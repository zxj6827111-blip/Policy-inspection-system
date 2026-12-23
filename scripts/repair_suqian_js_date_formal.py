"""Promote Suqian job 66 JS-DATE-003 clues to formal 日期问题 findings.

JS-DATE-003 compares the detail page 发文日期 with the body signature date. The user confirmed
these inconsistencies should be counted as formal date problems, not only as suspected clues.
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

RULE = "JS-DATE-003"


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
    conn.execute("PRAGMA busy_timeout=30000")
    job_id = args.job_id
    job = conn.execute("SELECT * FROM scan_jobs WHERE id=? AND deleted_at IS NULL", (job_id,)).fetchone()
    if not job:
        raise SystemExit(f"job #{job_id} not found")
    findings = conn.execute(
        """SELECT f.*, d.url, d.content_hash, s.captured_at
           FROM rule_findings f
           JOIN policy_documents d ON d.id=f.document_id
           JOIN document_snapshots s ON s.job_id=f.job_id AND s.document_id=f.document_id
           WHERE f.job_id=? AND f.rule_code=? AND f.is_current=1
             AND f.superseded_by IS NULL AND f.superseded_at IS NULL
           ORDER BY f.id""",
        (job_id, RULE),
    ).fetchall()
    ledger_rows = []
    for row in conn.execute(
        "SELECT * FROM regional_policy_ledger WHERE job_id=? AND checks_json LIKE ? ORDER BY document_id",
        (job_id, f'%"rule_code": "{RULE}"%'),
    ):
        checks = json.loads(row["checks_json"])
        if any(item.get("rule_code") == RULE and item.get("status") == "待核" for item in checks):
            ledger_rows.append(dict(row))

    summary = {
        "job_id": job_id,
        "JS_DATE_003_findings": len(findings),
        "ledgers_with_pending_rule": len(ledger_rows),
        "dry_run": not args.apply,
    }
    if not args.apply:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return

    before = dict(zip(("formal", "suspected", "total"),
                      (int(job["formal_finding_count"] or 0),
                       int(job["suspected_count"] or 0),
                       int(job["finding_total_count"] or 0))))
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    archive_dir = ROOT / "data" / "backups"
    archive_dir.mkdir(parents=True, exist_ok=True)
    archive_path = archive_dir / f"repair_suqian_js_date_formal_{stamp}.json"
    archive_path.write_text(
        json.dumps({
            "created_at": datetime.now(timezone.utc).isoformat(),
            "job_id": job_id,
            "findings": [dict(r) for r in findings],
            "ledgers": ledger_rows,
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
            (RULE, "2.0.0", now, None, "",
             "发文日期与正文落款不一致（日期问题，正式）", 1, 1, 0),
        )
        conn.execute(
            """UPDATE rule_versions SET description=?, allow_customer_output=1,
               auto_confirm_allowed=1, degraded=0
               WHERE rule_id=? AND version='2.0.0'""",
            ("发文日期与正文落款不一致（日期问题，正式）", RULE),
        )

        for row in findings:
            body_value = row["body_value"] or ""
            detail = f"发文日期与正文落款不一致：{body_value}"
            evidence = row["url"]
            evidence_fields = [
                {"field_name": "发文日期与正文落款", "raw_value": body_value,
                 "source_type": "page", "source_url": row["url"]},
                {"field_name": "URL", "raw_value": row["url"], "source_type": "page"},
            ]
            fingerprint = _hash([
                row["stable_key"], row["rule_version"], row["content_hash"], detail,
                row["page_value"], body_value, evidence, evidence_fields,
            ])
            conn.execute(
                """UPDATE rule_findings SET category='日期问题', severity='medium',
                   review_status=?, detail=?, body_value=?, evidence=?,
                   machine_status='confirmed_by_rule', allow_customer_output=1,
                   evidence_json=?, evidence_fingerprint=?
                   WHERE id=?""",
                (legacy_review_status("confirmed_by_rule", "unreviewed"), detail, body_value,
                 evidence, json.dumps(evidence_fields, ensure_ascii=False),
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
                        float(row["confidence"] or 0.9), now,
                    ),
                )

        for row in ledger_rows:
            checks = json.loads(row["checks_json"])
            for item in checks:
                if item.get("rule_code") == RULE and item.get("status") == "待核":
                    item["status"] = "不一致"
                    item["advice"] = "详情页发文日期与正文落款不一致，已作为日期问题记录。"
            payload = json.dumps(checks, ensure_ascii=False, sort_keys=True)
            conn.execute(
                """UPDATE regional_policy_ledger SET checks_json=?, checks_hash=?
                   WHERE job_id=? AND document_id=?""",
                (payload, hashlib.sha256(payload.encode()).hexdigest(),
                 job_id, row["document_id"]),
            )

        counts = refresh_job_counts(conn, job_id)
        if job_id == 66:
            if counts.get("formal_finding_count") != before["formal"] + len(findings):
                raise SystemExit(f"unexpected formal count: {counts.get('formal_finding_count')}")
            if counts.get("suspected_count") != before["suspected"] - len(findings):
                raise SystemExit(f"unexpected suspected count: {counts.get('suspected_count')}")
            if counts.get("finding_total_count") != before["total"]:
                raise SystemExit(f"unexpected total count: {counts.get('finding_total_count')}")
        conn.commit()
    except Exception:
        conn.rollback()
        raise

    summary.update({
        "archive": str(archive_path),
        "job_counts": {key: counts.get(key) for key in (
            "finding_count", "finding_total_count", "formal_finding_count",
            "suspected_count", "hint_count",
        )},
    })
    conn.close()
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
