"""Network-free Chromium tests with minimal DOM fixtures for the observed templates.

The source URLs identify the public examples, not a fetch request. All documents
below are local fixtures. Navigation and click results are intercepted.
"""
from dataclasses import replace
from datetime import date
import json
from pathlib import Path
import shutil

import pytest
from playwright.async_api import async_playwright

from app.config import SCAN_TARGETS
from app.domain import ItemReviewRequired
from app.huaian_collector import HuaianCollector


HOST = "https://www.huaian.gov.cn"
NOTICE = HOST + "/col/4122_231438/art/17828352/1785223346940hGKeeuyw.html"
TEXT = HOST + "/col/16801_148235/art/17828352/1785464974347xkD07iK5.html"
GRAPHIC = HOST + "/col/16801_148235/art/17881920/1790750727273En9OsFWL.html"
DOC = HOST + "/upload/2026-07/5fdf8ae0-9ed2-4181-9978-9d183a3074a7.doc"
NAV = '<a href="/index.html">首页</a><aside><a href="/other.html">政策解读</a></aside>'
BODY = f'<div class="wz3">某通知正文<a href="{DOC}">附件.doc</a></div>'
RELATED = f"""<div id="podecipDiv">
    <a href="{TEXT}">《测试实施办法》政策解读</a>
    <a href="{GRAPHIC}">一图读懂《测试实施办法》</a></div>"""


@pytest.fixture
async def page():
    async with async_playwright() as pw:
        options = [
            pw.chromium.executable_path, "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            shutil.which("chromium"), shutil.which("google-chrome"),
        ]
        binary = next((path for path in options if path and Path(path).is_file()), None)
        if not binary:
            pytest.skip("Scoped DOM regression needs Chrome or Playwright Chromium")
        browser = await pw.chromium.launch(
            headless=True, executable_path=binary,
            args=["--disable-background-networking", "--host-resolver-rules=MAP * ~NOTFOUND"],
        )
        try:
            ctx = await browser.new_context(java_script_enabled=False, offline=True, service_workers="block")

            async def route(request):
                await request.fulfill(status=200, content_type="text/html", body="<html></html>")

            await ctx.route("**/*", route)
            tab = await ctx.new_page()
            await tab.goto(NOTICE)
            yield tab
        finally:
            await browser.close()


@pytest.fixture
def collector():
    return HuaianCollector(None, None, SCAN_TARGETS["huaian_government"])


@pytest.mark.asyncio
async def test_scoped_controls_and_click_reopen_cannot_use_homepage(page, collector):
    source = NAV + BODY + RELATED
    await page.set_content(source)
    links = await collector._extract_huaian_detail_links(page, NOTICE, "某通知")
    assert [(a.kind, a.url) for a in links] == [("附件", DOC), ("政策解读", TEXT), ("政策解读", GRAPHIC)]
    selected = []

    async def inspect(tab, handle, link):
        selected.append(await handle.evaluate("el => el.href"))
        return dict(result="review_required", error_type="stop_before_navigation")

    async def load(tab, url):
        assert url == NOTICE
        await tab.goto(url)
        await tab.set_content(source)

    collector._check_related_click = inspect
    collector.context = page.context
    collector.safe_goto = load
    await collector._precheck_detail_links(page, links)
    for link in links:
        await collector.check_rendered_link(link.kind, link.url, replace(link, check_result=None))
    assert selected == [DOC, TEXT, GRAPHIC] * 2
    # Same label and address repeated in the same area; swapped controls; moved source.
    for changed in (
        NAV + BODY + BODY, NAV + BODY.replace("附件.doc", "另一份文件.doc"),
        NAV + BODY.replace(DOC, TEXT), NAV + BODY.replace("某通知正文", '<a href="/help">帮助</a>'),
        NAV + BODY.replace("wz3", "other"),
    ):
        await page.set_content(changed)
        result = await collector._check_scoped_detail_link(page, links[0])
        assert (result["result"], result["review_status"]) == ("review_required", "manual_review")
    assert len(selected) == 6


@pytest.mark.asyncio
async def test_scoped_response_requires_correct_target_and_attachment_bytes(page, collector):
    await page.set_content(NAV + BODY + RELATED)
    doc, text, _ = await collector._extract_huaian_detail_links(page, NOTICE, "某通知")
    for link, url, status, proof, result in [
        (doc, HOST + "/index.html", 200, "", "review_required"),
        (doc, DOC, 200, "", "review_required"),
        (doc, DOC, None, "download_size=1024", "ok"),
        (text, TEXT, 200, "", "ok"),
        (text, GRAPHIC, 200, "", "review_required"),
        (text, TEXT, 493, "", "review_required"),
        (text, TEXT, 404, "", "broken"),
    ]:
        async def simulated(tab, handle, target):
            return dict(result="broken" if status and status >= 400 else "ok", final_url=url,
                        status_code=status, evidence=proof, redirect_chain=[url])

        collector._check_related_click = simulated
        actual = await collector._check_scoped_detail_link(page, link)
        assert actual["result"] == result
        if actual["result"] == "ok":
            assert "未" in actual["evidence"]  # not content audit or reciprocity proof


@pytest.mark.asyncio
async def test_huaian_declared_link_not_rendered_and_graphic_body(page, collector):
    data = json.dumps([{"url": TEXT, "name": "政策解读"}, {"url": GRAPHIC, "name": "一图读懂"}])
    await page.set_content(NAV + BODY + f'<div id="podecipDiv"></div><script>var podecip={data};</script>')
    detail = await collector._parse_huaian_detail(page, "某通知")
    declared = [link for link in detail.record.related_links if not link.visible]
    assert [link.url for link in declared] == [TEXT, GRAPHIC]
    assert all(link.check_result["result"] == "review_required" for link in declared)
    assert "未呈现" in detail.review_reason
    await page.goto(GRAPHIC)
    await page.set_content(NAV + f"""
        <div class="nr-bt">一图读懂《测试实施办法》</div>
        <div class="nr-time">发布日期：2026-07-28</div>
        <div id="wh" class="wh">关联阅读：<a href="{NOTICE}">关于印发测试实施办法的通知</a></div>
        <div class="nr-wz3"><img src="/upload/2026-09/figure.jpg"></div>""")
    review = await collector._parse_huaian_detail(page, "某解读")
    assert "图像正文" in review.review_reason
    assert review.record.published_date == date(2026, 7, 28)
    assert not review.record.body_text
    assert [(link.kind, link.url) for link in review.record.related_links] == [("政策原文", NOTICE)]


@pytest.mark.asyncio
async def test_huaian_bureau_original_and_interpretation_county_attachment_only(page, collector):
    for prefix, kind in (("政策原文", "政策原文"), ("政策解读", "政策解读")):
        await page.set_content(NAV + f"""
            <div class="wh" id="wh" style="display:none">关联阅读：<a href="/wrong">其他</a></div>
            <div class="nr-zw"><p>实际正文</p><p>{prefix}：<a href="/col/linked.html">标题</a></p></div>""")
        detail = await collector._parse_huaian_detail(page, "某文件")
        assert detail.review_reason and "实际正文" in detail.record.body_text
        assert [(a.kind, a.url) for a in detail.record.related_links] == [(kind, HOST + "/col/linked.html")]
    await page.set_content(NAV + """
        <div class="list-rr"><p>时间：2026-06-05 15:46</p><div class="nr">
        <a href="/upload/1.pdf">某通知.pdf</a><a href="/upload/2.pdf">淮人社函〔2026〕69号某通知.pdf</a>
        </div></div>""")
    detail = await collector._parse_huaian_detail(page, "区级发布")
    assert detail.record.published_date == date(2026, 6, 5)
    assert not detail.record.body_text and not detail.record.body_document_numbers
    assert "未解析附件正文" in detail.review_reason
    assert [a.url for a in detail.record.related_links] == [HOST + "/upload/1.pdf", HOST + "/upload/2.pdf"]
    await page.set_content(NAV + "<div class='wz3'>您访问的页面不存在</div>")
    with pytest.raises(ItemReviewRequired, match="错误页"):
        await collector._parse_huaian_detail(page, "某文件")


@pytest.mark.asyncio
async def test_huaian_mobile_disclosure_template_does_not_use_nav_or_hidden_rows(page, collector):
    await page.goto(NOTICE.replace("/art/", "/xxgk/m/"))
    await page.set_content(NAV + f"""
        <div class="meta-data"><dl>
          <dd><label>索 引 号</label><div class="display-block">014289810/2026-00028</div></dd>
          <dd><label>发布机构</label><div class="display-block">淮安市人民政府办公室</div></dd>
          <dd><label>文　号</label><div class="display-block">淮政办发〔2026〕10号</div></dd>
          <dd><label>公开日期</label><div class="display-block">2026-07-28</div></dd>
          <dd style="display:none"><label>文号</label><div class="display-block">旧值</div></dd>
        </dl></div>
        <div id="artical" class="artical">正文<a href="{DOC}">附件.doc</a></div>""" + RELATED)
    detail = await collector._parse_huaian_detail(page, "市政府办通知")
    assert detail.header_detected and not detail.review_reason and not detail.missing_fields
    assert detail.record.page_document_number == "淮政办发〔2026〕10号"
    assert detail.record.published_date == date(2026, 7, 28)
    assert [a.url for a in detail.record.related_links] == [DOC, TEXT, GRAPHIC]


@pytest.mark.asyncio
async def test_unrendered_link_does_not_suppress_actual_missing_header_field(page, collector):
    data = json.dumps([{"url": TEXT, "name": "政策解读"}])
    await page.set_content(NAV + """
        <table class="wk1">
          <tr><td class="wz1">公开日期</td><td>2026-07-28</td></tr>
          <tr><td class="wz1">发布机构</td><td>市政府办公室</td></tr>
          <tr><td class="wz1">索引号</td><td>测试索引号</td></tr>
        </table>
        <div class="wz3">此处只有正式正文</div>""" + f"<script>var podecip={data};</script>")
    detail = await collector._parse_huaian_detail(page, "某通知")
    assert detail.header_detected and detail.missing_fields == ["文号"]
    assert not detail.review_reason
    link, = detail.record.related_links
    assert not link.visible
    await collector._precheck_detail_links(page, [link])
    assert link.check_result["error_type"] == "not_rendered"
    assert link.check_result["review_status"] == "manual_review"
    assert link.check_result["source_page_url"] == NOTICE and link.check_result["url"] == TEXT
