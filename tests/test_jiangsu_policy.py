"""Independent local controls. No official page or business database is changed by these tests."""
from dataclasses import asdict, replace
from datetime import date
from hashlib import sha256
from io import BytesIO
import json

from fastapi.testclient import TestClient
from openpyxl import load_workbook
import pytest

from app import exporter, main
from app.config import SCAN_TARGETS
from app.db import Database, utc_now
from app.domain import PolicyListItem, PolicyRecord, RelatedLink
from app.findings_model import OPEN_PROBLEM_RULE
from app.huaian_repeals import REPEALS
from app.jiangsu_policy import regional_signature_date
from app.repository import Repository
from app.rules import WorkdayCalendar, evaluate_record
from app.task_snapshot import regional_policy_checks
from tests.auth_helpers import authed_client_headers, bootstrap_users

HA = SCAN_TARGETS["huaian_government"]
SQ = SCAN_TARGETS["suqian_zcwj"]
NUMBER = "淮政发〔2026〕1号"
OLD = "淮政发〔2013〕170号"
TITLE = "市政府关于印发淮安市市区户外广告设置管理办法的通知"
ORDER_TITLE = "淮安市市区户外广告设施设置管理办法"
STAMP = date(2026, 1, 8)


def sample(target=HA, **kw):
    return replace(PolicyRecord(
        target.district, "构造验收用政策文件", "https://example.invalid/labelled-fixture",
        issuing_agency=target.district + "人民政府", source_site=target.label,
        header_detected=True, source_id="fixture-only", page_document_number=NUMBER,
        body_text="各有关单位：\n请遵照执行。", published_date=STAMP, authored_date=STAMP,
    ), **kw)


def inspect(row, calendar=None):
    return evaluate_record(row, [], calendar or WorkdayCalendar())


def codes(row):
    return [f.rule_code for f in inspect(row)]


@pytest.mark.parametrize("role", [
    "《某文件》政策解读", "一图读懂《某文件》", "【转载】原通知", "问答：《某文件》", "新闻答记者问",
])
def test_regional_role_protection_even_if_header_was_supplied(role):
    r = sample(title=role, body_text="淮政发〔2000〕100号", missing_metadata_fields=["索引号"])
    assert not inspect(r)
    assert set(inspect(r).outcomes.values()) == {"not_run"}


@pytest.mark.parametrize("raw", [
    "淮安市人民政府通过会议\n2025年3月7日", "根据淮安市人民政府\n2025年3月7日",
    "淮安市人民政府\n会议日期\n2025年3月7日", "市长：甲乙\n2025年3月1日\n淮安市人民政府\n2025年3月7日",
])
def test_nearby_dates_and_multiple_signatures_not_a_unique_signature(raw):
    assert regional_signature_date(raw, "淮安市人民政府") is None


def test_joint_signature_wps_inline_dates_and_document_scope():
    d = regional_signature_date("中共淮安市委人才工作领导小组办公室　淮安市人力资源和社会保障局\n2026\n年\n6\n月\n3\n日",
                                "淮安市人力资源和社会保障局")
    assert d == date(2026, 6, 3)
    r = sample(body_text="依据《前件》\n（淮政发〔2013〕170号）\n原文件废止。\n市长：甲乙\n2025年3月1日\n市长：乙甲\n2026年1月8日")
    assert codes(r) == ["JS-DATE-003"]


def test_problem_is_single_underlying_date_conflict_not_a_year_plus_delay():
    r = sample(SQ, page_document_number="宿政发〔2020〕8号", authored_date=date(2019, 1, 15),
               published_date=date(2020, 1, 20), body_text="宿迁市人民政府\n2020年1月15日",
               listed_issue_date="2020-01-15")
    findings = inspect(r, WorkdayCalendar(provider=lambda day: True))
    date_finding, = [f for f in findings if f.rule_code == "JS-DATE-003"]
    assert date_finding.allow_customer_output and date_finding.machine_status == "confirmed_by_rule"
    assert date_finding.category == "日期问题"
    assert "2019-01-15" in date_finding.detail
    assert date_finding.evidence == r.url
    assert findings.outcomes["DATE-001"] == findings.outcomes["DOC-002"] == "insufficient"
    inverted = replace(r, authored_date=date(2020, 2, 15))
    only = next(f for f in inspect(inverted) if f.rule_code == "DATE-002")
    assert "2020-01-15" in only.evidence
    assert "早于所列发文日期" in only.detail


def test_suqian_empty_body_is_content_missing_problem():
    r = sample(SQ, body_text="", authored_date=None, published_date=None,
               missing_metadata_fields=["文号"], page_document_number="")
    findings = inspect(r)
    content = [f for f in findings if f.rule_code == "CONTENT-001"]
    assert len(content) == 1
    assert content[0].machine_status == "confirmed_by_rule" and content[0].allow_customer_output
    assert "正文为空" in content[0].detail
    assert content[0].evidence == r.url
    assert inspect(sample(SQ)).outcomes["CONTENT-001"] == "pass"
    image_findings = evaluate_record(
        sample(SQ, body_text="", authored_date=None, published_date=None),
        [], WorkdayCalendar(), body_has_image=True,
    )
    assert not [f for f in image_findings if f.rule_code == "CONTENT-001"]
    image_content = [f for f in image_findings if f.rule_code == "CONTENT-002"]
    assert image_content and "图片" in image_content[0].detail
    assert image_content[0].category == "显示问题"
    assert image_content[0].machine_status == "confirmed_by_rule" and image_content[0].allow_customer_output
    assert "不作为问题" not in image_content[0].detail
    assert image_content[0].evidence == image_content[0].evidence.strip()
    assert image_findings.outcomes["CONTENT-001"] == "not_applicable"
    pdf_findings = evaluate_record(
        sample(SQ, body_text="", authored_date=None, published_date=None),
        [], WorkdayCalendar(), body_has_pdf=True,
    )
    pdf_content = [f for f in pdf_findings if f.rule_code == "CONTENT-002"]
    assert pdf_content and "PDF" in pdf_content[0].detail
    assert pdf_content[0].category == "显示问题" and pdf_content[0].allow_customer_output
    assert pdf_content[0].page_value == "PDF展示"
    assert not [f for f in inspect(sample(SQ, title="《某文件》政策解读", body_text=""))
                if f.rule_code in {"CONTENT-001", "CONTENT-002"}]


def test_suqian_template_artifact_in_metadata_is_a_formal_problem():
    r = sample(SQ, issuing_agency="${currentUser.inDepartmentName!}")
    findings = inspect(r)
    meta = [f for f in findings if f.rule_code == "META-002"]
    assert len(meta) == 1
    finding = meta[0]
    assert finding.category == "元数据问题"
    assert finding.machine_status == "confirmed_by_rule" and finding.allow_customer_output
    assert "发布机构" in finding.detail and "${currentUser.inDepartmentName!}" in finding.detail
    assert finding.page_value == "发布机构：${currentUser.inDepartmentName!}"
    assert finding.evidence == r.url
    assert findings.outcomes["META-002"] == "hit"
    assert findings.outcomes["META-001"] == "pass"
    assert not [f for f in inspect(sample(SQ)) if f.rule_code == "META-002"]
    assert inspect(sample(SQ)).outcomes["META-002"] == "pass"


@pytest.mark.parametrize("value", [
    "${currentUser.inDepartmentName!}", "{{ user.department }}", "<%= user %>",
    "<#assign dept=1>", "{% if dept %}", "#{session.department}",
])
def test_template_expression_variants_are_recognized_but_body_examples_are_not(value):
    r = sample(SQ, title="模板字段测试", issuing_agency=value)
    assert [f.rule_code for f in inspect(r) if f.rule_code == "META-002"] == ["META-002"]
    body_example = sample(SQ, body_text="正文中的语法示例：${notRendered} 与 {{ value }}。")
    assert not [f for f in inspect(body_example) if f.rule_code == "META-002"]


def test_calendar_out_of_range_never_completes_a_delay_by_weekday_guess():
    def missing(_day):
        raise NotImplementedError("unsupported year")

    r = sample(published_date=date(2026, 3, 8))
    for provider in (missing, None):
        fs = inspect(r, WorkdayCalendar(provider=provider))
        assert not fs and fs.outcomes["DATE-001"] == "insufficient"
    f, = inspect(r, WorkdayCalendar(provider=lambda d: d.weekday() < 5))
    assert f.rule_code == "DATE-001"


def test_formal_strict_number_and_missing_metadata_without_multi_document_guess():
    assert codes(sample(body_text="文号：淮政发﹝2026﹞02号\n各单位：")) == ["DOC-001"]
    assert not codes(sample(body_text="文号：淮政发﹝2026﹞01号\n各单位："))
    assert not codes(sample(page_document_number=NUMBER + "、" + OLD, body_text="淮测〔2026〕4号"))
    assert not codes(sample(body_text="附件：\n淮测〔2026〕4号\n各地："))
    assert codes(sample(missing_metadata_fields=["发布机构"], issuing_agency="")) == ["META-001"]


@pytest.mark.parametrize("effect,expected", [("有效。", "hit"), ("已废止", "pass"), ("", "insufficient"),
                                            ("部分废止", "insufficient"), ("有效期见附件", "insufficient")])
def test_old_file_requires_full_title_number_and_known_state(effect, expected):
    r = sample(title=TITLE, page_document_number=OLD, authored_date=date(2013, 1, 9),
               published_date=date(2013, 1, 9), effectiveness=effect)
    fs = inspect(r)
    assert fs.outcomes["JS-LIFE-001"] == expected
    if expected == "hit":
        f, = fs
        assert not f.allow_customer_output and f.machine_status == "suspected"
        assert "淮政规〔2025〕8号" in f.evidence and REPEALS[0]["url"] in f.evidence
    else:
        assert not fs
    assert not codes(replace(r, title=ORDER_TITLE))
    assert not codes(replace(r, district=SQ.district, source_site=SQ.label))


@pytest.mark.parametrize("text,expect", [
    (f"按照《{TITLE}》（{OLD}）执行。", True), ("依据淮政发﹝2013﹞170号办理。", True),
    (f"请参见{OLD}。", False), (f"依据《其他同年办法》（{OLD}）执行。", False),
    (f"不再按照{OLD}执行。", False), (f"原规定已废止，原依据{OLD}。", False),
    (f"关于废止《{TITLE}》（{OLD}）的通知。", False),
    (f"此前已废止{OLD}。按照{OLD}办理。", True),
    ("根据《市政府关于印发淮安市历史文化名城保护管理办法的通知》（淮政规〔2011〕7号）执行。", True),
    ("过去根据《市政府关于印发淮安市历史文化名城保护管理办法的通知》（淮政规〔2011〕7号）执行。", False),
    ("根据《市政府关于印发淮安市历史文化名城保护管理办法的通知》（淮政规〔2011〕7号）执行的规定已废止。", False),
])
def test_operational_citation_is_review_only(text, expect):
    r = sample(body_text=text)
    fs = inspect(r)
    assert bool(fs) == expect
    if expect:
        assert codes(r) == ["JS-LIFE-002"] and not fs[0].allow_customer_output
    assert not codes(replace(r, authored_date=None))
    assert not codes(replace(r, authored_date=date(2025, 12, 11), page_document_number="淮政发〔2025〕1号"))


def test_fifteen_catalog_entries_are_bound_to_current_evidence_and_not_offences():
    decision = REPEALS[0]
    assert [v[0] for v in decision["items"]].count("行政规范性文件") == 11
    assert [v[0] for v in decision["items"]].count("政策文件") == 4
    text = "决定予以废止：\n" + "\n".join(t+"（"+n+"）" for k, n, t in decision["items"])
    r = sample(title=decision["title"], page_document_number=decision["number"], body_text=text,
               authored_date=date(2025, 12, 8), published_date=date(2025, 12, 11), effectiveness="有效")
    fs = inspect(r)
    assert not fs
    assert sum(row["status"] == "清单收录" for row in fs.regional_checks) == 15
    fs = inspect(replace(r, body_text=text.replace(OLD, "已省略")))
    assert sum(row["status"] == "清单收录" for row in fs.regional_checks) == 14


def test_municipal_order_signed_publication_adoption_and_effective_dates_are_different():
    text = ("(2025年12月29日政府令第17号公布　2026年3月1日起施行)\n淮安市人民政府令\n第 17 号\n"
            "本办法于2025年12月21日审议通过。\n市长：甲乙\n2025年12月29日")
    r = sample(title=ORDER_TITLE, issuing_agency="淮安市某局", page_document_number="",
               missing_metadata_fields=["文号"], body_text=text, authored_date=date(2025, 12, 29),
               published_date=date(2026, 2, 24))
    fs = inspect(r, WorkdayCalendar(provider=lambda day: True))
    f, = fs
    assert f.rule_code == "JS-ORDER-001" and not f.allow_customer_output
    assert "2025-12-21" in f.evidence and "2025-12-29" in f.evidence and ".pdf" in f.evidence
    assert not codes(replace(r, body_text=text.replace("12月29日政府令", "12月21日政府令")))
    assert not codes(replace(r, body_text=text.partition("\n")[2]))
    assert not codes(replace(r, title=ORDER_TITLE+"（修订）"))
    assert not codes(replace(r, body_text=text.replace("17", "18")))
    assert codes(replace(r, issuing_agency="淮安市人民政府", body_text=text.partition("\n")[2],
                         published_date=date(2026, 1, 5))) == ["JS-ORDER-002"]


def test_links_require_visible_scoped_control_and_full_title():
    r = sample()
    a = RelatedLink("附件", r.url + "/asset.doc", source_page_url=r.url, source_area="详情页正文",
                    link_text="淮政发〔2026〕2号" + r.title + ".doc")
    assert codes(replace(r, related_links=[a])) == ["JS-LINK-001"]
    assert not codes(replace(r, related_links=[replace(a, visible=False), replace(a, source_page_url=r.url+"2"),
                                                replace(a, link_text="淮政发〔2026〕2号受理申请表.doc")]))
    b = replace(a, kind="政策解读", link_text=f"《{r.title}》（淮政发〔2026〕2号）政策解读")
    assert codes(replace(r, related_links=[b])) == ["JS-LINK-001"]


def test_list_values_never_repair_missing_details_and_local_version_preserves_old_snapshot():
    r = sample(SQ, listed_issue_date="2026-01-09", listed_effectiveness="有效", effectiveness="废止",
               listed_document_number="淮政发〔2026〕8号")
    assert set(codes(r)) == {"JS-LIST-001", "JS-LIST-003"}
    assert r.listed_issue_date != str(r.authored_date)
    assert inspect(r).outcomes["JS-LIST-002"] == "not_applicable"
    assert codes(replace(r, page_document_number="", authored_date=None, effectiveness="")) == []
    old = sample()
    raw = asdict(old)
    for name in ["effectiveness", "listed_effectiveness", "listed_document_number", "listed_issue_date"]:
        raw.pop(name)
    data = json.dumps(raw, ensure_ascii=False, sort_keys=True, default=str).encode()
    assert inspect(old).input_hash == sha256(data).hexdigest()
    assert inspect(replace(old, effectiveness="有效")).input_hash != inspect(old).input_hash


def store(db, row, status="checked_complete"):
    job = db.create_job([HA.label], "full", {})
    repo = Repository(db)
    did = repo.save_record(job, row, inspect(row))
    item = PolicyListItem(HA.district, 1, 0, row.title, row.url, source_site=HA.label, source_key=HA.key)
    repo.record_scan_item(job, item, detail_status=status, document_id=did, header_detected=True,
                          page_document_number=row.page_document_number)
    repo.record_job_document(job, did, HA.label, 1, 0, "processed")
    db.update_job(job, status="completed", coverage_status="complete", completion_kind="full", finished_at=utc_now(),
                  processed_count=1, examined_count=1, estimated_total=1)
    return job, did


def test_unavailable_detached_or_corrupt_artifact_never_closes_and_never_rewrites_history(tmp_path):
    db = Database(tmp_path / "review.db")
    db.initialize()
    b = sample(page_document_number=OLD, title=TITLE, effectiveness="有效",
               authored_date=date(2013, 1, 1), published_date=date(2013, 1, 1))

    def current():
        with db.connect() as c:
            return [r["rule_code"] for r in c.execute(f"SELECT * FROM rule_findings f WHERE {OPEN_PROBLEM_RULE}")]

    first, did = store(db, b)
    assert current() == ["JS-LIFE-001"]
    failed = db.create_job([HA.label], "full", {})
    Repository(db).note_unavailable(failed, did, "collection_error")
    store(db, replace(b, body_text=""), "detail_review")
    assert current() == ["JS-LIFE-001"]
    fixed, _ = store(db, replace(b, effectiveness="已废止"))
    assert current() == []
    with db.connect() as c:
        assert any(r["status"] == "待核" for r in regional_policy_checks(c, first))
        assert any(r["status"] == "已核对" for r in regional_policy_checks(c, fixed))
        c.execute("UPDATE regional_policy_ledger SET checks_json='[]' WHERE job_id=?", (fixed,))
        assert [r["status"] for r in regional_policy_checks(c, fixed)] == ["未判定"]
        assert any(r["status"] == "待核" for r in regional_policy_checks(c, first))
    Repository(db).note_unavailable(first, did, "collection_error")
    with db.connect() as c:
        assert [r["status"] for r in regional_policy_checks(c, first)] == ["未判定"]


@pytest.mark.real_auth
def test_isolated_ha_simulated_review_and_download(tmp_path, monkeypatch):
    # Only a deliberately labelled fictional document is reviewed, never a real authority's record.
    db = Database(tmp_path / "isolated.db")
    db.initialize()
    monkeypatch.setattr(main, "db", db)
    monkeypatch.setattr(main.app.state, "db", db, raising=False)
    monkeypatch.setattr(exporter, "EXPORT_DIR", tmp_path)
    user = bootstrap_users(db)["admin"]
    record = sample(title="构造测试：非真实政策", body_text=f"按照{OLD}办理。")
    job, did = store(db, record)
    client = TestClient(main.app)
    uri = f"/api/jobs/{job}"
    assert client.get(uri + "/export").status_code == 401
    headers = authed_client_headers(client, user["username"], user["password"])
    path = uri + "/export?scope=formal"
    before = client.get(path)
    assert before.status_code == 200 and before.content.startswith(b"PK")
    hit, = client.get(uri + "/findings").json()
    assert hit["rule_code"] == "JS-LIFE-002" and not hit["is_customer_formal"]
    res = client.post(f"/api/findings/{hit['id']}/review", headers=headers,
                      json={"decision": "confirmed", "note":"模拟签核，仅验证隔离用例"})
    assert res.status_code == 200 and res.json()["human_status"] == "human_confirmed"
    reviewed, = client.get(uri + "/findings").json()
    assert reviewed["is_customer_formal"] and reviewed["review_provenance"] == "direct"
    after = client.get(path)
    assert after.status_code == 200 and after.content != before.content
    book = load_workbook(BytesIO(after.content))
    if "客户正式问题" in book:
        assert set(book.sheetnames) == {"客户正式问题", "核查范围"}
        assert book["客户正式问题"].max_row == 2
        assert book["客户正式问题"]["F2"].value == "JS-LIFE-002"
        assert book["客户正式问题"]["D2"].value == record.title
        assert "模拟签核" not in str(list(book["客户正式问题"].values))
    else:
        assert sum(r[2] for r in list(book["问题汇总"].values)[1:]) == 1
    book.close()
    reject = client.post(f"/api/findings/{hit['id']}/review", headers=headers,
                         json={"decision":"dismissed", "note":"模拟撤销，仅验证隔离用例"})
    assert reject.status_code == 200
    reread = client.get(uri + "/findings").json()[0]
    assert not reread["is_customer_formal"]
    assert len(client.get(f"/api/findings/{hit['id']}/evidence").json()["review_history"]) == 2
    assert after.content != client.get(path).content


@pytest.mark.parametrize("text,has_hit", [
    ("过去按照宿政规发〔2021〕1号办理。", False),
    ("原来根据宿政规发〔2021〕1号执行。", False),
    ("根据《与养犬无关的办法》（宿政规发〔2021〕1号）办理。", False),
    ("培训资料附录：《某县通知》（新宿政规发〔2021〕1号）仍有效。", False),
    ("新宿政规发〔2021〕1号仍有效。", False),
    ("根据新宿政规发〔2021〕1号登记。", False),
    ("根据宿政规发〔2021〕1号办理。", True),
    ("依据《市政府关于印发宿迁市市区养犬管理办法的通知》（宿政规发﹝2021﹞1号）办理。", True),
])
def test_suqian_complete_citation_identity_and_present_use(text, has_hit):
    r = sample(SQ, page_document_number="宿政发〔2026〕33号", body_text=text)
    assert codes(r) == (["JS-LIFE-002"] if has_hit else [])


@pytest.mark.parametrize("body", [
    "附件：历史来函\n南京市人民政府\n2019年1月5日",
    "抄送：\n淮安市人民政府\n2019年1月5日",
    "附件1\n淮安市人民政府\n2019年1月5日",
    "引用原文：\n淮安市人民政府\n2019年1月5日",
    "《某文件》实施后请参照。\n淮政发〔2013〕170号",
    "来函：\n文号：淮政发〔2013〕170号",
])
def test_cited_signature_and_number_do_not_change_this_document_identity(body):
    authored = regional_signature_date(body, "淮安市人民政府")
    assert authored is None
    fs = inspect(sample(body_text=body, authored_date=authored))
    assert not fs and fs.outcomes["DOC-001"] == fs.outcomes["DOC-002"] == "insufficient"


def test_split_day_does_not_stop_at_the_first_digit():
    assert regional_signature_date("淮安市人民政府\n2025年8月2\n6日", "淮安市人民政府") == date(2025, 8, 26)
