"""Scoped content receipts. No live URLs or real signed records are requested."""
from dataclasses import asdict, replace
from datetime import date
from types import SimpleNamespace
import hashlib
import io
import json
import zipfile

import pytest

from app.config import SCAN_TARGETS
from app.domain import PolicyRecord, RelatedLink
from app.huaian_collector import HuaianCollector
from app.regional_content import capture_attachment, content_evidence
from tests.test_collector_parsing import FakeDownload
from tests.test_huaian_scoped_dom import page  # noqa: F401  (offline Playwright fixture)


AGENCY = "淮安市测试局"
TITLE = "关于试行虚构便民办法的通知"
NUMBER = "淮测〔2026〕9号"
LINES = [NUMBER, TITLE, "现将试行办法印发给你们，请遵照执行。", AGENCY, "2026年6月15日"]
BASE = "https://www.huaian.gov.cn"
ORIGINAL = BASE + "/example/article.html"


def article(suffix="docx"):
    html = suffix == "html"
    link = RelatedLink("政策解读" if html else "附件", BASE + "/example/target." + suffix,
                       "详情页正文", f"《{TITLE}》政策解读" if html else f"{TITLE}.{suffix}", ORIGINAL)
    record = PolicyRecord("淮安市", TITLE, ORIGINAL, source_site=SCAN_TARGETS["huaian_government"].label,
                          page_document_number=NUMBER, issuing_agency=AGENCY, published_date=date(2026, 6, 15),
                          related_links=[link])
    return record, link


def reply(link):
    return dict(asdict(link), status_code=200, result="ok", review_status="confirmed",
                final_url=link.url, evidence="download_size=100")


def docx(lines=LINES, extra=""):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as out:
        out.writestr("[Content_Types].xml",
                     '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                     '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-'
                     'officedocument.wordprocessingml.document.main+xml"/></Types>')
        out.writestr("_rels/.rels",
                     '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                     '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/'
                     'relationships/officeDocument" Target="word/document.xml"/></Relationships>')
        paragraphs = "".join(f"<w:p><w:r><w:t>{s}</w:t></w:r></w:p>" for s in lines)
        out.writestr("word/document.xml", '<w:document xmlns:w="http://schemas.openxmlformats.org/'
                     f'wordprocessingml/2006/main"><w:body>{paragraphs}{extra}</w:body></w:document>')
    return stream.getvalue()


def pdf(lines=LINES):
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject as Name

    writer = PdfWriter()
    sheet = writer.add_blank_page(600, 800)
    font = DictionaryObject({Name("/Type"): Name("/Font"), Name("/Subtype"): Name("/Type0"),
                             Name("/Encoding"): Name("/Identity-H"), Name("/BaseFont"): Name("/STSong-Light")})
    sheet[Name("/Resources")] = DictionaryObject({
        Name("/Font"): DictionaryObject({Name("/F1"): writer._add_object(font)})})
    text = " ".join(f"<{s.encode('utf-16-be').hex()}> Tj 0 -22 Td" for s in lines)
    stream = DecodedStreamObject()
    stream.set_data(f"BT /F1 12 Tf 40 680 Td {text} ET".encode())
    sheet[Name("/Contents")] = writer._add_object(stream)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def keep(link, data):
    return capture_attachment(link, data, status=200, headers={}, url=link.url)


@pytest.mark.parametrize("extension", ["docx", "pdf"])
async def test_actual_download_guarded_before_yielding_body(tmp_path, extension):
    record, link = article(extension)
    data = pdf() if extension == "pdf" else docx()
    path = tmp_path / ("download." + extension)
    path.write_bytes(data)
    old = json.dumps(record.snapshot_payload(), default=str)
    collector = HuaianCollector(None, None, SCAN_TARGETS["huaian_government"])
    result = await collector._classify_download(FakeDownload(link.url, str(path)), link)
    assert result["result"] == "ok" and result["status_code"] is None
    assert json.dumps(record.snapshot_payload(), default=str) == old
    proof = content_evidence(record, link, result)
    assert proof["status"] == "已核对", proof
    assert "请遵照执行" in proof["body_text"]
    assert proof["content_hash"] == hashlib.sha256(data).hexdigest()
    new_link = replace(link)
    assert content_evidence(replace(record, related_links=[new_link]), new_link, result)["status"] == "待核"


@pytest.mark.parametrize("lines", [
    ["淮测〔2025〕9号", *LINES[1:]], [NUMBER, "其他文件", *LINES[2:]],
    LINES[:3] + ["其他测试局", LINES[4]], [NUMBER, TITLE, AGENCY],
    ["附件一", *LINES], ["旧件摘录：" + NUMBER, *LINES[1:]], [*LINES, "淮测〔2025〕9号"],
])
def test_wrong_or_ambiguous_attachment_stays_pending(lines):
    record, link = article()
    assert keep(link, docx(lines))
    checked = content_evidence(record, link, reply(link))
    assert checked["status"] == "待核" and not checked["body_text"]


@pytest.mark.parametrize("payload", [
    b"", b"PK\x03\x04", b"<html>not a file</html>", docx(extra="<w:vanish/>"), docx()[:-30],
    docx(extra="<w:drawing/>"), pdf([]), pdf()[:-10], pdf(), b"\xd0\xcf\x11\xe0",
])
def test_no_attestation_for_bad_unreadable_mislabeled_or_ocr(payload):
    record, link = article()
    keep(link, payload)
    result = content_evidence(record, link, {**reply(link), "ocr_status": "ok"})
    assert result["status"] == "待核" and not result["body_text"]


def test_wrong_source_receipt_and_body_conflict():
    record, link = article()
    keep(link, docx())
    for change in [
        {"visible": False}, {"final_url": BASE + "/other"}, {"source_page_url": link.url},
        {"result": "review_required"}, {"status_code": 403}, {"review_status": "manual_review"}, {"evidence": ""},
    ]:
        assert content_evidence(record, link, {**reply(link), **change})["status"] == "待核"
    assert content_evidence(replace(record, listed_document_number="淮测〔2025〕8号"), link,
                            reply(link))["status"] == "待核"
    link.source_area = "详情页侧栏"
    assert content_evidence(record, link, reply(link))["status"] == "待核"
    link.url = "https://example.invalid/target.docx"
    keep(link, docx())
    assert content_evidence(record, link, reply(link))["status"] == "待核"


def test_distinct_anchors_same_and_different_bytes_and_partial_capture():
    record, first = article()
    second = replace(first, url=BASE + "/second.docx")
    record.related_links.append(second)
    keep(first, docx())
    assert content_evidence(record, second, reply(second))["status"] == "待核"
    data = docx()
    assert keep(first, data) and keep(second, data)
    first_hash = content_evidence(record, first, reply(first))["content_hash"]
    assert content_evidence(record, second, reply(second))["content_hash"] == first_hash
    keep(second, docx([*LINES, "修改。"]))
    assert content_evidence(record, second, reply(second))["content_hash"] != first_hash
    assert not capture_attachment(first, data, status=206, headers={"content-range": "bytes 0-10/9000"},
                                  url=first.url)
    assert content_evidence(record, first, reply(first))["status"] == "待核"


@pytest.mark.parametrize("case", ["good", "earlier", "wrong-number", "wrong-title", "no-backlink", "no-body",
                                  "wrong-backlink", "hidden", "wrong-source", "unrelated-date", "reference-only"])
async def test_scoped_interpretation_link_from_visible_evidence(page, case):
    record, link = article("html")
    collector = HuaianCollector(None, None, SCAN_TARGETS["huaian_government"])
    response = await page.goto(link.url)
    day = "2026-06-10" if case == "earlier" else "2026-06-16"
    number = "淮测〔2025〕7号" if case == "wrong-number" else NUMBER
    text = "" if case == "no-body" else f"《{TITLE}》（{number}）的核心内容为规范测试业务。"
    if case == "reference-only":
        text = f"《{TITLE}》（{number}）。"
    time_label = "印发时间" if case == "unrelated-date" else "发布日期"
    title = "《其他文件》解读" if case == "wrong-title" else link.link_text
    back = ORIGINAL + "?other=true" if case == "wrong-backlink" else ORIGINAL
    anchor = "" if case == "no-backlink" else f'<a href="{back}">政策原文</a>'
    state = "hidden" if case == "hidden" else ""
    await page.set_content(f'<h1>{title}</h1><div class="nr-time">{time_label}：{day}</div>'
                           f'<div class="nr-zw"><p {state}>{text}</p>{anchor}</div>')
    if case == "wrong-source":
        response = SimpleNamespace(url=BASE + "/elsewhere.html", status=200)
    result, _ = await collector._classify_rendered_page(page, link, [response])
    receipt = content_evidence(record, link, result)
    assert not receipt["body_text"]
    assert receipt["status"] == ("已核对" if case == "good" else "待核"), receipt
    if case == "good":
        assert len(receipt["content_hash"]) == 64 and "日期" in receipt["evidence"]


async def test_inline_pdf_response_does_not_retry_or_infer_from_http_alone():
    record, link = article("pdf")
    data = pdf()
    calls = []

    async def body():
        calls.append(True)
        return data

    response = SimpleNamespace(url=link.url, status=200, body=body, headers={"content-length": str(len(data))})
    collector = HuaianCollector(None, None, SCAN_TARGETS["huaian_government"])
    assert await collector._capture_scoped_response(link, [response]) == {"evidence": f"download_size={len(data)}"}
    assert content_evidence(record, link, reply(link))["status"] == "已核对"
    response.headers.clear()
    assert await collector._capture_scoped_response(link, [response]) == {}
    assert content_evidence(record, link, reply(link))["status"] == "待核"
    assert calls == [True]

def test_proof_from_another_response_status_is_not_reused():
    record, link = article()
    keep(link, docx())
    changed = {**reply(link), "status_code": 206}
    assert content_evidence(record, link, changed)["status"] == "待核"


def test_suqian_source_and_attachment_binding():
    record, link = article()
    target = SCAN_TARGETS["suqian_zcwj"]
    record.source_site = target.label
    record.district = target.district
    record.url = link.source_page_url = "https://www.suqian.gov.cn/example/notice.shtml"
    link.url = "https://www.suqian.gov.cn/example/file.docx"
    record.page_document_number = "宿测〔2026〕9号"
    record.issuing_agency = "宿迁市测试局"
    keep(link, docx([record.page_document_number, TITLE, LINES[2], record.issuing_agency, LINES[4]]))
    assert content_evidence(record, link, reply(link))["status"] == "已核对"
    link.url = "https://www.huaian.gov.cn/example/file.docx"
    keep(link, docx([record.page_document_number, TITLE, LINES[2], record.issuing_agency, LINES[4]]))
    assert content_evidence(record, link, reply(link))["status"] == "待核"


@pytest.mark.parametrize("ext,pack", [("pdf",pdf), ("docx",docx)])
@pytest.mark.parametrize("line,readable", [
    ("正文见附件1。",False), ("附件（另附）。",False),
    ("文件内容详见附件。",False), ("本文内容详见附件。",False), ("政策原文请点击下载。",False),
    ("（此页无正文，以下为签字盖章页）",False),
    ("暂无解读。",False), ("请点击下载。此页无正文。",False),
    ("详见附件。",False), ("此页无正文。",False), ("请点击下载。",False),
    ("原文另附。",False), ("此件公开发布。",False), ("（此页无正文）",False),
    ("附件下载（点击查看）。",False), ("正文：详见附件。",False), ("相关内容请见附件。",False),
    ("同意该方案。",True), ("同意。",True), ("批复如下：同意，详见附件。",True),
])
def test_attachment_and_html_require_same_substantive_content(ext, pack, line, readable):
    from app.jiangsu_policy import body_kind
    record, link = article(ext)
    data = pack([NUMBER, TITLE, line, AGENCY, "2026年6月15日"])
    assert keep(link, data)
    response = dict(reply(link), evidence="download_size=" + str(len(data)))
    outcome = content_evidence(record, link, response)
    assert (outcome["status"] == "已核对") == readable
    assert bool(outcome["body_text"]) == readable
    assert (body_kind(replace(record, body_text=line)) == "正文可读") == readable
    html = "\n".join([NUMBER, TITLE, line, AGENCY, "2026年6月15日"])
    assert (body_kind(replace(record, body_text=html)) == "正文可读") == readable


async def test_interpretation_with_exact_subject_link_and_date_still_requires_content(page):
    for body in ("详见附件。", "请点击下载。", "暂无解读。", "解读略。", "此页无正文。",
                 "正文：详见附件。此件公开发布。", "的核心内容为规范测试业务。"):
        record, link = article("html")
        collector = HuaianCollector(None, None, SCAN_TARGETS["huaian_government"])
        response = await page.goto(link.url)
        text = f"《{TITLE}》（{NUMBER}）{body}"
        await page.set_content(f'<h1>{link.link_text}</h1><div class="nr-time">发布日期：2026-06-16</div>'
                               f'<div class="nr-zw"><p>{text}</p><a href="{ORIGINAL}">政策原文</a></div>')
        result, _ = await collector._classify_rendered_page(page, link, [response])
        check = content_evidence(record, link, result)
        assert check["status"] == ("已核对" if body.startswith("的核心") else "待核"), (body, check)
