"""Additive only: never manufacture historical approvals, passes, or snapshots."""

from __future__ import annotations

import sqlite3


def apply_trust_r1(conn: sqlite3.Connection) -> None:
    additions = {
        "rule_findings": {
            "evidence_fingerprint": "TEXT NOT NULL DEFAULT ''",
            "review_origin_id": "INTEGER",
            "review_origin_event_id": "INTEGER",
            "reused_from_id": "INTEGER",
            "manual_recheck": "INTEGER NOT NULL DEFAULT 0",
            "site_scope": "TEXT NOT NULL DEFAULT ''",
        },
        "rule_versions": {
            "pre_degrade_auto": "INTEGER",
            "pre_degrade_output": "INTEGER",
        },
        "rule_effect_snapshots": {"site_scope": "TEXT NOT NULL DEFAULT ''", "precision_estimable": "INTEGER"},
        "document_snapshots": {"source_snapshot_id": "INTEGER"},
    }
    for table, columns in additions.items():
        names = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        for name, definition in columns.items():
            if name not in names:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
    conn.executescript("""
        CREATE INDEX IF NOT EXISTS idx_trust_transitions ON finding_transitions(document_id,rule_code,job_id);
        CREATE TABLE IF NOT EXISTS m3_scoped_checks (
            job_id INTEGER NOT NULL REFERENCES scan_jobs(id),
            document_id INTEGER NOT NULL REFERENCES policy_documents(id),
            snapshot_id INTEGER NOT NULL REFERENCES document_snapshots(id),
            captured_at TEXT NOT NULL,
            snapshot_hash TEXT NOT NULL,
            object_key TEXT NOT NULL,
            content_hash TEXT NOT NULL,
            checked_at TEXT NOT NULL,
            status TEXT NOT NULL,
            rule_codes_json TEXT NOT NULL DEFAULT '[]',
            PRIMARY KEY(job_id,document_id,object_key)
        );
        CREATE TABLE IF NOT EXISTS finding_snapshots (
            finding_id INTEGER PRIMARY KEY REFERENCES rule_findings(id),
            raw_json TEXT NOT NULL,
            captured_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS rule_observations (
            job_id INTEGER NOT NULL REFERENCES scan_jobs(id),
            document_id INTEGER NOT NULL REFERENCES policy_documents(id),
            rule_code TEXT NOT NULL,
            rule_version TEXT NOT NULL,
            site_scope TEXT NOT NULL,
            outcome TEXT NOT NULL CHECK(outcome IN (
                'hit','pass','insufficient','not_run','not_applicable','collection_error'
            )),
            observed_at TEXT NOT NULL,
            PRIMARY KEY(job_id,document_id,rule_code)
        );
        CREATE INDEX IF NOT EXISTS idx_trust_object ON rule_findings(document_id,rule_code,job_id,id);
        CREATE INDEX IF NOT EXISTS idx_trust_reviews ON finding_reviews(finding_id,id);
        CREATE TABLE IF NOT EXISTS rule_scope_blocks (
            rule_id TEXT NOT NULL, version TEXT NOT NULL, site_scope TEXT NOT NULL,
            PRIMARY KEY(rule_id,version,site_scope)
        );
    """)
