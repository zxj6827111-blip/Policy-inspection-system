"""列表位移回归：淮安/宿迁全量走快照/按身份续检，位移只记账不暂停。"""
from __future__ import annotations

import asyncio
import json
import sqlite3
from dataclasses import replace
from datetime import date

import pytest

from app import main
from app import regional_coverage as coverage
from app.config import SCAN_TARGETS, targets_for_site
from app.db import Database
from app.domain import DetailInspection, PolicyListItem, PolicyRecord, SafetyPause
from app.jobs import JobManager
from app.regional_coverage import REGIONAL_QUERY_CONTRACT
from app.repository import Repository
from app.snapshot_scan import discover_target_pages

HA = SCAN_TARGETS["huaian_government"]
DAY = date(2026, 12, 15)


class FakeBrowser:
    async def close(self):
        return None


class FakeChromium:
    async def launch(self, headless=True):
        return FakeBrowser()


class FakePlaywright:
    chromium = FakeChromium()


class FakePlaywrightContext:
    async def __aenter__(self):
        return FakePlaywright()

    async def __aexit__(self, *_args):
        return None


def _item(target, rid: str, page: int = 1, index: int = 0, title: str | None = None) -> PolicyListItem:
    return PolicyListItem(
        district=target.district,
        page_number=page,
        item_index=index,
        title=title or f"文件{rid}",
        url=f"https://www.huaian.gov.cn/col/1/art/{rid}.html",
        published_date=DAY,
        source_site=target.label,
        source_key=target.key,
        source_channel_id=target.channel_id,
        stable_id=f"{target.key}|id:{rid}",
        api_record_id=rid,
    )


class ShiftCollector:
    """模拟列表漂移：pages 可在两次运行之间重排/插入新条目。"""

    def __init__(self, target, pages):
        self.target = target
        self.pages = pages
        self.opened: list[str] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def check_robots(self):
        return None

    def ensure_allowed(self, _url):
        return None

    @property
    def rendered_hosts(self):
        return set()

    async def check_rendered_link(self, kind, url):
        return {"kind": kind, "url": url, "result": "ok"}

    async def select_district(self, _district):
        return None

    def _total(self):
        return sum(len(rows) for rows in self.pages.values())

    async def estimated_total(self):
        return self._total()

    def observed_total_count(self):
        return self._total()

    @property
    def _declared_total_pages(self):
        return max(self.pages) if self.pages else 0

    def _items(self, page_number):
        return [
            _item(self.target, rid, page_number, index)
            for index, rid in enumerate(self.pages.get(page_number, []))
        ]

    async def fetch_list_page(self, page_number):
        return self._items(page_number)

    async def discover_head_pages(self, max_pages=2):
        found = []
        for page_number in range(1, max(1, max_pages) + 1):
            found.extend(self._items(page_number))
        return found

    async def open_item(self, item):
        self.opened.append(item.url)
        return DetailInspection(
            PolicyRecord(
                district=item.district,
                title=item.title,
                url=item.url,
                published_date=item.published_date,
                authored_date=item.published_date,
                source_site=item.source_site,
                page_document_number="淮政发〔2026〕1号",
                body_text="同意。",
                header_detected=True,
            ),
            header_detected=True,
        )

    async def open_detail_url(self, _district, url, title):
        return await self.open_item(_item(self.target, url.rsplit("/", 1)[-1].split(".")[0]))


async def _wait(manager: JobManager, job_id: int):
    task = manager._tasks.get(job_id)
    if task:
        await asyncio.wait_for(task, timeout=30)


def test_regional_selection_reanchors_by_identity_and_records_shift(tmp_path):
    db = Database(tmp_path / "reanchor.db")
    db.initialize()
    job_id = db.create_job([HA.label], "full", {})
    first = _item(HA, "a", 1, 0)
    second = _item(HA, "b", 1, 1)

    coverage.select(db, job_id, HA, first)
    coverage.select(db, job_id, HA, second)

    # 同一身份的内容发生变化仍然 fail-closed，不允许拼接旧证据。
    with pytest.raises(SafetyPause):
        coverage.select(db, job_id, HA, replace(first, title="已变化"))

    # 同一身份移动到另一条已选记录的位置：按身份重新锚定，只记事件不暂停。
    moved = replace(first, page_number=1, item_index=1)
    coverage.select(db, job_id, HA, moved)

    with db.connect() as conn:
        rows = {
            row["identity"]: dict(row)
            for row in conn.execute(
                "SELECT * FROM regional_selections WHERE job_id=? AND target_key=?",
                (job_id, HA.key),
            )
        }
        events = conn.execute(
            "SELECT event_type,message,details_json FROM job_events WHERE job_id=? AND event_type='selection_reanchored'",
            (job_id,),
        ).fetchall()
    assert rows[first.stable_id]["page_number"] == 1
    assert rows[first.stable_id]["item_index"] == 1
    assert rows[first.stable_id]["list_digest"] == coverage._digest(coverage._dump([
        first.url, first.title, first.published_date, first.source_channel_id,
        first.doc_flag, first.content_fingerprint, first.api_record_id,
    ]))
    assert len(events) == 1
    details = json.loads(events[0]["details_json"])
    assert (details["old_page"], details["old_item_index"]) == (1, 0)
    assert (details["new_page"], details["new_item_index"]) == (1, 1)

    # 位置不再唯一：两条身份可以暂时共享同一位置，结果行仍按 URL 归属。
    repo = Repository(db)
    repo.record_scan_item(job_id, second, detail_status="checked_complete")
    collision = replace(first, page_number=1, item_index=1)
    repo.record_scan_item(job_id, collision, detail_status="checked_complete")
    with db.connect() as conn:
        selected = {row["url"]: row for row in coverage.selections(conn, job_id)}
    assert selected[first.url]["detail_status"] == "checked_complete"
    assert selected[second.url]["detail_status"] == "checked_complete"


def test_old_regional_selection_unique_position_schema_migrates_preserving_rows(tmp_path):
    path = tmp_path / "legacy-selections.db"
    db = Database(path)
    db.initialize()
    job_id = db.create_job([HA.label], "full", {})
    with sqlite3.connect(path) as conn:
        conn.execute("DROP TABLE regional_selections")
        conn.execute(
            """CREATE TABLE regional_selections (
                job_id INTEGER NOT NULL REFERENCES scan_jobs(id) ON DELETE CASCADE,
                target_key TEXT NOT NULL, source_label TEXT NOT NULL, identity TEXT NOT NULL,
                page_number INTEGER NOT NULL, item_index INTEGER NOT NULL,
                list_digest TEXT NOT NULL, title TEXT NOT NULL, url TEXT NOT NULL, selected_at TEXT NOT NULL,
                document_id INTEGER, snapshot_hash TEXT NOT NULL DEFAULT '',
                PRIMARY KEY(job_id,target_key,identity),
                UNIQUE(job_id,target_key,page_number,item_index)
            )"""
        )
        conn.execute(
            """INSERT INTO regional_selections(job_id,target_key,source_label,identity,page_number,item_index,
                list_digest,title,url,selected_at) VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (job_id, HA.key, HA.label, f"{HA.key}|id:old", 2, 3, "digest", "旧记录",
             "https://www.huaian.gov.cn/old.html", "2026-12-15T00:00:00+00:00"),
        )

    Database(path).initialize()

    migrated = Database(path)
    migrated.initialize()
    with migrated.connect() as conn:
        row = conn.execute(
            "SELECT * FROM regional_selections WHERE job_id=? AND identity=?",
            (job_id, f"{HA.key}|id:old"),
        ).fetchone()
        ddl = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='regional_selections'"
        ).fetchone()[0]
    assert row["page_number"] == 2 and row["item_index"] == 3
    assert "UNIQUE(job_id,target_key,page_number,item_index)" not in " ".join(ddl.split())


@pytest.mark.asyncio
async def test_huaian_snapshot_resume_survives_list_shift(tmp_path, monkeypatch):
    async def _no_wait(self):
        return None

    monkeypatch.setattr("app.safety.SafetyController.before_request", _no_wait)
    monkeypatch.setattr("app.jobs.async_playwright", lambda: FakePlaywrightContext())

    db = Database(tmp_path / "shift-job.db")
    db.initialize()
    manager = JobManager(db)
    pages = {1: ["a", "b"], 2: ["c"]}
    collector = ShiftCollector(HA, pages)
    monkeypatch.setattr(manager, "_collector_for_target", lambda _browser, _safety, _target: collector)

    job_id = await manager.create_and_start([HA.label], "full", max_documents=1)
    await _wait(manager, job_id)
    job = db.get_job(job_id)
    assert job["status"] == "partial"
    assert job["generation_id"] is not None
    assert json.loads(job["safety_json"])["regional_query_contract"] == REGIONAL_QUERY_CONTRACT
    repo = Repository(db)
    generation = repo.get_generation(int(job["generation_id"]))
    assert generation["query_contract"] == REGIONAL_QUERY_CONTRACT
    assert repo.generation_item_counts(int(generation["id"]))["total"] == 3
    assert collector.opened == [_item(HA, "a").url]

    # 隔一段时间恢复：列表头部插入新条目，原条目整体位移。
    pages.clear()
    pages.update({1: ["n", "a"], 2: ["b", "c"]})
    with db.connect() as conn:
        conn.execute(
            "UPDATE generation_items SET page_number=2,item_index=0 WHERE job_id=? AND stable_id=?",
            (job_id, f"{HA.key}|id:b"),
        )
        conn.execute(
            "UPDATE generation_items SET page_number=2,item_index=1 WHERE job_id=? AND stable_id=?",
            (job_id, f"{HA.key}|id:c"),
        )
    db.update_job(job_id, max_documents=0, batch_examined_count=0)

    await manager.resume(job_id)
    await _wait(manager, job_id)

    final = db.get_job(job_id)
    assert final["status"] == "completed", final.get("pause_reason")
    assert final["coverage_status"] == "complete"
    counts = repo.generation_item_counts(int(final["generation_id"]))
    assert counts["total"] == 4 and counts.get("pending", 0) == 0
    assert repo.scan_item_count(job_id) == 4
    assert sorted(collector.opened) == sorted([
        _item(HA, rid).url for rid in ("a", "b", "c", "n")
    ])
    with db.connect() as conn:
        selected = coverage.selections(conn, job_id)
    assert {row["url"] for row in selected} == {_item(HA, rid).url for rid in ("a", "b", "c", "n")}


@pytest.mark.asyncio
async def test_discovery_repairs_cross_page_shift_without_pausing(tmp_path):
    db = Database(tmp_path / "repair.db")
    db.initialize()
    repo = Repository(db)
    job_id = db.create_job([HA.label], "full", {})
    generation_id = repo.create_generation(job_id, target_key=HA.key, generation_kind="full")

    class DriftCollector(ShiftCollector):
        def __init__(self):
            super().__init__(HA, {1: ["a", "b"], 2: ["c"]})
            self.page_two_calls = 0

        async def estimated_total(self):
            return 3

        async def fetch_list_page(self, page_number):
            if page_number == 2 and self.page_two_calls == 0:
                self.page_two_calls += 1
                return self._items_from_ids(["b"], 2)
            return await super().fetch_list_page(page_number)

        def _items_from_ids(self, ids, page_number):
            return [_item(self.target, rid, page_number, i) for i, rid in enumerate(ids)]

    collector = DriftCollector()
    result = await discover_target_pages(
        collector=collector, target=HA, generation_id=generation_id, job_id=job_id,
        repo=repo, db=db, start_page=1, is_running=lambda: True,
    )
    assert result["present"] == 3
    counts = repo.generation_item_counts(generation_id)
    assert counts["total"] == 3
    with db.connect() as conn:
        event = conn.execute(
            "SELECT message FROM job_events WHERE job_id=? AND event_type='list_shift_repaired'",
            (job_id,),
        ).fetchone()
    assert event is not None and "补采第 1 轮" in event["message"]


@pytest.mark.asyncio
async def test_old_regional_position_job_is_blocked_and_ui_says_rebuild_only(tmp_path, monkeypatch):
    db = Database(tmp_path / "old-regional.db")
    db.initialize()
    manager = JobManager(db)
    labels = [target.label for target in targets_for_site("jiangsu_huaian")]
    old_job = db.create_job(labels, "full", {}, 0)
    db.update_job(
        old_job, status="paused", coverage_status="partial", completion_kind="data_pause",
        pause_reason="续检时目录位置或对象已变化，旧证据保留，请另建批次",
    )

    with pytest.raises(ValueError, match="列表续检契约已失效"):
        await manager.resume(old_job)
    plan = manager.automatic_plan(labels)
    assert plan["action"] == "create"
    assert int(plan["job"]["id"]) == old_job
    assert "旧淮安/宿迁任务" in manager.resume_block_reason(db.get_job(old_job))

    monkeypatch.setattr(main, "db", db)
    monkeypatch.setattr(main, "manager", manager)
    site = main._site_status("jiangsu_huaian")
    assert site["next_action"] == "create"
    assert "旧淮安/宿迁任务" in site["resume_blocked_reason"]

    # 旧任务已停止时也不能让页面回落成“尚未扫描”的假正常状态。
    stopped = db.create_job(labels, "full", {}, 0)
    db.update_job(stopped, status="stopped", coverage_status="partial", completion_kind="stopped",
                  pause_reason="用户停止")
    site = main._site_status("jiangsu_huaian")
    assert "旧淮安/宿迁任务" in site["resume_blocked_reason"]

    # 新任务写入当前契约。
    fresh_safety = manager._safety_payload(labels)
    assert fresh_safety["regional_query_contract"] == REGIONAL_QUERY_CONTRACT
