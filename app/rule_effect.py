"""Reviewed precision, split by the version and site of the observation.

The legacy false_positive_rate response key is the *dismissal share among
reviewed cases*, not FP/(FP+TN). No negative reference population is observed.
"""
from __future__ import annotations

import json
from collections import Counter
from typing import Any

from app.db import Database, utc_now
from app.findings_model import (
    EFFECTIVE_FINDING_SQL, HUMAN_CONFIRMED, HUMAN_DISMISSED, HUMAN_NEEDS_MORE,
)


def _effect_rows(conn, job_id: int | None) -> list[dict[str, Any]]:
    where = " AND f.job_id=?" if job_id is not None else ""
    rows = conn.execute(
        f"""SELECT f.rule_code, f.rule_version, f.site_scope, f.document_id, f.stable_key,
                   f.evidence_fingerprint, f.human_status, f.allow_customer_output,
                   fr.id AS event_id, fr.decision, fr.reason_code, fr.reviewer_username,
                   fr.created_at, a.consistency, source_job.deleted_at AS origin_deleted,
                   source.document_id AS source_document, source.rule_code AS source_rule,
                   source.rule_version AS source_version,source.evidence_fingerprint AS source_fp
            FROM rule_findings f
            LEFT JOIN finding_reviews fr ON fr.id=COALESCE(
                (SELECT MAX(x.id) FROM finding_reviews x WHERE x.finding_id=f.id),
                f.review_origin_event_id)
            LEFT JOIN rule_findings source ON source.id=fr.finding_id
            LEFT JOIN scan_jobs source_job ON source_job.id=source.job_id
            LEFT JOIN review_assignments a ON a.finding_id=fr.finding_id
            WHERE {EFFECTIVE_FINDING_SQL} {where} ORDER BY f.job_id DESC,f.id DESC""",
        (job_id,) if job_id is not None else (),
    )
    groups: dict[tuple, dict] = {}
    seen = set()
    for row in rows:
        group = row["rule_code"], row["rule_version"], row["site_scope"]
        # One assessed object/evidence pair, regardless of retry count, number
        # of voters, copies, or number of revisions to the final decision.
        key = group, row["document_id"], row["stable_key"], row["evidence_fingerprint"]
        if key in seen:
            continue
        seen.add(key)
        item = groups.setdefault(group, {
            "rule_code": group[0], "rule_version": group[1], "site_scope": group[2],
            "trigger_count": 0, "confirmed_count": 0, "dismissed_count": 0,
            "needs_more_count": 0, "unreviewed_count": 0, "dismiss_reasons": Counter(),
            "allow_customer_output": int(row["allow_customer_output"] or 0),
        })
        item["trigger_count"] += 1
        human = row["human_status"]
        if (
            not row["event_id"] or not row["created_at"]
            or row["reviewer_username"] in ("", "legacy", None)
            or row["origin_deleted"] is not None or row["source_document"] != row["document_id"]
            or row["source_rule"] != row["rule_code"] or row["source_version"] != row["rule_version"]
            or row["source_fp"] != row["evidence_fingerprint"]
            or row["consistency"] not in (None, "agree", "arbitrated") or row["decision"] != human
        ):
            item["unreviewed_count"] += 1
        elif human == HUMAN_CONFIRMED:
            item["confirmed_count"] += 1
        elif human == HUMAN_DISMISSED:
            item["dismissed_count"] += 1
            if row["reason_code"]:
                item["dismiss_reasons"][row["reason_code"]] += 1
        elif human == HUMAN_NEEDS_MORE:
            item["needs_more_count"] += 1
        else:
            item["unreviewed_count"] += 1
    result = []
    for key, item in sorted(groups.items()):
        count = item["confirmed_count"] + item["dismissed_count"]
        item["reviewed_count"] = count
        item["precision"] = round(item["confirmed_count"] / count, 4) if count else None
        item["dismissal_rate"] = round(item["dismissed_count"] / count, 4) if count else None
        item["false_positive_rate"] = item["dismissal_rate"]  # legacy compatibility only
        item["top_dismiss_reasons"] = [
            {"reason_code": reason, "count": n}
            for reason, n in item.pop("dismiss_reasons").most_common(5)
        ]
        result.append(item)
    return result


def compute_rule_effectiveness(db: Database, *, job_id: int | None = None) -> list[dict[str, Any]]:
    with db.connect() as conn:
        return _effect_rows(conn, job_id)


def snapshot_rule_effectiveness(
    db: Database, *, job_id: int | None = None, snapshot_kind: str = "live"
) -> dict[str, Any]:
    """Retain pre-R1 snapshot compatibility, with an explicit estimability flag."""
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        stats = _effect_rows(conn, job_id)
        now = utc_now()
        for s in stats:
            rv = conn.execute(
                """SELECT auto_confirm_allowed,degraded,allow_customer_output FROM rule_versions
                   WHERE rule_id=? AND version=?""", (s["rule_code"], s["rule_version"]),
            ).fetchone()
            # Legacy uniqueness includes timestamp, not rule version or site. Use
            # each row's actual write timestamp instead of replacing other sites.
            conn.execute(
                """INSERT INTO rule_effect_snapshots(
                    snapshot_at,job_id,rule_code,rule_version,site_scope,
                    trigger_count,reviewed_count,confirmed_count,dismissed_count,needs_more_count,
                    precision_value,false_positive_rate,top_dismiss_reasons_json,
                    auto_confirm_allowed,customer_output_allowed,degraded,sample_size,snapshot_kind,
                    precision_estimable
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    utc_now(), job_id, s["rule_code"], s["rule_version"], s["site_scope"],
                    s["trigger_count"], s["reviewed_count"], s["confirmed_count"],
                    s["dismissed_count"], s["needs_more_count"],
                    s["precision"] or 0.0, s["dismissal_rate"] or 0.0,  # legacy NOT NULL columns
                    json.dumps(s["top_dismiss_reasons"], ensure_ascii=False),
                    rv["auto_confirm_allowed"] if rv else 0, rv["allow_customer_output"] if rv else 0,
                    rv["degraded"] if rv else 0, s["reviewed_count"], snapshot_kind,
                    int(s["precision"] is not None),
                ),
            )
    return {"snapshot_at": now, "rules": len(stats), "kind": snapshot_kind}
