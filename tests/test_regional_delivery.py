"""Offline, invented cases only. No production credentials, live requests or OCR workers."""
import base64
from dataclasses import asdict
from datetime import date
from io import BytesIO

from fastapi.testclient import TestClient
from openpyxl import load_workbook
import pytest

from app import exporter, main
from app.config import SCAN_TARGETS
from app.db import Database, utc_now
from app.domain import PolicyListItem, PolicyRecord, RelatedLink
from app.repository import Repository
from app.rules import evaluate_record, WorkdayCalendar
from app.suqian_collector import SuqianCollector, parse_suqian_timestamp
from tests.auth_helpers import authed_client_headers, bootstrap_users
from tests.test_suqian_collector import SuqianDetailPage, sample_detail_text, sample_table_rows


SQ = SCAN_TARGETS["suqian_zcwj"]
URL = "https://example.invalid/isolated-demo"
pytestmark = pytest.mark.real_auth


@pytest.fixture
def delivery(tmp_path, monkeypatch):
    db = Database(tmp_path / "isolated.db")
    db.initialize()
    monkeypatch.setattr(main, "db", db)
    monkeypatch.setattr(main.app.state, "db", db, raising=False)
    monkeypatch.setattr(exporter, "EXPORT_DIR", tmp_path)
    user = bootstrap_users(db)["admin"]
    client = TestClient(main.app)
    assert client.get("/api/jobs/1/export?scope=formal").status_code == 401
    client.headers.update(authed_client_headers(client, user["username"], user["password"]))
    return db, client


def seed(db, title="虚构测试，不指涉任何真实政策", listed="宿政发〔2026〕9号", day=8):
    rec = PolicyRecord(
        SQ.district, title, URL, issuing_agency="虚构测试单位", source_site=SQ.label,
        source_id="case-only", page_document_number="宿政发〔2026〕9号", header_detected=True,
        related_links=[RelatedLink("附件", URL + "/file", "附件区", "=测试附件", URL)],
        body_text="虚构测试。", authored_date=date(2026, 1, 8), published_date=date(2026, 1, day),
        listed_document_number=listed,
    )
    job = db.create_job([SQ.label], "full", {})
    repo = Repository(db)
    did = repo.save_record(job, rec, evaluate_record(rec, [], WorkdayCalendar()))
    item = PolicyListItem(SQ.district, 1, 0, rec.title, rec.url, source_site=SQ.label, source_key=SQ.key)
    repo.record_scan_item(job, item, detail_status="checked_complete", document_id=did, header_detected=True,
                          page_document_number=rec.page_document_number)
    repo.record_job_document(job, did, SQ.label, 1, 0, "processed")
    repo.save_link_check(job, did, dict(asdict(rec.related_links[0]), status_code=493,
                                       result="review_required", review_status="manual_review"))
    db.update_job(job, status="completed", coverage_status="complete", completion_kind="full", finished_at=utc_now(),
                  processed_count=1, examined_count=1, estimated_total=1)
    return job, did


def download(client, job, formal=False):
    response = client.get(f"/api/jobs/{job}/export" + ("?scope=formal" if formal else ""))
    assert response.status_code == 200 and response.content.startswith(b"PK")
    assert "no-store" in response.headers["cache-control"]
    book = load_workbook(BytesIO(response.content))
    assert all(c.data_type not in {"f", "e"} for s in book for row in s for c in row)
    assert sum(r[2] for r in list(book["核查范围" if formal else "问题汇总"].values)[1:]) == (
        book["客户正式问题"].max_row - 1
    )
    return book


@pytest.mark.parametrize("prefix", ["=", "+", "-", "@", "#REF!", "\t="])
def test_public_titles_and_notes_stay_text_in_both_paths(delivery, prefix):
    db, client = delivery
    title = prefix + "内部合成验证"
    job, _ = seed(db, title=title, listed="宿政发〔2026〕8号")
    uri = f"/api/jobs/{job}"
    hit, = client.get(uri + "/findings").json()
    assert hit["rule_code"] == "JS-LIST-001" and not hit["is_customer_formal"]
    assert download(client, job, True)["客户正式问题"].max_row == 1
    note = prefix + "仅供隔离测试的复核备注"
    res = client.post(f"/api/findings/{hit['id']}/review", json={"decision": "confirmed", "note": note})
    assert res.status_code == 200
    all_rows = download(client, job)
    formal = download(client, job, True)
    assert formal.sheetnames == ["客户正式问题", "核查范围"]
    assert "复核备注" not in str([list(s.values) for s in formal])
    assert list(all_rows["客户正式问题"].values) == list(formal["客户正式问题"].values)
    for workbook in (all_rows, formal):
        sheet = workbook["客户正式问题"]
        assert sheet["A2"].data_type == "n" and sheet["A2"].value == job
        assert sheet["D2"].data_type == "s" and sheet["D2"].value == title
        assert sheet["N2"].hyperlink.target == URL
    assert all_rows["复核明细"]["N2"].data_type == "s"
    assert all_rows["关联待核"]["D2"].data_type == "s"
    assert all_rows["关联核查"]["F2"].value == "待核"
    assert all_rows["关联核查"]["G2"].hyperlink is None
    assert all_rows["关联待核"]["E2"].hyperlink is None
    assert client.get(uri + "/policy-checks?page_size=1").json()["total"] > 1
    assert client.get(uri + "/export?scope=invalid").status_code in {400, 422}
    client.post(f"/api/findings/{hit['id']}/review", json={"decision": "needs_more_evidence", "note": "待补证"})
    assert download(client, job, True)["客户正式问题"].max_row == 1


def test_content_missing_evidence_is_a_clickable_url(delivery):
    db, client = delivery
    rec = PolicyRecord(
        SQ.district, "空正文测试", URL, issuing_agency="虚构测试单位", source_site=SQ.label,
        source_id="case-only", header_detected=True, body_text="", missing_metadata_fields=["文号"],
    )
    job = db.create_job([SQ.label], "full", {})
    repo = Repository(db)
    did = repo.save_record(job, rec, evaluate_record(rec, [], WorkdayCalendar()))
    item = PolicyListItem(SQ.district, 1, 0, rec.title, rec.url, source_site=SQ.label, source_key=SQ.key)
    repo.record_scan_item(job, item, detail_status="content_missing", document_id=did, header_detected=True)
    repo.record_job_document(job, did, SQ.label, 1, 0, "processed")
    db.update_job(job, status="completed", coverage_status="complete", completion_kind="full",
                  finished_at=utc_now(), processed_count=1, examined_count=1, estimated_total=1)
    book = download(client, job, True)
    sheet = book["客户正式问题"]
    row = next(r for r in sheet.iter_rows(min_row=2) if r[5].value == "CONTENT-001")
    assert row[10].value == URL
    assert row[10].hyperlink is not None and row[10].hyperlink.target == URL
    assert exporter._link_target(URL + "；正文未以文字呈现") == URL


def test_image_display_is_a_formal_display_problem_with_clickable_evidence(delivery):
    db, client = delivery
    rec = PolicyRecord(
        SQ.district, "图片正文测试", URL, issuing_agency="虚构测试单位", source_site=SQ.label,
        source_id="case-only", header_detected=True, body_text="", missing_metadata_fields=["文号"],
    )
    job = db.create_job([SQ.label], "full", {})
    repo = Repository(db)
    did = repo.save_record(job, rec, evaluate_record(rec, [], WorkdayCalendar(), body_has_image=True))
    item = PolicyListItem(SQ.district, 1, 0, rec.title, rec.url, source_site=SQ.label, source_key=SQ.key)
    repo.record_scan_item(job, item, detail_status="content_displayed", document_id=did, header_detected=True)
    repo.record_job_document(job, did, SQ.label, 1, 0, "processed")
    db.update_job(job, status="completed", coverage_status="complete", completion_kind="full",
                  finished_at=utc_now(), processed_count=1, examined_count=1, estimated_total=1)
    formal = download(client, job, True)
    sheet = formal["客户正式问题"]
    assert sheet.max_row == 2
    row = next(r for r in sheet.iter_rows(min_row=2) if r[5].value == "CONTENT-002")
    assert row[6].value == "显示问题"
    assert row[10].value == URL and row[10].hyperlink is not None
    all_rows = download(client, job)
    review = all_rows["复核明细"]
    marker = next(r for r in review.iter_rows(min_row=2) if r[5].value == "CONTENT-002")
    assert marker[12].value == "是"
    assert marker[9].value == URL and marker[9].hyperlink is not None
    assert all_rows["问题汇总"]["B2"].value == "显示问题"
    assert all_rows["问题汇总"]["C2"].value == 1
    assert "正文以图片/PDF展示（显示问题） 1 条" in all_rows["问题汇总"]["E2"].value


def test_template_artifact_metadata_problem_is_formal_and_exported(delivery):
    db, client = delivery
    rec = PolicyRecord(
        SQ.district, "模板字段测试", URL, issuing_agency="${currentUser.inDepartmentName!}",
        source_site=SQ.label, source_id="case-only", header_detected=True, body_text="虚构测试正文。",
        authored_date=date(2026, 1, 8), published_date=date(2026, 1, 8),
        missing_metadata_fields=["文号"],
    )
    job = db.create_job([SQ.label], "full", {})
    repo = Repository(db)
    did = repo.save_record(job, rec, evaluate_record(rec, [], WorkdayCalendar()))
    item = PolicyListItem(SQ.district, 1, 0, rec.title, rec.url, source_site=SQ.label, source_key=SQ.key)
    repo.record_scan_item(job, item, detail_status="checked_incomplete", document_id=did,
                          header_detected=True, missing_fields=["文号"])
    repo.record_job_document(job, did, SQ.label, 1, 0, "processed")
    db.update_job(job, status="completed", coverage_status="complete", completion_kind="full",
                  finished_at=utc_now(), processed_count=1, examined_count=1, estimated_total=1)
    formal = download(client, job, True)
    row = next(r for r in formal["客户正式问题"].iter_rows(min_row=2) if r[5].value == "META-002")
    assert row[6].value == "元数据问题"
    assert "${currentUser.inDepartmentName!}" in row[8].value
    assert row[10].value == URL and row[10].hyperlink is not None
    all_rows = download(client, job)
    assert any(
        "${currentUser.inDepartmentName!}" in str(cell.value)
        for sheet in all_rows.worksheets
        for row in sheet.iter_rows()
        for cell in row
    )
    meta_issues = [r for r in all_rows["元数据问题"].iter_rows(min_row=2)
                   if "${currentUser.inDepartmentName!}" in str(r[4].value)]
    assert meta_issues and meta_issues[0][7].hyperlink is not None


def test_no_issue_not_confused_with_complete_and_old_task_does_not_read_current_header(delivery):
    db, client = delivery
    first, did = seed(db, title="历史校验\x01数据", day=7)
    hit, = client.get(f"/api/jobs/{first}/findings").json()
    assert hit["rule_code"] == "DATE-002"
    latest, _ = seed(db, title="后续版本")
    assert download(client, latest, True)["客户正式问题"].max_row == 1
    assert download(client, first, True)["客户正式问题"]["D2"].value == "历史校验�数据"
    assert "后续版本" not in str(client.get(f"/api/jobs/{first}/policy-checks").json())
    assert "正式问题" in download(client, latest)["问题汇总"]["B2"].value
    assert client.get("/api/jobs/99999/policy-checks").status_code == 404


def test_reading_interpretation_observations_not_inferred_from_http_alone(delivery):
    db, client = delivery
    job, did = seed(db)
    rp = f"/api/reading-checks/{did}"
    listing = f"/api/interpretations/{did}"
    interp = client.post(listing, json={"interpretation_type":"image_text", "interpretation_url":URL + "/jd"})
    assert interp.status_code == 200
    iid = interp.json()["interpretation_id"]
    ip = f"/api/interpretations/{iid}/check"
    assert client.get(f"/api/interpretations?document_id={did}").json()[0]["matched_target"] is None
    for path in (rp, ip, f"/api/ocr-queue/enqueue/{did}"):
        assert client.post(path, json={"job_id": job + 1}).status_code == 400
    for path, field in ((rp, "page_status"), (ip, "link_status")):
        for code in [403, 429, 493, 503]:
            row = client.post(path, json={"job_id":job, field:"error", "http_status":code}).json()
            assert row["machine_status"] == "transient_error" and not row["allow_customer_output"]
        payload = {"job_id":job, field:"ok", "http_status":200}
        assert client.post(path, json=payload).json()["machine_status"] == "insufficient_data"
        assert client.post(path, json={**payload, "page_body_length":-1}).status_code == 422
        assert client.post(path, json={**payload, "page_body_length":0}).json()["rule_code"] in {
            "READ-004", "INTERP-007"
        }
    for condition, code in (({"matched_target":False}, "INTERP-002"), ({"target_url_mismatch":True}, "INTERP-004")):
        row = client.post(ip, json=dict(job_id=job, link_status="ok", http_status=200, page_body_length=34,
                                        **condition)).json()
        assert row["rule_code"] == code
    read = client.post(rp, json=dict(job_id=job, page_status="ok", http_status=200, page_body_length=34,
                                     has_no_data_placeholder=True)).json()
    assert read["rule_code"] == "READ-005"
    assert any(r["rule_code"] == "READ-005" for r in client.get(f"{rp.rsplit('/',1)[0]}?document_id={did}").json())
    full = download(client, job)
    assert {"INTERP-002", "INTERP-004"} <= {r[11] for r in full["政策解读问题"].values}
    assert "READ-005" in {r[11] for r in full["阅办联动问题"].values}
    assert download(client, job, True)["客户正式问题"].max_row == 1


def test_pdf_attachment_status_and_ocr_queue_read_back_without_ocr_worker(delivery):
    db, client = delivery
    job, did = seed(db)
    with db.connect() as conn:
        sid = conn.execute("SELECT id FROM document_snapshots WHERE job_id=?", (job,)).fetchone()["id"]
    doc = f"/api/pdf/documents/{did}"
    payload = base64.b64encode(b"%PDF-1.4\nbroken content\n%%EOF").decode()
    data = dict(job_id=job, snapshot_id=sid, pdf_payload_b64=payload, run_compare=False, run_ocr=False)
    res = client.post(doc + "/process", json=data)
    assert res.status_code == 200 and res.json()["pdf_status"] != "ok"
    assert client.get(doc).json()["pdf_status"] == res.json()["pdf_status"]
    attach = f"/api/attachments/{did}"
    att = client.post(attach + "/process", json=dict(job_id=job, snapshot_id=sid, url=URL + "/file",
                                                     filename="test.docx", payload_b64=base64.b64encode(b"PK\x03\x04demo").decode()))
    assert att.status_code == 200 and client.get(attach).json()["attachments"][0]["id"] == att.json()["attachment_id"]
    enqueue = f"/api/ocr-queue/enqueue/{did}"
    ident = client.post(enqueue, json={"job_id":job}).json()["item_id"]
    row, = client.get("/api/ocr-queue").json()
    assert row["document_id"] == did and row["status"] == "pending" and row["id"] == ident
    ledger = download(client, job)["专项核验"]
    assert {r[3] for r in list(ledger.values)[1:]} == {"PDF 核验", "附件核验", "OCR 队列"}
    assert all(r[4] == "待核" for r in list(ledger.values)[1:] if r[3] in {"PDF 核验", "OCR 队列"})
    assert all(r[8].hyperlink is None for r in list(ledger.rows)[1:])
    assert "附件/PDF/OCR 记录待核" in download(client, job, True)["核查范围"]["E2"].value
    with db.connect() as conn:
        conn.execute("UPDATE m3_scoped_checks SET snapshot_hash='invalid', status='ok' WHERE job_id=?", (job,))
    changed = download(client, job)["专项核验"]
    assert all(r[4] == "未判定" for r in list(changed.values)[1:] if r[3] in {"PDF 核验", "附件核验"})
    assert all(r[9] is None for r in list(changed.values)[1:])


def test_unmapped_inventory_key_stays_traceable_without_a_fake_link(delivery):
    db, client = delivery
    job, _ = seed(db)
    key = "f002ab87a12b41a88a5be07082320c5f"
    fake = f"https://www.suqian.gov.cn/zcwjk/unresolved/{key}.shtml"
    db.add_job_event(job, "detail_review", f"尚未核实：{fake}。", url=fake, target=fake)
    export = download(client, job)
    log = export["扫描运行记录"]
    assert log.max_row >= 3
    assert log["X3"].value == f"未映射（库存编号：{key}）" and log["X3"].hyperlink is None
    assert key in log["U3"].value and key in log["W3"].value
    for workbook in (export, download(client, job, True)):
        for sheet in workbook:
            for row in sheet:
                for cell in row:
                    assert "unresolved/" not in str(cell.value)
                    assert not cell.hyperlink or "unresolved/" not in cell.hyperlink.target


@pytest.mark.asyncio
async def test_suqian_detail_list_values_separate_and_timestamps_in_milliseconds():
    assert parse_suqian_timestamp(1785457032) is None
    reader = SuqianCollector(None, None, SQ)
    rows = sample_table_rows()
    rows[1][-1]["value"] = "已废止"
    page = SuqianDetailPage(text=sample_detail_text(), zoomcon="虚构正文。", table_rows=rows)
    reader._listing[page.url] = dict(listed_effectiveness="有效", listed_issue_date="2025-01-04",
                                     listed_document_number="宿政发〔2025〕99号")
    rec = (await reader._parse_suqian_detail(page, "测试")).record
    assert rec.page_document_number == "宿政办发〔2026〕33号"
    assert rec.authored_date == date(2026, 7, 17) and rec.listed_issue_date == "2025-01-04"
    assert rec.effectiveness == "已废止" and rec.listed_effectiveness == "有效"
    reader._listing.clear()
    assert not (await reader._parse_suqian_detail(page, "测试")).record.listed_document_number
