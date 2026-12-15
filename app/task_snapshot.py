"""Same-version projections shared by task reports, lists and evidence.

Never repair a historical page with a later value from policy_documents.
A superseded finding without its own archived revision is unverifiable even
when this job has a newer snapshot for the same document.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3

from app.findings_model import EFFECTIVE_FINDING_SQL, enrich_finding_row, is_effective_finding

UNKNOWN = "未知（无可核实快照）"
_FIELDS = (
    "district", "source_id", "source_site", "title", "url", "issuing_agency",
    "page_document_number", "published_date", "authored_date", "body_text",
)


def snapshot_fields(raw: str | None, *, body: bool = False) -> dict:
    try:
        doc = json.loads(raw) if raw else None
    except (ValueError, TypeError):
        doc = None
    if not isinstance(doc, dict) or not doc:
        status = "missing" if raw is None or doc == {} else "invalid"
        doc = {}
    else:
        status = "available"
    result = {}
    for key in _FIELDS:
        value = doc.get(key)
        if not isinstance(value, str) and not (
            key.endswith("_date") and key in doc and value is None
        ):
            if status == "available":
                status = "partial"
            value = None if key.endswith("_date") else "" if key in ("url", "body_text") else UNKNOWN
        if key != "body_text" or body:
            result[key] = value
    result["title"] = result["title"] or UNKNOWN
    result["snapshot_status"] = status
    result["snapshot_sha256"] = hashlib.sha256(raw.encode()).hexdigest() if raw else None
    return result


def regional_link_reviews(conn: sqlite3.Connection, job_id: int) -> list[dict]:
    """Match visible or explicitly declared-but-unrendered links to the current regional snapshot."""
    results = []
    rows = conn.execute(
        """SELECT lc.*, ds.raw_json FROM link_checks lc
           JOIN document_snapshots ds USING (job_id, document_id)
           WHERE lc.job_id=?
             AND ((lc.visible=1 AND (lc.result='review_required' OR lc.review_status='manual_review'))
               OR (lc.visible=0 AND lc.interaction_type='declared' AND lc.error_type='not_rendered'
                   AND lc.result='review_required' AND lc.review_status='manual_review'))
             AND lc.document_id IN (
                SELECT document_id FROM scan_item_results WHERE job_id=? AND document_id IS NOT NULL
                AND (target_key GLOB 'huaian_*' OR target_key GLOB 'suqian_*')
             )
           ORDER BY lc.document_id,lc.id""", (job_id, job_id),
    )
    current = None
    for row in rows:
        if row["document_id"] != current:
            current = row["document_id"]
            try:
                doc = json.loads(row["raw_json"])
            except (ValueError, TypeError):
                doc = {}
            related = doc.get("related_links") if isinstance(doc, dict) else None
            identities = {
                (link.get("visible", True),) + tuple(str(link.get(key, "")) for key in (
                    "kind", "url", "source_area", "source_page_url", "link_text"
                ))
                for link in (related if isinstance(related, list) else [])
                if isinstance(link, dict) and (
                    link.get("visible", True) is True
                    or (link.get("visible") is False and link.get("interaction_type") == "declared")
                )
            }
        if (row["visible"], row["link_kind"], row["original_url"], row["source_area"],
                row["source_page_url"], row["link_text"]) in identities:
            results.append({k: row[k] for k in row.keys() if k != "raw_json"})
    return results


# Historical rows were sometimes assigned a human status by projecting a
# machine flag. Never rewrite those rows or let the flag prove its own origin.
_REVIEW_NAMES = {
    "human_confirmed": "人工确认",
    "human_dismissed": "人工排除",
    "needs_more_evidence": "待补证",
}
REVIEW_COUNT_HELP = {
    "human_confirmed_count": "兼容统计：原人工确认标记总数，包含缺凭据的历史标记，不代表均已人工核验。",
    "verified_human_confirmed_count": "有对应人工确认事件（直接或同证据明确继承）。",
    "legacy_record_human_confirmed_count": "有历史确认裁定记录，但无法证明是对本版本的具名核验。",
    "unverified_human_confirmed_count": "人工确认标记缺少可对应的裁定凭据，需重新核实。",
}


def _review_records(conn: sqlite3.Connection, condition: str, params: tuple):
    """Only explicit event references prove inheritance; no same-rule guessing."""
    return conn.execute(
        f"""SELECT f.id, f.job_id, f.human_status, f.evidence_fingerprint,
                    rev.id AS event_id, rev.finding_id AS event_finding_id,
                    rev.decision AS event_decision, rev.created_at AS event_time,
                    rev.reviewer_username, d.decision AS old_decision, d.reviewed_at,
                    CASE WHEN rev.finding_id=f.id THEN 'direct'
                         WHEN rev.id=f.review_origin_event_id AND src.id=f.review_origin_id
                           AND src.document_id=f.document_id AND src.rule_code=f.rule_code
                           AND src.rule_version=f.rule_version AND src.stable_key=f.stable_key
                           AND f.evidence_fingerprint<>'' AND src.evidence_fingerprint=f.evidence_fingerprint
                           AND origin.id IS NOT NULL AND origin.deleted_at IS NULL
                           AND NOT EXISTS (SELECT 1 FROM finding_reviews later
                                           WHERE later.finding_id=src.id AND later.id>rev.id)
                         THEN 'inherited' END AS binding,
                    EXISTS (SELECT 1 FROM review_assignments a
                            WHERE a.finding_id IN (f.id,rev.finding_id)
                              AND a.consistency NOT IN ('agree','arbitrated')) AS unresolved
             FROM rule_findings f
             LEFT JOIN finding_reviews rev ON rev.id=COALESCE(
                 (SELECT MAX(x.id) FROM finding_reviews x WHERE x.finding_id=f.id),
                 f.review_origin_event_id)
             LEFT JOIN rule_findings src ON src.id=rev.finding_id
             LEFT JOIN scan_jobs origin ON origin.id=src.job_id
             LEFT JOIN review_decisions d ON d.finding_id=f.id
             WHERE f.human_status IN ('human_confirmed','human_dismissed','needs_more_evidence')
               AND {condition}""", params,
    )


def _provenance(row: sqlite3.Row) -> str:
    if row["unresolved"]:
        return "unverified"
    if row["event_id"] is not None:
        if not row["binding"] or row["event_decision"] != row["human_status"] or not row["event_time"]:
            return "unverified"
        if (row["reviewer_username"] or "").strip() not in ("", "legacy"):
            return row["binding"]
    # Old review_decisions did not record an actor and may have been mirrored
    # on a rescan. Acknowledge a documented decision, not a fresh signed review.
    legacy = {"human_confirmed": "confirmed", "human_dismissed": "dismissed"}
    if (not row["evidence_fingerprint"] and row["reviewed_at"]
            and row["old_decision"] == legacy.get(row["human_status"])):
        return "legacy_record"
    return "unverified"


def attach_review_counts(conn: sqlite3.Connection, jobs: list[dict]) -> None:
    """Additional read-only breakdown; existing formal and raw counts remain intact."""
    index = {j["id"]: j for j in jobs}
    if not index:
        return
    for job in jobs:
        for key in REVIEW_COUNT_HELP:
            if key != "human_confirmed_count":
                job[key] = 0
    params = tuple(index)
    markers = ",".join("?" for _ in params)
    condition = f"f.job_id IN ({markers}) AND f.human_status='human_confirmed' AND {EFFECTIVE_FINDING_SQL}"
    for review in _review_records(conn, condition, params):
        source = _provenance(review)
        bucket = "verified" if source in ("direct", "inherited") else source
        index[review["job_id"]][f"{bucket}_human_confirmed_count"] += 1


def _attach_review_labels(conn: sqlite3.Connection, items: list[dict]) -> None:
    selected = {r["id"]: r for r in items if r["human_status"] in _REVIEW_NAMES}
    ids = tuple(selected)
    for i in range(0, len(ids), 400):
        batch = ids[i:i + 400]
        markers = ",".join("?" for _ in batch)
        for review in _review_records(conn, f"f.id IN ({markers})", batch):
            item = selected[review["id"]]
            source = _provenance(review)
            label = _REVIEW_NAMES[review["human_status"]]
            item["review_provenance"] = source
            item["human_status_label"] = {
                "direct": f"{label}（有人工裁定）",
                "inherited": f"{label}（同证据继承裁定）",
                "legacy_record": f"{label}（有历史裁定记录，未绑定本次版本）",
                "unverified": f"历史标记·无法核实（原标记：{label}）",
            }[source]
            if source in ("direct", "inherited"):
                item["verified_review_event_id"] = review["event_id"]


def finding_rows(
    conn: sqlite3.Connection,
    condition: str,
    params: tuple = (),
    *,
    body: bool = False,
    limit: int | None = None,
) -> list[dict]:
    """condition is internal SQL for alias f. Only values in params come from requests."""
    cursor = conn.execute(
        f"""SELECT f.*,COALESCE(r.note,'') AS review_note,
               fs.raw_json AS revision_json, fs.captured_at AS revision_time,
               ds.raw_json AS document_json, ds.captured_at AS document_time
            FROM rule_findings f
            JOIN scan_jobs j ON j.id=f.job_id AND j.deleted_at IS NULL
            LEFT JOIN review_decisions r ON r.finding_id=f.id
            LEFT JOIN finding_snapshots fs ON fs.finding_id=f.id
            LEFT JOIN document_snapshots ds ON ds.job_id=f.job_id AND ds.document_id=f.document_id
                AND fs.finding_id IS NULL
            WHERE {condition} ORDER BY f.id DESC LIMIT ?""",
        (*params, limit if limit is not None else -1),
    )
    rows = []
    for row in cursor:
        item = dict(row)
        current = is_effective_finding(item)
        revision = item.pop("revision_json")
        document = item.pop("document_json")
        if not current:
            document = None
        revision_time = item.pop("revision_time")
        document_time = item.pop("document_time")
        item["is_effective"] = current
        item["snapshot_source"] = (
            "finding" if revision is not None else "document" if document is not None else "none"
        )
        item["snapshot_captured_at"] = (
            revision_time if revision is not None else document_time if document is not None else None
        )
        item.update(snapshot_fields(revision if revision is not None else document, body=body))
        item["review_provenance"] = "none"
        item["human_status_label"] = "未人工复核"
        rows.append(enrich_finding_row(item))
    _attach_review_labels(conn, rows)
    return rows


def regional_policy_checks(conn: sqlite3.Connection, job_id: int) -> list[dict]:
    """Replay only rows sealed by the actual scan; never execute newer rules on an old export."""
    items = conn.execute(
        """SELECT i.document_id, i.target_key, i.source_label, i.title, i.url, i.detail_status, i.reason,
                  ds.raw_json, l.checks_json, l.snapshot_hash, l.checks_hash, l.site_scope
           FROM scan_item_results i JOIN scan_jobs j ON j.id=i.job_id AND j.deleted_at IS NULL
           LEFT JOIN document_snapshots ds ON ds.job_id=i.job_id AND ds.document_id=i.document_id
           LEFT JOIN rule_observations o ON o.job_id=i.job_id AND o.document_id=i.document_id AND o.rule_code='META-001'
           LEFT JOIN regional_policy_ledger l ON l.job_id=i.job_id AND l.document_id=i.document_id
                AND o.snapshot_hash=l.snapshot_hash AND o.site_scope=l.site_scope
           WHERE i.job_id=? AND (i.target_key GLOB 'huaian_*' OR i.target_key GLOB 'suqian_*')
           ORDER BY i.target_key,i.page_number,i.item_index""", (job_id,),
    )
    results = []
    for item in items:
        raw = item["raw_json"] or ""
        digest = hashlib.sha256(raw.encode()).hexdigest() if raw else ""
        document = snapshot_fields(raw) if raw else {}
        meta = dict(document_id=item["document_id"], source_site=item["source_label"],
                    title=item["title"], url=item["url"], snapshot_sha256=digest)
        if "/zcwjk/unresolved/" in (meta["url"] or ""):
            meta["url"] = ""
        payload = item["checks_json"] or ""
        if (item["detail_status"] != "exception" and document.get("snapshot_status") == "available"
                and digest == item["snapshot_hash"]
                and document["source_site"] == item["site_scope"] == item["source_label"]
                and hashlib.sha256(payload.encode()).hexdigest() == item["checks_hash"]):
            try:
                checks = json.loads(payload)
            except (TypeError, ValueError):
                checks = []
            fields = ("rule_code", "label", "status", "evidence", "reference_url", "advice")
            if isinstance(checks, list) and checks and all(
                isinstance(row, dict) and all(isinstance(row.get(k), str) for k in fields) for row in checks
            ):
                # Use the exact detail snapshot, not the current policy_documents entry or a list-title guess.
                meta.update(title=document["title"], url=document["url"])
                results.extend({**meta, **{k: row[k] for k in fields}} for row in checks)
                continue
        # A missing, legacy, unreadable or superseded observation is not a negative result.
        reason = item["reason"] if item["detail_status"] in {"detail_review", "exception"} else ""
        results.append(dict(**meta, rule_code="JS-COVERAGE", label="文件证据", status="未判定",
                            evidence=reason or "无同任务同来源可验证核查记录，不能据此判定通过。",
                            reference_url="", advice="补取原文与可核实字段，重新检查。"))
    return results
