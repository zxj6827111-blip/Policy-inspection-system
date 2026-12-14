"""Conservative version-level policy; a site's failures cannot be averaged away."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from app.db import Database, utc_now
from app.findings_model import STRICT_AUTO_CONFIRM_RULES
from app.migrations.m2 import AUTO_CONFIRM_PRECISION_THRESHOLD, SUSPECTED_PRECISION_THRESHOLD
from app.rule_effect import _effect_rows


def evaluate_rule_degradation(db: Database, *, job_id: int | None = None) -> dict[str, Any]:
    verdicts = []
    degraded = restored = 0
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        groups = defaultdict(list)
        for row in _effect_rows(conn, job_id):
            groups[row["rule_code"], row["rule_version"]].append(row)
        now = utc_now()
        for (code, version), scopes in groups.items():
            rv = conn.execute(
                """SELECT * FROM rule_versions WHERE rule_id=? AND version=?
                   AND julianday(effective_from)<=julianday(?)
                   AND (effective_to IS NULL OR julianday(effective_to)>julianday(?))""",
                (code, version, now, now),
            ).fetchone()
            if not rv:
                continue
            auto = code in STRICT_AUTO_CONFIRM_RULES
            threshold = AUTO_CONFIRM_PRECISION_THRESHOLD if auto else SUSPECTED_PRECISION_THRESHOLD
            results = []
            for s in scopes:
                count = s["reviewed_count"]
                # Never use a rounded display percentage for a policy decision.
                meets = s["confirmed_count"] / count >= threshold if count >= 10 else None
                scope_key = (code, version, s["site_scope"])
                if meets is False:
                    conn.execute("INSERT OR IGNORE INTO rule_scope_blocks VALUES (?,?,?)", scope_key)
                elif meets is True:
                    conn.execute(
                        "DELETE FROM rule_scope_blocks WHERE rule_id=? AND version=? AND site_scope=?",
                        scope_key,
                    )
                results.append({
                    "rule_code": code, "rule_version": version, "site_scope": s["site_scope"],
                    "is_auto_confirm_rule": auto, "threshold": threshold,
                    "precision": s["precision"], "reviewed_count": count, "meets_threshold": meets,
                })
            blocked = [r[0] for r in conn.execute(
                "SELECT site_scope FROM rule_scope_blocks WHERE rule_id=? AND version=? ORDER BY site_scope",
                (code, version),
            )]
            action = "no_change"
            if blocked and not rv["degraded"]:
                conn.execute(
                    """UPDATE rule_versions SET degraded=1, degraded_reason=?, degraded_at=?,
                       pre_degrade_auto=auto_confirm_allowed, pre_degrade_output=allow_customer_output,
                       auto_confirm_allowed=0,allow_customer_output=0 WHERE id=?""",
                    (f"分站终裁精度不足 {threshold}: {blocked}", now, rv["id"]),
                )
                action = "degraded"
                degraded += 1
            elif (
                rv["degraded"] and not blocked and any(r["meets_threshold"] is True for r in results)
                and rv["pre_degrade_auto"] is not None and rv["pre_degrade_output"] is not None
            ):
                # A legacy/manual disable has no saved authorization; never guess it.
                conn.execute(
                    """UPDATE rule_versions SET degraded=0,degraded_reason='',degraded_at=NULL,
                       auto_confirm_allowed=pre_degrade_auto,allow_customer_output=pre_degrade_output,
                       pre_degrade_auto=NULL,pre_degrade_output=NULL WHERE id=?""", (rv["id"],),
                )
                action = "restored"
                restored += 1
            for result in results:
                result.update(
                    action=action, blocked_sites=blocked,
                    degraded=bool(blocked or (rv["degraded"] and action != "restored")),
                )
            verdicts.extend(results)
    return {
        "evaluated": len(verdicts), "degraded": degraded, "restored": restored, "verdicts": verdicts,
        "thresholds": {
            "auto_confirm": AUTO_CONFIRM_PRECISION_THRESHOLD,
            "suspected": SUSPECTED_PRECISION_THRESHOLD,
        },
    }
