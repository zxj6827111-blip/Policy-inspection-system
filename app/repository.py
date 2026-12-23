from __future__ import annotations

import hashlib
import json
from datetime import date, datetime, timedelta, timezone
from typing import Any

from app.db import Database, utc_now
from app.findings_model import (
    EFFECTIVE_FINDING_SQL, OPEN_PROBLEM_RULE, RECTIFIED_BY_LATER_SCAN, STRICT_AUTO_CONFIRM_RULES,
    legacy_review_status, map_legacy_status_to_machine,
)
from app.rules import EvaluatedFindings, RULE_VERSIONS
from app.domain import Finding, PolicyListItem, PolicyRecord


PAGE_LINK_CHECK_VERSION = 2


def refresh_job_counts(conn, job_id: int) -> dict[str, int]:
    """Refresh on the writer connection; progress must never add another delta."""
    from app.finding_counts import compute_counts_from_rows

    rows = conn.execute(
        f"""SELECT rule_code, machine_status, human_status, review_status,
            allow_customer_output FROM rule_findings f
            WHERE f.job_id=? AND {EFFECTIVE_FINDING_SQL}""", (job_id,),
    )
    counts = compute_counts_from_rows([dict(row) for row in rows])
    columns = ", ".join(f"{key}=?" for key in counts)
    conn.execute(f"UPDATE scan_jobs SET {columns} WHERE id=?", (*counts.values(), job_id))
    return counts


def _hash(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _key(row: dict) -> str:
    return row["stable_key"] or f"{row['document_id']}:{row['rule_code']}"


def _review(conn, previous: dict | None, fingerprint: str, version: str):
    """Never infer a decision from the legacy UI projection or an unaudited field."""
    if previous is None:
        return "unreviewed", None, None, False
    # A direct review always supersedes an inherited event. Do not silently
    # turn one vote or an unresolved disagreement into a final decision.
    event = conn.execute(
        """SELECT fr.* FROM finding_reviews fr WHERE fr.finding_id=?
           ORDER BY fr.id DESC LIMIT 1""", (previous["id"],),
    ).fetchone()
    if not event and previous["review_origin_event_id"]:
        event = conn.execute(
            """SELECT fr.* FROM finding_reviews fr
               JOIN rule_findings original ON original.id=fr.finding_id
               JOIN scan_jobs j ON j.id=original.job_id AND j.deleted_at IS NULL
               WHERE fr.id=? AND fr.finding_id=? AND original.document_id=?
                 AND original.rule_code=? AND original.rule_version=?
                 AND original.evidence_fingerprint=? AND NOT EXISTS (
                     SELECT 1 FROM finding_reviews r WHERE r.finding_id=fr.finding_id AND r.id>fr.id
                 )""",
            (previous["review_origin_event_id"], previous["review_origin_id"],
             previous["document_id"], previous["rule_code"], version, fingerprint),
        ).fetchone()
    status = previous["human_status"] or "unreviewed"
    if status == "unreviewed" and not event:
        return status, None, None, bool(previous["manual_recheck"])
    if (
        event and status in {"human_confirmed", "human_dismissed", "needs_more_evidence"}
        and event["decision"] == status and event["created_at"]
        and event["reviewer_username"] not in ("", "legacy", None)
        and previous["rule_version"] == version
        and fingerprint and previous["evidence_fingerprint"] == fingerprint
        and not conn.execute(
            """SELECT 1 FROM review_assignments WHERE finding_id IN (?,?)
               AND consistency NOT IN ('agree','arbitrated')""",
            (previous["id"], event["finding_id"]),
        ).fetchone()
    ):
        return status, event["finding_id"], event["id"], False
    return "unreviewed", None, None, True


def _machine_policy(conn, code: str, version: str, machine: str, manual: bool, now: str):
    if machine in {"pending", "confirmed", "dismissed"}:
        machine = map_legacy_status_to_machine(machine, code)
    authorized = code in STRICT_AUTO_CONFIRM_RULES and not manual and conn.execute(
        """SELECT 1 FROM rule_versions WHERE rule_id=? AND version=?
           AND julianday(effective_from)<=julianday(?)
           AND (effective_to IS NULL OR julianday(effective_to)>julianday(?))
           AND degraded=0 AND auto_confirm_allowed=1 AND allow_customer_output=1""",
        (code, version, now, now),
    ).fetchone() is not None
    if machine == "confirmed_by_rule" and not authorized:
        machine = "suspected"
    return machine, int(authorized)


def _store_observations(conn, job_id, document_id, scope, findings, now, snapshot_hash):
    # Only a real, complete engine evaluation may attest to a pass.
    outcomes = dict.fromkeys((code for code in RULE_VERSIONS if not code.startswith("JS-")), "not_run")
    if isinstance(findings, EvaluatedFindings):
        outcomes.update(findings.outcomes)
    versions = dict(RULE_VERSIONS)
    for finding in findings:
        versions[finding.rule_code] = finding.rule_version
        outcomes[finding.rule_code] = "hit"
    conn.executemany(
        """INSERT INTO rule_observations(
           job_id,document_id,rule_code,rule_version,site_scope,outcome,observed_at,snapshot_hash)
           VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(job_id,document_id,rule_code) DO UPDATE SET
           rule_version=excluded.rule_version,site_scope=excluded.site_scope,
           outcome=excluded.outcome,observed_at=excluded.observed_at,snapshot_hash=excluded.snapshot_hash
           WHERE rule_version<>excluded.rule_version OR site_scope<>excluded.site_scope
             OR outcome<>excluded.outcome OR snapshot_hash<>excluded.snapshot_hash""",
        [(job_id, document_id, code, versions[code], scope, result, now, snapshot_hash)
         for code, result in outcomes.items()],
    )
    return outcomes


def _withdraw_unsupported_closures(conn, job_id: int, document_id: int) -> None:
    """Append at most one withdrawal per previously supported transition.

    Scope is intentionally limited to the same job and document. Other rules
    keep their own valid proof and prior jobs keep their own histories.
    """
    conn.execute(
        """INSERT INTO finding_closure_events(
               transition_id,event,reason,baseline_finding_id,rule_version,site_scope,
               observed_at,snapshot_id,captured_at,snapshot_hash,snapshot_json,recorded_at)
           SELECT t.id,'withdrawn',COALESCE(o.outcome,'missing') || ': proof no longer current',
                  e.baseline_finding_id,e.rule_version,e.site_scope,e.observed_at,
                  e.snapshot_id,e.captured_at,e.snapshot_hash,'',?
           FROM finding_transitions t
           JOIN finding_closure_events e ON e.id=(
               SELECT MAX(e2.id) FROM finding_closure_events e2 WHERE e2.transition_id=t.id)
           LEFT JOIN rule_observations o ON o.job_id=t.job_id AND o.document_id=t.document_id
               AND o.rule_code=t.rule_code
           WHERE t.job_id=? AND t.document_id=? AND t.kind='closed' AND e.event='observed_pass'
             AND NOT EXISTS (SELECT 1 FROM supported_finding_closures c WHERE c.id=t.id)""",
        (utc_now(), job_id, document_id),
    )


def _attest_closure(conn, old: dict, job_id: int, key: str, snapshot) -> int:
    """Attach proof to the exact original case, even after a withdrawn retry."""
    cursor = conn.execute(
        """INSERT INTO finding_closure_events(
               transition_id,event,reason,baseline_finding_id,rule_version,site_scope,
               observed_at,snapshot_id,captured_at,snapshot_hash,snapshot_json,recorded_at)
           SELECT t.id,'observed_pass','same rule, version, site and document',?,?,?,?,?,?,?,?,?
           FROM finding_transitions t WHERE t.kind='closed' AND t.job_id=? AND t.document_id=?
             AND t.baseline_job_id=? AND t.rule_code=? AND t.stable_key=?
             AND NOT EXISTS (SELECT 1 FROM supported_finding_closures c WHERE c.id=t.id)""",
        (old["id"], old["checked_version"], old["checked_site"], old["observed_at"],
         snapshot["id"], snapshot["captured_at"], old["snapshot_hash"], snapshot["raw_json"], utc_now(),
         job_id, old["document_id"], old["job_id"], old["rule_code"], key),
    )
    return cursor.rowcount


class Repository:
    def __init__(self, db: Database):
        self.db = db

    def save_record(self, job_id: int, record: PolicyRecord, findings: list[Finding]) -> int:
        raw = record.snapshot_payload()
        raw["published_date"] = record.published_date.isoformat() if record.published_date else None
        raw["authored_date"] = record.authored_date.isoformat() if record.authored_date else None
        content_hash = _hash(raw)
        if isinstance(findings, EvaluatedFindings) and findings.input_hash != content_hash:
            raise ValueError("规则评估与待存档快照不一致，须重新评估")
        now = utc_now()
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not conn.execute("SELECT 1 FROM scan_jobs WHERE id=? AND deleted_at IS NULL", (job_id,)).fetchone():
                raise ValueError("任务已删除或不存在")
            existing = conn.execute("SELECT id FROM policy_documents WHERE url=?", (record.url,)).fetchone()
            if existing:
                document_id = int(existing["id"])
                conn.execute(
                    """UPDATE policy_documents SET district=?,source_id=?,source_site=?,title=?,issuing_agency=?,page_document_number=?,
                    published_date=?,authored_date=?,body_text=?,topic_category=?,disclosure_attribute=?,content_hash=?,last_seen_job_id=?,last_seen_at=?,
                    last_detail_checked_at=? WHERE id=?""",
                    (record.district, record.source_id, record.source_site, record.title, record.issuing_agency, record.page_document_number,
                     raw["published_date"], raw["authored_date"], record.body_text, record.topic_category,
                     record.disclosure_attribute, content_hash, job_id, now, now, document_id),
                )
            else:
                cur = conn.execute(
                    """INSERT INTO policy_documents(district,source_id,source_site,url,title,issuing_agency,page_document_number,
                    published_date,authored_date,body_text,topic_category,disclosure_attribute,content_hash,last_detail_checked_at,first_seen_job_id,
                    last_seen_job_id,first_seen_at,last_seen_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (record.district, record.source_id, record.source_site, record.url, record.title, record.issuing_agency,
                     record.page_document_number, raw["published_date"], raw["authored_date"], record.body_text,
                     record.topic_category, record.disclosure_attribute, content_hash, now, job_id, job_id, now, now),
                )
                document_id = int(cur.lastrowid)
            # Preserve the pre-upgrade evidence before changing a same-job snapshot.
            # A genuinely absent snapshot stays explicitly unavailable.
            conn.execute(
                f"""INSERT OR IGNORE INTO finding_snapshots(finding_id,raw_json,captured_at)
                    SELECT f.id,COALESCE(ds.raw_json,'{{}}'),COALESCE(ds.captured_at,'')
                    FROM rule_findings f LEFT JOIN document_snapshots ds
                      ON ds.job_id=f.job_id AND ds.document_id=f.document_id
                    WHERE f.job_id=? AND f.document_id=? AND {EFFECTIVE_FINDING_SQL}""",
                (job_id, document_id),
            )
            snapshot_json = json.dumps(raw, ensure_ascii=False)
            scope = record.source_site or record.district
            conn.execute(
                """INSERT INTO document_snapshots(job_id,document_id,captured_at,raw_json)
                   VALUES(?,?,?,?) ON CONFLICT(job_id,document_id) DO UPDATE SET
                   captured_at=excluded.captured_at,raw_json=excluded.raw_json,source_snapshot_id=NULL
                   WHERE raw_json<>excluded.raw_json OR source_snapshot_id IS NOT NULL""",
                (job_id, document_id, now, snapshot_json),
            )
            outcomes = _store_observations(
                conn, job_id, document_id, scope, findings, now, hashlib.sha256(snapshot_json.encode()).hexdigest(),
            )
            if isinstance(findings, EvaluatedFindings) and record.district in {"淮安市", "宿迁市"}:
                payload = json.dumps(findings.regional_checks, ensure_ascii=False, sort_keys=True)
                conn.execute(
                    """INSERT INTO regional_policy_ledger(job_id,document_id,site_scope,snapshot_hash,checks_json,checks_hash)
                       VALUES(?,?,?,?,?,?) ON CONFLICT(job_id,document_id) DO UPDATE SET
                       site_scope=excluded.site_scope, snapshot_hash=excluded.snapshot_hash,
                       checks_json=excluded.checks_json, checks_hash=excluded.checks_hash""",
                    (job_id, document_id, scope, hashlib.sha256(snapshot_json.encode()).hexdigest(),
                     payload, hashlib.sha256(payload.encode()).hexdigest()),
                )
            prior_rows = [dict(row) for row in conn.execute(
                f"""SELECT f.* FROM rule_findings f WHERE f.document_id=? AND f.job_id<=?
                    AND {EFFECTIVE_FINDING_SQL} AND {RECTIFIED_BY_LATER_SCAN}
                    ORDER BY f.job_id DESC,f.id DESC""", (document_id, job_id),
            )]
            previous_by_key = {}
            for row in prior_rows:
                previous_by_key.setdefault(_key(row), row)

            new_ids = {}
            for f in findings:
                # A rule may report several distinct attachments on a document.
                stable_key = f"{document_id}:{f.rule_code}"
                if f.rule_code.startswith(("PDF-", "ATT-")):
                    stable_key += ":" + _hash([f.page_value, f.body_value, f.evidence, f.evidence_fields])
                version = f.rule_version or "1.0.0"
                fingerprint = _hash([stable_key, version, content_hash, f.detail, f.page_value,
                                     f.body_value, f.evidence, f.evidence_fields])
                if stable_key in new_ids:
                    continue
                prev = previous_by_key.get(stable_key)
                human, origin_id, event_id, manual = _review(conn, prev, fingerprint, version)
                machine, allow = _machine_policy(
                    conn, f.rule_code, version, f.machine_status or f.status, manual, now,
                )
                if (
                    prev and prev["job_id"] == job_id
                    and prev["evidence_fingerprint"] == fingerprint
                    and prev["human_status"] == human and prev["machine_status"] == machine
                    and prev["allow_customer_output"] == allow and prev["review_origin_event_id"] == event_id
                    and prev["reused_from_id"] is None
                ):
                    new_ids[stable_key] = prev["id"]
                    continue
                confidence = float(f.confidence or 0)
                cur = conn.execute(
                    """INSERT INTO rule_findings(
                        job_id,document_id,rule_code,category,severity,review_status,detail,
                        page_value,body_value,evidence,created_at,
                        machine_status,human_status,rule_version,confidence,allow_customer_output,evidence_json,
                        lineage_key,stable_key,evidence_fingerprint,review_origin_id,review_origin_event_id,
                        site_scope,manual_recheck
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        job_id, document_id, f.rule_code, f.category, f.severity,
                        legacy_review_status(machine, human), f.detail, f.page_value, f.body_value,
                        f.evidence, now, machine, human, version, confidence, allow,
                        json.dumps(f.evidence_fields or [], ensure_ascii=False),
                        stable_key, stable_key, fingerprint, origin_id, event_id, scope, int(manual),
                    ),
                )
                finding_id = int(cur.lastrowid)
                new_ids[stable_key] = finding_id
                conn.execute("INSERT INTO finding_snapshots VALUES (?,?,?)", (finding_id, snapshot_json, now))
                fields = list(getattr(f, "evidence_fields", None) or [])
                if not fields:
                    for field_name, raw, source in (
                        ("page_value", f.page_value, "page"),
                        ("body_value", f.body_value, "body"),
                        ("evidence", f.evidence, "mixed"),
                        ("detail", f.detail, "system"),
                    ):
                        if raw:
                            fields.append(
                                {
                                    "field_name": field_name,
                                    "raw_value": raw,
                                    "source_type": source,
                                    "excerpt": str(raw)[:500],
                                }
                            )
                for item in fields:
                    conn.execute(
                        """INSERT INTO finding_evidence(
                            finding_id, evidence_type, source_type, source_url, field_name,
                            raw_value, normalized_value, excerpt, confidence, created_at
                        ) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                        (
                            finding_id,
                            item.get("evidence_type", "field"),
                            item.get("source_type", "page"),
                            item.get("source_url", record.url),
                            item.get("field_name", ""),
                            item.get("raw_value", ""),
                            item.get("normalized_value", item.get("raw_value", "")),
                            item.get("excerpt", str(item.get("raw_value", ""))[:500]),
                            float(item.get("confidence", confidence) or confidence),
                            now,
                        ),
                    )

            # Preserve independent specialist results. Missing evidence on a same-job
            # retry is not a pass and does not erase the last evidenced observation.
            for old in prior_rows:
                if old["job_id"] != job_id:
                    continue
                new_id = new_ids.get(_key(old))
                if new_id == old["id"]:
                    continue
                if new_id is None and (
                    outcomes.get(old["rule_code"]) != "pass" or old["site_scope"] != scope
                    or old["rule_version"] != RULE_VERSIONS.get(old["rule_code"])
                ):
                    continue
                conn.execute(
                    """UPDATE rule_findings SET is_current=0, superseded_by=?, superseded_at=?
                       WHERE id=?""", (new_id, now, old["id"]),
                )
            self._reconcile(conn, job_id, document_id, fresh_evaluation=isinstance(findings, EvaluatedFindings))
            refresh_job_counts(conn, job_id)
            return document_id

    def record_scan_item(
        self, job_id: int, item: PolicyListItem, *, detail_status: str, header_detected: bool = False,
        source_id: str = "", topic_category: str = "", disclosure_attribute: str = "",
        authored_date: date | None = None, page_document_number: str = "", published_date: date | None = None,
        issuing_agency: str = "", missing_fields: list[str] | None = None, document_id: int | None = None,
        reused_document_id: int | None = None, baseline_job_id: int | None = None, reason: str = "",
        link_check_version: int = PAGE_LINK_CHECK_VERSION,
    ) -> None:
        """记录列表条目详情结果。

        快照条目有稳定身份时按 URL 幂等更新；位置已被其他稳定条目占用时改用负数
        item_index 保留审计行。旧的非快照路径仍按页码位置 upsert。
        """
        listed = item.published_date.isoformat() if item.published_date else None
        authored = authored_date.isoformat() if authored_date else None
        published = published_date.isoformat() if published_date else None
        missing_json = json.dumps(missing_fields or [], ensure_ascii=False)
        now = utc_now()
        with self.db.connect() as conn:
            if getattr(item, "stable_id", None):
                existing = conn.execute(
                    """SELECT id FROM scan_item_results
                    WHERE job_id=? AND target_key=? AND url=?
                    ORDER BY checked_at DESC LIMIT 1""",
                    (job_id, item.source_key, item.url),
                ).fetchone()
                existing_id = int(existing["id"]) if existing else None
                item_index = self._conflict_safe_item_index(
                    conn,
                    job_id=job_id,
                    target_key=item.source_key,
                    page_number=item.page_number,
                    item_index=item.item_index,
                    existing_result_id=existing_id,
                )
                if existing_id is not None:
                    conn.execute(
                        """UPDATE scan_item_results SET page_number=?,item_index=?,title=?,listed_date=?,
                        detail_status=?,header_detected=?,source_id=?,topic_category=?,disclosure_attribute=?,
                        authored_date=?,page_document_number=?,published_date=?,issuing_agency=?,
                        missing_fields_json=?,document_id=?,reused_document_id=?,baseline_job_id=?,
                        link_check_version=?,reason=?,checked_at=?,source_label=?,channel_id=?
                        WHERE id=?""",
                        (
                            item.page_number, item_index, item.title, listed, detail_status,
                            int(header_detected), source_id, topic_category, disclosure_attribute,
                            authored, page_document_number, published, issuing_agency, missing_json,
                            document_id, reused_document_id, baseline_job_id, link_check_version, reason, now,
                            item.source_site, item.source_channel_id, existing_id,
                        ),
                    )
                    return
                conn.execute(
                    """INSERT INTO scan_item_results(job_id,target_key,source_label,channel_id,page_number,item_index,title,url,
                    listed_date,detail_status,header_detected,source_id,topic_category,disclosure_attribute,authored_date,
                    page_document_number,published_date,issuing_agency,missing_fields_json,document_id,reused_document_id,
                    baseline_job_id,link_check_version,reason,checked_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        job_id, item.source_key, item.source_site, item.source_channel_id, item.page_number, item_index,
                        item.title, item.url, listed, detail_status,
                        int(header_detected), source_id, topic_category, disclosure_attribute,
                        authored, page_document_number, published, issuing_agency,
                        missing_json, document_id, reused_document_id,
                        baseline_job_id, link_check_version, reason, now,
                    ),
                )
                return
            conn.execute(
                """INSERT INTO scan_item_results(job_id,target_key,source_label,channel_id,page_number,item_index,title,url,
                listed_date,detail_status,header_detected,source_id,topic_category,disclosure_attribute,authored_date,
                page_document_number,published_date,issuing_agency,missing_fields_json,document_id,reused_document_id,
                baseline_job_id,link_check_version,reason,checked_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(job_id,target_key,page_number,item_index) DO UPDATE SET title=excluded.title,url=excluded.url,
                listed_date=excluded.listed_date,detail_status=excluded.detail_status,header_detected=excluded.header_detected,
                source_id=excluded.source_id,topic_category=excluded.topic_category,
                disclosure_attribute=excluded.disclosure_attribute,authored_date=excluded.authored_date,
                page_document_number=excluded.page_document_number,published_date=excluded.published_date,
                issuing_agency=excluded.issuing_agency,missing_fields_json=excluded.missing_fields_json,
                document_id=excluded.document_id,reused_document_id=excluded.reused_document_id,
                baseline_job_id=excluded.baseline_job_id,link_check_version=excluded.link_check_version,
                reason=excluded.reason,checked_at=excluded.checked_at""",
                (
                    job_id, item.source_key, item.source_site, item.source_channel_id, item.page_number, item.item_index,
                    item.title, item.url, listed, detail_status,
                    int(header_detected), source_id, topic_category, disclosure_attribute,
                    authored, page_document_number, published, issuing_agency,
                    missing_json, document_id, reused_document_id,
                    baseline_job_id, link_check_version, reason, now,
                ),
            )

    def _conflict_safe_item_index(
        self,
        conn,
        *,
        job_id: int,
        target_key: str,
        page_number: int,
        item_index: int,
        existing_result_id: int | None = None,
    ) -> int:
        position_conflict = conn.execute(
            """SELECT id FROM scan_item_results
            WHERE job_id=? AND target_key=? AND page_number=? AND item_index=?
              AND (? IS NULL OR id!=?)
            LIMIT 1""",
            (job_id, target_key, page_number, item_index, existing_result_id, existing_result_id),
        ).fetchone()
        if not position_conflict:
            return item_index
        if existing_result_id is not None:
            existing = conn.execute(
                "SELECT item_index FROM scan_item_results WHERE id=?", (existing_result_id,),
            ).fetchone()
            if existing and int(existing["item_index"]) < 0:
                existing_index = int(existing["item_index"])
                negative_conflict = conn.execute(
                    """SELECT id FROM scan_item_results
                    WHERE job_id=? AND target_key=? AND page_number=? AND item_index=? AND id!=?
                    LIMIT 1""",
                    (job_id, target_key, page_number, existing_index, existing_result_id),
                ).fetchone()
                if not negative_conflict:
                    return existing_index
        row = conn.execute(
            """SELECT MIN(item_index) AS min_index FROM scan_item_results
            WHERE job_id=? AND target_key=? AND page_number=? AND item_index<0""",
            (job_id, target_key, page_number),
        ).fetchone()
        min_index = int(row["min_index"]) if row and row["min_index"] is not None else 0
        return min_index - 1 if min_index < 0 else -1

    def baseline_item(self, baseline_job_id: int, item: PolicyListItem) -> dict | None:
        with self.db.connect() as conn:
            row = conn.execute(
                f"""SELECT s.*,
                EXISTS(
                    SELECT 1 FROM link_checks l
                    WHERE l.job_id=s.job_id
                      AND l.document_id=COALESCE(s.document_id,s.reused_document_id)
                      AND (l.visible=0 OR l.review_status='legacy_hidden'
                           OR TRIM(COALESCE(l.source_area,''))=''
                           OR TRIM(COALESCE(l.source_page_url,''))='')
                ) AS has_legacy_hidden_links,
                EXISTS(
                    SELECT 1 FROM rule_findings f
                    WHERE f.document_id=COALESCE(s.document_id,s.reused_document_id)
                      AND {OPEN_PROBLEM_RULE}
                      AND COALESCE(f.human_status, '') <> 'human_dismissed'
                ) AS has_open_findings,
                EXISTS(
                    SELECT 1 FROM link_checks l
                    WHERE l.document_id=COALESCE(s.document_id,s.reused_document_id)
                      AND l.link_kind='附件'
                ) AS has_attachment_checks,
                EXISTS(
                    SELECT 1 FROM policy_documents d
                    WHERE d.id=COALESCE(s.document_id,s.reused_document_id)
                      AND d.body_text LIKE '%附件%'
                ) AS declares_attachment,
                EXISTS(
                    SELECT 1 FROM link_checks l
                    WHERE l.document_id=COALESCE(s.document_id,s.reused_document_id)
                      AND l.result='broken'
                      AND l.status_code IS NULL
                      AND COALESCE(l.error_type,'')='click_no_response'
                ) AS has_unevidenced_broken_links
                FROM scan_item_results s JOIN scan_jobs j ON j.id=s.job_id AND j.deleted_at IS NULL
                WHERE s.job_id=? AND s.target_key=? AND s.url=?
                AND NOT EXISTS(SELECT 1 FROM document_snapshots ns JOIN scan_jobs nj ON nj.id=ns.job_id
                    WHERE ns.document_id=COALESCE(s.document_id,s.reused_document_id)
                    AND ns.job_id>s.job_id AND nj.deleted_at IS NULL)
                ORDER BY s.checked_at DESC LIMIT 1""",
                (baseline_job_id, item.source_key, item.url),
            ).fetchone()
        return dict(row) if row else None

    def current_job_item(self, job_id: int, url: str) -> dict | None:
        """恢复任务时复用已落库的详情结果，避免同一 URL 再次访问目标站。"""
        with self.db.connect() as conn:
            row = conn.execute(
                """SELECT * FROM scan_item_results
                WHERE job_id=? AND url=? AND detail_status!='exception'
                ORDER BY CASE WHEN detail_status IN
                    ('checked_complete','checked_incomplete','no_header_pass',
                     'content_missing','content_displayed') THEN 0 ELSE 1 END,
                    checked_at DESC LIMIT 1""",
                (job_id, url),
            ).fetchone()
        return dict(row) if row else None

    def scan_item_count(self, job_id: int) -> int:
        # 列表外复验行用 page_number=0/item_index<0 作哨兵，不属于列表项，
        # 不能拿来和 generation 的列表条目数做覆盖校验。
        with self.db.connect() as conn:
            return int(conn.execute(
                "SELECT COUNT(*) FROM scan_item_results WHERE job_id=?"
                " AND NOT (page_number=0 AND item_index<0)", (job_id,)
            ).fetchone()[0])

    def copy_baseline_findings(self, baseline_job_id: int, job_id: int, document_id: int) -> list[Finding]:
        """Copy an observation once; never manufacture a fresh pass or a review."""
        if baseline_job_id >= job_id:
            return []
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            snapshot = conn.execute(
                """SELECT s.* FROM document_snapshots s JOIN scan_jobs j ON j.id=s.job_id
                   WHERE s.job_id=? AND s.document_id=? AND j.deleted_at IS NULL
                   AND EXISTS(SELECT 1 FROM scan_jobs WHERE id=? AND deleted_at IS NULL)
                   AND NOT EXISTS(SELECT 1 FROM document_snapshots n
                                  JOIN scan_jobs v ON v.id=n.job_id AND v.deleted_at IS NULL
                                  WHERE n.document_id=s.document_id AND n.job_id>s.job_id AND n.job_id<=?)""",
                (baseline_job_id, document_id, job_id, job_id),
            ).fetchone()
            if not snapshot:
                return []
            conn.execute(
                """INSERT INTO document_snapshots(job_id,document_id,captured_at,raw_json,source_snapshot_id)
                   VALUES (?,?,?,?,?)""",
                (job_id, document_id, snapshot["captured_at"], snapshot["raw_json"],
                 snapshot["source_snapshot_id"] or snapshot["id"]),
            )
            rows = conn.execute(
                f"""SELECT f.* FROM rule_findings f WHERE f.job_id=? AND f.document_id=?
                    AND {OPEN_PROBLEM_RULE}
                    AND NOT EXISTS (SELECT 1 FROM rule_findings n
                                    WHERE n.job_id=? AND n.document_id=f.document_id
                                    AND n.stable_key=f.stable_key)""",
                (baseline_job_id, document_id, job_id),
            ).fetchall()
            now = utc_now()
            findings: list[Finding] = []
            for source in rows:
                row = dict(source)
                code, version = row["rule_code"], row["rule_version"]
                human, origin, event, manual = _review(conn, row, row["evidence_fingerprint"], version)
                machine, allow = _machine_policy(
                    conn, code, version, row["machine_status"] or row["review_status"], manual, now,
                )
                # Reuse can narrow, never expand, the original permission.
                allow = min(int(row["allow_customer_output"] or 0), allow)
                if not allow and machine == "confirmed_by_rule":
                    machine = "suspected"
                review_status = legacy_review_status(machine, human)
                cur = conn.execute(
                    """INSERT INTO rule_findings(
                        job_id,document_id,rule_code,category,severity,review_status,detail,
                        page_value,body_value,evidence,created_at,
                        machine_status,human_status,rule_version,confidence,allow_customer_output,evidence_json,
                        lineage_key,stable_key,evidence_fingerprint,review_origin_id,review_origin_event_id,
                        site_scope,manual_recheck,reused_from_id
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        job_id, document_id, code, row["category"], row["severity"], review_status,
                        row["detail"], row["page_value"], row["body_value"], row["evidence"], now,
                        machine, human, version, row["confidence"], allow, row["evidence_json"],
                        _key(row), _key(row), row["evidence_fingerprint"], origin, event,
                        row["site_scope"], int(manual), row["id"],
                    ),
                )
                fid = int(cur.lastrowid)
                conn.execute(
                    """INSERT INTO finding_snapshots(finding_id,raw_json,captured_at)
                       SELECT ?,raw_json,captured_at FROM finding_snapshots WHERE finding_id=?""",
                    (fid, row["id"]),
                )
                conn.execute(
                    """INSERT INTO finding_evidence(
                       finding_id,evidence_type,source_type,source_url,field_name,
                       raw_value,normalized_value,excerpt,confidence,created_at)
                       SELECT ?,evidence_type,source_type,source_url,field_name,
                       raw_value,normalized_value,excerpt,confidence,created_at
                       FROM finding_evidence WHERE finding_id=?""", (fid, row["id"]),
                )
                findings.append(Finding(
                    code, row["category"], row["severity"], review_status, row["detail"],
                    row["page_value"], row["body_value"], row["evidence"],
                    machine_status=machine, human_status=human, rule_version=version,
                    confidence=row["confidence"], allow_customer_output=bool(allow),
                ))
            refresh_job_counts(conn, job_id)
            return findings

    def copy_baseline_link_checks(self, baseline_job_id: int, job_id: int, document_id: int) -> None:
        """沿用未变化文件的外链检查结论，保证增量导出仍能呈现既有外链问题。"""
        with self.db.connect() as conn:
            rows = conn.execute(
                """SELECT link_kind,original_url,final_url,status_code,result,error_type,page_title,
                checked_at,redirect_chain_json,source_area,link_text,source_page_url,interaction_type,
                visible,review_status,evidence FROM link_checks
                WHERE job_id=? AND document_id=?
                  AND visible=1 AND review_status!='legacy_hidden'
                  AND TRIM(COALESCE(source_area,''))!=''
                  AND TRIM(COALESCE(source_page_url,''))!=''""",
                (baseline_job_id, document_id),
            ).fetchall()
            conn.executemany(
                """INSERT INTO link_checks(job_id,document_id,link_kind,original_url,final_url,status_code,result,
                error_type,page_title,checked_at,redirect_chain_json,source_area,link_text,source_page_url,
                interaction_type,visible,review_status,evidence) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(job_id,document_id,original_url,source_area,source_page_url,link_text) DO UPDATE SET
                link_kind=excluded.link_kind,final_url=excluded.final_url,status_code=excluded.status_code,
                result=excluded.result,error_type=excluded.error_type,page_title=excluded.page_title,
                checked_at=excluded.checked_at,redirect_chain_json=excluded.redirect_chain_json,
                interaction_type=excluded.interaction_type,visible=excluded.visible,
                review_status=excluded.review_status,evidence=excluded.evidence""",
                [
                    (
                        job_id, document_id, row["link_kind"], row["original_url"], row["final_url"],
                        row["status_code"], row["result"], row["error_type"], row["page_title"],
                        row["checked_at"], row["redirect_chain_json"], row["source_area"], row["link_text"],
                        row["source_page_url"], row["interaction_type"], row["visible"], row["review_status"],
                        row["evidence"],
                    )
                    for row in rows
                ],
            )

    def vanished_open_findings(self, job_id: int, target, limit: int = 400) -> list[dict]:
        """本轮没在列表里出现、但库里仍挂着未关闭问题的文档。

        增量只按当期列表建队列，这类文档永远不会被重开：既确认不了问题是否还在，
        也销不掉号。候选只从「未关闭问题」这一小撮行出发，并用 (job_id,target_key,url)
        索引判断本轮有没有复验过——按 url 全表比对会在两万多条的来源上先把扫描拖慢。
        """
        with self.db.connect() as conn:
            rows = conn.execute(
                f"""SELECT d.id AS document_id, d.url AS url, d.title AS title,
                          (SELECT i.stable_id FROM source_inventory i
                           WHERE i.target_key=? AND i.url=d.url LIMIT 1) AS stable_id,
                          COUNT(DISTINCT f.rule_code) AS open_rules
                   FROM rule_findings f
                   JOIN policy_documents d ON d.id=f.document_id
                   WHERE (f.allow_customer_output=1 OR f.human_status='human_confirmed')
                     AND f.human_status<>'human_dismissed' AND f.job_id<>?
                     AND d.source_site=? AND {OPEN_PROBLEM_RULE}
                     AND NOT EXISTS (SELECT 1 FROM scan_item_results n
                                     WHERE n.job_id=? AND n.target_key=? AND n.url=d.url)
                   GROUP BY d.id
                   ORDER BY open_rules DESC, d.url LIMIT ?""",
                (target.key, job_id, target.label, job_id, target.key, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def close_open_findings_as_vanished(self, job_id: int, document_id: int, note: str) -> int:
        """Compatibility entry: a missing/offline page is not affirmative remediation evidence."""
        self.note_unavailable(job_id, document_id, "insufficient")
        return 0

    def note_unavailable(self, job_id: int, document_id: int, outcome: str) -> None:
        if outcome not in {"insufficient", "collection_error", "not_applicable"}:
            raise ValueError("缺证记录不接受通过结论")
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not conn.execute("SELECT 1 FROM scan_jobs WHERE id=? AND deleted_at IS NULL", (job_id,)).fetchone():
                return
            # A retry may fail after this very job already reported a clean page;
            # that earlier grant would otherwise hide the row from OPEN_PROBLEM_RULE.
            conn.execute(
                """UPDATE rule_observations SET outcome=?,observed_at=?,snapshot_hash=''
                   WHERE job_id=? AND document_id=? AND outcome<>?""",
                (outcome, utc_now(), job_id, document_id, outcome),
            )
            _withdraw_unsupported_closures(conn, job_id, document_id)
            conn.execute(
                """INSERT INTO rule_observations(job_id,document_id,rule_code,rule_version,site_scope,outcome,observed_at)
                   SELECT ?,document_id,rule_code,rule_version,site_scope,?,? FROM rule_findings f
                   WHERE document_id=? AND job_id<? AND """ + OPEN_PROBLEM_RULE + """
                   ON CONFLICT(job_id,document_id,rule_code) DO NOTHING""",
                (job_id, outcome, utc_now(), document_id, job_id),
            )

    def document(self, document_id: int) -> dict | None:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM policy_documents WHERE id=?", (document_id,)).fetchone()
        return dict(row) if row else None

    def reconcile_rectifications(self, job_id: int, document_id: int) -> dict[str, int]:
        """Audit a persisted result. Never issue new proof from a replay alone."""
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            return self._reconcile(conn, job_id, document_id)

    @staticmethod
    def _reconcile(conn, job_id: int, document_id: int, *, fresh_evaluation: bool = False) -> dict[str, int]:
        counts = {"closed": 0, "reconfirmed_after_dismissal": 0}
        _withdraw_unsupported_closures(conn, job_id, document_id)
        snapshot = conn.execute(
            """SELECT s.* FROM document_snapshots s JOIN scan_jobs j ON j.id=s.job_id
               WHERE s.job_id=? AND s.document_id=? AND j.deleted_at IS NULL
               AND s.source_snapshot_id IS NULL""", (job_id, document_id),
        ).fetchone()
        if not snapshot:
            return counts
        doc = json.loads(snapshot["raw_json"])
        snapshot_hash = hashlib.sha256(snapshot["raw_json"].encode()).hexdigest()
        current = {_key(dict(r)): dict(r) for r in conn.execute(
            f"""SELECT f.* FROM rule_findings f WHERE f.job_id=? AND f.document_id=?
                AND {EFFECTIVE_FINDING_SQL}""", (job_id, document_id),
        )}
        # Compare with the latest observation *before* this job, after filtering
        # deleted jobs and already closed cases. Never mutate old job findings.
        earlier = conn.execute(
            f"""SELECT f.*,o.outcome,o.rule_version AS checked_version,o.site_scope AS checked_site,
                       o.observed_at,o.snapshot_hash
                FROM rule_findings f JOIN rule_observations o
                  ON o.job_id=? AND o.document_id=f.document_id AND o.rule_code=f.rule_code
                WHERE f.document_id=? AND f.job_id<? AND {EFFECTIVE_FINDING_SQL}
                  AND {RECTIFIED_BY_LATER_SCAN}
                ORDER BY f.job_id DESC,f.id DESC""", (job_id, document_id, job_id),
        ).fetchall()
        seen = set()
        for row in earlier:
            old = dict(row)
            key, code = _key(old), old["rule_code"]
            if key in seen:
                continue
            seen.add(key)
            new = current.get(key)
            if old["human_status"] == "human_dismissed" and new and old["outcome"] == "hit":
                kind = "reconfirmed_after_dismissal"
            elif (
                fresh_evaluation and not new and old["outcome"] == "pass"
                and key == f"{document_id}:{code}"
                and old["rule_version"] == old["checked_version"]
                and old["snapshot_hash"] == snapshot_hash
                and old["site_scope"] and old["site_scope"] == old["checked_site"]
                and old["human_status"] != "human_dismissed"
                and old["machine_status"] not in {"auto_excluded", "insufficient_data", "collection_error"}
            ):
                kind = "closed"
            else:
                continue
            cursor = conn.execute(
                """INSERT INTO finding_transitions(
                    job_id,baseline_job_id,document_id,stable_key,rule_code,category,severity,
                    kind,detail,before_value,after_value,source_site,district,title,document_url,recorded_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(job_id,stable_key,kind) DO NOTHING""",
                (
                    job_id, old["job_id"], document_id, key, code, old["category"], old["severity"],
                    kind, old["detail"], old["page_value"], new["page_value"] if new else "",
                    doc["source_site"], doc["district"], doc["title"], doc["url"], utc_now(),
                ),
            )
            if kind == "closed":
                counts[kind] += _attest_closure(conn, old, job_id, key, snapshot)
            else:
                counts[kind] += cursor.rowcount
        return counts

    def incremental_decision(
        self, url: str, title: str, published_date: date | None, refresh_days: int = 30,
        job_id: int | None = None,
    ) -> tuple[bool, str, int | None]:
        """只有稳定元数据一致且近期检查过正文时才跳过详情。"""
        with self.db.connect() as conn:
            row = conn.execute(
                """SELECT d.id,d.title,d.published_date,d.last_detail_checked_at,j.action
                FROM policy_documents d LEFT JOIN scan_job_documents j ON j.document_id=d.id AND j.job_id=?
                WHERE d.url=?""", (job_id or -1, url)
            ).fetchone()
        if not row:
            return False, "新增文件", None
        if row["action"] == "checking_links":
            return False, "上次关联链接检查未完成", int(row["id"])
        if row["title"].strip() != title.strip():
            return False, "列表标题发生变化", int(row["id"])
        listed_date = published_date.isoformat() if published_date else None
        if listed_date and row["published_date"] != listed_date:
            return False, "发布日期发生变化", int(row["id"])
        checked = row["last_detail_checked_at"]
        if not checked:
            return False, "历史记录尚未建立正文复检时间", int(row["id"])
        try:
            checked_at = datetime.fromisoformat(checked)
            if checked_at.tzinfo is None:
                checked_at = checked_at.replace(tzinfo=timezone.utc)
        except ValueError:
            return False, "正文复检时间无效", int(row["id"])
        if datetime.now(timezone.utc) - checked_at > timedelta(days=refresh_days):
            return False, f"距上次正文检查超过{refresh_days}天", int(row["id"])
        return True, "URL、标题和发布日期未变化，且正文近期已检查", int(row["id"])

    def record_job_document(
        self, job_id: int, document_id: int, district: str, page_number: int,
        item_index: int, action: str, reason: str = ""
    ) -> None:
        now = utc_now()
        with self.db.connect() as conn:
            conn.execute(
                """INSERT INTO scan_job_documents(job_id,document_id,district,page_number,item_index,action,reason,recorded_at)
                VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(job_id,document_id) DO UPDATE SET
                page_number=excluded.page_number,item_index=excluded.item_index,action=excluded.action,
                reason=excluded.reason,recorded_at=excluded.recorded_at""",
                (job_id, document_id, district, page_number, item_index, action, reason, now),
            )
            conn.execute(
                "UPDATE policy_documents SET last_seen_job_id=?,last_seen_at=? WHERE id=?",
                (job_id, now, document_id),
            )

    def record_scan_exception(
        self, job_id: int, item: PolicyListItem, category: str, message: str, *, needs_review: bool = False,
    ) -> None:
        """保存单条政策异常，不写入不完整的政策正文。"""
        now = utc_now()
        with self.db.connect() as conn:
            conn.execute(
                """INSERT INTO scan_exceptions(job_id,district,page_number,item_index,title,url,category,
                first_error,last_error,status,retry_count,first_seen_at,last_checked_at,resolved_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,0,?,?,NULL)
                ON CONFLICT(job_id,url) DO UPDATE SET district=excluded.district,page_number=excluded.page_number,
                item_index=excluded.item_index,title=excluded.title,category=excluded.category,
                last_error=excluded.last_error,status=excluded.status,last_checked_at=excluded.last_checked_at,resolved_at=NULL""",
                (job_id, item.district, item.page_number, item.item_index, item.title, item.url, category,
                 message, message, "review_required" if needs_review else "pending", now, now),
            )

    def pending_scan_exceptions(self, job_id: int, district: str) -> list[dict]:
        with self.db.connect() as conn:
            rows = conn.execute(
                """SELECT * FROM scan_exceptions WHERE job_id=? AND district=? AND status='pending'
                ORDER BY page_number,item_index""",
                (job_id, district),
            ).fetchall()
        return [dict(row) for row in rows]

    def resolve_scan_exception(self, exception_id: int) -> None:
        now = utc_now()
        with self.db.connect() as conn:
            conn.execute(
                """UPDATE scan_exceptions SET status='resolved',retry_count=retry_count+1,last_checked_at=?,
                resolved_at=?,last_error='' WHERE id=?""",
                (now, now, exception_id),
            )

    def fail_scan_exception_retest(self, exception_id: int, message: str) -> None:
        now = utc_now()
        with self.db.connect() as conn:
            conn.execute(
                """UPDATE scan_exceptions SET status='review_required',retry_count=retry_count+1,
                last_error=?,last_checked_at=? WHERE id=?""",
                (message, now, exception_id),
            )

    def save_link_check(self, job_id: int, document_id: int, result: dict[str, Any], *, receipt=None) -> None:
        with self.db.connect() as conn:
            cursor = conn.execute(
                """INSERT INTO link_checks(job_id,document_id,link_kind,original_url,final_url,status_code,result,
                error_type,page_title,checked_at,redirect_chain_json,source_area,link_text,source_page_url,
                interaction_type,visible,review_status,evidence) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(job_id,document_id,original_url,source_area,source_page_url,link_text) DO UPDATE SET link_kind=excluded.link_kind,
                final_url=excluded.final_url,status_code=excluded.status_code,result=excluded.result,
                error_type=excluded.error_type,page_title=excluded.page_title,checked_at=excluded.checked_at,
                redirect_chain_json=excluded.redirect_chain_json,interaction_type=excluded.interaction_type,
                visible=excluded.visible,review_status=excluded.review_status,evidence=excluded.evidence RETURNING id""",
                (job_id, document_id, result["kind"], result["url"], result.get("final_url", ""),
                 result.get("status_code"), result["result"], result.get("error_type", ""),
                 result.get("page_title", ""), utc_now(),
                 json.dumps(result.get("redirect_chain", []), ensure_ascii=False),
                 result.get("source_area", ""), result.get("link_text", ""), result.get("source_page_url", ""),
                 result.get("interaction_type", ""), int(bool(result.get("visible", True))),
                 result.get("review_status", "confirmed"), result.get("evidence", "")),
            )
            link_id = cursor.fetchone()[0]
            if receipt is not None:
                from app.regional_coverage import save_receipt
                save_receipt(conn, job_id, document_id, link_id, *receipt)

    # ---- generation / inventory helpers (snapshot continuous scan) ----

    def create_generation(
        self, job_id: int, *, target_key: str = "", generation_kind: str = "full",
        query_contract: str = "", phase: str = "discovering",
    ) -> int:
        now = utc_now()
        with self.db.connect() as conn:
            cur = conn.execute(
                """INSERT INTO scan_generations(
                    job_id,target_key,phase,generation_kind,query_contract,started_at
                ) VALUES(?,?,?,?,?,?)""",
                (job_id, target_key, phase, generation_kind, query_contract, now),
            )
            return int(cur.lastrowid)

    def get_generation(self, generation_id: int) -> dict | None:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM scan_generations WHERE id=?", (generation_id,)).fetchone()
        return dict(row) if row else None

    def latest_generation_for_job(self, job_id: int) -> dict | None:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM scan_generations WHERE job_id=? ORDER BY id DESC LIMIT 1", (job_id,),
            ).fetchone()
        return dict(row) if row else None

    def update_generation(self, generation_id: int, **values) -> None:
        if not values:
            return
        allowed = {
            "phase", "observed_total", "discovered_count", "completed_count", "reused_count",
            "new_count", "retry_count", "review_count", "catchup_round", "list_cursor_page",
            "list_cursor_item", "finished_at", "stats_json", "target_key",
        }
        values = {k: v for k, v in values.items() if k in allowed}
        if not values:
            return
        sql = ",".join(f"{k}=?" for k in values)
        with self.db.connect() as conn:
            conn.execute(f"UPDATE scan_generations SET {sql} WHERE id=?", [*values.values(), generation_id])

    def upsert_generation_item(
        self, generation_id: int, job_id: int, item: PolicyListItem, *, is_new: bool | None = None,
    ) -> tuple[int, bool]:
        """幂等写入 generation_items。返回 (id, created_new_pending)。"""
        now = utc_now()
        stable = item.stable_id or f"{item.source_key}|url:{item.url}"
        listed = item.published_date.isoformat() if item.published_date else None
        with self.db.connect() as conn:
            existing = conn.execute(
                "SELECT id,status,content_fingerprint FROM generation_items WHERE generation_id=? AND stable_id=?",
                (generation_id, stable),
            ).fetchone()
            if existing:
                status = existing["status"]
                fp_changed = (existing["content_fingerprint"] or "") != (item.content_fingerprint or "")
                new_status = status
                if fp_changed and status in {"completed", "reused"}:
                    new_status = "pending"
                conn.execute(
                    """UPDATE generation_items SET title=?,url=?,listed_date=?,doc_flag=?,content_fingerprint=?,
                    channel_id=?,page_number=?,item_index=?,api_record_id=?,last_seen_at=?,status=?,
                    last_error=CASE WHEN ?='pending' AND status IN ('completed','reused') THEN '' ELSE last_error END
                    WHERE id=?""",
                    (
                        item.title, item.url, listed, item.doc_flag or "", item.content_fingerprint or "",
                        item.source_channel_id or "", item.page_number, item.item_index,
                        item.api_record_id or "", now, new_status,
                        new_status, int(existing["id"]),
                    ),
                )
                created = False
                reopened = new_status == "pending" and status != "pending"
                return int(existing["id"]), reopened
            cur = conn.execute(
                """INSERT INTO generation_items(
                    generation_id,job_id,target_key,stable_id,api_record_id,title,url,listed_date,doc_flag,
                    content_fingerprint,channel_id,page_number,item_index,status,first_seen_at,last_seen_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    generation_id, job_id, item.source_key, stable, item.api_record_id or "",
                    item.title, item.url, listed, item.doc_flag or "", item.content_fingerprint or "",
                    item.source_channel_id or "", item.page_number, item.item_index, "pending", now, now,
                ),
            )
            return int(cur.lastrowid), True

    def claim_generation_item(self, job_id: int, target_key: str | None = None) -> dict | None:
        with self.db.connect() as conn:
            if target_key:
                row = conn.execute(
                    """SELECT * FROM generation_items
                    WHERE job_id=? AND target_key=? AND status IN ('pending','retry')
                    ORDER BY page_number,item_index,id LIMIT 1""",
                    (job_id, target_key),
                ).fetchone()
            else:
                row = conn.execute(
                    """SELECT * FROM generation_items
                    WHERE job_id=? AND status IN ('pending','retry')
                    ORDER BY page_number,item_index,id LIMIT 1""",
                    (job_id,),
                ).fetchone()
            if not row:
                return None
            conn.execute(
                "UPDATE generation_items SET status='checking',attempt_count=attempt_count+1 WHERE id=? AND status IN ('pending','retry')",
                (int(row["id"]),),
            )
            claimed = conn.execute("SELECT * FROM generation_items WHERE id=?", (int(row["id"]),)).fetchone()
        return dict(claimed) if claimed else None

    def complete_generation_item(
        self, item_id: int, *, status: str, detail_status: str = "", document_id: int | None = None,
        error: str = "",
    ) -> None:
        now = utc_now()
        completed_at = now if status in {"completed", "reused", "review"} else None
        with self.db.connect() as conn:
            conn.execute(
                """UPDATE generation_items SET status=?,detail_status=?,document_id=COALESCE(?,document_id),
                last_error=?,completed_at=COALESCE(?,completed_at) WHERE id=?""",
                (status, detail_status, document_id, error, completed_at, item_id),
            )

    def generation_item_counts(self, generation_id: int) -> dict[str, int]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS c FROM generation_items WHERE generation_id=? GROUP BY status",
                (generation_id,),
            ).fetchall()
        counts = {row["status"]: int(row["c"]) for row in rows}
        total = sum(counts.values())
        return {
            "total": total,
            "pending": counts.get("pending", 0),
            "checking": counts.get("checking", 0),
            "completed": counts.get("completed", 0),
            "reused": counts.get("reused", 0),
            "retry": counts.get("retry", 0),
            "review": counts.get("review", 0),
            **counts,
        }

    def generation_target_item_count(self, generation_id: int, target_key: str) -> int:
        with self.db.connect() as conn:
            return int(conn.execute(
                "SELECT COUNT(*) FROM generation_items WHERE generation_id=? AND target_key=?",
                (generation_id, target_key),
            ).fetchone()[0])
    def generation_items_for_job(self, job_id: int, *, status: str | None = None) -> list[dict]:
        with self.db.connect() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM generation_items WHERE job_id=? AND status=? ORDER BY id",
                    (job_id, status),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM generation_items WHERE job_id=? ORDER BY id", (job_id,),
                ).fetchall()
        return [dict(r) for r in rows]

    def mark_checking_as_retry(self, job_id: int) -> int:
        """进程中断时把 checking 改回 retry，保证可恢复。"""
        with self.db.connect() as conn:
            cur = conn.execute(
                "UPDATE generation_items SET status='retry' WHERE job_id=? AND status='checking'",
                (job_id,),
            )
            return int(cur.rowcount or 0)

    def open_generation_item_count(self, job_id: int, target_key: str | None = None) -> int:
        with self.db.connect() as conn:
            if target_key:
                row = conn.execute(
                    """SELECT COUNT(*) FROM generation_items
                    WHERE job_id=? AND target_key=? AND status IN ('pending','checking','retry')""",
                    (job_id, target_key),
                ).fetchone()
            else:
                row = conn.execute(
                    """SELECT COUNT(*) FROM generation_items
                    WHERE job_id=? AND status IN ('pending','checking','retry')""",
                    (job_id,),
                ).fetchone()
        return int(row[0])

    def upsert_source_inventory(self, item: PolicyListItem, generation_id: int) -> None:
        now = utc_now()
        stable = item.stable_id or f"{item.source_key}|url:{item.url}"
        listed = item.published_date.isoformat() if item.published_date else None
        with self.db.connect() as conn:
            existing = conn.execute(
                "SELECT id FROM source_inventory WHERE target_key=? AND stable_id=?",
                (item.source_key, stable),
            ).fetchone()
            if existing:
                conn.execute(
                    """UPDATE source_inventory SET title=?,url=?,listed_date=?,doc_flag=?,content_fingerprint=?,
                    last_seen_at=?,last_generation_id=?,is_present=1,api_record_id=? WHERE id=?""",
                    (
                        item.title, item.url, listed, item.doc_flag or "", item.content_fingerprint or "",
                        now, generation_id, item.api_record_id or "", int(existing["id"]),
                    ),
                )
            else:
                conn.execute(
                    """INSERT INTO source_inventory(
                        target_key,stable_id,api_record_id,title,url,listed_date,doc_flag,content_fingerprint,
                        first_seen_at,last_seen_at,last_generation_id,is_present
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,1)""",
                    (
                        item.source_key, stable, item.api_record_id or "", item.title, item.url, listed,
                        item.doc_flag or "", item.content_fingerprint or "", now, now, generation_id,
                    ),
                )

    def mark_inventory_absent(self, target_key: str, present_stable_ids: set[str]) -> int:
        """完整对账：不在当前列表中的条目标记为不再出现，不删除历史。"""
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT id,stable_id FROM source_inventory WHERE target_key=? AND is_present=1",
                (target_key,),
            ).fetchall()
            marked = 0
            for row in rows:
                if row["stable_id"] not in present_stable_ids:
                    conn.execute("UPDATE source_inventory SET is_present=0 WHERE id=?", (int(row["id"]),))
                    marked += 1
            return marked

    def mark_inventory_absent_for_generation(self, target_key: str, generation_id: int) -> int:
        """Use persisted generation membership so interrupted reconciliations resume safely."""
        with self.db.connect() as conn:
            cur = conn.execute(
                """UPDATE source_inventory SET is_present=0
                WHERE target_key=? AND is_present=1 AND COALESCE(last_generation_id, -1) != ?""",
                (target_key, generation_id),
            )
            return int(cur.rowcount or 0)
    def inventory_entry(self, target_key: str, stable_id: str) -> dict | None:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM source_inventory WHERE target_key=? AND stable_id=?",
                (target_key, stable_id),
            ).fetchone()
        return dict(row) if row else None

    def update_inventory_detail(
        self, target_key: str, stable_id: str, *, detail_status: str, document_id: int | None,
    ) -> None:
        with self.db.connect() as conn:
            conn.execute(
                """UPDATE source_inventory SET last_detail_status=?,last_document_id=COALESCE(?,last_document_id)
                WHERE target_key=? AND stable_id=?""",
                (detail_status, document_id, target_key, stable_id),
            )

    def get_or_create_schedule(
        self, site_key: str, source_signature: list[str], *,
        incremental_hours: float = 6.0, reconcile_days: float = 7.0,
    ) -> dict:
        now = utc_now()
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM continuous_schedules WHERE site_key=?", (site_key,),
            ).fetchone()
            if row:
                return self._converge_schedule_intervals(
                    conn, dict(row), incremental_hours, reconcile_days,
                )
            from datetime import datetime, timedelta, timezone
            base = datetime.now(timezone.utc)
            next_inc = (base + timedelta(hours=float(incremental_hours))).isoformat()
            next_full = (base + timedelta(days=float(reconcile_days))).isoformat()
            conn.execute(
                """INSERT INTO continuous_schedules(
                    site_key,source_signature,enabled,incremental_interval_hours,full_reconcile_interval_days,
                    next_incremental_at,next_full_reconcile_at,updated_at
                ) VALUES(?,?,1,?,?,?,?,?)""",
                (
                    site_key, json.dumps(source_signature, ensure_ascii=False),
                    incremental_hours, reconcile_days, next_inc, next_full, now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM continuous_schedules WHERE site_key=?", (site_key,),
            ).fetchone()
        return dict(row)

    def _converge_schedule_intervals(
        self, conn: Any, row: dict, incremental_hours: float, reconcile_days: float,
    ) -> dict:
        """调用方传的周期（来自环境变量）是唯一事实来源，改了就把表里的值和下一轮时间一起收敛。

        调度行创建后只会被调度器原样读出，若这里不收敛，改完 CONTINUOUS_SCAN_* 后
        表里仍按旧节奏判到期：既可能提前跑，也可能一直不跑。
        """
        from datetime import datetime, timedelta, timezone

        same = (
            float(row.get("incremental_interval_hours") or 0) == float(incremental_hours)
            and float(row.get("full_reconcile_interval_days") or 0) == float(reconcile_days)
        )
        if same:
            return row
        now = datetime.now(timezone.utc)
        next_inc = self._next_after(row.get("last_incremental_at"), incremental_hours, now)
        next_full = self._next_after(row.get("last_full_reconcile_at"), reconcile_days * 24, now)
        conn.execute(
            """UPDATE continuous_schedules SET incremental_interval_hours=?, full_reconcile_interval_days=?,
            next_incremental_at=?, next_full_reconcile_at=?, updated_at=? WHERE site_key=?""",
            (incremental_hours, reconcile_days, next_inc, next_full, utc_now(), row["site_key"]),
        )
        return dict(conn.execute(
            "SELECT * FROM continuous_schedules WHERE site_key=?", (row["site_key"],),
        ).fetchone())

    @staticmethod
    def _next_after(last_at: str | None, interval_hours: float, now: Any) -> str:
        from datetime import datetime, timedelta, timezone

        base = now
        if last_at:
            try:
                base = datetime.fromisoformat(str(last_at))
                if base.tzinfo is None:
                    base = base.replace(tzinfo=timezone.utc)
            except (TypeError, ValueError):
                base = now
        # 缩短周期时允许下一轮立刻到期，但不把时间戳留在过去。
        return max(base + timedelta(hours=float(interval_hours)), now).isoformat()

    def get_schedule(self, site_key: str) -> dict | None:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM continuous_schedules WHERE site_key=?", (site_key,),
            ).fetchone()
        return dict(row) if row else None

    def update_schedule(self, site_key: str, **values) -> None:
        allowed = {
            "enabled", "last_incremental_at", "last_full_reconcile_at", "next_incremental_at",
            "next_full_reconcile_at", "last_job_id", "last_status", "updated_at",
            "incremental_interval_hours", "full_reconcile_interval_days", "source_signature",
            "consecutive_failures",
        }
        values = {k: v for k, v in values.items() if k in allowed}
        if not values:
            return
        values.setdefault("updated_at", utc_now())
        sql = ",".join(f"{k}=?" for k in values)
        with self.db.connect() as conn:
            conn.execute(f"UPDATE continuous_schedules SET {sql} WHERE site_key=?", [*values.values(), site_key])

    def list_schedules(self) -> list[dict]:
        with self.db.connect() as conn:
            rows = conn.execute("SELECT * FROM continuous_schedules ORDER BY site_key").fetchall()
        return [dict(r) for r in rows]

    def schedule_for_last_job(self, job_id: int) -> dict | None:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM continuous_schedules WHERE last_job_id=?", (job_id,),
            ).fetchone()
        return dict(row) if row else None
    def due_schedules(self, now_iso: str | None = None) -> list[dict]:
        now = now_iso or utc_now()
        with self.db.connect() as conn:
            rows = conn.execute(
                """SELECT * FROM continuous_schedules WHERE enabled=1
                AND (
                    (next_incremental_at IS NOT NULL AND next_incremental_at<=?)
                    OR (next_full_reconcile_at IS NOT NULL AND next_full_reconcile_at<=?)
                )""",
                (now, now),
            ).fetchall()
        return [dict(r) for r in rows]
