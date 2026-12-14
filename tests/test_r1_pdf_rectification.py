"""R1: real isolated SQLite, deliberately interleaved scans, no live services."""

import base64
import io
import json
from types import SimpleNamespace

import pytest

from app.db import Database, utc_now
from app.domain import PolicyRecord, RelatedLink
from app.pdf_service import process_attachment, process_document_pdf
from app.rectification import (
    RectificationTaskInput, create_task, get_status_history, get_task, transition_status,
)
from app.repository import Repository
from app.rules import evaluate_record

URL = "https://example.test/"
PDF = b"%PDF-1.4\nbroken content\n%%EOF"
NUMBER = "普府〔2024〕10号"


@pytest.fixture()
def db(tmp_path):
    db = Database(tmp_path / "r1.db")
    db.initialize()
    return db


def scan(db, slug="a", body=NUMBER, *, check=False, mode="full", kind=None):
    job_id = db.create_job(["普陀区"], mode, {})
    record = PolicyRecord(
        district="普陀区", source_site="putuo", title="政策文件", url=URL + slug,
        body_text=body, page_document_number=NUMBER,
        related_links=[RelatedLink("附件", URL + slug + x) for x in ("1.png", "2.png")],
    )
    findings = evaluate_record(record, [], None) if check else []
    doc_id = Repository(db).save_record(job_id, record, findings)
    db.update_job(job_id, status="completed", coverage_status="complete",
                  completion_kind=kind or mode, finished_at=utc_now())
    with db.connect() as conn:
        sid = conn.execute("SELECT id FROM document_snapshots WHERE job_id=?", (job_id,)).fetchone()[0]
    return {"document_id": doc_id, "job_id": job_id, "snapshot_id": sid}


def _valid_png():
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), "white").save(buf, format="PNG")
    return buf.getvalue()


def attach(db, scope, filename="a1.png", payload=None, attachment_id=None):
    return process_attachment(
        db, **scope, attachment_id=attachment_id, url=URL + filename,
        filename=filename, expected_kind="image", payload=payload,
        fetch_error="HTTP 404" if payload is None else "",
    )


def pdf(db, scope):
    return process_document_pdf(db, **scope, pdf_payload=PDF, run_ocr=False, run_compare=False)


def rows(db, sql, *args):
    with db.connect() as conn:
        return [dict(r) for r in conn.execute(sql, args)]


def test_interleaved_tasks_replay_and_distinct_attachments(db):
    a, b = scan(db), scan(db, "b")
    first = attach(db, a)
    second = attach(db, a, "a2.png")
    assert first.attachment_id != second.attachment_id
    assert attach(db, a, attachment_id=first.attachment_id) == first
    assert pdf(db, a).findings_generated == 1
    assert pdf(db, a).findings_generated == 0
    result = rows(db, "SELECT * FROM rule_findings ORDER BY id")
    assert [f["rule_code"] for f in result] == ["ATT-001", "ATT-001", "PDF-001"]
    assert len({f["stable_key"] for f in result}) == 3
    for f in result:
        assert (f["job_id"], f["document_id"]) == (a["job_id"], a["document_id"])
        assert (f["machine_status"], f["human_status"], f["review_status"]) == (
            "suspected", "unreviewed", "pending",
        )
        assert json.loads(f["evidence_json"])[0]["snapshot_id"] == a["snapshot_id"]
    assert len(rows(db, "SELECT * FROM finding_evidence")) == 3
    assert len(rows(db, "SELECT * FROM finding_snapshots")) == 3
    assert len(rows(db, "SELECT * FROM m3_scoped_checks")) == 3
    assert db.get_job(a["job_id"])["finding_count"] == 3
    assert db.get_job(b["job_id"])["finding_count"] == 0
    assert db.get_job(a["job_id"])["formal_finding_count"] == 0
    success = attach(db, a, payload=_valid_png())
    assert success.attachment_id == first.attachment_id
    assert db.get_job(a["job_id"])["finding_count"] == 2
    assert rows(db, "SELECT id FROM rule_findings WHERE is_current=0") == [{"id": result[0]["id"]}]


def test_independent_analysis_has_no_scan_counts(db):
    a, b = scan(db), scan(db, "b")
    standalone = {"document_id": a["document_id"]}
    assert attach(db, standalone).job_id is None
    result = pdf(db, standalone)
    assert result.findings_generated == 0 and result.rule_codes == ["PDF-001"]
    assert not rows(db, "SELECT * FROM rule_findings")
    assert not rows(db, "SELECT * FROM m3_scoped_checks")
    assert all(db.get_job(s["job_id"])["finding_count"] == 0 for s in (a, b))


def test_mismatched_and_deleted_scopes_are_atomic(db):
    a, b = scan(db), scan(db, "b")
    existing = attach(db, b, "b1.png")
    for field in a:
        mismatched = {**a, field: b[field]}
        for process in (pdf, attach):
            with pytest.raises(ValueError):
                process(db, mismatched)
    for field in ("job_id", "snapshot_id"):
        for process in (pdf, attach):
            with pytest.raises(ValueError):
                process(db, {**a, field: None})
    with pytest.raises(ValueError):
        attach(db, a, attachment_id=existing.attachment_id)
    with pytest.raises(ValueError):
        attach(db, a, "b1.png")
    db.delete_job(a["job_id"], "admin")
    for process in (pdf, attach):
        with pytest.raises(ValueError):
            process(db, a)
    assert len(rows(db, "SELECT * FROM rule_findings")) == 1
    assert len(rows(db, "SELECT * FROM attachment_records")) == 1
    assert not rows(db, "SELECT * FROM policy_documents WHERE pdf_hash<>''")


def test_late_response_does_not_replace_newer_document_projection(db):
    a, b = scan(db), scan(db, body="新正文")
    assert a["document_id"] == b["document_id"]
    success = attach(db, b, payload=_valid_png())
    attach(db, a, attachment_id=success.attachment_id)
    pdf(db, a)
    assert rows(db, "SELECT status FROM attachment_records") == [{"status": "ok"}]
    assert not rows(db, "SELECT * FROM policy_documents WHERE pdf_hash<>''")
    assert db.get_job(b["job_id"])["finding_count"] == 0
    assert db.get_job(a["job_id"])["finding_count"] == 2


def rechecking(db, a, code="DOC-001", finding=None):
    task = create_task(db, RectificationTaskInput(
        document_id=a["document_id"], finding_id=finding, rule_code=code,
        responsible_unit="政策处", deadline="2030-01-01",
    )).task_id
    for status in ("assigned", "notified", "feedback_uploaded", "rechecking"):
        transition_status(db, task, status, actor="worker")
    return task


def approval(db, task, evidence):
    return transition_status(db, task, "passed", actor="reviewer", reason="已核对复查原文",
                             after_evidence=evidence)


def test_missing_placeholder_unrelated_or_stale_proof_cannot_pass(db):
    old = scan(db, body="普府〔2024〕12号", check=True)
    finding = rows(db, "SELECT id FROM rule_findings WHERE rule_code='DOC-001'")[0]["id"]
    other = scan(db, "b")
    with pytest.raises(ValueError):
        rechecking(db, other, finding=finding)
    with pytest.raises(ValueError):
        rechecking(db, old, "DATE-001", finding)
    task = rechecking(db, old, finding=finding)
    assert get_task(db, task)["after_evidence_template"] is None
    scan(db, body="", check=True)
    assert get_task(db, task)["after_evidence_template"] is None
    fresh = scan(db, check=True)
    candidate = get_task(db, task)["after_evidence_template"]
    proof = {**candidate, "excerpt": NUMBER}
    assert proof["snapshot_id"] == fresh["snapshot_id"]
    before = get_status_history(db, task)
    for item in (None, {}, {"type": "screenshot", "url": URL}, {"file": "evidence.pdf"},
                 {**proof, "excerpt": "号"}, {**proof, "excerpt": "不存在的原文"}, {**proof, "snapshot_id": old["snapshot_id"]},
                 {**proof, "task_id": task + 1}, {**proof, "finding_id": finding + 1},
                 {**proof, "document_id": other["document_id"]}, {**proof, "rule_code": "DATE-001"}):
        with pytest.raises(ValueError, match="RECT-003"):
            approval(db, task, [item] if item is not None else [])
    assert get_task(db, task)["status"] == "rechecking"
    assert get_status_history(db, task) == before
    assert rows(db, "SELECT rectification_status FROM policy_documents WHERE id=?", old["document_id"])[0][
        "rectification_status"] == "in_progress"
    approval(db, task, [proof])
    assert json.loads(get_status_history(db, task)[-1]["evidence_json"])["verified_after"] == [proof]
    db.delete_job(fresh["job_id"], "admin")
    with pytest.raises(ValueError, match="RECT-003"):
        transition_status(db, task, "signoff", actor="admin")
    assert get_task(db, task)["closed_at"] is None
    transition_status(db, task, "rechecking", actor="reviewer")
    scan(db, check=True)
    proof = {**get_task(db, task)["after_evidence_template"], "excerpt": NUMBER}
    approval(db, task, [proof])
    transition_status(db, task, "signoff", actor="admin")
    transition_status(db, task, "reopened", actor="admin")
    for status in ("assigned", "notified", "feedback_uploaded", "rechecking"):
        transition_status(db, task, status, actor="worker")
    with pytest.raises(ValueError, match="RECT-003"):
        approval(db, task, [proof])


def test_post_attachment_proof_must_be_same_item_not_sibling(db):
    a = scan(db)
    first = attach(db, a)
    second = attach(db, a, "a2.png")
    findings = rows(db, "SELECT id FROM rule_findings ORDER BY id")
    task = rechecking(db, a, "ATT-001", findings[0]["id"])
    sibling = rechecking(db, a, "ATT-001", findings[1]["id"])
    fresh = scan(db)
    data = _valid_png()
    attach(db, fresh, "a2.png", data, second.attachment_id)
    assert get_task(db, task)["after_evidence_template"] is None
    attach(db, fresh, "a1.png", data, first.attachment_id)
    proof = get_task(db, task)["after_evidence_template"]
    assert proof["object_key"] == f"att:{first.attachment_id}"
    approval(db, task, [proof])
    transition_status(db, task, "signoff", actor="admin")
    assert get_task(db, sibling)["status"] == "rechecking"
    assert rows(db, "SELECT rectification_status FROM policy_documents")[0]["rectification_status"] == "in_progress"


@pytest.mark.asyncio
async def test_route_bindings_actor_and_refusal(db, monkeypatch):
    from fastapi import HTTPException
    from app import main

    a, b = scan(db), scan(db, "b")
    monkeypatch.setattr(main, "db", db)
    events = []
    args = dict(request=SimpleNamespace(client=None, headers={}), user=SimpleNamespace(username="worker"),
                auth=SimpleNamespace(audit=lambda **event: events.append(event)))
    request = main.AttachmentProcessRequest(
        job_id=a["job_id"], snapshot_id=a["snapshot_id"], url=URL + "a1.png", filename="a1.png",
    )
    result = await main.attachment_process_endpoint(a["document_id"], request, **args)
    assert result["job_id"] == a["job_id"] and result["attachment_id"]
    pdf_request = main.PdfProcessRequest(
        job_id=a["job_id"], snapshot_id=a["snapshot_id"],
        pdf_payload_b64=base64.b64encode(PDF).decode(), run_ocr=False,
    )
    parsed = await main.pdf_process_endpoint(a["document_id"], pdf_request, **args)
    assert (parsed["job_id"], parsed["snapshot_id"]) == (a["job_id"], a["snapshot_id"])
    with pytest.raises(HTTPException) as exc:
        await main.pdf_process_endpoint(b["document_id"], pdf_request, **args)
    assert exc.value.status_code == 400
    with pytest.raises(HTTPException) as exc:
        await main.attachment_process_endpoint(b["document_id"], request, **args)
    assert exc.value.status_code == 400
    task = rechecking(db, a)
    payload = main.RectificationTransitionRequest(to_status="passed", actor="ignored")
    with pytest.raises(HTTPException) as exc:
        await main.transition_rectification_task_endpoint(task, payload, **args)
    assert exc.value.status_code == 400
    payload = main.RectificationTransitionRequest(to_status="failed", actor="ignored")
    await main.transition_rectification_task_endpoint(task, payload, **args)
    assert get_status_history(db, task)[-1]["actor"] == "worker"


def test_deleted_while_parsing_must_not_publish(db, monkeypatch):
    a = scan(db)

    def remove_job(_):
        db.delete_job(a["job_id"], "admin")
        return "corrupted"

    monkeypatch.setattr("app.pdf_service.detect_pdf_integrity", remove_job)
    with pytest.raises(ValueError):
        pdf(db, a)
    assert not rows(db, "SELECT * FROM policy_documents WHERE pdf_hash<>''")
    assert not rows(db, "SELECT * FROM rule_findings")


def test_legacy_passed_without_proof_cannot_signoff_or_change_history(db):
    a = scan(db)
    task = rechecking(db, a)
    with db.connect() as conn:
        conn.execute("UPDATE rectification_tasks SET status='passed' WHERE id=?", (task,))
    history = get_status_history(db, task)
    with pytest.raises(ValueError, match="RECT-003"):
        transition_status(db, task, "signoff", actor="admin", reason="未提供凭证")
    assert get_status_history(db, task) == history
    assert get_task(db, task)["closed_at"] is None
    transition_status(db, task, "rechecking", actor="admin")
    current = scan(db, check=True)
    with db.connect() as conn:
        conn.execute("UPDATE document_snapshots SET source_snapshot_id=? WHERE id=?",
                     (a["snapshot_id"], current["snapshot_id"]))
    assert get_task(db, task)["after_evidence_template"] is None


def linked_recheck(db):
    old = scan(db, body="普府〔2024〕12号", check=True)
    fid = rows(db, "SELECT id FROM rule_findings WHERE rule_code='DOC-001'")[0]["id"]
    return rechecking(db, old, finding=fid)


@pytest.mark.parametrize("change", [
    {"status": status} for status in (
        "pending", "running", "paused", "cooling", "stopped", "cancelled", "failed", "partial",
    )
] + [
    {"coverage_status": "partial"}, {"coverage_status": "not_started"},
    {"completion_kind": "limit"}, {"completion_kind": "incremental"},
    {"finished_at": None},
])
def test_incomplete_or_failed_recheck_never_supplies_proof(db, change):
    task = linked_recheck(db)
    scan(db, check=True)  # Older green result must not be used to mask the latest failure.
    latest = scan(db, check=True)
    template = get_task(db, task)["after_evidence_template"]
    assert template["observation"] == "pass"
    before = get_status_history(db, task)
    db.update_job(latest["job_id"], **change)
    assert get_task(db, task)["after_evidence_template"] is None
    with pytest.raises(ValueError, match="RECT-003"):
        approval(db, task, [{**template, "excerpt": NUMBER}])
    assert get_status_history(db, task) == before
    assert get_task(db, task)["status"] == "rechecking"


@pytest.mark.parametrize("mode,kind", [
    ("full", "full"), ("full", "full_reconcile"), ("incremental", "incremental"),
])
def test_real_recheck_completed_then_revalidate_at_signoff(db, mode, kind):
    task = linked_recheck(db)
    latest = scan(db, check=True, mode=mode, kind=kind)
    template = get_task(db, task)["after_evidence_template"]
    approval(db, task, [{**template, "excerpt": NUMBER}])
    db.update_job(latest["job_id"], status="failed")
    with pytest.raises(ValueError, match="RECT-003"):
        transition_status(db, task, "signoff", actor="admin")
    assert get_task(db, task)["status"] == "passed"
    db.update_job(latest["job_id"], status="completed")
    transition_status(db, task, "signoff", actor="admin")
    assert get_task(db, task)["status"] == "signoff"


@pytest.mark.parametrize("field,value", [
    ("rule_version", "0.9.0"), ("snapshot_hash", ""), ("snapshot_hash", "bad-hash"),
    ("site_scope", "wrong"), ("observed_at", "2014-01-01T00:00:00Z"),
    ("outcome", "insufficient"), ("outcome", "not_run"), ("outcome", "collection_error"),
    ("outcome", "not_applicable"),
])
def test_mismatched_or_insufficient_observation_cannot_close(db, field, value):
    task = linked_recheck(db)
    fresh = scan(db, check=True)
    template = get_task(db, task)["after_evidence_template"]
    with db.connect() as conn:
        conn.execute(f"UPDATE rule_observations SET {field}=? WHERE job_id=? AND rule_code='DOC-001'",
                     (value, fresh["job_id"]))
    with pytest.raises(ValueError, match="RECT-003"):
        approval(db, task, [{**template, "excerpt": NUMBER}])
    assert get_task(db, task)["status"] == "rechecking"


def _issuer_scan(db, code, *, before=False, machine_issue=False):
    from app.domain import Finding

    job = db.create_job(["普陀区"], "full", {})
    record = PolicyRecord(
        district="普陀区", source_site="putuo", title="测试文件", url=URL + "issuer",
        issuing_agency="原机关" if before else "新机关",
    )
    findings = [Finding(code, "机关", "high", "pending", "机关不匹配")] if machine_issue else []
    did = Repository(db).save_record(job, record, findings)
    db.update_job(job, status="completed", coverage_status="complete",
                  completion_kind="full", finished_at=utc_now())
    return {"document_id": did, "job_id": job}


@pytest.mark.parametrize("code", ["ORG-001", "AGENCY-001"])
@pytest.mark.parametrize("missing", [True, False])
def test_linked_issuer_not_run_or_missing_never_becomes_manual(db, code, missing):
    old = _issuer_scan(db, code, before=True, machine_issue=True)
    fid = rows(db, "SELECT id FROM rule_findings WHERE rule_code=?", code)[0]["id"]
    linked = rechecking(db, old, code, fid)
    unlinked = rechecking(db, old, code)
    latest = _issuer_scan(db, code)
    with db.connect() as conn:
        if missing:
            conn.execute("DELETE FROM rule_observations WHERE job_id=? AND rule_code=?",
                         (latest["job_id"], code))
        sid = conn.execute("SELECT id FROM document_snapshots WHERE job_id=?", (latest["job_id"],)).fetchone()[0]
    for task, finding in ((linked, fid), (unlinked, None)):
        assert get_task(db, task)["after_evidence_template"] is None
        supplied = {"task_id": task, "finding_id": finding, "document_id": old["document_id"],
                    "snapshot_id": sid, "rule_code": code, "verification_mode": "manual_issuer",
                    "excerpt": "新机关"}
        with pytest.raises(ValueError, match="RECT-003"):
            approval(db, task, [supplied])
        assert get_task(db, task)["status"] == "rechecking"


def test_genuine_manual_issuer_requires_explicit_mode_full_excerpt_and_justification(db):
    old = _issuer_scan(db, "ORG-001", before=True)
    task = rechecking(db, old, "ORG-001")
    assert get_task(db, task)["after_evidence_template"] is None
    _issuer_scan(db, "ORG-001")
    template = get_task(db, task)["after_evidence_template"]
    assert template["verification_mode"] == "manual_issuer" and template["observation"] == "not_run"
    proof = {**template, "excerpt": "新机关"}
    for bad in ({k: v for k, v in proof.items() if k != "verification_mode"},
                {**proof, "excerpt": "原机关"}, {**proof, "excerpt": "新"}):
        with pytest.raises(ValueError, match="RECT-003"):
            approval(db, task, [bad])
    with pytest.raises(ValueError, match="核验依据"):
        transition_status(db, task, "passed", after_evidence=[proof], actor="reviewer")
    transition_status(db, task, "passed", after_evidence=[proof], actor="reviewer", reason="核对页面所列发文机关")
    transition_status(db, task, "signoff", actor="admin")
    assert get_task(db, task)["status"] == "signoff"
    assert json.loads(get_status_history(db, task)[-1]["evidence_json"])["verified_after"] == [proof]


@pytest.mark.parametrize("invalidate", ["reopened", "deleted", "invalid_check", "failed", "recurrence"])
def test_signed_specialist_filters_only_exact_original_and_reopens(db, invalidate):
    from app.findings_model import OPEN_PROBLEM_RULE

    old = scan(db)
    first = attach(db, old)
    attach(db, old, "a2.png")
    pdf(db, old)
    ids = [r["id"] for r in rows(db, "SELECT id FROM rule_findings ORDER BY id")]
    task = rechecking(db, old, "ATT-001", ids[0])
    fresh = scan(db)
    data = _valid_png()
    attach(db, fresh, payload=data, attachment_id=first.attachment_id)
    template = get_task(db, task)["after_evidence_template"]

    def globally_open():
        return [r["id"] for r in rows(
            db, f"SELECT f.id FROM rule_findings f WHERE {OPEN_PROBLEM_RULE} ORDER BY f.id",
        )]

    approval(db, task, [template])
    assert globally_open() == ids
    transition_status(db, task, "signoff", actor="admin")
    assert globally_open() == ids[1:]  # second URL and the PDF remain separate
    assert db.get_job(old["job_id"])["finding_count"] == 3
    assert not rows(db, "SELECT id FROM rule_findings WHERE is_current=0")
    if invalidate == "reopened":
        transition_status(db, task, "reopened", actor="admin")
    elif invalidate == "deleted":
        db.delete_job(fresh["job_id"], "admin")
    elif invalidate == "invalid_check":
        with db.connect() as conn:
            conn.execute("UPDATE m3_scoped_checks SET content_hash='changed' WHERE job_id=?",
                         (fresh["job_id"],))
    elif invalidate == "failed":
        db.update_job(fresh["job_id"], status="failed")
    else:
        later = scan(db)
        attach(db, later, attachment_id=first.attachment_id)
        assert globally_open() == [*ids[1:], ids[-1] + 1]
        return
    assert globally_open() == ids


def test_changed_snapshot_after_rule_pass_does_not_become_proof(db):
    task = linked_recheck(db)
    fresh = scan(db, check=True)
    with db.connect() as conn:
        conn.execute("UPDATE document_snapshots SET raw_json=json_set(raw_json, '$.body_text', '已变更') WHERE id=?",
                     (fresh["snapshot_id"],))
    assert get_task(db, task)["after_evidence_template"] is None


def test_signed_pdf_keeps_other_rules_and_reopens_on_lost_evidence(db, monkeypatch):
    from app.findings_model import OPEN_PROBLEM_RULE
    from app.pdf import PdfExtractionResult

    old = scan(db)
    pdf(db, old)
    attach(db, old)
    fid = rows(db, "SELECT id FROM rule_findings WHERE rule_code='PDF-001'")[0]["id"]
    task = rechecking(db, old, "PDF-001", fid)
    fresh = scan(db)
    with monkeypatch.context() as patch:
        patch.setattr("app.pdf_service.detect_pdf_integrity", lambda _: "ok")
        patch.setattr("app.pdf_service.extract_pdf_text",
                      lambda _: PdfExtractionResult([], 1, "有效的正文", {}))
        process_document_pdf(db, **fresh, pdf_payload=b"updated", run_compare=False, run_ocr=False)
    approval(db, task, [get_task(db, task)["after_evidence_template"]])
    transition_status(db, task, "signoff", actor="admin")
    query = f"SELECT f.rule_code FROM rule_findings f WHERE {OPEN_PROBLEM_RULE} ORDER BY f.id"
    assert rows(db, query) == [{"rule_code": "ATT-001"}]
    pdf(db, fresh)
    assert rows(db, query) == [{"rule_code": "ATT-001"}, {"rule_code": "PDF-001"}]


def test_narrowing_legacy_attachment_proof_preserves_only_same_signed_bytes(db):
    from app.findings_model import OPEN_PROBLEM_RULE

    old = scan(db)
    attachment = attach(db, old)
    finding_id = rows(db, "SELECT id FROM rule_findings")[0]["id"]
    task = rechecking(db, old, "ATT-001", finding_id)
    fresh = scan(db)
    data = _valid_png()
    attach(db, fresh, payload=data, attachment_id=attachment.attachment_id)
    with db.connect() as conn:
        # A previous M3 release populated all three codes from a matching header.
        conn.execute("UPDATE m3_scoped_checks SET rule_codes_json=? WHERE job_id=?",
                     (json.dumps(["ATT-001", "ATT-002", "ATT-003"]), fresh["job_id"]))
    original = get_task(db, task)["after_evidence_template"]
    approval(db, task, [original])
    transition_status(db, task, "signoff", actor="admin")
    query = f"SELECT f.id FROM rule_findings f WHERE {OPEN_PROBLEM_RULE}"
    assert not rows(db, query)
    attach(db, fresh, payload=data, attachment_id=attachment.attachment_id)
    check = rows(db, "SELECT * FROM m3_scoped_checks WHERE job_id=?", fresh["job_id"])[0]
    assert check["checked_at"] == original["checked_at"]
    assert json.loads(check["rule_codes_json"]) == ["ATT-001", "ATT-002"]
    assert not rows(db, query)
    result = attach(db, fresh, payload=data[:8], attachment_id=attachment.attachment_id)
    assert result.status == "review_required"
    assert rows(db, query) == [{"id": finding_id}]
