"""Remove Suqian JS-LIST-002 false positives caused by the hidden C_FWRQ API field.

The visible list page date matches the detail page publication date; C_FWRQ is an
internal list-API field that often differs by a day (or more) and is not shown to users.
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

from app.repository import refresh_job_counts  # noqa: E402

RULE = "JS-LIST-002"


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
    findings = conn.execute(
        """SELECT * FROM rule_findings
           WHERE job_id=? AND rule_code=? AND is_current=1 AND superseded_by IS NULL
             AND superseded_at IS NULL ORDER BY id""",
        (job_id, RULE),
    ).fetchall()
    ledger_rows = []
    for row in conn.execute(
        "SELECT * FROM regional_policy_ledger WHERE job_id=? AND checks_json LIKE ? ORDER BY document_id",
        (job_id, f'%"rule_code": "{RULE}"%'),
    ):
        checks = json.loads(row["checks_json"])
        if any(item.get("rule_code") == RULE for item in checks):
            ledger_rows.append(dict(row))

    summary = {
        "job_id": job_id,
        "false_positive_findings": len(findings),
        "ledgers_with_rule": len(ledger_rows),
        "dry_run": not args.apply,
    }
    if not args.apply:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    archive_dir = ROOT / "data" / "backups"
    archive_dir.mkdir(parents=True, exist_ok=True)
    archive_path = archive_dir / f"repair_suqian_list_date_false_positive_{stamp}.json"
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
        for row in findings:
            conn.execute(
                "UPDATE rule_findings SET is_current=0, superseded_by=NULL, superseded_at=? WHERE id=?",
                (now, row["id"]),
            )
        conn.execute(
            "UPDATE rule_observations SET outcome='not_applicable', observed_at=? "
            "WHERE job_id=? AND rule_code=?",
            (now, job_id, RULE),
        )
        for row in ledger_rows:
            checks = json.loads(row["checks_json"])
            kept = [item for item in checks if item.get("rule_code") != RULE]
            payload = json.dumps(kept, ensure_ascii=False, sort_keys=True)
            conn.execute(
                """UPDATE regional_policy_ledger SET checks_json=?, checks_hash=?
                   WHERE job_id=? AND document_id=?""",
                (payload, hashlib.sha256(payload.encode()).hexdigest(),
                 job_id, row["document_id"]),
            )
        counts = refresh_job_counts(conn, job_id)

        remaining = conn.execute(
            """SELECT COUNT(*) FROM rule_findings WHERE job_id=? AND rule_code=?
               AND is_current=1""",
            (job_id, RULE),
        ).fetchone()[0]
        remaining_ledger = conn.execute(
            "SELECT COUNT(*) FROM regional_policy_ledger WHERE job_id=? AND checks_json LIKE ?",
            (job_id, f'%"rule_code": "{RULE}"%'),
        ).fetchone()[0]
        if job_id == 66:
            if remaining or remaining_ledger:
                raise SystemExit(f"stale JS-LIST-002 rows: findings={remaining}, ledger={remaining_ledger}")
            if counts.get("formal_finding_count") != 653 or counts.get("suspected_count") != 124:
                raise SystemExit(f"unexpected job counts: {counts}")
            if counts.get("hint_count") != 0:
                raise SystemExit(f"unexpected hint count: {counts}")
        conn.commit()
    except Exception:
        conn.rollback()
        raise

    summary.update({
        "archive": str(archive_path),
        "remaining_findings": remaining,
        "remaining_ledgers": remaining_ledger,
        "job_counts": {key: counts.get(key) for key in (
            "finding_count", "finding_total_count", "formal_finding_count",
            "suspected_count", "hint_count",
        )},
    })
    conn.close()
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
