"""Offline trust gates: real SQLite, XLSX round-trip and actual UI functions."""

from __future__ import annotations

import json
import shutil
import subprocess
from datetime import date
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from app import exporter, main
from app.db import Database
from app.domain import Finding, PolicyListItem, PolicyRecord
from app.findings_model import EFFECTIVE_FINDING_SQL
from app.repository import Repository
from app.task_snapshot import UNKNOWN


LABEL = "区级网站·普陀区·区政府文件"
URL = "https://example.invalid/task-page"


@pytest.fixture
def db(tmp_path, monkeypatch):
    db = Database(tmp_path / "isolated.db")
    db.initialize()
    monkeypatch.setattr(main, "db", db)
    monkeypatch.setattr(exporter, "EXPORT_DIR", tmp_path)
    return db


def make_job(db):
    job = db.create_job(["putuo_government"], "full", {})
    db.update_job(job, status="completed", coverage_status="complete")
    return job


def seed(db, job, *, title="原题", page=1, body=2, url=URL):
    record = PolicyRecord(
        "普陀区", title, url, source_id=f"索引{page}", source_site=LABEL,
        issuing_agency=f"原机关{page}", page_document_number=f"普府〔2026〕{page}号",
        body_text=f"普府〔2026〕{body}号\n原文第{body}版", authored_date=date(2026, 1, page),
        published_date=date(2026, 1, body), header_detected=True,
    )
    issues = [] if page == body else [Finding(
        "DOC-001", "文号问题", "high", "confirmed", f"文号不一致：{page}与{body}",
        record.page_document_number, f"普府〔2026〕{body}号", record.body_text,
        machine_status="confirmed_by_rule", allow_customer_output=True,
    )]
    repo = Repository(db)
    doc = repo.save_record(job, record, issues)
    repo.record_job_document(job, doc, LABEL, 1, 0, "processed")
    return doc


def get_fid(db, job):
    with db.connect() as c:
        return c.execute(
            f"SELECT id FROM rule_findings f WHERE job_id=? AND {EFFECTIVE_FINDING_SQL}", (job,),
        ).fetchone()[0]


def workbook(db, job):
    return load_workbook(exporter.export_job(db, job))


def signature(db, job):
    target = exporter.export_job(db, job)
    return json.loads(target.with_suffix(".json").read_text())["signature"]


def counts(wb):
    summary = sum(row[2] for row in list(wb["问题汇总"].values)[1:])
    detail = sum(row[23] for row in list(wb["全量明细"].values)[1:])
    return summary, detail


@pytest.mark.asyncio
async def test_historical_initial_export_evidence_and_queue_are_same_snapshot(db):
    old, new = make_job(db), make_job(db)
    doc = seed(db, old)
    fid = get_fid(db, old)
    Repository(db).save_link_check(old, doc, {
        "kind": "关联", "url": URL + "/missing", "source_area": "正文",
        "source_page_url": URL, "result": "broken", "status_code": 404,
    })
    assert seed(db, new, title="另一期", page=3, body=3) == doc

    wb = workbook(db, old)
    assert counts(wb) == (1, 1)
    row = list(wb["文号与机构问题"].values)[1]
    assert (row[2], row[3], row[8], row[10], row[11]) == (
        "索引1", "原题", "普府〔2026〕1号", "原机关1", "普府〔2026〕2号",
    )
    assert wb["外链问题"]["C2"].value == "原题"
    assert wb["全量明细"]["F2"].value == "原题"
    assert wb["全量明细"]["L2"].value == "普府〔2026〕1号"
    item = (await main.list_findings(old))[0]
    queue = (await main.review_queue(old, "all", 1, 10))["items"][0]
    ev = await main.finding_evidence(fid)
    for projection in (item, queue, ev):
        assert projection["title"] == "原题"
        assert projection["snapshot_status"] == "available"
        assert projection["page_document_number"] == "普府〔2026〕1号"
        assert projection["snapshot_sha256"] == item["snapshot_sha256"]
    assert "原文第2版" in ev["body_text"]
    assert "body_text" not in item
    before = signature(db, old)
    seed(db, new, title="再改题", page=4, body=4)
    assert signature(db, old) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("raw,expected", [
    (None, "missing"), ("{", "invalid"), ('{"district":"普陀区"}', "partial"),
])
async def test_unverified_legacy_snapshots_never_join_live_metadata(db, raw, expected):
    job = make_job(db)
    doc = seed(db, job)
    fid = get_fid(db, job)
    with db.connect() as c:
        c.execute("DELETE FROM finding_snapshots WHERE finding_id=?", (fid,))
        if raw is None:
            c.execute("DELETE FROM document_snapshots WHERE job_id=?", (job,))
        else:
            c.execute("UPDATE document_snapshots SET raw_json=? WHERE job_id=?", (raw, job))
    assert seed(db, make_job(db), title="错误的新标题", page=4, body=4) == doc
    ev = await main.finding_evidence(fid)
    assert ev["snapshot_status"] == expected and ev["is_effective"]
    assert ev["title"] == ev["page_document_number"] == UNKNOWN
    assert not ev["url"] and not ev["body_text"]
    assert ev["body_value"] == "普府〔2026〕2号"
    wb = workbook(db, job)
    assert wb["文号与机构问题"]["D2"].value == UNKNOWN
    assert wb["文号与机构问题"]["I2"].value == UNKNOWN
    assert wb["扫描运行记录"]["B3"].value == "历史快照待核实"


@pytest.mark.asyncio
async def test_same_job_revision_identity_legacy_null_and_noncurrent(db):
    job = make_job(db)
    seed(db, job)
    first = get_fid(db, job)
    seed(db, job, title="第二版", page=4, body=5)
    second = get_fid(db, job)
    assert second != first
    noncurrent = await main.finding_evidence(first)
    assert not noncurrent["is_effective"]
    assert noncurrent["title"] == "原题"
    assert (await main.finding_evidence(second))["title"] == "第二版"
    assert len(await main.list_findings(job)) == 1
    wb = workbook(db, job)
    assert counts(wb) == (1, 1)
    assert wb["文号与机构问题"].max_row == 2
    assert wb["文号与机构问题"]["D2"].value == "第二版"
    with db.connect() as c:
        c.execute("DELETE FROM finding_snapshots WHERE finding_id IN (?,?)", (first, second))
        c.execute("UPDATE rule_findings SET is_current=1 WHERE id=?", (first,))
        # An old nullable is_current column uses SQL NULL as the legacy effective default.
        assert c.execute(f"""SELECT count(*) FROM
            (SELECT job_id,NULL is_current,NULL superseded_by,NULL superseded_at
             FROM rule_findings WHERE id=?) f WHERE {EFFECTIVE_FINDING_SQL}""", (second,)).fetchone()[0] == 1
    assert (await main.finding_evidence(first))["snapshot_status"] == "missing"
    assert (await main.finding_evidence(second))["snapshot_source"] == "document"
    assert counts(workbook(db, job)) == (1, 1)
    with db.connect() as c:
        c.execute("UPDATE rule_findings SET is_current=0 WHERE id=?", (second,))
    assert (await main.finding_summary(job))["total"] == 0
    assert (await main.get_job(job))["formal_finding_count"] == 0
    wb = workbook(db, job)
    assert counts(wb) == (0, 0)
    assert wb["文号与机构问题"].max_row == 1
    with db.connect() as c:
        c.execute("UPDATE scan_jobs SET deleted_at='2026-12-01' WHERE id=?", (job,))
    with pytest.raises(HTTPException) as exc:
        await main.finding_evidence(second)
    assert exc.value.status_code == 404
    with pytest.raises(ValueError):
        workbook(db, job)


def test_formal_issue_count_not_multiplied_by_duplicate_list_occurrences(db):
    job = make_job(db)
    doc = seed(db, job)
    repo = Repository(db)
    for index, label in enumerate(("其他栏目", LABEL, LABEL)):
        repo.record_scan_item(
            job, PolicyListItem("普陀区", 1, index, "原题", URL,
                               source_site=label, source_key=f"source-{index}"),
            detail_status="checked_complete" if index == 1 else "reused_current_detail",
            document_id=doc, header_detected=True, page_document_number="普府〔2026〕1号",
        )
    wb = workbook(db, job)
    assert counts(wb) == (1, 1)
    assert wb["全量明细"].max_row == 4
    assert [r[0] for r in list(wb["全量明细"].values)[1:] if r[23]] == [LABEL]
    assert wb["文号与机构问题"].max_row == 2


def test_cache_invalidation_same_size_snapshot_specialist_rectification_and_review(db):
    job = make_job(db)
    doc = seed(db, job)
    fid = get_fid(db, job)
    original = signature(db, job)
    with db.connect() as c:
        c.execute("UPDATE finding_snapshots SET raw_json=REPLACE(raw_json,'原题','改题')")
    assert signature(db, job) != original
    assert workbook(db, job)["文号与机构问题"]["D2"].value == "改题"
    with db.connect() as c:
        c.execute("""INSERT INTO media_checks (document_id,job_id,media_type,media_url,rule_code,checked_at)
                     VALUES(?,?,'image','https://example.invalid/media','MEDIA-001','2026-01-01')""",
                  (doc, job))
        c.execute("""INSERT INTO rectification_tasks (finding_id,document_id,rule_code,title,created_at,updated_at)
                     VALUES(?,?,'DOC-001','整改一','2026-01-01','2026-01-01')""", (fid, doc))
        c.execute("""INSERT INTO review_decisions (finding_id,decision,reviewed_at,note)
                     VALUES(?,'confirmed','2026-01-01','复核一')""", (fid,))
    wb = workbook(db, job)
    assert wb["媒体资源问题"]["D2"].value == "原题"
    assert wb["整改任务跟踪"]["D2"].value == "改题"
    assert wb["整改任务跟踪"]["F2"].value == "整改一"
    prior = signature(db, job)
    for sql in (
        "UPDATE media_checks SET rule_code='MEDIA-002'",
        "UPDATE rectification_tasks SET title='整改二'",
        "UPDATE review_decisions SET note='复核二'",
        "UPDATE rule_findings SET detail='文号不一致：1与8'",
    ):
        with db.connect() as c:
            c.execute(sql)
        new = signature(db, job)
        assert new != prior
        prior = new
    path = exporter.export_job(db, job)
    path.write_bytes(b"incomplete cache")
    wb = workbook(db, job)
    assert wb["媒体资源问题"]["M2"].value == "MEDIA-002"
    assert wb["整改任务跟踪"]["F2"].value == "整改二"
    assert wb["文号与机构问题"]["N2"].value == "文号不一致：1与8"
    with db.connect() as c:
        c.execute("UPDATE rule_findings SET is_current=0 WHERE id=?", (fid,))
    assert workbook(db, job)["整改任务跟踪"].max_row == 1


def test_metadata_sheet_does_not_resurrect_dismissed_issue(db):
    job = make_job(db)
    repo = Repository(db)
    doc = repo.save_record(job, PolicyRecord("普陀区", "元数据", URL, source_site=LABEL), [
        Finding("META-001", "元数据问题", "high", "confirmed", "缺失", allow_customer_output=True),
    ])
    repo.record_scan_item(
        job, PolicyListItem("普陀区", 1, 0, "元数据", URL, source_site=LABEL, source_key="putuo_government"),
        detail_status="checked_incomplete", header_detected=True, missing_fields=["公开主体"], document_id=doc,
    )
    assert workbook(db, job)["元数据问题"].max_row == 2
    with db.connect() as c:
        c.execute("UPDATE rule_findings SET human_status='human_dismissed', review_status='dismissed'")
    wb = workbook(db, job)
    assert counts(wb) == (0, 0)
    assert wb["元数据问题"].max_row == 1


def test_unlisted_confirmed_is_not_a_customer_problem(db):
    job = make_job(db)
    Repository(db).save_record(job, PolicyRecord("普陀区", "非白名单", URL, source_site=LABEL), [
        Finding("RULE-X", "机构问题", "high", "confirmed", "模拟线索", allow_customer_output=True),
    ])
    wb = workbook(db, job)
    assert counts(wb) == (0, 0)
    assert wb["文号与机构问题"]["P2"].value == "pending"
    assert wb["文号与机构问题"]["T2"].value == "否"


def test_same_rule_distinct_attachments_api_and_workbook(db, monkeypatch):
    from app.domain import RelatedLink

    job = make_job(db)
    links = [RelatedLink("附件", URL + f"/{name}.png") for name in ("a", "b")]
    doc = Repository(db).save_record(job, PolicyRecord(
        "普陀区", "附件核对", URL, source_site=LABEL, related_links=links,
    ), [])
    with db.connect() as c:
        sid = c.execute("SELECT id FROM document_snapshots WHERE job_id=?", (job,)).fetchone()[0]
    monkeypatch.setattr(main.app.state, "db", db, raising=False)
    # No lifespan: neither scheduler nor background recovery is involved.
    client = TestClient(main.app)
    path = f"/api/attachments/{doc}/process"
    for link in links:
        args = {"url": link.url, "filename": link.url.rsplit("/", 1)[-1],
                "job_id": job, "snapshot_id": sid, "expected_kind": "image", "fetch_error": "404"}
        result = client.post(path, json=args)
        assert result.status_code == 200
        payload = result.json()
        assert payload["job_id"] == job and payload["snapshot_id"] == sid
        args["attachment_id"] = payload["attachment_id"]
        assert client.post(path, json=args).json() == payload
    args["snapshot_id"] = sid + 1
    assert client.post(path, json=args).status_code == 400
    entries = client.get(f"/api/jobs/{job}/findings").json()
    assert len(entries) == 2 and {r["rule_code"] for r in entries} == {"ATT-001"}
    assert len({r["stable_key"] for r in entries}) == 2
    for index, entry in enumerate(entries):
        result = client.post(f"/api/findings/{entry['id']}/review",
                             json={"decision": "confirmed", "note": f"附件{index}"})
        assert result.json()["counts"]["formal_finding_count"] == index + 1
    evidence = client.get(f"/api/findings/{entries[0]['id']}/evidence").json()
    assert [r["comment"] for r in evidence["review_history"]] == ["附件0"]
    wb = workbook(db, job)
    assert counts(wb) == (2, 2)
    assert wb["PDF 与附件问题"].max_row == 3
    assert len({r[10] for r in list(wb["PDF 与附件问题"].values)[1:]}) == 2


@pytest.mark.skipif(not shutil.which("node"), reason="requires Node.js for offline UI checks")
def test_rectification_detail_and_evidence_are_different_entities():
    script = Path(__file__).resolve().parents[1] / "app/static/app.js"
    node_test = r"""
const fs = require('node:fs');
const assert = require('node:assert/strict');
const src = fs.readFileSync(process.argv[1], 'utf8');
const code = src.slice(src.indexOf('function formatCellValue('), src.indexOf('function beginGenericRequest('))
           + src.slice(src.indexOf('async function openEvidence('), src.indexOf('// ---------- 任务中心'));
let genericRowsCache = [], genericDetailSerial = 0, calls = [], shown = 0, nodes = {};
const document = {createElement: () => ({
    children: [], appendChild(child) { this.children.push(child); nodes[child.id] = child; },
    scrollIntoView() {}, addEventListener(name, f) { this[name] = f; },
    querySelectorAll() { return []; },
})};
const window = {};
const $ = selector => nodes[selector.slice(1)] || null;
const escapeHtml = String, fmtNum = String, validatedUrl = String;
const toast = x => { throw Error(x); };
const item = {id:1, finding_id:18, title:'任务', rule_code:'DOC-001', document_id:12};
let evidence = {id:18, title:'原文', rule_code:'DOC-001', document_id:12, is_effective:true,
                district:'普陀区', snapshot_status:'available'};
const api = async path => {
    calls.push(path);
    if (path === '/api/rectification/tasks/1') {
        return {...item, after_evidence_template:{snapshot_id:324},status_history:[]};
    }
    assert.equal(path, '/api/findings/18/evidence');
    if (!evidence) throw Error('记录已删除');
    return evidence;
};
eval(code);
async function render(path) {
    nodes = {'generic-body':document.createElement(), 'generic-detail-close':document.createElement(),
             'evidence-subtitle':{}, 'evidence-dialog':{showModal() {shown++;}}};
    renderGenericData('任务', [item], path);
    const entity = $('#generic-body').innerHTML.match(/data-entity="(\w+)"/)[1];
    await openGenericRow({dataset:{idx:'0', entity}});
    return $('#generic-detail').children[0];
}
(async () => {
    const route = '/api/rectification/tasks?status=signoff';
    let note = await render(route);
    assert.deepEqual(calls, ['/api/rectification/tasks/1']);
    assert.match(nodes['generic-detail'].innerHTML, /after_evidence_template.*324/);
    assert.match(note.children[0].textContent, /关联问题证据 #18/);
    await note.children[0].click();
    assert.equal(shown,1);
    assert.equal(calls[1],'/api/findings/18/evidence');
    assert.match(nodes['evidence-subtitle'].textContent,/原文/);
    calls = [];
    await render('/api/other');
    assert.deepEqual(calls,[]);
    item.finding_id = null;
    assert.match((await render(route)).textContent, /未关联/);
    assert.deepEqual(calls, ['/api/rectification/tasks/1']);
    item.finding_id = 18;
    for (const invalid of [{...evidence, document_id:13}, {...evidence, rule_code:'PDF-001'},
                           {...evidence, is_effective:false}, null]) {
        evidence = invalid;
        note = await render(route);
        await note.children[0].click();
        assert.match(note.textContent, /关联证据不可用/);
        assert.equal(shown,1);
    }
})().catch(error => {console.error(error); process.exitCode=1;});
"""
    subprocess.run(["node", "-e", node_test, str(script)], check=True, timeout=15)


def test_unscoped_pairs_do_not_impersonate_an_old_scan_or_use_other_document_versions(db):
    old, other = make_job(db), make_job(db)
    doc = seed(db, old)
    peer = seed(db, other, title="仅新期有此文", url=URL + "/second")
    seed(db, other, title="另一期标题", page=4, body=4)
    with db.connect() as c:
        c.execute("""INSERT INTO duplicate_pairs
                     (document_id_a,document_id_b,duplicate_type,human_status,created_at)
                     VALUES(?,?,'DUP-001','human_confirmed','2026-01-01')""", (doc, peer))
        c.execute("""INSERT INTO reconciliation_matches
                     (municipal_document_id,district_document_id,match_status,human_status,created_at)
                     VALUES(?,?,'RECON-001','human_confirmed','2026-01-01')""", (doc, peer))
        obs = c.execute("""INSERT INTO archive_observations(document_id,job_id,observed_at)
                           VALUES(?,?,'2026-01-01')""", (doc, old)).lastrowid
        c.execute("""INSERT INTO archive_findings
                     (document_id,rule_code,first_observation_id,human_status,created_at)
                     VALUES(?,'ARCH-001',?,'human_confirmed','2026-01-01')""", (doc, obs))
    wb = workbook(db, old)
    for name in ("重复数据问题", "双渠道对账差异"):
        header = next(wb[name].values)
        assert wb[name]["C2"].value == "原题"
        assert wb[name]["E2"].value == UNKNOWN
        assert wb[name][2][header.index("是否客户正式问题")].value == "否"
        assert any("全局参考" in str(cell.value) for cell in wb[name][2])
    assert wb["异常归档问题"]["D2"].value == "原题"
    assert wb["异常归档问题"]["L2"].value == "是"
    assert workbook(db, other)["异常归档问题"].max_row == 1


def test_task_occurrence_must_not_mix_current_page_with_issue_snapshot(db):
    job = make_job(db)
    doc = seed(db, job)
    Repository(db).record_scan_item(
        job, PolicyListItem("普陀区", 1, 0, "标题已变", URL, source_site=LABEL),
        document_id=doc, detail_status="checked_complete", header_detected=True,
        page_document_number="普府〔2026〕8号", issuing_agency="另一期机关",
    )
    wb = workbook(db, job)
    assert counts(wb) == (1, 1)
    assert wb["全量明细"]["F2"].value == "原题"
    assert wb["全量明细"]["L2"].value == "普府〔2026〕1号"
    assert wb["全量明细"]["N2"].value == "原机关1"
