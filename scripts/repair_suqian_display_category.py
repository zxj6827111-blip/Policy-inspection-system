"""Reclassify Suqian job 66 CONTENT-002 rows as formal 显示问题 (display problems).

The first content split stored CONTENT-002 as a non-formal 内容问题 hint. The user clarified
these 66 image/PDF pages must remain in the problem output under a new category 显示问题.
This script updates existing rows in place, keeping their stable keys and snapshots.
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
from app.rules import _content_display_detail  # noqa: E402

EXPECTED_DISPLAY = 66
EXPECTED_CONTENT = 5
EXPECTED_SCOPE = 351
REASON_DISPLAY = "详情页正文以图片/PDF形式展示，已记录 CONTENT-002（显示问题）"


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
    job = conn.execute("SELECT * FROM scan_jobs WHERE id=? AND deleted_at IS NULL", (job_id,)).fetchone()
    if not job or job["status"] != "completed":
        raise SystemExit(f"job #{job_id} is not a completed non-deleted job")

    rows = conn.execute(
        """SELECT f.*, d.url, d.content_hash, s.raw_json, s.captured_at
           FROM rule_findings f
           JOIN policy_documents d ON d.id=f.document_id
           JOIN document_snapshots s ON s.job_id=f.job_id AND s.document_id=f.document_id
           WHERE f.job_id=? AND f.rule_code='CONTENT-002' AND f.is_current=1
           ORDER BY f.id""",
        (job_id,),
    ).fetchall()
    if job_id == 66 and len(rows) != EXPECTED_DISPLAY:
        raise SystemExit(f"expected {EXPECTED_DISPLAY} current CONTENT-002 rows, got {len(rows)}")

    already = all(
        row["category"] == "显示问题"
        and row["machine_status"] == "confirmed_by_rule"
        and int(row["allow_customer_output"] or 0) == 1
        for row in rows
    )
    summary = {
        "job_id": job_id,
        "current_content_002": len(rows),
        "already_display_problem": already,
        "dry_run": not args.apply,
    }
    if not args.apply:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    archive_dir = ROOT / "data" / "backups"
    archive_dir.mkdir(parents=True, exist_ok=True)
    archive_path = archive_dir / f"repair_suqian_display_category_{stamp}.json"
    archive_path.write_text(
        json.dumps({
            "created_at": datetime.now(timezone.utc).isoformat(),
            "job_id": job_id,
            "content_002_findings": [dict(row) for row in rows],
        }, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    now = datetime.now(timezone.utc).isoformat()
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            """INSERT OR IGNORE INTO rule_versions(
                rule_id,version,effective_from,effective_to,config_hash,description,allow_customer_output,
                auto_confirm_allowed,degraded
            ) VALUES(?,?,?,?,?,?,?,?,?)""",
            ("CONTENT-002", "1.0.0", now, None, "",
             "正文以图片或PDF形式直接展示（显示问题）", 1, 1, 0),
        )
        conn.execute(
            """UPDATE rule_versions SET description=?, allow_customer_output=1,
               auto_confirm_allowed=1, degraded=0
               WHERE rule_id='CONTENT-002' AND version='1.0.0'""",
            ("正文以图片或PDF形式直接展示（显示问题）",),
        )

        urls = []
        for row in rows:
            page_value = row["page_value"] or ""
            has_image = "图片" in page_value
            has_pdf = "PDF" in page_value
            page_value, detail = _content_display_detail(has_image, has_pdf)
            body_value = "正文未以文字呈现"
            evidence = row["url"]
            evidence_fields = [
                {"field_name": "正文状态", "raw_value": page_value, "source_type": "page",
                 "source_url": row["url"]},
                {"field_name": "URL", "raw_value": row["url"], "source_type": "page"},
            ]
            fingerprint = _hash([
                row["stable_key"], row["rule_version"], row["content_hash"], detail,
                page_value, body_value, evidence, evidence_fields,
            ])
            conn.execute(
                """UPDATE rule_findings SET category='显示问题', severity='medium',
                   review_status=?, detail=?, page_value=?, body_value=?, evidence=?,
                   machine_status='confirmed_by_rule', allow_customer_output=1,
                   evidence_json=?, evidence_fingerprint=?
                   WHERE id=?""",
                (legacy_review_status("confirmed_by_rule", "unreviewed"), detail, page_value,
                 body_value, evidence, json.dumps(evidence_fields, ensure_ascii=False),
                 fingerprint, row["id"]),
            )
            conn.execute("DELETE FROM finding_evidence WHERE finding_id=?", (row["id"],))
            for item in evidence_fields:
                conn.execute(
                    """INSERT INTO finding_evidence(
                        finding_id,evidence_type,source_type,source_url,field_name,
                        raw_value,normalized_value,excerpt,confidence,created_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                    (
                        row["id"], item.get("evidence_type", "field"),
                        item.get("source_type", "page"), item.get("source_url", row["url"]),
                        item.get("field_name", ""), item.get("raw_value", ""),
                        item.get("raw_value", ""), str(item.get("raw_value", ""))[:500],
                        float(row["confidence"] or 0.95), now,
                    ),
                )
            urls.append(row["url"])

        for index in range(0, len(urls), 150):
            chunk = urls[index:index + 150]
            marks = ",".join("?" for _ in chunk)
            conn.execute(
                f"""UPDATE scan_item_results SET reason=?
                    WHERE job_id=? AND detail_status='content_displayed' AND url IN ({marks})""",
                (REASON_DISPLAY, job_id, *chunk),
            )

        counts = refresh_job_counts(conn, job_id)
        content_001 = conn.execute(
            "SELECT COUNT(*) FROM rule_findings WHERE job_id=? AND rule_code='CONTENT-001' AND is_current=1",
            (job_id,),
        ).fetchone()[0]
        content_002 = conn.execute(
            "SELECT COUNT(*) FROM rule_findings WHERE job_id=? AND rule_code='CONTENT-002' AND is_current=1",
            (job_id,),
        ).fetchone()[0]
        display_formal = conn.execute(
            """SELECT COUNT(*) FROM rule_findings WHERE job_id=? AND rule_code='CONTENT-002'
               AND category='显示问题' AND machine_status='confirmed_by_rule'
               AND allow_customer_output=1 AND is_current=1""",
            (job_id,),
        ).fetchone()[0]
        item_statuses = {
            row["detail_status"]: int(row["c"])
            for row in conn.execute(
                "SELECT detail_status, COUNT(*) c FROM scan_item_results WHERE job_id=? GROUP BY detail_status",
                (job_id,),
            )
        }
        if job_id == 66:
            if content_001 != EXPECTED_CONTENT or content_002 != EXPECTED_DISPLAY or display_formal != EXPECTED_DISPLAY:
                raise SystemExit(f"unexpected CONTENT counts: {content_001}/{content_002}/{display_formal}")
            if item_statuses.get("content_displayed") != EXPECTED_DISPLAY:
                raise SystemExit(f"unexpected item statuses: {item_statuses}")
            if item_statuses.get("out_of_scope") != EXPECTED_SCOPE or item_statuses.get("detail_review") != 1:
                raise SystemExit(f"unexpected non-content statuses: {item_statuses}")
            if counts.get("formal_finding_count") != 653 or counts.get("hint_count") != 0:
                raise SystemExit(f"unexpected job counts: {counts}")
        conn.commit()
    except Exception:
        conn.rollback()
        raise

    summary.update({
        "archive": str(archive_path),
        "content_001": content_001,
        "content_002": content_002,
        "display_formal": display_formal,
        "item_statuses": item_statuses,
        "job_counts": {key: counts.get(key) for key in (
            "finding_count", "finding_total_count", "formal_finding_count",
            "suspected_count", "hint_count",
        )},
    })
    conn.close()
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
