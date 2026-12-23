"""Ensure the META-002 template-artifact rule is seeded and auto-confirmable.

phase1 seeds missing rule_versions rows with INSERT OR IGNORE, while m2 only
initializes auto_confirm_allowed on its first run. Existing production
databases therefore need this explicit one-time sync when a new strict rule
is introduced.
"""
from __future__ import annotations

import sqlite3

from app.db import utc_now

MIGRATION_ID = "meta_002_template_artifact_v1"
DESCRIPTION = "元数据字段显示未渲染模板代码（疑似乱码）"


def migrate(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS schema_migrations (
            id TEXT PRIMARY KEY, applied_at TEXT NOT NULL, notes TEXT NOT NULL DEFAULT ''
        )"""
    )
    if conn.execute("SELECT 1 FROM schema_migrations WHERE id=?", (MIGRATION_ID,)).fetchone():
        return
    now = utc_now()
    conn.execute(
        """INSERT OR IGNORE INTO rule_versions(
            rule_id,version,effective_from,effective_to,config_hash,description,allow_customer_output,
            auto_confirm_allowed,degraded
        ) VALUES(?,?,?,?,?,?,?,?,?)""",
        ("META-002", "1.0.0", now, None, "", DESCRIPTION, 1, 1, 0),
    )
    conn.execute(
        """UPDATE rule_versions SET description=?, allow_customer_output=1,
           auto_confirm_allowed=1, degraded=0
           WHERE rule_id='META-002' AND version='1.0.0'""",
        (DESCRIPTION,),
    )
    conn.execute(
        "INSERT OR REPLACE INTO schema_migrations(id, applied_at, notes) VALUES(?,?,?)",
        (MIGRATION_ID, now, "META-002 rule_versions row ready for auto-confirm"),
    )
