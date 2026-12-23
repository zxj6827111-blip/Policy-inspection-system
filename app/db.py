from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from app.config import DB_PATH, ensure_directories


SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS scan_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    districts_json TEXT NOT NULL,
    mode TEXT NOT NULL CHECK(mode IN ('full', 'incremental')),
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    current_url TEXT NOT NULL DEFAULT '',
    current_district TEXT NOT NULL DEFAULT '',
    current_page INTEGER NOT NULL DEFAULT 1,
    current_item_index INTEGER NOT NULL DEFAULT -1,
    processed_count INTEGER NOT NULL DEFAULT 0,
    finding_count INTEGER NOT NULL DEFAULT 0,
    estimated_total INTEGER NOT NULL DEFAULT 0,
    max_documents INTEGER NOT NULL DEFAULT 0,
    batch_examined_count INTEGER NOT NULL DEFAULT 0,
    examined_count INTEGER NOT NULL DEFAULT 0,
    skipped_count INTEGER NOT NULL DEFAULT 0,
    current_district_index INTEGER NOT NULL DEFAULT 0,
    total_by_district_json TEXT NOT NULL DEFAULT '{}',
    examined_by_district_json TEXT NOT NULL DEFAULT '{}',
    coverage_status TEXT NOT NULL DEFAULT 'not_started',
    completion_kind TEXT NOT NULL DEFAULT '',
    access_count INTEGER NOT NULL DEFAULT 0,
    retry_count INTEGER NOT NULL DEFAULT 0,
    rest_count INTEGER NOT NULL DEFAULT 0,
    resumed_count INTEGER NOT NULL DEFAULT 0,
    pause_reason TEXT NOT NULL DEFAULT '',
    cooldown_until TEXT,
    last_error TEXT NOT NULL DEFAULT '',
    safety_json TEXT NOT NULL DEFAULT '{}',
    baseline_job_id INTEGER,
    source_signature TEXT NOT NULL DEFAULT '[]',
    scan_phase TEXT NOT NULL DEFAULT 'idle',
    generation_id INTEGER,
    generation_stats_json TEXT NOT NULL DEFAULT '{}',
    deleted_at TEXT,
    deleted_by TEXT NOT NULL DEFAULT '',
    FOREIGN KEY(baseline_job_id) REFERENCES scan_jobs(id)
);

CREATE TABLE IF NOT EXISTS policy_documents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    district TEXT NOT NULL,
    source_id TEXT NOT NULL DEFAULT '',
    source_site TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    issuing_agency TEXT NOT NULL DEFAULT '',
    page_document_number TEXT NOT NULL DEFAULT '',
    published_date TEXT,
    authored_date TEXT,
    body_text TEXT NOT NULL DEFAULT '',
    topic_category TEXT NOT NULL DEFAULT '',
    disclosure_attribute TEXT NOT NULL DEFAULT '',
    content_hash TEXT NOT NULL,
    last_detail_checked_at TEXT,
    first_seen_job_id INTEGER NOT NULL,
    last_seen_job_id INTEGER NOT NULL,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    FOREIGN KEY(first_seen_job_id) REFERENCES scan_jobs(id),
    FOREIGN KEY(last_seen_job_id) REFERENCES scan_jobs(id)
);

CREATE TABLE IF NOT EXISTS document_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL,
    document_id INTEGER NOT NULL,
    captured_at TEXT NOT NULL,
    raw_json TEXT NOT NULL,
    UNIQUE(job_id, document_id),
    FOREIGN KEY(job_id) REFERENCES scan_jobs(id),
    FOREIGN KEY(document_id) REFERENCES policy_documents(id)
);

CREATE TABLE IF NOT EXISTS rule_findings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL,
    document_id INTEGER NOT NULL,
    rule_code TEXT NOT NULL,
    category TEXT NOT NULL,
    severity TEXT NOT NULL,
    review_status TEXT NOT NULL,
    detail TEXT NOT NULL,
    page_value TEXT NOT NULL DEFAULT '',
    body_value TEXT NOT NULL DEFAULT '',
    evidence TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    FOREIGN KEY(job_id) REFERENCES scan_jobs(id),
    FOREIGN KEY(document_id) REFERENCES policy_documents(id)
);

CREATE TABLE IF NOT EXISTS link_checks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL,
    document_id INTEGER NOT NULL,
    link_kind TEXT NOT NULL,
    original_url TEXT NOT NULL,
    final_url TEXT NOT NULL DEFAULT '',
    status_code INTEGER,
    result TEXT NOT NULL,
    error_type TEXT NOT NULL DEFAULT '',
    page_title TEXT NOT NULL DEFAULT '',
    checked_at TEXT NOT NULL,
    redirect_chain_json TEXT NOT NULL DEFAULT '[]',
    source_area TEXT NOT NULL DEFAULT '',
    link_text TEXT NOT NULL DEFAULT '',
    source_page_url TEXT NOT NULL DEFAULT '',
    interaction_type TEXT NOT NULL DEFAULT '',
    visible INTEGER NOT NULL DEFAULT 1 CHECK(visible IN (0, 1)),
    review_status TEXT NOT NULL DEFAULT 'confirmed',
    evidence TEXT NOT NULL DEFAULT '',
    FOREIGN KEY(job_id) REFERENCES scan_jobs(id),
    FOREIGN KEY(document_id) REFERENCES policy_documents(id)
);

CREATE TABLE IF NOT EXISTS scan_job_documents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL,
    document_id INTEGER NOT NULL,
    district TEXT NOT NULL,
    page_number INTEGER NOT NULL,
    item_index INTEGER NOT NULL,
    action TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    recorded_at TEXT NOT NULL,
    UNIQUE(job_id, document_id),
    FOREIGN KEY(job_id) REFERENCES scan_jobs(id),
    FOREIGN KEY(document_id) REFERENCES policy_documents(id)
);

CREATE TABLE IF NOT EXISTS regional_selections (
    job_id INTEGER NOT NULL REFERENCES scan_jobs(id) ON DELETE CASCADE,
    target_key TEXT NOT NULL, source_label TEXT NOT NULL, identity TEXT NOT NULL,
    page_number INTEGER NOT NULL, item_index INTEGER NOT NULL,
    list_digest TEXT NOT NULL, title TEXT NOT NULL, url TEXT NOT NULL, selected_at TEXT NOT NULL,
    document_id INTEGER, snapshot_hash TEXT NOT NULL DEFAULT '',
    PRIMARY KEY(job_id,target_key,identity)
);

CREATE INDEX IF NOT EXISTS idx_regional_selections_position
ON regional_selections(job_id,target_key,page_number,item_index);

CREATE TABLE IF NOT EXISTS regional_link_receipts (
    job_id INTEGER NOT NULL REFERENCES scan_jobs(id) ON DELETE CASCADE,
    document_id INTEGER NOT NULL REFERENCES policy_documents(id) ON DELETE CASCADE,
    snapshot_hash TEXT NOT NULL, anchor_index INTEGER NOT NULL,
    link_id INTEGER NOT NULL REFERENCES link_checks(id) ON DELETE CASCADE,
    receipt_json TEXT NOT NULL, digest TEXT NOT NULL,
    PRIMARY KEY(job_id,document_id,snapshot_hash,anchor_index)
);

CREATE TABLE IF NOT EXISTS regional_policy_ledger (
    job_id INTEGER NOT NULL REFERENCES scan_jobs(id),
    document_id INTEGER NOT NULL REFERENCES policy_documents(id),
    site_scope TEXT NOT NULL,
    snapshot_hash TEXT NOT NULL,
    checks_json TEXT NOT NULL,
    checks_hash TEXT NOT NULL,
    PRIMARY KEY(job_id,document_id)
);

CREATE TABLE IF NOT EXISTS scan_item_results (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL,
    target_key TEXT NOT NULL,
    source_label TEXT NOT NULL,
    channel_id TEXT NOT NULL DEFAULT '',
    page_number INTEGER NOT NULL,
    item_index INTEGER NOT NULL,
    title TEXT NOT NULL,
    url TEXT NOT NULL,
    listed_date TEXT,
    detail_status TEXT NOT NULL,
    header_detected INTEGER NOT NULL DEFAULT 0 CHECK(header_detected IN (0, 1)),
    source_id TEXT NOT NULL DEFAULT '',
    topic_category TEXT NOT NULL DEFAULT '',
    disclosure_attribute TEXT NOT NULL DEFAULT '',
    authored_date TEXT,
    page_document_number TEXT NOT NULL DEFAULT '',
    published_date TEXT,
    issuing_agency TEXT NOT NULL DEFAULT '',
    missing_fields_json TEXT NOT NULL DEFAULT '[]',
    document_id INTEGER,
    reused_document_id INTEGER,
    baseline_job_id INTEGER,
    link_check_version INTEGER NOT NULL DEFAULT 1,
    reason TEXT NOT NULL DEFAULT '',
    checked_at TEXT NOT NULL,
    UNIQUE(job_id, target_key, page_number, item_index),
    FOREIGN KEY(job_id) REFERENCES scan_jobs(id),
    FOREIGN KEY(document_id) REFERENCES policy_documents(id),
    FOREIGN KEY(reused_document_id) REFERENCES policy_documents(id),
    FOREIGN KEY(baseline_job_id) REFERENCES scan_jobs(id)
);

CREATE INDEX IF NOT EXISTS idx_scan_item_results_baseline_lookup
ON scan_item_results(job_id, target_key, url);

CREATE TABLE IF NOT EXISTS job_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    message TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    details_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    FOREIGN KEY(job_id) REFERENCES scan_jobs(id)
);

CREATE TABLE IF NOT EXISTS scan_exceptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL,
    district TEXT NOT NULL,
    page_number INTEGER NOT NULL,
    item_index INTEGER NOT NULL,
    title TEXT NOT NULL,
    url TEXT NOT NULL,
    category TEXT NOT NULL,
    first_error TEXT NOT NULL,
    last_error TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('pending','resolved','review_required')),
    retry_count INTEGER NOT NULL DEFAULT 0,
    first_seen_at TEXT NOT NULL,
    last_checked_at TEXT,
    resolved_at TEXT,
    UNIQUE(job_id, url),
    FOREIGN KEY(job_id) REFERENCES scan_jobs(id)
);

CREATE TABLE IF NOT EXISTS review_decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    finding_id INTEGER NOT NULL UNIQUE,
    decision TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    reviewed_at TEXT NOT NULL,
    FOREIGN KEY(finding_id) REFERENCES rule_findings(id)
);

CREATE TABLE IF NOT EXISTS agency_rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    district TEXT NOT NULL,
    agency_name TEXT NOT NULL,
    aliases_json TEXT NOT NULL,
    document_prefixes_json TEXT NOT NULL,
    UNIQUE(district, agency_name)
);

CREATE TABLE IF NOT EXISTS holiday_calendar (
    calendar_date TEXT PRIMARY KEY,
    is_workday INTEGER NOT NULL CHECK(is_workday IN (0, 1)),
    source_note TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS scan_generations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL,
    target_key TEXT NOT NULL DEFAULT '',
    phase TEXT NOT NULL DEFAULT 'discovering',
    generation_kind TEXT NOT NULL DEFAULT 'full',
    query_contract TEXT NOT NULL DEFAULT '',
    observed_total INTEGER NOT NULL DEFAULT 0,
    discovered_count INTEGER NOT NULL DEFAULT 0,
    completed_count INTEGER NOT NULL DEFAULT 0,
    reused_count INTEGER NOT NULL DEFAULT 0,
    new_count INTEGER NOT NULL DEFAULT 0,
    retry_count INTEGER NOT NULL DEFAULT 0,
    review_count INTEGER NOT NULL DEFAULT 0,
    catchup_round INTEGER NOT NULL DEFAULT 0,
    list_cursor_page INTEGER NOT NULL DEFAULT 1,
    list_cursor_item INTEGER NOT NULL DEFAULT -1,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    stats_json TEXT NOT NULL DEFAULT '{}',
    FOREIGN KEY(job_id) REFERENCES scan_jobs(id)
);

CREATE TABLE IF NOT EXISTS generation_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    generation_id INTEGER NOT NULL,
    job_id INTEGER NOT NULL,
    target_key TEXT NOT NULL,
    stable_id TEXT NOT NULL,
    api_record_id TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    listed_date TEXT,
    doc_flag TEXT NOT NULL DEFAULT '',
    content_fingerprint TEXT NOT NULL DEFAULT '',
    channel_id TEXT NOT NULL DEFAULT '',
    page_number INTEGER NOT NULL DEFAULT 1,
    item_index INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending',
    detail_status TEXT NOT NULL DEFAULT '',
    document_id INTEGER,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '',
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    completed_at TEXT,
    UNIQUE(generation_id, stable_id),
    FOREIGN KEY(generation_id) REFERENCES scan_generations(id),
    FOREIGN KEY(job_id) REFERENCES scan_jobs(id)
);

CREATE INDEX IF NOT EXISTS idx_generation_items_claim
ON generation_items(job_id, target_key, status);

CREATE INDEX IF NOT EXISTS idx_generation_items_stable
ON generation_items(job_id, stable_id);

CREATE TABLE IF NOT EXISTS source_inventory (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    target_key TEXT NOT NULL,
    stable_id TEXT NOT NULL,
    api_record_id TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    listed_date TEXT,
    doc_flag TEXT NOT NULL DEFAULT '',
    content_fingerprint TEXT NOT NULL DEFAULT '',
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    last_generation_id INTEGER,
    is_present INTEGER NOT NULL DEFAULT 1 CHECK(is_present IN (0, 1)),
    last_detail_status TEXT NOT NULL DEFAULT '',
    last_document_id INTEGER,
    UNIQUE(target_key, stable_id)
);

CREATE TABLE IF NOT EXISTS continuous_schedules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    site_key TEXT NOT NULL UNIQUE,
    source_signature TEXT NOT NULL DEFAULT '[]',
    enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0, 1)),
    incremental_interval_hours REAL NOT NULL DEFAULT 6,
    full_reconcile_interval_days REAL NOT NULL DEFAULT 7,
    last_incremental_at TEXT,
    last_full_reconcile_at TEXT,
    next_incremental_at TEXT,
    next_full_reconcile_at TEXT,
    last_job_id INTEGER,
    last_status TEXT NOT NULL DEFAULT '',
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);
"""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class Database:
    def __init__(self, path: Path = DB_PATH):
        self.path = path

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=30, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        # M6 锁治理：显式设置 PRAGMA（connect timeout=30 等效，但连接后显式声明更稳健）
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=30000")  # 30s，与 connect timeout 一致
        # WAL 模式下 synchronous=NORMAL 在写性能与数据安全间取平衡（崩溃不损坏，仅断电风险）
        conn.execute("PRAGMA synchronous=NORMAL")
        # cache_size 正数=页数，负数=KB。设 -65536 = 64MB，提升读吞吐
        conn.execute("PRAGMA cache_size=-65536")
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def initialize(self) -> None:
        ensure_directories()
        with self.connect() as conn:
            conn.executescript(SCHEMA)
            self._migrate(conn)
            self._seed_agencies(conn)
            self._migrate_phase1(conn)
            self._migrate_m2(conn)
            self._migrate_m3(conn)
            self._migrate_m4(conn)
            self._migrate_m5(conn)
            self._migrate_m6(conn)
            self._migrate_rectify_ledger(conn)
            from app.migrations.trust_r1 import apply_trust_r1

            apply_trust_r1(conn)
            from app.migrations.city_recon import migrate
            migrate(conn)
            from app.migrations.regional_selection_identity import migrate as migrate_regional_selections
            migrate_regional_selections(conn)
            from app.migrations.template_artifact import migrate as migrate_template_artifact
            migrate_template_artifact(conn)

    @staticmethod
    def _migrate_rectify_ledger(conn: sqlite3.Connection) -> None:
        from app.migrations.rectify_ledger import run_rectify_ledger_migration

        run_rectify_ledger_migration(conn)

    @staticmethod
    def _migrate(conn: sqlite3.Connection) -> None:
        """为已有本地数据库执行只增不删的兼容迁移。"""
        additions = {
            "scan_jobs": {
                "max_documents": "INTEGER NOT NULL DEFAULT 0",
                "batch_examined_count": "INTEGER NOT NULL DEFAULT 0",
                "examined_count": "INTEGER NOT NULL DEFAULT 0",
                "skipped_count": "INTEGER NOT NULL DEFAULT 0",
                "current_district_index": "INTEGER NOT NULL DEFAULT 0",
                "total_by_district_json": "TEXT NOT NULL DEFAULT '{}'",
                "examined_by_district_json": "TEXT NOT NULL DEFAULT '{}'",
                "coverage_status": "TEXT NOT NULL DEFAULT 'not_started'",
                "completion_kind": "TEXT NOT NULL DEFAULT ''",
                "access_count": "INTEGER NOT NULL DEFAULT 0",
                "retry_count": "INTEGER NOT NULL DEFAULT 0",
                "rest_count": "INTEGER NOT NULL DEFAULT 0",
                "resumed_count": "INTEGER NOT NULL DEFAULT 0",
                "baseline_job_id": "INTEGER",
                "source_signature": "TEXT NOT NULL DEFAULT '[]'",
                "scan_phase": "TEXT NOT NULL DEFAULT 'idle'",
                "generation_id": "INTEGER",
                "generation_stats_json": "TEXT NOT NULL DEFAULT '{}'",
                "deleted_at": "TEXT",
                "deleted_by": "TEXT NOT NULL DEFAULT ''",
            },
            "policy_documents": {
                "last_detail_checked_at": "TEXT",
                "source_site": "TEXT NOT NULL DEFAULT ''",
                "topic_category": "TEXT NOT NULL DEFAULT ''",
                "disclosure_attribute": "TEXT NOT NULL DEFAULT ''",
            },
            "scan_item_results": {
                "link_check_version": "INTEGER NOT NULL DEFAULT 0",
            },
            "link_checks": {
                "redirect_chain_json": "TEXT NOT NULL DEFAULT '[]'",
                "source_area": "TEXT NOT NULL DEFAULT ''",
                "link_text": "TEXT NOT NULL DEFAULT ''",
                "source_page_url": "TEXT NOT NULL DEFAULT ''",
                "interaction_type": "TEXT NOT NULL DEFAULT ''",
                "visible": "INTEGER NOT NULL DEFAULT 1",
                "review_status": "TEXT NOT NULL DEFAULT 'confirmed'",
                "evidence": "TEXT NOT NULL DEFAULT ''",
            },
            "continuous_schedules": {
                "consecutive_failures": "INTEGER NOT NULL DEFAULT 0",
            },
            "generation_items": {
                "channel_id": "TEXT NOT NULL DEFAULT ''",
            },
        }
        for table, columns in additions.items():
            existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
            for name, definition in columns.items():
                if name not in existing:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
        # 旧版接口抓取结果没有页面位置证据，不得进入客户导出或增量基线复用。
        conn.execute(
            """UPDATE link_checks SET visible=0,review_status='legacy_hidden'
            WHERE TRIM(COALESCE(source_area,''))='' OR TRIM(COALESCE(source_page_url,''))=''"""
        )
        # 旧版本曾把限量试扫误标为 completed；只修正没有新完成标记的遗留任务。
        conn.execute(
            """UPDATE scan_jobs SET status='partial',coverage_status='partial',completion_kind='legacy_incomplete',
            pause_reason=CASE WHEN pause_reason='' THEN '旧版本限量试扫未覆盖全部记录，可手动恢复' ELSE pause_reason END,
            max_documents=CASE WHEN max_documents=0 THEN MAX(processed_count,1) ELSE max_documents END,
            examined_count=MAX(examined_count,processed_count),batch_examined_count=MAX(batch_examined_count,processed_count)
            WHERE status='completed' AND completion_kind='' AND coverage_status='not_started'
              AND estimated_total>processed_count"""
        )
        conn.execute(
            """UPDATE scan_jobs SET examined_count=processed_count
            WHERE examined_count=0 AND processed_count>0"""
        )
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS scan_job_documents (
                id INTEGER PRIMARY KEY AUTOINCREMENT, job_id INTEGER NOT NULL, document_id INTEGER NOT NULL,
                district TEXT NOT NULL, page_number INTEGER NOT NULL, item_index INTEGER NOT NULL,
                action TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '', recorded_at TEXT NOT NULL,
                UNIQUE(job_id, document_id), FOREIGN KEY(job_id) REFERENCES scan_jobs(id),
                FOREIGN KEY(document_id) REFERENCES policy_documents(id));
            CREATE TABLE IF NOT EXISTS job_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT, job_id INTEGER NOT NULL, event_type TEXT NOT NULL,
                message TEXT NOT NULL DEFAULT '', url TEXT NOT NULL DEFAULT '', details_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL, FOREIGN KEY(job_id) REFERENCES scan_jobs(id));
            DROP INDEX IF EXISTS uq_link_check_per_job_url;
            CREATE UNIQUE INDEX IF NOT EXISTS uq_link_check_per_occurrence
                ON link_checks(job_id, document_id, original_url, source_area, source_page_url, link_text);
            CREATE TABLE IF NOT EXISTS scan_item_results (
                id INTEGER PRIMARY KEY AUTOINCREMENT, job_id INTEGER NOT NULL, target_key TEXT NOT NULL,
                source_label TEXT NOT NULL, channel_id TEXT NOT NULL DEFAULT '', page_number INTEGER NOT NULL,
                item_index INTEGER NOT NULL, title TEXT NOT NULL, url TEXT NOT NULL, listed_date TEXT,
                detail_status TEXT NOT NULL, header_detected INTEGER NOT NULL DEFAULT 0,
                source_id TEXT NOT NULL DEFAULT '', topic_category TEXT NOT NULL DEFAULT '',
                disclosure_attribute TEXT NOT NULL DEFAULT '', authored_date TEXT, page_document_number TEXT NOT NULL DEFAULT '',
                published_date TEXT, issuing_agency TEXT NOT NULL DEFAULT '', missing_fields_json TEXT NOT NULL DEFAULT '[]',
                document_id INTEGER, reused_document_id INTEGER, baseline_job_id INTEGER, reason TEXT NOT NULL DEFAULT '',
                link_check_version INTEGER NOT NULL DEFAULT 1, checked_at TEXT NOT NULL,
                UNIQUE(job_id,target_key,page_number,item_index));
            CREATE INDEX IF NOT EXISTS idx_scan_item_results_baseline_lookup
                ON scan_item_results(job_id,target_key,url);

            CREATE TABLE IF NOT EXISTS scan_generations (
                id INTEGER PRIMARY KEY AUTOINCREMENT, job_id INTEGER NOT NULL, target_key TEXT NOT NULL DEFAULT '',
                phase TEXT NOT NULL DEFAULT 'discovering', generation_kind TEXT NOT NULL DEFAULT 'full',
                query_contract TEXT NOT NULL DEFAULT '', observed_total INTEGER NOT NULL DEFAULT 0,
                discovered_count INTEGER NOT NULL DEFAULT 0, completed_count INTEGER NOT NULL DEFAULT 0,
                reused_count INTEGER NOT NULL DEFAULT 0, new_count INTEGER NOT NULL DEFAULT 0,
                retry_count INTEGER NOT NULL DEFAULT 0, review_count INTEGER NOT NULL DEFAULT 0,
                catchup_round INTEGER NOT NULL DEFAULT 0, list_cursor_page INTEGER NOT NULL DEFAULT 1,
                list_cursor_item INTEGER NOT NULL DEFAULT -1, started_at TEXT NOT NULL, finished_at TEXT,
                stats_json TEXT NOT NULL DEFAULT '{}', FOREIGN KEY(job_id) REFERENCES scan_jobs(id));
            CREATE TABLE IF NOT EXISTS generation_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT, generation_id INTEGER NOT NULL, job_id INTEGER NOT NULL,
                target_key TEXT NOT NULL, stable_id TEXT NOT NULL, api_record_id TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL DEFAULT '', url TEXT NOT NULL DEFAULT '', listed_date TEXT,
                doc_flag TEXT NOT NULL DEFAULT '', content_fingerprint TEXT NOT NULL DEFAULT '',
                channel_id TEXT NOT NULL DEFAULT '', page_number INTEGER NOT NULL DEFAULT 1, item_index INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'pending', detail_status TEXT NOT NULL DEFAULT '',
                document_id INTEGER, attempt_count INTEGER NOT NULL DEFAULT 0, last_error TEXT NOT NULL DEFAULT '',
                first_seen_at TEXT NOT NULL, last_seen_at TEXT NOT NULL, completed_at TEXT,
                UNIQUE(generation_id, stable_id));
            CREATE INDEX IF NOT EXISTS idx_generation_items_claim ON generation_items(job_id, target_key, status);
            CREATE INDEX IF NOT EXISTS idx_generation_items_stable ON generation_items(job_id, stable_id);
            CREATE TABLE IF NOT EXISTS source_inventory (
                id INTEGER PRIMARY KEY AUTOINCREMENT, target_key TEXT NOT NULL, stable_id TEXT NOT NULL,
                api_record_id TEXT NOT NULL DEFAULT '', title TEXT NOT NULL DEFAULT '', url TEXT NOT NULL DEFAULT '',
                listed_date TEXT, doc_flag TEXT NOT NULL DEFAULT '', content_fingerprint TEXT NOT NULL DEFAULT '',
                first_seen_at TEXT NOT NULL, last_seen_at TEXT NOT NULL, last_generation_id INTEGER,
                is_present INTEGER NOT NULL DEFAULT 1, last_detail_status TEXT NOT NULL DEFAULT '',
                last_document_id INTEGER, UNIQUE(target_key, stable_id));
            CREATE TABLE IF NOT EXISTS continuous_schedules (
                id INTEGER PRIMARY KEY AUTOINCREMENT, site_key TEXT NOT NULL UNIQUE,
                source_signature TEXT NOT NULL DEFAULT '[]', enabled INTEGER NOT NULL DEFAULT 1,
                incremental_interval_hours REAL NOT NULL DEFAULT 6, full_reconcile_interval_days REAL NOT NULL DEFAULT 7,
                last_incremental_at TEXT, last_full_reconcile_at TEXT, next_incremental_at TEXT,
                next_full_reconcile_at TEXT, last_job_id INTEGER, last_status TEXT NOT NULL DEFAULT '',
                consecutive_failures INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL);
            """
        )

    @staticmethod
    def _seed_agencies(conn: sqlite3.Connection) -> None:
        rows = [
            ("普陀区", "上海市普陀区人民政府", ["普陀区人民政府", "普陀区政府"], ["普府", "普府办"]),
            ("崇明区", "上海市崇明区人民政府", ["崇明区人民政府", "崇明区政府"], ["沪崇府", "崇府", "沪崇府办"]),
        ]
        conn.executemany(
            "INSERT OR IGNORE INTO agency_rules(district,agency_name,aliases_json,document_prefixes_json) VALUES(?,?,?,?)",
            [(d, a, json.dumps(x, ensure_ascii=False), json.dumps(p, ensure_ascii=False)) for d, a, x, p in rows],
        )


    @staticmethod
    def _migrate_phase1(conn: sqlite3.Connection) -> None:
        from app.migrations.phase1 import run_phase1_migration
        from app.migrations.closeout import run_closeout_migration
        from app.knowledge.organizations import seed_organizations
        run_phase1_migration(conn)
        run_closeout_migration(conn)
        seed_organizations(conn)

    @staticmethod
    def _migrate_m2(conn: sqlite3.Connection) -> None:
        from app.migrations.m2 import run_m2_migration

        run_m2_migration(conn)

    @staticmethod
    def _migrate_m3(conn: sqlite3.Connection) -> None:
        from app.migrations.m3 import run_m3_migration

        run_m3_migration(conn)

    @staticmethod
    def _migrate_m4(conn: sqlite3.Connection) -> None:
        from app.migrations.m4 import run_m4_migration

        run_m4_migration(conn)

    @staticmethod
    def _migrate_m5(conn: sqlite3.Connection) -> None:
        from app.migrations.m5 import run_m5_migration

        run_m5_migration(conn)

    @staticmethod
    def _migrate_m6(conn: sqlite3.Connection) -> None:
        from app.migrations.m6 import run_m6_migration

        run_m6_migration(conn)

    def create_job(
        self, districts: list[str], mode: str, safety: dict[str, Any], max_documents: int = 0,
        baseline_job_id: int | None = None,
    ) -> int:
        now = utc_now()
        with self.connect() as conn:
            cur = conn.execute(
                """INSERT INTO scan_jobs(districts_json,mode,status,created_at,safety_json,max_documents,
                coverage_status,baseline_job_id,source_signature) VALUES(?,?,?,?,?,?,?,?,?)""",
                (json.dumps(districts, ensure_ascii=False), mode, "pending", now,
                 json.dumps(safety, ensure_ascii=False), max_documents, "not_started", baseline_job_id,
                 json.dumps(sorted(districts), ensure_ascii=False)),
            )
            return int(cur.lastrowid)

    def update_job(self, job_id: int, **values: Any) -> None:
        if not values:
            return
        allowed = {
            "status", "started_at", "finished_at", "current_url", "current_district",
            "current_page", "processed_count", "finding_count", "estimated_total",
            "current_item_index",
            "max_documents", "batch_examined_count", "examined_count", "skipped_count",
            "current_district_index", "total_by_district_json", "examined_by_district_json",
            "coverage_status", "completion_kind", "access_count", "retry_count", "rest_count",
            "resumed_count", "pause_reason", "cooldown_until", "last_error",
            "baseline_job_id", "source_signature", "scan_phase", "generation_id", "generation_stats_json",
        }
        values = {k: v for k, v in values.items() if k in allowed}
        sql = ",".join(f"{key}=?" for key in values)
        with self.connect() as conn:
            conn.execute(f"UPDATE scan_jobs SET {sql} WHERE id=?", [*values.values(), job_id])

    def add_job_event(self, job_id: int, event_type: str, message: str = "", url: str = "", **details: Any) -> None:
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO job_events(job_id,event_type,message,url,details_json,created_at) VALUES(?,?,?,?,?,?)",
                (job_id, event_type, message, url, json.dumps(details, ensure_ascii=False), utc_now()),
            )

    def get_job(self, job_id: int) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM scan_jobs WHERE id=? AND deleted_at IS NULL", (job_id,)
            ).fetchone()
            return dict(row) if row else None

    def delete_job(self, job_id: int, deleted_by: str) -> dict[str, Any] | None:
        """Soft-delete a non-running job while preserving its audit lineage."""
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM scan_jobs WHERE id=? AND deleted_at IS NULL", (job_id,)
            ).fetchone()
            if not row:
                return None
            if row["status"] in {"pending", "running", "cooling"}:
                raise ValueError("执行中的任务不能删除，请先停止任务")
            deleted_at = utc_now()
            updated = conn.execute(
                """UPDATE scan_jobs SET deleted_at=?,deleted_by=?
                WHERE id=? AND deleted_at IS NULL
                AND status NOT IN ('pending','running','cooling')""",
                (deleted_at, deleted_by, job_id),
            )
            if updated.rowcount != 1:
                raise ValueError("任务状态已变化，请刷新后重试")
            payload = dict(row)
            payload.update({"deleted_at": deleted_at, "deleted_by": deleted_by})
            return payload

    def list_jobs(self, limit: int = 30) -> list[dict[str, Any]]:
        """List jobs with live finding count semantics (formal vs total)."""
        from app.finding_counts import compute_counts_from_rows
        from app.findings_model import EFFECTIVE_FINDING_SQL
        from app.task_snapshot import attach_review_counts

        with self.connect() as conn:
            conn.execute("BEGIN")
            rows = conn.execute(
                """SELECT j.*,
                (SELECT COUNT(*) FROM scan_item_results s WHERE s.job_id=j.id
                 AND NOT (s.page_number=0 AND s.item_index<0)) AS scan_item_count
                FROM scan_jobs j WHERE j.deleted_at IS NULL ORDER BY j.id DESC LIMIT ?""",
                (limit,),
            ).fetchall()
            if not rows:
                return []

            # 任务列表是轮询热路径。一次批量读取线索，避免每个任务再执行一条查询。
            job_ids = [int(row["id"]) for row in rows]
            placeholders = ",".join("?" for _ in job_ids)
            finding_rows = conn.execute(
                f"""SELECT job_id,rule_code,machine_status,human_status,review_status,
                allow_customer_output,is_current
                FROM rule_findings f
                WHERE job_id IN ({placeholders}) AND {EFFECTIVE_FINDING_SQL}""",
                job_ids,
            ).fetchall()
            findings_by_job: dict[int, list[dict[str, Any]]] = {job_id: [] for job_id in job_ids}
            for finding in finding_rows:
                findings_by_job[int(finding["job_id"])].append(dict(finding))

            result: list[dict[str, Any]] = []
            for row in rows:
                item = dict(row)
                item.update(compute_counts_from_rows(findings_by_job[int(item["id"])]))
                result.append(item)
            attach_review_counts(conn, result)
            return result

    def active_job(self) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                """SELECT * FROM scan_jobs WHERE deleted_at IS NULL
                AND status IN ('pending','running','cooling') ORDER BY id DESC LIMIT 1"""
            ).fetchone()
            return dict(row) if row else None

    def eligible_baselines(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """SELECT * FROM scan_jobs WHERE deleted_at IS NULL
                AND mode='full' AND status='completed'
                AND coverage_status='complete'
                AND EXISTS(SELECT 1 FROM scan_item_results s WHERE s.job_id=scan_jobs.id)
                ORDER BY id DESC"""
            ).fetchall()
        return [dict(row) for row in rows]

    def agency_rules(self, district: str) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM agency_rules WHERE district=?", (district,)).fetchall()
            return [dict(row) for row in rows]
