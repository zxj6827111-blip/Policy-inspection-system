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

    # Additive: pre-R1 labels never become proven by migration.
    if "snapshot_hash" not in {r["name"] for r in conn.execute("PRAGMA table_info(rule_observations)")}:
        conn.execute("ALTER TABLE rule_observations ADD COLUMN snapshot_hash TEXT NOT NULL DEFAULT ''")

    from app.findings_model import effective_finding_sql, finding_key_sql
    from app.signed_rectification import COMPLETED_JOB_SQL

    # The old transition is an append-only notice, *not* the effective state.
    # Bind it to an immutable successful observation, retaining both that proof
    # and its later withdrawal when the same job retries the same object.
    conn.executescript(f"""
        CREATE TABLE IF NOT EXISTS finding_closure_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            transition_id INTEGER NOT NULL REFERENCES finding_transitions(id),
            event TEXT NOT NULL CHECK (event IN ('observed_pass','withdrawn')),
            reason TEXT NOT NULL,
            baseline_finding_id INTEGER NOT NULL REFERENCES rule_findings(id),
            rule_version TEXT NOT NULL, site_scope TEXT NOT NULL, observed_at TEXT NOT NULL,
            snapshot_id INTEGER NOT NULL, captured_at TEXT NOT NULL, snapshot_hash TEXT NOT NULL,
            snapshot_json TEXT NOT NULL, recorded_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_closure_event_latest ON finding_closure_events(transition_id,id);
        CREATE VIEW IF NOT EXISTS supported_finding_closures AS
        SELECT t.*,e.baseline_finding_id,e.id AS closure_event_id
        FROM finding_transitions t
        JOIN finding_closure_events e ON e.id=(
            SELECT MAX(e2.id) FROM finding_closure_events e2 WHERE e2.transition_id=t.id)
        JOIN rule_findings original ON original.id=e.baseline_finding_id
            AND original.job_id=t.baseline_job_id AND original.document_id=t.document_id
            AND original.rule_code=t.rule_code AND {finding_key_sql("original")}=t.stable_key
            AND original.rule_version=e.rule_version AND original.site_scope=e.site_scope
        JOIN rule_observations o ON o.job_id=t.job_id AND o.document_id=t.document_id
            AND o.rule_code=t.rule_code AND o.rule_version=e.rule_version
            AND o.site_scope=e.site_scope AND o.outcome='pass'
            AND o.observed_at=e.observed_at AND o.snapshot_hash=e.snapshot_hash
        JOIN document_snapshots ds ON ds.id=e.snapshot_id AND ds.job_id=t.job_id
            AND ds.document_id=t.document_id AND ds.source_snapshot_id IS NULL
            AND ds.captured_at=e.captured_at AND ds.raw_json=e.snapshot_json
        WHERE t.kind='closed' AND e.event='observed_pass' AND e.snapshot_hash<>''
            AND t.job_id>t.baseline_job_id AND {effective_finding_sql("original")}
            AND original.human_status<>'human_dismissed'
            AND NOT EXISTS (
                SELECT 1 FROM rule_findings newer WHERE newer.document_id=t.document_id
                AND newer.rule_code=t.rule_code AND {finding_key_sql("newer")}=t.stable_key
                AND newer.job_id>t.baseline_job_id AND newer.job_id<=t.job_id
                AND {effective_finding_sql("newer")});
        CREATE VIEW IF NOT EXISTS completed_finding_closures AS
        SELECT supported.* FROM supported_finding_closures supported
        JOIN scan_jobs tj ON tj.id=supported.job_id
        WHERE {COMPLETED_JOB_SQL};
        CREATE VIEW IF NOT EXISTS effective_finding_closures AS
        SELECT c.* FROM completed_finding_closures c WHERE NOT EXISTS (
            SELECT 1 FROM completed_finding_closures prior
            WHERE prior.baseline_finding_id=c.baseline_finding_id AND prior.job_id<c.job_id);
    """)
