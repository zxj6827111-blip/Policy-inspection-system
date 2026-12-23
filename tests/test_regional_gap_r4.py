"""R4: counterexamples and archived-template semantic regressions; no network."""
from dataclasses import asdict, replace
from datetime import date
from io import BytesIO
from unittest.mock import AsyncMock

import pytest
from openpyxl import load_workbook

from app import exporter, regional_coverage as coverage
from app.config import SCAN_TARGETS
from app.db import Database
from app.domain import DetailInspection, PolicyListItem, PolicyRecord, RelatedLink, SafetyPause
from app.huaian_repeals import REPEALS
from app.jiangsu_policy import body_kind, inspection_date, regional_signature_date, run_checks
from app.jobs import JobManager
from app.regional_targets import regional_targets
from app.rules import WorkdayCalendar, evaluate_record
from app.task_snapshot import regional_policy_checks

HA = SCAN_TARGETS["huaian_government"]
SQ = SCAN_TARGETS["suqian_zcwj"]
T = date(2026, 12, 14)


def sample(site=HA, **kwargs):
    return replace(PolicyRecord(
        site.district, "测试标题", "https://example.invalid/doc", source_id="test",
        source_site=site.label, header_detected=True, issuing_agency=site.district + "人民政府",
        page_document_number="淮政规〔2026〕12号", authored_date=T, published_date=T, body_text="同意。",
    ), **kwargs)


def test_lifecycle_binding_and_amendment_sections():
    catalog = REPEALS[1]
    lines = [f"{name}（{n}）" for _, n, name in catalog["items"]]
    body = ("一、对下列市政府行政规范性文件予以废止\n（一）" + lines[0] +
            "\n二、对下列市政府办公室文件予以废止\n（二）" + lines[1] + "\n（三）" + lines[2] +
            "\n三、对下列市政府行政规范性文件予以修改\n" +
            "\n".join(f"对《{name}》予以修改：" for _,name in catalog["amendments"]))
    record = sample(title=catalog["title"], page_document_number=catalog["number"], body_text=body)
    audit = run_checks(record, as_of=T)
    assert [r["status"] for r in audit.rows].count("清单收录") == 3
    assert [r["status"] for r in audit.rows].count("条款修改") == 2
    assert not evaluate_record(record, [], WorkdayCalendar())
    for lead in ("决定予以废止：其他文件。修改下列文件", "不予废止：", "文件拟废止：",
                 "决定废止以下文件：甲。附件二 修改", "本通知只是引用"):
        rows = run_checks(replace(record, body_text=lead+"\n"+lines[0])).rows
        assert not any(row["status"] == "清单收录" for row in rows)


@pytest.mark.parametrize("day,active", [("2027-01-31", False), ("2027-02-01", True), ("2027-02-02", True)])
def test_effective_date_and_title_collision(day, active):
    catalog = REPEALS[2]
    _, number, title = catalog["items"][0]
    old = sample(page_document_number=number, title=title, effectiveness="有效。")
    audit = run_checks(old, as_of=date.fromisoformat(day))
    assert (audit.outcomes["JS-LIFE-001"] == "hit") == active
    assert "JS-LIFE-001" not in run_checks(replace(old, page_document_number=catalog["number"])).outcomes
    decision = replace(old, page_document_number=catalog["number"],
                       body_text=f"八、本通告自2027年2月1日起施行。原《{title}》（{number}）同时废止。")
    assert len([v for v in run_checks(decision).rows if v["status"] == "清单收录"]) == 1
    assert inspection_date("2027-01-31T16:01:00Z") == date(2027,2,1)
    citation = sample(page_document_number="淮政发〔2027〕2号", body_text=f"依据{number}办理。",
                      authored_date=date.fromisoformat(day), published_date=date.fromisoformat(day))
    assert (run_checks(citation, as_of=date.fromisoformat(day)).outcomes["JS-LIFE-002"] == "hit") == active


def test_year_not_serial_and_reference_negative_cases():
    number = REPEALS[0]["items"][0][1]
    rec = sample(page_document_number="淮政发〔2024〕2026号", body_text=f"按要求，根据{number}执行。")
    fs = evaluate_record(rec, [], WorkdayCalendar())
    assert [f.rule_code for f in fs] == ["DOC-002"]
    fresh = replace(rec, page_document_number="淮政发〔2026〕9号")
    assert run_checks(fresh).outcomes["JS-LIFE-002"] == "hit"
    assert not run_checks(replace(fresh, district="宿迁市", source_site=SQ.label)).outcomes.get("JS-LIFE-002")
    assert run_checks(replace(fresh, body_text="本通知同时废止原规定。")).rows[-1]["rule_code"] == "JS-LIFE-CANDIDATE"


def test_signature_roles_and_publication_not_inferred():
    body = ("淮安市人民政府令\n第 19 号\n2026年10月13日审议通过，现予公布。\n"
            "代市长：杨新忠\n2026\n年\n10\n月\n21\n日\n（此件公开发布）\n淮安市人民政府\n2020年3月3日")
    rec = sample(page_document_number="", missing_metadata_fields=["文号"], body_text=body,
                 authored_date=date(2026,10,21), published_date=date(2026,10,21))
    assert run_checks(rec).signatures == [date(2026,10,21)]
    assert [v.rule_code for v in evaluate_record(rec,[],WorkdayCalendar())] == ["JS-ORDER-002"]
    assert not regional_signature_date("市长：某某某\n2026年10月21日","淮安市民政局")
    assert not regional_signature_date("附件：\n淮安市人民政府\n2026年10月21日","淮安市人民政府")
    body = ("宿迁市住房和城乡建设局 宿迁市自然资源和规划局\n国家金融监督管理总局宿迁监管分局\n"
            "2026年12月3日\n（此件公开发布）\n宿迁市住房和城乡建设局办公室\n2026年12月4日印发")
    assert regional_signature_date(body,"市住房和城乡建设局","宿迁市") == date(2026,12,3)
    assert not regional_signature_date(body,"市住房和城乡建设局","淮安市")


@pytest.mark.parametrize("text,expected", [("\x7f测试\u200b标题","仅标题"),("同意。","正文可读"),
    ("全文请见附件。","仅附件入口"),("附件下载\n原文.pdf","仅附件入口"),("图片","图像待识别"),(" \n","无可核验正文")])
def test_unread_body_preserves_independent_date_check(text, expected):
    r = sample(SQ, body_text=text, authored_date=date(2026,12,15), page_document_number="宿办发〔2026〕22号")
    assert body_kind(r) == expected
    fs = evaluate_record(r,[],WorkdayCalendar())
    if expected == "正文可读":
        expected_codes = {"DATE-002"}
    elif expected == "图像待识别":
        expected_codes = {"CONTENT-002", "DATE-002"}
    else:
        expected_codes = {"CONTENT-001", "DATE-002"}
    assert {f.rule_code for f in fs} == expected_codes
    if expected != "正文可读":
        assert "pass" not in fs.outcomes.values()
        assert not any(row["rule_code"] == "JS-DATE-003" for row in fs.regional_checks)


async def test_selected_before_io_partial_links_and_same_snapshot_resume(tmp_path,monkeypatch):
    db=Database(tmp_path/"db")
    db.initialize()
    mgr=JobManager(db)
    job=db.create_job([SQ.label],"full",{})
    db.update_job(job,status="running")
    r=sample(SQ, body_text="\x7f测试标题",page_document_number="宿办发〔2026〕22号")
    r.related_links=[RelatedLink("附件",r.url+str(i),source_page_url=r.url,source_area="详情页附件",
                                 link_text="原件.pdf") for i in range(2)]
    item=PolicyListItem(SQ.district,1,0,r.title,r.url,source_site=SQ.label,source_key=SQ.key)
    collector=AsyncMock()
    collector.open_item.side_effect=lambda _: DetailInspection(r,True)
    checker=AsyncMock()
    response=lambda link: {**asdict(link),"result":"review_required","review_status":"manual_review","status_code":200}
    checker.check.side_effect=[response(r.related_links[0]),SafetyPause("停在第二个入口")]
    async def run():
        await mgr._process_list_item(job,db.get_job(job),SQ,item,collector,checker,WorkdayCalendar(),{})
    with pytest.raises(SafetyPause):
        await run()
    with db.connect() as c:
        selected=coverage.selections(c,job)
        targets=regional_targets(c,job)
        assert [a["status"] for a in targets]==["待核","未执行"]
        assert coverage.summaries(selected,[],targets)[SQ.label]["unarchived"]==1
    with pytest.raises(SafetyPause):
        coverage.select(db,job,SQ,replace(item,title="已变化"))
    with pytest.raises(SafetyPause):
        coverage.guard_snapshot(db,job,SQ,item,replace(r,body_text="新页"))
    checker.check.side_effect=[response(r.related_links[1])]
    await run()
    assert checker.check.await_count==3
    with db.connect() as c:
        check=coverage.summaries(coverage.selections(c,job),regional_policy_checks(c,job),regional_targets(c,job))[SQ.label]
        assert check["selected"]==check["archived"]==check["body_pending"]==1
        assert check["attachment_pending"]==2 and not check["absent"] and not check["unarchived"]
    monkeypatch.setattr(exporter,"EXPORT_DIR",tmp_path)
    full, formal = [load_workbook(BytesIO(exporter.download_bytes(db,job,formal_only=mode)[1])) for mode in (False,True)]
    assert formal.sheetnames==["客户正式问题","核查范围"]
    assert full["问题汇总"]["E2"].value==formal["核查范围"]["E2"].value
    assert "正文未读或缺证 1 件" in formal["核查范围"]["E2"].value
    assert full["关联核查"].max_row==3
    with db.connect() as c:
        c.execute("UPDATE regional_link_receipts SET digest='bad'")
        assert not coverage.receipts(c,job)


def test_gazette_partial_amendment_is_not_a_repeal_or_full_text():
    # Minimal attributed fixture, not a claim of reading the .doc. See official source below.
    url = "https://www.huaian.gov.cn/col/4122_231438/art/16382880/1640740970908ifzkOx0V.html"
    title = "淮安市市区建筑垃圾资源化利用管理办法"
    doc = sample(title=title, url=url, page_document_number="淮政规〔2021〕5号",
                 effectiveness="根据淮政规〔2026〕2号部分修改", body_text=title,
                 related_links=[RelatedLink("附件", url+"/sample.doc", source_page_url=url)])
    audit = run_checks(doc)
    assert audit.rows[0]["status"] == "仅标题"
    assert not any(row["rule_code"].startswith("JS-LIFE") for row in audit.rows)
    with_text = run_checks(replace(doc, body_text="有效期按本办法执行。"))
    assert not any(row["rule_code"].startswith("JS-LIFE") for row in with_text.rows)


def test_same_city_other_issuer_and_missing_dates_cannot_be_closed():
    catalog = REPEALS[0]
    _, n, name = catalog["items"][0]
    doc = sample(title=name, page_document_number=n, effectiveness="废止", issuing_agency="淮安市其他局")
    assert run_checks(doc).outcomes["JS-LIFE-001"] == "insufficient"
    no_publication = sample(body_text=f"依据{n}办理。", published_date=None)
    assert run_checks(no_publication).outcomes["JS-LIFE-002"] == "insufficient"
    assert not regional_signature_date("附件1：其他通知\n淮安市人民政府\n2025年3月1日", "淮安市人民政府")
    assert regional_signature_date("附件：申请表.docx\n淮安市人民政府\n2025年3月1日", "淮安市人民政府") == date(2025,3,1)
    a = run_checks(sample(body_text="第一件予以废止。\n第二件予以修改。"))
    assert sum(v["rule_code"] == "JS-LIFE-CANDIDATE" for v in a.rows) == 2


@pytest.mark.parametrize("different", [False, True])
async def test_main_attachment_anchors_are_independent_and_not_first_hit(tmp_path, different):
    from app.regional_content import capture_attachment
    from tests.test_regional_content import article, docx, reply, LINES

    db = Database(tmp_path/"test.db")
    db.initialize()
    mgr = JobManager(db)
    job = db.create_job([HA.label], "full", {})
    doc, first = article()
    doc.body_text = doc.title
    second = replace(first, url=first.url.replace("target", "mirror"), element_index=42)
    doc.related_links.append(second)
    item = PolicyListItem(HA.district, 1, 0, doc.title, doc.url, source_site=HA.label, source_key=HA.key)
    collector = AsyncMock()
    collector.open_item.side_effect = lambda _: DetailInspection(doc, True)
    checker = AsyncMock()
    raw = docx()
    for i, link in enumerate(doc.related_links):
        payload = docx(LINES[:-1]+["2026年6月16日"]) if i and different else raw
        assert capture_attachment(link, payload, status=200, headers={}, url=link.url)
    checker.check.side_effect = [reply(first), reply(second)]
    await mgr._process_list_item(job, db.get_job(job), HA, item, collector, checker, WorkdayCalendar(), {})
    with db.connect() as c:
        rows = regional_targets(c, job)
        assert len(rows) == 2
        assert len({r["content_hash"] for r in rows}) == (2 if different else 1)
        assert {row["content_status"] for row in rows} == ({"待核"} if different else {"已核对"})
        scope = coverage.summaries(coverage.selections(c,job),regional_policy_checks(c,job),rows)[HA.label]
        assert scope["main_verified"] == (0 if different else 1)
        assert scope["body_pending"] == 1 and scope["pending"]


@pytest.mark.parametrize("prefix", [
    "拟对下列文件予以废止：", "现决定将下列文件中的个别条款予以废止：",
    "废止下列文件：其他文件；本次尚需讨论的文件：", "建议对下列文件予以废止：",
    "拟决定：一、对下列市政府行政规范性文件予以废止", "决定废止：另行研究对象：",
    "决定废止：其他文件;其他栏目：", "决定废止：其他文件。其他栏目：",
    "同意废止下列文件：其他文件\n二、仅作摘录的文件：","对下列文件中不再适用的部分予以废止：",
    "第一批予以废止：甲。附件：", "予以废止：甲\n保留：", "对下列文件不予以废止：",
])
def test_ambiguous_whole_repeal_headings(prefix):
    cat = REPEALS[1]
    _, num, title = cat["items"][0]
    doc = sample(title=cat["title"], page_document_number=cat["number"],
                 body_text=f"{prefix}《{title}》（{num}）")
    assert all(v["status"] != "清单收录" for v in run_checks(doc).rows)
    actual = replace(doc, body_text=f"决定废止下列文件：《{title}》（{num}）。")
    assert sum(v["status"]=="清单收录" for v in run_checks(actual).rows) == 1
    assert all(v["status"] != "清单收录" for v in run_checks(replace(
        actual, body_text=f"决定废止下列文件：《{title}》（{num}）的第四条。")).rows)


@pytest.mark.parametrize("text", [
    "测试标题\n附件下载（点击查看）", "测试标题\n附件1：正文", "附件见下方。", "测试标题\n测试标题",
    "详见附件1。", "请点击附件下载。", "正文：详见附件。", "[图片1]",
    "测试标题 点击下载", "全文：请见附件一。", "测试标题\n【图片2】", "正文：请下载附件。",
])
def test_unread_action_only_bodies(text):
    doc = sample(body_text=text)
    assert body_kind(doc) != "正文可读"
    assert not {"JS-DATE-003", "JS-LIFE-002"}.intersection(run_checks(doc).outcomes)
    for content in ["同意。","同意，详见附件1。","不同意。","测试标题 予以批准。"]:
        assert body_kind(replace(doc, body_text=content)) == "正文可读"


@pytest.mark.parametrize("text", [
    "起草说明\n请核对第三方意见：\n市长：李测试\n2026年5月21日",
    "附件一 旧文件\n淮安市人民政府\n2026年5月21日",
    "以下为原文：\n市长：丁某某\n2026年5月21日",
    "历史来文\n淮安市人民政府\n2026年5月21日",
    "下面引用其他单位旧件：\n市长：张三\n2026年5月21日",
    "现予执行。\n原通知照录：\n淮安市人民政府\n2026年5月21日",
    "转发某来函\n原文件如下：\n市长：李测试\n2026年5月21日",
    "附件（2）关于转发的规定\n淮安市人民政府\n2026年5月21日",
    "原通知全文如下：\n淮安市人民政府\n2026年5月21日",
])
async def test_inner_signatures_do_not_leak(text):
    from app.huaian_collector import HuaianCollector
    from tests.test_huaian_collector import HuaianDetailPage, table_row

    rows = [
        table_row("主题分类", "政府文件", "体裁分类", "通知"),
        table_row("索 引 号", "TEST/2026-01", "发布机构", "淮安市人民政府"),
        table_row("文 号", "淮政发〔2026〕12号", "公开日期", "2026-05-20"),
    ]
    collector = HuaianCollector(None, None, HA)
    async def evaluate(body):
        page = HuaianDetailPage(table_rows=rows, wz3=body)
        inspection = await collector._parse_huaian_detail(page, "隔离测试通知")
        assert inspection.header_detected and not inspection.review_reason
        return evaluate_record(inspection.record, [], WorkdayCalendar())

    findings = await evaluate(text)
    assert not any(f.allow_customer_output for f in findings)
    assert not any(f.rule_code == "DATE-002" for f in findings)
    assert findings.outcomes["DATE-002"] == "insufficient"
    positive = await evaluate("各单位，请认真执行。\n淮安市人民政府\n2026年5月21日")
    assert [f.rule_code for f in positive if f.allow_customer_output] == ["DATE-002"]
    assert regional_signature_date(text, "淮安市人民政府") is None
    outer = "现予转发，请遵照执行。\n淮安市人民政府\n2026年6月1日\n"
    assert regional_signature_date(outer + text, "淮安市人民政府") == date(2026,6,1)


@pytest.mark.parametrize("prefix,suffix", [
    ("禁止适用","办理。"), ("请勿依据","办理。"), ("严禁执行","。"), ("并未根据","办理。"),
    ("不依据","办理。"), ("未根据","办理。"), ("不按照","执行。"), ("附件：旧文摘录\n根据","办理。"),
    ("以下系原文：\n根据","办理。"), ("“根据","办理”的表述已删除。"), ("“根据","办理”。"),
])
def test_non_operative_citation_remains_insufficient(prefix,suffix):
    n = REPEALS[0]["items"][0][1]
    doc = sample(body_text=f"{prefix}{n}{suffix}")
    assert run_checks(doc).outcomes["JS-LIFE-002"] == "insufficient"
    assert not any(f.rule_code=="JS-LIFE-002" for f in evaluate_record(doc, [], WorkdayCalendar()))
    current = replace(doc, body_text=f"原规定已废止。请根据{n}办理。")
    assert run_checks(current).outcomes["JS-LIFE-002"] == "hit"


@pytest.mark.parametrize("body", [
    "测试标题\n淮政规〔2026〕12号\n淮安市人民政府\n2026年12月14日",
    "文件标题：测试标题\n发布机构：淮安市人民政府\n文号：淮政规〔2026〕12号\n成文日期：2026年12月14日",
    "测试标题\n淮政规〔2026〕12号\n淮安市人民政府\n2026年12月14日\n原文.pdf",
    "本文内容详见附件。", "政策原文请点击下载。", "文件内容详见附件。", "（此页无正文，以下为签字盖章页）",
])
def test_record_envelope_is_not_body(body):
    record = sample(body_text=body)
    assert body_kind(record) != "正文可读"
    assert body_kind(replace(record, body_text="同意该方案。\n"+body)) == "正文可读"
    assert not any(x == "pass" for x in evaluate_record(record, [], WorkdayCalendar()).outcomes.values())


@pytest.mark.parametrize("fragment", [
    "现予执行。\n市长：张三\n2026年5月21日",
    "测试标题\n淮政发〔2026〕12号\n淮安市人民政府\n2026年5月21日",
])
def test_ambiguous_signature_blocks_do_not_authorize_an_inferred_date(fragment):
    outer = "现予转发，请遵照执行。\n淮安市人民政府\n2026年6月1日\n"
    for text in (fragment, outer + fragment):
        # The second block has no explicit boundary; neither conflicting date is safe.
        stamp = regional_signature_date(text, "淮安市人民政府", "淮安市", require_outer=True)
        assert stamp is None
        record = sample(body_text=text, authored_date=stamp, published_date=date(2026,5,1))
        assert not any(f.allow_customer_output for f in evaluate_record(record,[],WorkdayCalendar()))
    assert regional_signature_date(outer + "附件：\n" + fragment, "淮安市人民政府",
                                   "淮安市", require_outer=True) == date(2026,6,1)
