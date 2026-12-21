"""Allow regional selections to be re-anchored by stable identity, not page position.

The old table had UNIQUE(job_id,target_key,page_number,item_index). Government
lists sorted by publish time shift between requests, so a new item can occupy a
position that still belongs to another identity. Drop only that positional
uniqueness; the (job_id,target_key,identity) primary key and every evidence row
remain intact.
"""
from __future__ import annotations

import re
import sqlite3

_UNIQUE_POSITION = re.compile(
    r"UNIQUE\s*\(\s*job_id\s*,\s*target_key\s*,\s*page_number\s*,\s*item_index\s*\)"
)


def migrate(conn: sqlite3.Connection) -> None:
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='regional_selections'"
    ).fetchone()
    if not row or not _UNIQUE_POSITION.search(row[0] or ""):
        return
    conn.execute("DROP TABLE IF EXISTS regional_selections_identity_new")
    conn.execute(
        """CREATE TABLE regional_selections_identity_new (
            job_id INTEGER NOT NULL REFERENCES scan_jobs(id) ON DELETE CASCADE,
            target_key TEXT NOT NULL, source_label TEXT NOT NULL, identity TEXT NOT NULL,
            page_number INTEGER NOT NULL, item_index INTEGER NOT NULL,
            list_digest TEXT NOT NULL, title TEXT NOT NULL, url TEXT NOT NULL, selected_at TEXT NOT NULL,
            document_id INTEGER, snapshot_hash TEXT NOT NULL DEFAULT '',
            PRIMARY KEY(job_id,target_key,identity)
        )"""
    )
    conn.execute(
        """INSERT INTO regional_selections_identity_new(
            job_id,target_key,source_label,identity,page_number,item_index,list_digest,title,url,
            selected_at,document_id,snapshot_hash)
        SELECT job_id,target_key,source_label,identity,page_number,item_index,list_digest,title,url,
            selected_at,document_id,snapshot_hash FROM regional_selections"""
    )
    conn.execute("DROP TABLE regional_selections")
    conn.execute("ALTER TABLE regional_selections_identity_new RENAME TO regional_selections")
    conn.execute(
        """CREATE INDEX IF NOT EXISTS idx_regional_selections_position
        ON regional_selections(job_id,target_key,page_number,item_index)"""
    )
