"""Backfill Suqian job 66: exclude upper-level reference channels and record CONTENT-001 for empty-content pages.

Idempotent one-off repair for production job #66:
- 351 detail_scope review_required exceptions from the 4 reference channels (national/ministry/Jiangsu)
  are marked out_of_scope on scan_item_results/generation_items and their scan_exceptions rows removed.
- 71 detail_review pages with no readable body text are recorded as CONTENT-001 findings
  (except the one government-order page whose body is readable and only has a blank doc-number field).
  Their scan_exceptions rows are removed and item status becomes content_missing.

Always writes a JSON archive of the removed exception rows before mutating the database.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.findings_model import legacy_review_status  # noqa: E402
from app.repository import refresh_job_counts  # noqa: E402
from app.suqian_collector import SUQIAN_REFERENCE_CHANNELS  # noqa: E402

CONTENT_DETAIL = "详情页无正文文字：页面正文为空或仅有图片/附件，未以文字呈现"
OUT_OF_SCOPE_REASON = "上级来源文件（国家级/国家部委/江苏省），不纳入本级核验范围"
EXPECTED_SCOPE = 351
EXPECTED_REVIEW = 72
EXPECTED_CONTENT = 71


def _hash(value) -> str:
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True).encode()
    ).hexdigest()


def _chunks(values: list, size: int = 150):
    for index in range(0, len(values), size):
        yield values[index:index + size]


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
    job = conn.execute("SELECT * FROM scan_jobs WHERE id=? AND deleted_at IS NULL", (job_id,)).fetchone()
    if not job or job["status"] != "completed":
        raise SystemExit(f"job #{job_id} is not a completed non-deleted job")

    scope_rows = conn.execute(
        """SELECT * FROM scan_exceptions
           WHERE job_id=? AND category='detail_scope' AND status='review_required' ORDER BY id""",
        (job_id,),
    ).fetchall()
    for row in scope_rows:
        match = re.search(r"（([0-9a-f]{32})）", row["last_error"] or "")
        if not match or match.group(1) not in SUQIAN_REFERENCE_CHANNELS:
            raise SystemExit(f"unexpected detail_scope row #{row['id']}: {row['last_error']}")

    review_rows = conn.execute(
        """SELECT e.*, d.id AS doc_id
           FROM scan_exceptions e JOIN policy_documents d ON d.url=e.url
           WHERE e.job_id=? AND e.category='detail_review' AND e.status='review_required'
           ORDER BY e.id""",
        (job_id,),
    ).fetchall()
    gov_order_rows = [
        row for row in review_rows if (row["last_error"] or "").startswith("正文有独立政府令号")
    ]
    content_rows = [
        row for row in review_rows if not (row["last_error"] or "").startswith("正文有独立政府令号")
    ]
    if job_id == 66:
        if len(scope_rows) != EXPECTED_SCOPE:
            raise SystemExit(f"expected {EXPECTED_SCOPE} detail_scope rows, got {len(scope_rows)}")
        if len(review_rows) != EXPECTED_REVIEW:
            raise SystemExit(f"expected {EXPECTED_REVIEW} detail_review rows, got {len(review_rows)}")
        if len(content_rows) != EXPECTED_CONTENT or len(gov_order_rows) != 1:
            raise SystemExit(
                f"expected {EXPECTED_CONTENT} content rows + 1 gov-order row, "
                f"got {len(content_rows)} + {len(gov_order_rows)}"
            )

    summary = {
        "job_id": job_id,
        "scope_rows": len(scope_rows),
        "content_rows": len(content_rows),
        "gov_order_kept": len(gov_order_rows),
        "dry_run": not args.apply,
    }
    if not args.apply:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    archive_dir = ROOT / "data" / "backups"
    archive_dir.mkdir(parents=True, exist_ok=True)
    archive_path = archive_dir / f"repair_suqian_scope_content_{stamp}.json"
    archive = {
        "created_at": datetime.now(timezone.utc).isoformat(),
        "job_id": job_id,
        "scope_exceptions": [dict(row) for row in scope_rows],
        "review_exceptions": [dict(row) for row in review_rows],
    }
    archive_path.write_text(json.dumps(archive, ensure_ascii=False, indent=2), encoding="utf-8")

    now = datetime.now(timezone.utc).isoformat()
    content_urls = [row["url"] for row in content_rows]
    scope_ids = [int(row["id"]) for row in scope_rows]
    content_ids = [int(row["id"]) for row in content_rows]
    scope_urls = [row["url"] for row in scope_rows]

    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            """INSERT OR IGNORE INTO rule_versions(
                rule_id,version,effective_from,effective_to,config_hash,description,allow_customer_output
            ) VALUES(?,?,?,?,?,?,?)""",
            ("CONTENT-001", "1.0.0", now, None, "", "详情页无正文文字", 1),
        )
        conn.execute(
            """UPDATE rule_versions SET allow_customer_output=1, auto_confirm_allowed=1, degraded=0
               WHERE rule_id='CONTENT-001' AND version='1.0.0'"""
        )

        inserted_findings = []
        for row in content_rows:
            doc_id = int(row["doc_id"])
            doc = conn.execute("SELECT * FROM policy_documents WHERE id=?", (doc_id,)).fetchone()
            snapshot = conn.execute(
                "SELECT raw_json, captured_at FROM document_snapshots WHERE job_id=? AND document_id=?",
                (job_id, doc_id),
            ).fetchone()
            if not doc or not snapshot:
                raise SystemExit(f"missing document/snapshot for content row #{row['id']} doc {doc_id}")
            existing = conn.execute(
                "SELECT id FROM rule_findings WHERE job_id=? AND document_id=? AND rule_code='CONTENT-001' AND is_current=1",
                (job_id, doc_id),
            ).fetchone()
            if existing:
                continue
            evidence_fields = [
                {"field_name": "正文状态", "raw_value": "无正文文字", "source_type": "page",
                 "source_url": doc["url"]},
                {"field_name": "URL", "raw_value": doc["url"], "source_type": "page"},
                {"field_name": "文件标题", "raw_value": doc["title"], "source_type": "page",
                 "source_url": doc["url"]},
            ]
            stable_key = f"{doc_id}:CONTENT-001"
            version = "1.0.0"
            page_value = "无正文文字"
            body_value = ""
            evidence = f"{doc['url']}；正文未以文字呈现"
            fingerprint = _hash([
                stable_key, version, doc["content_hash"], CONTENT_DETAIL,
                page_value, body_value, evidence, evidence_fields,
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
                    job_id, doc_id, "CONTENT-001", "内容问题", "high",
                    legacy_review_status("confirmed_by_rule", "unreviewed"), CONTENT_DETAIL,
                    page_value, body_value, evidence, now,
                    "confirmed_by_rule", "unreviewed", version, 0.95, 1,
                    json.dumps(evidence_fields, ensure_ascii=False),
                    stable_key, stable_key, fingerprint, None, None,
                    doc["source_site"] or doc["district"], 0,
                ),
            )
            finding_id = int(cur.lastrowid)
            inserted_findings.append(finding_id)
            conn.execute(
                "INSERT INTO finding_snapshots VALUES (?,?,?)",
                (finding_id, snapshot["raw_json"], snapshot["captured_at"] or now),
            )
            for item in evidence_fields:
                conn.execute(
                    """INSERT INTO finding_evidence(
                        finding_id,evidence_type,source_type,source_url,field_name,
                        raw_value,normalized_value,excerpt,confidence,created_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                    (
                        finding_id, item.get("evidence_type", "field"),
                        item.get("source_type", "page"), item.get("source_url", doc["url"]),
                        item.get("field_name", ""), item.get("raw_value", ""),
                        item.get("raw_value", ""), str(item.get("raw_value", ""))[:500],
                        0.95, now,
                    ),
                )
            snapshot_hash = hashlib.sha256(snapshot["raw_json"].encode()).hexdigest()
            conn.execute(
                """INSERT INTO rule_observations(
                    job_id,document_id,rule_code,rule_version,site_scope,outcome,observed_at,snapshot_hash
                ) VALUES(?,?,?,?,?,?,?,?)
                ON CONFLICT(job_id,document_id,rule_code) DO UPDATE SET
                    rule_version=excluded.rule_version, site_scope=excluded.site_scope,
                    outcome=excluded.outcome, observed_at=excluded.observed_at,
                    snapshot_hash=excluded.snapshot_hash""",
                (job_id, doc_id, "CONTENT-001", version, doc["source_site"] or doc["district"],
                 "hit", now, snapshot_hash),
            )

        for chunk in _chunks(content_urls):
            marks = ",".join("?" for _ in chunk)
            updated = conn.execute(
                f"""UPDATE scan_item_results SET detail_status='content_missing', reason=?
                    WHERE job_id=? AND detail_status='detail_review' AND url IN ({marks})""",
                (f"详情页无正文文字，已记录 CONTENT-001", job_id, *chunk),
            ).rowcount
            if updated != len(chunk):
                raise SystemExit(f"content scan_item_results updated {updated}, expected {len(chunk)}")
            updated = conn.execute(
                f"""UPDATE generation_items SET detail_status='content_missing'
                    WHERE job_id=? AND detail_status='detail_review' AND url IN ({marks})""",
                (job_id, *chunk),
            ).rowcount
            if updated != len(chunk):
                raise SystemExit(f"content generation_items updated {updated}, expected {len(chunk)}")
        for chunk in _chunks(content_ids):
            marks = ",".join("?" for _ in chunk)
            deleted = conn.execute(
                f"DELETE FROM scan_exceptions WHERE id IN ({marks})", chunk
            ).rowcount
            if deleted != len(chunk):
                raise SystemExit(f"content exceptions deleted {deleted}, expected {len(chunk)}")

        for chunk in _chunks(scope_urls):
            marks = ",".join("?" for _ in chunk)
            updated = conn.execute(
                f"""UPDATE scan_item_results SET detail_status='out_of_scope', reason=?
                    WHERE job_id=? AND detail_status='exception' AND url IN ({marks})""",
                (OUT_OF_SCOPE_REASON, job_id, *chunk),
            ).rowcount
            if updated != len(chunk):
                raise SystemExit(f"scope scan_item_results updated {updated}, expected {len(chunk)}")
            updated = conn.execute(
                f"""UPDATE generation_items SET status='completed', detail_status='out_of_scope',
                    last_error='', completed_at=COALESCE(completed_at, ?)
                    WHERE job_id=? AND detail_status='exception' AND url IN ({marks})""",
                (now, job_id, *chunk),
            ).rowcount
            if updated != len(chunk):
                raise SystemExit(f"scope generation_items updated {updated}, expected {len(chunk)}")
        for chunk in _chunks(scope_ids):
            marks = ",".join("?" for _ in chunk)
            deleted = conn.execute(
                f"DELETE FROM scan_exceptions WHERE id IN ({marks})", chunk
            ).rowcount
            if deleted != len(chunk):
                raise SystemExit(f"scope exceptions deleted {deleted}, expected {len(chunk)}")

        gen_ids = [int(r["id"]) for r in conn.execute(
            "SELECT id FROM scan_generations WHERE job_id=?", (job_id,)
        )]
        totals = {"total": 0, "completed": 0, "reused": 0, "retry": 0, "review": 0, "pending": 0}
        for gen_id in gen_ids:
            for row in conn.execute(
                "SELECT status, COUNT(*) c FROM generation_items WHERE generation_id=? GROUP BY status",
                (gen_id,),
            ):
                counts = {"total": int(row["c"])}
                if row["status"] in totals:
                    counts[row["status"]] = int(row["c"])
                for key, value in counts.items():
                    totals[key] += value
        stats = json.loads(job["generation_stats_json"] or "{}")
        stats.update({key: totals[key] for key in ("completed", "reused", "retry", "review", "pending")})
        stats["discovered"] = totals["total"]
        item_counts = conn.execute(
            """SELECT COUNT(*) total,
               SUM(detail_status IN ('checked_complete','checked_incomplete','no_header_pass','content_missing')) processed
               FROM scan_item_results WHERE job_id=? AND NOT (page_number=0 AND item_index<0)""",
            (job_id,),
        ).fetchone()
        examined = int(item_counts["total"])
        processed = int(item_counts["processed"] or 0)
        conn.execute(
            """UPDATE scan_jobs SET generation_stats_json=?, examined_count=?, processed_count=?,
               skipped_count=?, updated_at=? WHERE id=?""",
            (json.dumps(stats, ensure_ascii=False), examined, processed,
             examined - processed, now, job_id),
        )
        counts = refresh_job_counts(conn, job_id)

        remaining = conn.execute(
            "SELECT category,status,COUNT(*) c FROM scan_exceptions WHERE job_id=? GROUP BY category,status",
            (job_id,),
        ).fetchall()
        remaining_summary = [dict(row) for row in remaining]
        if job_id == 66 and remaining_summary != [{"category": "detail_review", "status": "review_required", "c": 1}]:
            raise SystemExit(f"unexpected remaining exceptions: {remaining_summary}")
        item_statuses = {
            row["detail_status"]: int(row["c"])
            for row in conn.execute(
                "SELECT detail_status, COUNT(*) c FROM scan_item_results WHERE job_id=? GROUP BY detail_status",
                (job_id,),
            )
        }
        if job_id == 66 and (
            item_statuses.get("content_missing") != EXPECTED_CONTENT
            or item_statuses.get("out_of_scope") != EXPECTED_SCOPE
            or item_statuses.get("detail_review") != 1
        ):
            raise SystemExit(f"unexpected scan_item_results statuses: {item_statuses}")
        gen_review = conn.execute(
            "SELECT COUNT(*) FROM generation_items WHERE job_id=? AND status='review'", (job_id,)
        ).fetchone()[0]
        if gen_review != 0:
            raise SystemExit(f"generation review items still present: {gen_review}")
        content_count = conn.execute(
            "SELECT COUNT(*) FROM rule_findings WHERE job_id=? AND rule_code='CONTENT-001' AND is_current=1",
            (job_id,),
        ).fetchone()[0]
        conn.commit()
    except Exception:
        conn.rollback()
        raise

    summary.update({
        "archive": str(archive_path),
        "inserted_content_findings": len(inserted_findings),
        "remaining_exceptions": remaining_summary,
        "item_statuses": item_statuses,
        "content_findings": content_count,
        "job_counts": {key: counts.get(key) for key in (
            "finding_count", "formal_finding_count", "suspected_count", "hint_count",
            "insufficient_data_count", "collection_error_count",
        )},
        "processed_count": processed,
        "skipped_count": examined - processed,
    })
    conn.close()
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
