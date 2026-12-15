"""Offline receipt for 12 frozen Huai'an pages + one separately verified first-page PDF.

Run in an isolated project copy: python -m scripts.replay_huaian_evidence PATH_TO_FIXTURES.
No requests to government sites; source selection is NOT an observed city list, or a legal review.
"""
from __future__ import annotations

import asyncio
from collections import defaultdict
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import sys
import tempfile

from chinese_calendar import is_workday
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from playwright.async_api import async_playwright
from pypdf import PdfReader

from app import exporter, main
from app.auth.service import AuthService
from app.config import SCAN_TARGETS
from app.db import Database
from app.huaian_collector import HuaianCollector
from app.huaian_repeals import ORDER_REFERENCES
from app.jobs import JobManager
from app.rules import WorkdayCalendar
from app.task_snapshot import regional_policy_checks


class FrozenLinks:
    async def check(self, kind, url, related):
        # Never invent a live HTTP status. The address and visibility are evidence; reachability is unknown.
        if not related.visible:
            return related.check_result
        return dict(kind=kind, url=url, result="review_required", error_type="offline_not_requested",
                    source_area=related.source_area, source_page_url=related.source_page_url,
                    link_text=related.link_text, interaction_type="offline", visible=True,
                    review_status="manual_review", evidence="冻结样本，仅核对页面所列链接；未发起在线访问。")


async def scan(path: Path, db: Database, manager: JobManager):
    spec = json.loads((path / "manifest.json").read_text())
    assert set(spec) == {"gov", "law", "gzw", "gzwjd", "hz", "rsj", "rsjjd", "interp", "graphic",
                         "mobile", "order-city", "order-dept"}
    pdf = (path / "order.pdf").read_bytes()
    ref = ORDER_REFERENCES[0]
    assert sha256(pdf).hexdigest() == ref["sha256"]
    first = re.sub(r"\s+", "", PdfReader(BytesIO(pdf)).pages[0].extract_text())
    assert ref["title"] in first and "2025年12月21日政府令第17号公布" in first and "2026年3月1日施行" in first
    templates, records, items = {}, {}, defaultdict(list)
    async with async_playwright() as pw:
        binary = next((v for v in [pw.chromium.executable_path, shutil.which("chromium"), shutil.which("google-chrome"),
                                     "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"] if v and Path(v).is_file()), None)
        browser = await pw.chromium.launch(headless=True, executable_path=binary,
                                           args=["--disable-background-networking", "--host-resolver-rules=MAP * ~NOTFOUND"])
        ctx = await browser.new_context(java_script_enabled=False, offline=True, service_workers="block")
        async def offline(route):
            if route.request.url in templates and route.request.is_navigation_request():
                return await route.fulfill(status=200, content_type="text/html; charset=utf-8", body=templates[route.request.url])
            await route.abort()
        await ctx.route("**/*", offline)
        page = await ctx.new_page()
        for key, info in spec.items():
            raw = (path / f"{key}.html").read_bytes()
            assert sha256(raw).hexdigest() == info["sha256"]
            url = info["url"]
            templates[url] = raw.decode("utf-8")
            await page.goto(url, wait_until="domcontentloaded")
            group = ("government" if key in {"gov", "law", "order-city", "mobile", "interp", "graphic"}
                     else "counties" if key == "hz" else "bureaus")
            targets = items["huaian_" + group]
            c = HuaianCollector(None, None, SCAN_TARGETS["huaian_" + group])
            detail = await c._parse_huaian_detail(page, "")
            rec = detail.record
            assert rec.title and rec.url == url
            if key == "rsj":
                assert str(rec.authored_date) == "2026-06-03"
            item = c._item_from_record(dict(title=rec.title, path=url, id=key), 1, len(targets))
            targets.append(item)
            records[url] = detail
        await browser.close()

    class Pages:
        async def open_item(self, item):
            return records[item.url]

    job = db.create_job([SCAN_TARGETS[k].label for k in items], "full", {})
    db.update_job(job, status="running", estimated_total=len(spec))
    for key, members in items.items():
        target = SCAN_TARGETS[key]
        await manager._record_target_total(job, target.label, len(members))
        for item in members:
            await manager._process_list_item(job, db.get_job(job), target, item, Pages(),
                                             FrozenLinks(), WorkdayCalendar(provider=is_workday), {})
    manager._validate_complete_coverage(job)
    db.update_job(job, status="completed", coverage_status="complete")
    return job


def verify(source: Path):
    if os.getenv("APP_ENV") != "test" or os.getenv("POLICY_AUTH_DISABLED") != "0":
        raise SystemExit("Must set APP_ENV=test and POLICY_AUTH_DISABLED=0")
    out = Path(tempfile.mkdtemp(prefix="ha-public-offline-"))
    print("OUTPUT", out, flush=True)
    db = Database(out / "offline.db")
    db.initialize()
    main.manager = JobManager(db)
    main.db = main.app.state.db = db
    exporter.EXPORT_DIR = out
    job = asyncio.run(scan(source, db, main.manager))
    with db.connect() as conn:
        checks = regional_policy_checks(conn, job)
        print("CHECKS", [(r["rule_code"], r["status"], r["title"][:9]) for r in checks], flush=True)
        assert len([r for r in checks if r["status"] == "清单收录"]) == 15
        links = [dict(row) for row in conn.execute("SELECT link_kind, visible, result FROM link_checks WHERE job_id=?", (job,))]
        assert len(links) == 19 and sum(r["visible"] for r in links) == 9 and all(row["result"] == "review_required" for row in links)
    api = TestClient(main.app)
    uri = f"/api/jobs/{job}"
    unauth = api.get(uri + "/export")
    assert unauth.status_code in {401, 403}
    secret = secrets.token_urlsafe(28)
    AuthService(db).create_user("offline_ha", secret, ["admin"])
    assert api.post("/api/auth/login", json={"username":"offline_ha", "password":secret}).status_code == 200
    findings = api.get(uri + "/findings").json()
    print("FINDINGS", [(r["rule_code"],r["title"],r["evidence"]) for r in findings], flush=True)
    assert sorted(r["rule_code"] for r in findings) == ["JS-ORDER-001", "JS-ORDER-002"]
    assert all(not r["is_customer_formal"] and r["human_status"] == "unreviewed" for r in findings)
    queue = api.get(uri + "/review-queue?review_status=all").json()
    assert queue["total"] == len(findings)
    for finding in findings:
        ev = api.get(f"/api/findings/{finding['id']}/evidence").json()
        assert ev["snapshot_sha256"] == finding["snapshot_sha256"] and ev["snapshot_status"] == "available"
        if ev["rule_code"] == "JS-ORDER-001":
            assert any(v["source_url"] == ORDER_REFERENCES[0]["url"] for v in ev["evidence_fields"])
    res = api.get(uri + "/export")
    assert res.status_code == 200 and "attachment" in res.headers["content-disposition"]
    book = load_workbook(BytesIO(res.content), read_only=True)
    counts = {w.title: w.max_row-1 for w in book}
    assert counts["全量明细"] == 12
    assert sum(v[2] for v in list(book["问题汇总"].values)[1:]) == 0
    if "文件核查" in counts:
        assert counts["文件核查"] == len(checks)
        rows = list(book["文件核查"].values)
        assert sum("清单收录" in r for r in rows) == 15
    book.close()
    (out / "淮安_离线12页_非全市_待人工核对.xlsx").write_bytes(res.content)
    report = dict(scope="冻结网页12页（同一原件含移动版）；模拟名单，不代表全市。关联链接未在线复测。",
                  job_id=job, workbook_sha256=sha256(res.content).hexdigest(), sheets=counts,
                  anonymous=unauth.status_code, authenticated=res.status_code,
                  findings=len(findings), formal=0, pending=len(findings), checks=checks, links=links)
    (out / "receipt.json").write_text(json.dumps(report, ensure_ascii=False, indent=2))
    print("OK", counts, report["workbook_sha256"], flush=True)


if __name__ == "__main__":
    verify(Path(sys.argv[1]))
