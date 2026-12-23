"""Shanghai municipal list-response timeouts must retry/cooldown instead of failing the job."""
from __future__ import annotations

import asyncio
import random

import pytest

from app import collector as collector_module
from app.collector import BrowserCollector
from app.config import SafetyConfig
from app.domain import CooldownPause, SafetyPause
from app.safety import SafetyController


class FakeSleep:
    def __init__(self, on_sleep=None):
        self.calls: list[float] = []
        self.on_sleep = on_sleep

    async def __call__(self, seconds):
        self.calls.append(seconds)
        if self.on_sleep:
            self.on_sleep()


class ListRequest:
    def __init__(self, site_id="0085"):
        self.post_data = '{"siteIdList":["%s"],"pageNo":14}' % site_id


class ListResponse:
    def __init__(self, site_id="0085", status=200, records=None):
        self.url = "https://www.shanghai.gov.cn/gwk/policy/page"
        self.request = ListRequest(site_id)
        self.status = status
        self._records = records or [{"siteId": site_id, "businessId": "b1", "title": "条目", "publishDate": "2026-12-23"}]

    async def json(self):
        return {"data": {"records": self._records, "totalCount": 409}}


class FakeBody:
    async def inner_text(self):
        return "正常页面"


class FakeListPage:
    def __init__(self, response=None):
        self.listeners = []
        self.clicks = 0
        self.response = response
        self.on_click = None

    def on(self, event, callback):
        assert event == "response"
        self.listeners.append(callback)

    def remove_listener(self, event, callback):
        assert event == "response"
        self.listeners.remove(callback)

    def emit(self, response):
        for listener in list(self.listeners):
            listener(response)

    async def wait_for_timeout(self, _ms):
        return None

    def locator(self, _selector):
        return self

    async def count(self):
        return 1

    async def is_disabled(self):
        return False

    async def inner_text(self):
        return "正常页面"

    async def click(self):
        self.clicks += 1
        if self.on_click:
            self.on_click(self.clicks)


def _collector(page, *, max_retries=2, sleep=None):
    safety = SafetyController(
        SafetyConfig(max_retries=max_retries),
        sleep=sleep or FakeSleep(),
        rng=random.Random(1),
    )
    collector = BrowserCollector(None, safety)
    collector.page = page
    collector._current_records = [{"siteId": "0085"}]
    return collector, safety


@pytest.mark.asyncio
async def test_next_page_timeout_retries_and_succeeds(monkeypatch):
    monkeypatch.setattr(collector_module, "LIST_RESPONSE_TIMEOUT_SECONDS", 0.01)
    page = FakeListPage()
    page.on_click = lambda clicks: page.emit(ListResponse()) if clicks == 2 else None
    collector, safety = _collector(page)

    assert await collector._next_page() is True
    assert page.clicks == 2
    assert safety._pages == 1 and safety._failures == 0
    assert not safety._lock.locked()
    assert collector._current_records[0]["businessId"] == "b1"


@pytest.mark.asyncio
async def test_late_response_during_backoff_is_consumed_without_second_click(monkeypatch):
    monkeypatch.setattr(collector_module, "LIST_RESPONSE_TIMEOUT_SECONDS", 0.01)
    page = FakeListPage()
    sleep = FakeSleep(on_sleep=lambda: page.emit(ListResponse()))
    collector, safety = _collector(page, sleep=sleep)

    assert await collector._next_page() is True
    assert page.clicks == 1, "迟到的响应不能在退避结束后再次点击而跳过一页"
    assert sleep.calls and 30 <= sleep.calls[0] <= 60
    assert safety._pages == 1 and safety._failures == 0


@pytest.mark.asyncio
async def test_persistent_list_timeout_becomes_cooldown_not_job_failure(monkeypatch):
    monkeypatch.setattr(collector_module, "LIST_RESPONSE_TIMEOUT_SECONDS", 0.01)
    page = FakeListPage()
    collector, safety = _collector(page)

    with pytest.raises(CooldownPause, match="连续网络失败"):
        await collector._next_page()
    assert page.clicks == 3
    assert not safety._lock.locked()
    assert safety._failures == 3
