"""Offline tests for the two Jiangsu local templates, retries and evidence preservation."""
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock

from bs4 import BeautifulSoup
from openpyxl import load_workbook
import pytest

from app import exporter, jobs, main
from app.collector import SCOPED_LINKS_JS
from app.config import SCAN_TARGETS
from app.db import Database
from app.domain import DetailInspection, ItemReviewRequired, PolicyListItem, PolicyRecord, RelatedLink, SafetyPause
from app.jobs import JobManager
from app.rules import WorkdayCalendar, evaluate_record, extract_declared_document_numbers
from app.suqian_collector import (
    SUQIAN_REFERENCE_CHANNELS, SuqianCollector, SuqianSzfwjCollector,
    suqian_list_item,
)

ZC = SCAN_TARGETS["suqian_zcwj"]
SZ = SCAN_TARGETS["suqian_szfwj"]
HA = SCAN_TARGETS["huaian_government"]
DAY = date(2026, 7, 20)
NUMBER = "宿政办发〔2026〕33号"
OLD = "宿政办发〔2019〕46号"


@pytest.mark.parametrize("body", [
    "根据苏政发〔2025〕6号\n有关要求，现通知如下。",
    f"根据《实施办法》\n{OLD}\n现通知如下。", f"依据\n{OLD}\n有关要求", f"转发{OLD}", f"（{OLD}）", f"参见：\n{OLD}", f"{OLD}\n已收悉。",
])
def test_quoted_numbers_not_own_declarations(body):
    assert not extract_declared_document_numbers(body)
    r = PolicyRecord(ZC.district, "引用", "https://www.suqian.gov.cn/x", body_text=body,
                     source_site=ZC.label, page_document_number=NUMBER, header_detected=True)
    f = evaluate_record(r, [], WorkdayCalendar())
    assert not f and f.outcomes["DOC-001"] == "insufficient"


@pytest.mark.parametrize("title", ["《管理规定》", "市政府关于印发实施办法的通知（试行）"])
@pytest.mark.parametrize("label", ["", "文号："])
def test_title_ending_is_not_a_reference(title, label):
    number = "宿政规发〔2026〕8号"
    assert extract_declared_document_numbers(f"{title}\n{label}{number}\n各单位：") == [number]


@pytest.mark.parametrize("target", [ZC, SZ, HA])
def test_local_template_needs_its_own_evidence_not_unrelated_fields(target):
    r = PolicyRecord(target.district, "通知", "https://example.test/1", source_site=target.label,
                     source_id="" if target == ZC else "索引号1", issuing_agency="市政府",
                     page_document_number=NUMBER, body_text="正文", header_detected=True,
                     published_date=DAY, authored_date=DAY if target == ZC else None)
    assert evaluate_record(r, [], WorkdayCalendar()).outcomes["META-001"] == "pass"
    r.published_date = None
    assert evaluate_record(r, [], WorkdayCalendar()).outcomes["META-001"] == "insufficient"
    r.published_date = DAY
    r.source_site = "未经核实的来源"
    assert evaluate_record(r, [], WorkdayCalendar()).outcomes["META-001"] == "insufficient"


@pytest.mark.parametrize("channel,prefix", [
    ("06f3b56d874a41e79653e1a92e32ad47", "sucq"),
    ("5d648aa2e13f42c0b22a3d3623d525f1", "shuyx"),
    ("fad307633e094b3fa4e4118ab3fe98f0", "sihx"),
    ("5bcc4e7820c24153969074a0f96ee796", "siyx"),
    ("f205499c4c3f406ca6c338f0b83a1eb9", "hbxq"),
    ("281e7a5a29bc4c059957186d1a4d7ff3", "jjkfq"),
    ("4b96ae3965c2477ca348a8474ed04f38", "yanghe"),
    ("5ce274dfd9504b7e9bea3fe62c59baa8", "ssipac"),
])
def test_county_channel_transferred_to_inventory(channel, prefix):
    item = suqian_list_item({"TITLE": "通知", "CHANNEL_ID": channel, "URL": "202406/sample.shtml"}, 1, 2, ZC)
    assert item.source_channel_id == channel and item.url.endswith(f"/zcwjk/{prefix}/202406/sample.shtml")
    assert not item.doc_flag


@pytest.mark.parametrize("channel", sorted(SUQIAN_REFERENCE_CHANNELS))
async def test_reference_channel_is_out_of_scope(channel):
    item = suqian_list_item({"TITLE": "通知", "CHANNEL_ID": channel, "URL": "202406/sample.shtml"}, 1, 2, ZC)
    collector = SuqianCollector(None, None, ZC)
    with pytest.raises(ItemReviewRequired) as exc:
        await collector.open_item(item)
    assert exc.value.category == "out_of_scope"
    with pytest.raises(ItemReviewRequired, match="未访问"):
        await collector.open_detail_url(item.district, item.url, item.title)


async def test_unknown_channel_still_requires_review():
    item = suqian_list_item({"TITLE": "通知", "CHANNEL_ID": "unknown", "URL": "202406/sample.shtml"}, 1, 2, ZC)
    collector = SuqianCollector(None, None, ZC)
    with pytest.raises(ItemReviewRequired, match="未核验") as exc:
        await collector.open_item(item)
    assert exc.value.category == "detail_scope"


async def test_out_of_scope_reference_item_is_skipped_without_exception(tmp_path):
    db = Database(tmp_path / "scope.db")
    db.initialize()
    manager = JobManager(db)
    job = db.create_job([ZC.label], "full", {})
    item = suqian_list_item(
        {"TITLE": "国务院办公厅关于印发《电子印章管理办法》的通知",
         "CHANNEL_ID": sorted(SUQIAN_REFERENCE_CHANNELS)[0], "URL": "202511/sample.shtml"},
        1, 0, ZC,
    )

    class ScopeCollector:
        async def open_item(self, _item):
            raise ItemReviewRequired("上级来源文件，不纳入本级检查范围", "out_of_scope")

    await manager._process_list_item(job, db.get_job(job), ZC, item, ScopeCollector(), None, WorkdayCalendar(), {})
    with db.connect() as conn:
        row = dict(conn.execute("SELECT detail_status,reason FROM scan_item_results WHERE job_id=?", (job,)).fetchone())
        assert row["detail_status"] == "out_of_scope"
        assert conn.execute("SELECT COUNT(*) FROM scan_exceptions WHERE job_id=?", (job,)).fetchone()[0] == 0
    assert db.get_job(job)["skipped_count"] == 1


async def test_suqian_empty_content_is_content_problem_not_review_exception(tmp_path):
    db = Database(tmp_path / "content.db")
    db.initialize()
    manager = JobManager(db)
    job = db.create_job([ZC.label], "full", {})
    url = "https://www.suqian.gov.cn/zcwjk/xqbmzc/202607/sample.shtml"
    item = suqian_list_item(
        {"TITLE": "关于印发《宿迁市市级环境质量自动监测站运维项目支出标准（试行）》的通知",
         "CHANNEL_ID": "4d79b50ea5684d4b8b63643a46ff6071", "URL": "202607/sample.shtml"},
        1, 0, ZC,
    )
    record = PolicyRecord(
        "宿迁市", item.title, url, source_site=ZC.label, source_id="索引", issuing_agency="市财政局",
        page_document_number="", published_date=DAY, authored_date=DAY,
        body_text="", header_detected=True, missing_metadata_fields=["文号"],
    )

    class EmptyContentCollector:
        async def open_item(self, _item):
            detail = DetailInspection(
                record, True, missing_fields=["文号"],
                review_reason="未提取到独立正文，需人工核验，未判定通过",
            )
            return detail

    await manager._process_list_item(job, db.get_job(job), ZC, item, EmptyContentCollector(), None, WorkdayCalendar(), {})
    with db.connect() as conn:
        findings = [dict(r) for r in conn.execute(
            "SELECT rule_code,machine_status,allow_customer_output,is_current FROM rule_findings WHERE job_id=?", (job,)
        )]
        content = [f for f in findings if f["rule_code"] == "CONTENT-001"]
        assert len(content) == 1
        assert content[0]["machine_status"] == "confirmed_by_rule" and content[0]["allow_customer_output"] == 1
        item_result = dict(conn.execute(
            "SELECT detail_status FROM scan_item_results WHERE job_id=?", (job,)
        ).fetchone())
        assert item_result["detail_status"] == "content_missing"
        assert conn.execute("SELECT COUNT(*) FROM scan_exceptions WHERE job_id=?", (job,)).fetchone()[0] == 0


async def test_suqian_image_or_pdf_body_is_a_formal_display_problem(tmp_path):
    db = Database(tmp_path / "display.db")
    db.initialize()
    manager = JobManager(db)
    job = db.create_job([ZC.label], "full", {})
    url = "https://www.suqian.gov.cn/zcwjk/xqbmzc/202607/sample.shtml"
    item = suqian_list_item(
        {"TITLE": "关于印发《宿迁市市级环境质量自动监测站运维项目支出标准（试行）》的通知",
         "CHANNEL_ID": "4d79b50ea5684d4b8b63643a46ff6071", "URL": "202607/sample.shtml"},
        1, 0, ZC,
    )
    record = PolicyRecord(
        "宿迁市", item.title, url, source_site=ZC.label, source_id="索引", issuing_agency="市财政局",
        page_document_number="", published_date=DAY, authored_date=DAY,
        body_text="", header_detected=True, missing_metadata_fields=["文号"],
    )

    class ImageCollector:
        async def open_item(self, _item):
            return DetailInspection(
                record, True, missing_fields=["文号"],
                review_reason="未提取到独立正文，需人工核验，未判定通过", body_has_image=True,
            )

    await manager._process_list_item(job, db.get_job(job), ZC, item, ImageCollector(), None, WorkdayCalendar(), {})
    with db.connect() as conn:
        content = [dict(r) for r in conn.execute(
            "SELECT rule_code,category,machine_status,allow_customer_output,is_current FROM rule_findings WHERE job_id=?",
            (job,),
        ) if r["rule_code"].startswith("CONTENT-")]
        assert len(content) == 1
        assert content[0]["rule_code"] == "CONTENT-002"
        assert content[0]["category"] == "显示问题"
        assert content[0]["machine_status"] == "confirmed_by_rule" and content[0]["allow_customer_output"] == 1
        row = dict(conn.execute(
            "SELECT detail_status FROM scan_item_results WHERE job_id=?", (job,)
        ).fetchone())
        assert row["detail_status"] == "content_displayed"
        assert conn.execute("SELECT COUNT(*) FROM scan_exceptions WHERE job_id=?", (job,)).fetchone()[0] == 0
    counts = db.get_job(job)
    assert counts["formal_finding_count"] == 1
    assert counts["hint_count"] == 0


@pytest.mark.parametrize("target,status,payload", [
    (ZC, 200, "handleZcsdList([])"), (ZC, 200, "<html>非列表</html>"), (ZC, 493, "JFE Forbidden"),
    (SZ, 200, "<html>非列表</html>"), (SZ, 493, "JFE Forbidden"),
    (SZ, 200, "createPageHTML('page_div',2,2,'xxgk_list','shtml',32)"),
])
async def test_empty_unavailable_or_wrong_page_never_counts_as_zero(target, status, payload):
    collector = (SuqianCollector if target == ZC else SuqianSzfwjCollector)(
        None, SimpleNamespace(before_request=AsyncMock(), after_request=lambda *args, **kwargs: None), target,
    )
    response = SimpleNamespace(status=status, text=AsyncMock(return_value=payload),
                               body=AsyncMock(return_value=payload.encode()), dispose=AsyncMock())
    collector.context = SimpleNamespace(request=SimpleNamespace(get=AsyncMock(return_value=response)))
    with pytest.raises(SafetyPause):
        await collector.select_district(target.district)
    response.dispose.assert_awaited_once()


class Scope:
    """Unlike a self-returning mock, locate only matching DESCENDANTS."""
    def __init__(self, nodes):
        self.nodes = nodes

    def locator(self, selector):
        return Scope([node for n in self.nodes for node in n.select(selector)])

    async def count(self):
        return len(self.nodes)

    async def evaluate_all(self, script):
        assert script == SCOPED_LINKS_JS
        return [{"text": n.get_text(strip=True), "href": n.get("href", ""), "index": i}
                for i, n in enumerate(self.nodes)]


@pytest.mark.parametrize("government", [True, False])
async def test_collect_descendant_anchors_and_ignore_navigation(government):
    root = Scope([BeautifulSoup("""
    <nav><a href="/home.shtml">政策解读</a></nav>
    <table class="table_content"><tr><td><span id="fujian"><a href="test.docx">下载</a></span></td></tr></table>
    <div id="zoomcon"><a href="test.docx">重复附件</a></div>
    <aside><a href="/">首页</a><a href="jd.shtml">政策解读</a></aside>
    <ul id="xggj"><li><a href="faq.shtml">【政策简明问答】</a></li></ul>
    """, "html.parser")])
    c = SuqianSzfwjCollector(None, None, SZ) if government else SuqianCollector(None, None, ZC)
    links = await c._scoped_links(root, "https://www.suqian.gov.cn/file.shtml")
    assert [(i.kind, i.url.rsplit("/", 1)[-1]) for i in links] == [
        ("附件", "test.docx"), ("政策解读", "jd.shtml"), ("政策解读", "faq.shtml"),
    ]


class LocalRuntime:
    def __init__(self, *args, **kwargs):
        self.chromium = self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def launch(self, **kwargs):
        return self

    async def close(self):
        pass

    async def check_robots(self):
        pass

    def ensure_allowed(self, url):
        raise AssertionError("This offline fixture must not initiate any network requests")

    async def check_rendered_link(self, *args, **kwargs):
        raise AssertionError


class Source(LocalRuntime):
    def __init__(self, target):
        self.target = target
        self.repairs = False
        self.opened = []
        self.retested = []

    async def select_district(self, district):
        pass

    async def estimated_total(self):
        return 4 if self.target == ZC else 1

    async def iter_items(self, district, start_page=1, start_item_index=-1):
        for n in range(start_item_index + 1, await self.estimated_total()):
            yield PolicyListItem(district, 1, n, f"{self.target.key}_{n}",
                                 f"https://www.suqian.gov.cn/{self.target.key}/{n}.shtml", DAY,
                                 source_channel_id="actual-channel", stable_id=f"{self.target.key}:{n}")

    async def open_item(self, item):
        self.opened.append(item.item_index)
        if self.target == SZ:
            raise ItemReviewRequired("需使用政府文件模板复测")
        if item.item_index == 0:
            raise ItemReviewRequired("未映射频道", "detail_scope")
        if item.item_index == 1:
            return DetailInspection(PolicyRecord(item.district, item.title, item.url, authored_date=DAY,
                published_date=DAY, body_text="转载", page_document_number=NUMBER), False, review_reason="转载，待核")
        missing = item.item_index == 2 and not self.repairs
        body = f"文号：{OLD}\n各单位：" if item.item_index == 2 and self.repairs else "各单位："
        link = RelatedLink("附件", "https://www.suqian.gov.cn/test.pdf", source_area="详情页附件",
                           source_page_url=item.url, link_text="下载")
        record = PolicyRecord(item.district, item.title, item.url, issuing_agency="宿迁市人民政府",
            page_document_number="" if missing else NUMBER, authored_date=DAY, published_date=DAY,
            body_text=body, related_links=[link] if item.item_index == 3 else [])
        return DetailInspection(record, True, missing_fields=["文号"] if missing else [])

    async def open_detail_url(self, district, url, title):
        self.retested.append(url)
        assert self.target == SZ and "/suqian_szfwj/" in url
        return DetailInspection(PolicyRecord(district, title, url, source_id="索引", issuing_agency="市政府",
            page_document_number=NUMBER, published_date=DAY, body_text="正文"), True)


async def test_real_manager_resume_retest_projection_and_identical_input_increment(tmp_path, monkeypatch):
    db = Database(tmp_path / "offline.db")
    db.initialize()
    manager = JobManager(db)
    sources = {t.key: Source(t) for t in [ZC, SZ]}
    monkeypatch.setattr(jobs, "async_playwright", LocalRuntime)
    monkeypatch.setattr(manager, "_collector_for_target", lambda b, s, t: sources[t.key])
    monkeypatch.setattr(main, "db", db)
    monkeypatch.setattr(exporter, "EXPORT_DIR", tmp_path)
    monkeypatch.setattr(exporter, "ensure_directories", lambda: None)
    seen = []

    class Checker(LocalRuntime):
        async def check(self, kind, url, related):
            broken = sources[ZC.key].repairs
            seen.append((related.source_page_url, broken))
            return dict(kind=kind, url=url, result="broken" if broken else "ok", status_code=404 if broken else 200,
                        source_area=related.source_area, source_page_url=related.source_page_url)

    monkeypatch.setattr(jobs, "LinkChecker", Checker)

    async def run(baseline=None, limit=0):
        job = await manager.create_and_start([ZC.label, SZ.label], "incremental" if baseline else "full",
                                             baseline_job_id=baseline, max_documents=limit)
        await manager._tasks[job]
        if limit:
            assert db.get_job(job)["status"] == "partial"
            await manager.resume(job)
            await manager._tasks[job]
        result = await main.get_job(job)
        assert result["status"] == "completed" and result["list_coverage_status"] == "complete"
        assert result["detail_coverage_status"] == "review_required" and result["detail_review_count"] == 2
        assert (result["examined_count"], result["processed_count"], result["skipped_count"]) == (5, 3, 2)
        stats = await main.item_stats(job)
        assert stats["no_header_pass"] == stats["baseline_reused"] == 0
        assert stats["detail_review"] == stats["exception"] == 1
        wb = load_workbook(exporter.export_job(db, job))
        rows = {row[5]: row for row in list(wb["全量明细"].values)[1:]}
        assert rows["suqian_zcwj_0"][16] == rows["suqian_zcwj_1"][16] == "待复核"
        assert rows["suqian_szfwj_0"][1] == "actual-channel"
        assert len(rows) == 5 and result["formal_finding_count"] == sum(row[23] for row in rows.values()) == 1
        assert wb["外链问题"].max_row == 1 + int(sources[ZC.key].repairs)
        if baseline:
            assert wb["本期整改销号"].max_row == 2
        return job, [row[21] for row in rows.values() if row[23]]

    job, hits = await run(limit=3)
    assert hits == ["META-001"]
    sources[ZC.key].repairs = True
    _, increment_hits = await run(job)
    _, full_hits = await run()
    assert full_hits == increment_hits == ["DOC-001"]
    assert len(seen) == 3 and [flag for _, flag in seen] == [False, True, True]
    assert not sources[ZC.key].retested
    assert len(sources[SZ.key].retested) == 3
    assert sources[ZC.key].opened == [0, 1, 2, 3] * 3

    # An old link-check row for a different anchor must not count on the latest snapshot.
    with db.connect() as conn:
        source = conn.execute("SELECT * FROM link_checks WHERE job_id=?", (job,)).fetchone()
    link = dict(kind="附件", url=source["original_url"], source_area=source["source_area"],
                source_page_url=source["source_page_url"], link_text="已移除", result="review_required",
                review_status="manual_review", error_type="access_restricted")
    manager.repo.save_link_check(job, source["document_id"], link)
    assert (await main.get_job(job))["link_review_count"] == 0
    assert "关联待核" not in load_workbook(exporter.export_job(db, job)).sheetnames
    link["link_text"] = "下载"
    manager.repo.save_link_check(job, source["document_id"], link)
    assert (await main.get_job(job))["link_review_count"] == 1
    wb = load_workbook(exporter.export_job(db, job))
    assert wb["关联待核"].max_row == 2 and wb["关联待核"]["G2"].value == "否"
    assert wb["外链问题"].max_row == 1
    rows = list(wb["全量明细"].values)[1:]
    assert sum(row[23] for row in rows) == 1
    assert any("关联链接 1 项待核" in row[26] for row in rows)
    assert any("关联链接待核 1 项" in row[4] for row in list(wb["问题汇总"].values)[1:])


def test_unverified_publication_blocks_date_only(tmp_path):
    db = Database(tmp_path / "dates.db")
    db.initialize()
    manager = JobManager(db)
    record = PolicyRecord(SZ.district, "发文日期≠公开日期", "https://www.suqian.gov.cn/test",
                          source_id="索引", issuing_agency="市政府", page_document_number=NUMBER,
                          authored_date=DAY, published_date=None, body_text=f"文号：{OLD}\n各单位：")
    findings, status, reason = manager._evaluate_inspection(SZ, DetailInspection(record, True), WorkdayCalendar())
    assert status == "detail_review" and "公开时间" in reason
    assert findings.outcomes["META-001"] == "insufficient"
    assert findings.outcomes["DATE-001"] == findings.outcomes["DATE-002"] == "insufficient"
    assert [finding.rule_code for finding in findings] == ["DOC-001"]


async def test_unrendered_declarations_are_not_hidden_controls_or_confirmed_issues(tmp_path, monkeypatch):
    db = Database(tmp_path / "declared.db")
    db.initialize()
    monkeypatch.setattr(main, "db", db)
    monkeypatch.setattr(exporter, "EXPORT_DIR", tmp_path)
    monkeypatch.setattr(exporter, "ensure_directories", lambda: None)
    manager = JobManager(db)
    job = db.create_job([HA.label], "full", {})
    page = "https://www.huaian.gov.cn/doc.html"
    declared = RelatedLink("政策解读", "https://www.huaian.gov.cn/jd.html", "详情页侧栏", "解读",
                           page, interaction_type="declared", visible=False)
    hidden = RelatedLink("政策解读", "https://www.huaian.gov.cn/hidden.html", "详情页侧栏", "隐藏",
                         page, interaction_type="click", visible=False)
    record = PolicyRecord(HA.district, "通知", page, source_site=HA.label, source_id="索引",
                          issuing_agency="市政府", page_document_number=NUMBER, published_date=DAY,
                          body_text="正文", header_detected=True, related_links=[declared, hidden])
    doc_id = manager.repo.save_record(job, record, [])
    item = PolicyListItem(HA.district, 1, 0, "通知", page, source_key=HA.key, source_site=HA.label)
    manager._record_item_result(job, item, DetailInspection(record, True), detail_status="checked_complete",
                                document_id=doc_id)
    db.update_job(job, status="completed", coverage_status="complete", examined_count=1, estimated_total=1)

    def save(link, **override):
        data = dict(kind=link.kind, url=link.url, source_area=link.source_area, link_text=link.link_text,
                    source_page_url=page, result="review_required", review_status="manual_review",
                    interaction_type="declared", visible=False, error_type="not_rendered")
        manager.repo.save_link_check(job, doc_id, {**data, **override})

    save(hidden)
    save(declared, link_text="旧标签")
    save(declared, error_type="unverified_target")
    assert (await main.get_job(job))["link_review_count"] == 0
    save(declared, interaction_type="click")
    assert (await main.get_job(job))["link_review_count"] == 0
    save(declared)
    api = await main.get_job(job)
    assert api["detail_review_count"] == api["formal_finding_count"] == 0
    assert api["link_review_count"] == 1 and api["detail_coverage_status"] == "review_required"
    book = load_workbook(exporter.export_job(db, job))
    assert book["关联待核"].max_row == 2 and book["外链问题"].max_row == 1
    assert book["关联待核"]["F2"].value == "已声明但未呈现，未访问"
    assert book["问题汇总"]["B2"].value == "暂无正式问题，仍有待核"
    assert book["问题汇总"]["C2"].value == 0
