"""Backfill META-002 findings for historical Suqian job 66 pages with raw template code.

Pages such as hbxq/202209/... display the unrendered FreeMarker expression
${currentUser.inDepartmentName!} in the 发布机构 metadata field. The check now
runs during ordinary scans; this idempotent repair adds the findings to the
already-completed job 66 from its own frozen snapshots (no live re-fetch).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.findings_model import legacy_review_status  # noqa: E402
from app.repository import refresh_job_counts  # noqa: E402
from app.rules import find_template_artifacts, template_artifact_payload  # noqa: E402

RULE = "META-002"
VERSION = "1.0.0"
EXPECTED_JOB66_HITS = 7


def _hash(value) -> str:
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True).encode()
    ).hexdigest()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default=str(ROOT / "data" / "policy_inspector.db"))
    parser.add_argument("--job-id", type=int, default=66)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    conn = sqlite3.connect(args.db, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    job_id = args.job_id
    job = conn.execute(
        "SELECT * FROM scan_jobs WHERE id=? AND deleted_at IS NULL", (job_id,)
    ).fetchone()
    if not job or job["status"] != "completed":
        raise SystemExit(f"job #{job_id} is not a completed non-deleted job")

    candidates = []
    seen_docs = set()
    rows = conn.execute(
        """SELECT i.document_id, i.url AS item_url, ds.id AS snapshot_id, ds.raw_json,
                  ds.captured_at, d.id AS doc_id, d.url, d.source_site, d.district,
                  d.content_hash
           FROM scan_item_results i
           JOIN document_snapshots ds ON ds.job_id=i.job_id AND ds.document_id=i.document_id
           JOIN policy_documents d ON d.id=i.document_id
           WHERE i.job_id=? AND i.document_id IS NOT NULL
           ORDER BY i.document_id, i.id""",
        (job_id,),
    ).fetchall()
    for row in rows:
        doc_id = int(row["document_id"])
        if doc_id in seen_docs:
            continue
        seen_docs.add(doc_id)
        try:
            fields = json.loads(row["raw_json"] or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(fields, dict):
            continue
        artifacts = find_template_artifacts(fields)
        if artifacts:
            candidates.append((row, fields, artifacts))

    existing = conn.execute(
        f"""SELECT document_id, id FROM rule_findings
            WHERE job_id=? AND rule_code=? AND is_current=1
              AND superseded_by IS NULL AND superseded_at IS NULL""",
        (job_id, RULE),
    ).fetchall()
    existing_docs = {int(r["document_id"]): int(r["id"]) for r in existing}
    missing = [row for row, _fields, _artifacts in candidates
               if int(row["document_id"]) not in existing_docs]

    if job_id == 66 and len(candidates) != EXPECTED_JOB66_HITS:
        raise SystemExit(
            f"expected {EXPECTED_JOB66_HITS} META-002 candidate documents, got {len(candidates)}"
        )

    summary = {
        "job_id": job_id,
        "candidate_documents": len(candidates),
        "already_recorded": len(existing_docs),
        "to_insert": len(missing),
        "documents": [
            {
                "document_id": int(row["document_id"]),
                "title": fields.get("title", ""),
                "url": row["url"],
                "issuing_agency": fields.get("issuing_agency", ""),
                "artifacts": artifacts,
            }
            for row, fields, artifacts in candidates
        ],
        "dry_run": not args.apply,
    }
    if not args.apply:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    archive_dir = ROOT / "data" / "backups"
    archive_dir.mkdir(parents=True, exist_ok=True)
    archive_path = archive_dir / f"repair_suqian_template_artifact_{stamp}.json"
    archive_path.write_text(
        json.dumps({
            "created_at": datetime.now(timezone.utc).isoformat(),
            "job_id": job_id,
            "candidates": summary["documents"],
            "existing_findings": [dict(r) for r in existing],
            "job_before": {
                k: job[k] for k in (
                    "finding_count", "finding_total_count", "formal_finding_count",
                    "suspected_count", "hint_count",
                )
            },
        }, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    now = datetime.now(timezone.utc).isoformat()
    inserted_ids = []
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            """INSERT OR IGNORE INTO rule_versions(
                rule_id,version,effective_from,effective_to,config_hash,description,
                allow_customer_output,auto_confirm_allowed,degraded
            ) VALUES(?,?,?,?,?,?,?,?,?)""",
            (RULE, VERSION, now, None, "",
             "元数据字段显示未渲染模板代码（疑似乱码）", 1, 1, 0),
        )
        conn.execute(
            """UPDATE rule_versions SET description=?, allow_customer_output=1,
               auto_confirm_allowed=1, degraded=0
               WHERE rule_id=? AND version=?""",
            ("元数据字段显示未渲染模板代码（疑似乱码）", RULE, VERSION),
        )

        for row, _fields, artifacts in candidates:
            doc_id = int(row["document_id"])
            if doc_id in existing_docs:
                continue
            url = row["url"]
            payload = template_artifact_payload(url, artifacts)
            stable_key = f"{doc_id}:{RULE}"
            detail = payload["detail"]
            page_value = payload["page_value"]
            evidence = payload["evidence"]
            evidence_fields = payload["evidence_fields"]
            fingerprint = _hash([
                stable_key, VERSION, row["content_hash"], detail,
                page_value, "", evidence, evidence_fields,
            ])
            cur = conn.execute(
                """INSERT INTO rule_findings(
                    job_id,document_id,rule_code,category,severity,review_status,detail,
                    page_value,body_value,evidence,created_at,
                    machine_status,human_status,rule_version,confidence,allow_customer_output,evidence_json,
                    lineage_key,stable_key,evidence_fingerprint,review_origin_id,review_origin_event_id,
                    site_scope,manual_recheck
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    job_id, doc_id, RULE, "元数据问题", "high",
                    legacy_review_status("confirmed_by_rule", "unreviewed"), detail,
                    page_value, "", evidence, now,
                    "confirmed_by_rule", "unreviewed", VERSION, 0.99, 1,
                    json.dumps(evidence_fields, ensure_ascii=False),
                    stable_key, stable_key, fingerprint, None, None,
                    row["source_site"] or row["district"] or "宿迁市", 0,
                ),
            )
            finding_id = int(cur.lastrowid)
            inserted_ids.append(finding_id)
            conn.execute(
                "INSERT INTO finding_snapshots VALUES (?,?,?)",
                (finding_id, row["raw_json"], row["captured_at"] or now),
            )
            for item in evidence_fields:
                conn.execute(
                    """INSERT INTO finding_evidence(
                        finding_id,evidence_type,source_type,source_url,field_name,
                        raw_value,normalized_value,excerpt,confidence,created_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                    (
                        finding_id, item.get("evidence_type", "field"),
                        item.get("source_type", "page"), item.get("source_url", url),
                        item.get("field_name", ""), item.get("raw_value", ""),
                        item.get("raw_value", ""),
                        str(item.get("excerpt", item.get("raw_value", "")))[:500],
                        0.99, now,
                    ),
                )
            snapshot_hash = hashlib.sha256(row["raw_json"].encode()).hexdigest()
            conn.execute(
                """INSERT INTO rule_observations(
                    job_id,document_id,rule_code,rule_version,site_scope,outcome,observed_at,snapshot_hash
                ) VALUES(?,?,?,?,?,?,?,?)
                ON CONFLICT(job_id,document_id,rule_code) DO UPDATE SET
                    rule_version=excluded.rule_version, site_scope=excluded.site_scope,
                    outcome=excluded.outcome, observed_at=excluded.observed_at,
                    snapshot_hash=excluded.snapshot_hash""",
                (job_id, doc_id, RULE, VERSION,
                 row["source_site"] or row["district"] or "宿迁市", "hit", now, snapshot_hash),
            )

        counts = refresh_job_counts(conn, job_id)
        current_meta = conn.execute(
            f"""SELECT COUNT(*) FROM rule_findings
                WHERE job_id=? AND rule_code=? AND is_current=1
                  AND superseded_by IS NULL AND superseded_at IS NULL""",
            (job_id, RULE),
        ).fetchone()[0]
        formal_meta = conn.execute(
            f"""SELECT COUNT(*) FROM rule_findings
                WHERE job_id=? AND rule_code=? AND category='元数据问题'
                  AND machine_status='confirmed_by_rule' AND allow_customer_output=1
                  AND is_current=1 AND superseded_by IS NULL AND superseded_at IS NULL""",
            (job_id, RULE),
        ).fetchone()[0]
        if job_id == 66:
            if current_meta != EXPECTED_JOB66_HITS or formal_meta != EXPECTED_JOB66_HITS:
                raise SystemExit(
                    f"unexpected META-002 counts after repair: current={current_meta}, formal={formal_meta}"
                )
            if counts.get("formal_finding_count") != 653 + current_meta:
                raise SystemExit(f"unexpected formal count: {counts}")
            if counts.get("finding_total_count") != 777 + current_meta:
                raise SystemExit(f"unexpected total count: {counts}")
            if counts.get("suspected_count") != 124 or counts.get("hint_count") != 0:
                raise SystemExit(f"unexpected suspected/hint counts: {counts}")
        conn.commit()
    except Exception:
        conn.rollback()
        raise

    summary.update({
        "archive": str(archive_path),
        "inserted_finding_ids": inserted_ids,
        "current_meta_002": current_meta,
        "formal_meta_002": formal_meta,
        "job_counts": {key: counts.get(key) for key in (
            "finding_count", "finding_total_count", "formal_finding_count",
            "suspected_count", "hint_count",
        )},
    })
    conn.close()
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
