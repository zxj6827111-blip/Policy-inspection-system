"""Read-only presentation of historic manual-review flags; no reclassification."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from app import exporter, main
from app.db import Database
from app.domain import PolicyRecord
from app.repository import Repository
from app.review_batch import batch_review
from app.rules import WorkdayCalendar, evaluate_record


@pytest.fixture
def case(tmp_path, monkeypatch):
    db = Database(tmp_path / "legacy.db")
    db.initialize()
    monkeypatch.setattr(main, "db", db)
    monkeypatch.setattr(main.app.state, "db", db, raising=False)
    monkeypatch.setattr(exporter, "EXPORT_DIR", tmp_path)
    return db, TestClient(main.app)


def scan(db):
    job = db.create_job(["Synthetic"], "full", {})
    record = PolicyRecord(
        "Synthetic", "旧页面", "https://example.invalid/old", source_site="A",
        page_document_number="沪测〔2024〕1号", body_text="沪测〔2024〕2号", header_detected=True,
    )
    Repository(db).save_record(job, record, evaluate_record(record, [], WorkdayCalendar()))
    with db.connect() as c:
        fid = c.execute("SELECT id FROM rule_findings WHERE job_id=?", (job,)).fetchone()[0]
    return job, fid


def human_cell(db, job):
    return load_workbook(exporter.export_job(db, job))["文号与机构问题"]["R2"].value


def confirm(db, fid):
    result = batch_review(db, finding_ids=[fid], decision="human_confirmed", reviewer_id=23,
                          reviewer_username="审核员", note="已核对原文")
    assert result.updated == 1


@pytest.mark.parametrize("proof", ["missing", "legacy", "named"])
def test_legacy_read_only_distinguishes_flag_old_record_and_named_event(case, proof):
    db, client = case
    job, fid = scan(db)
    # Old ca255a83 stored this flag on retry even without any review.
    with db.connect() as c:
        c.execute("""UPDATE rule_findings SET human_status='human_confirmed',
                     evidence_fingerprint='' WHERE id=?""", (fid,))
        if proof == "legacy":
            c.execute("""INSERT INTO review_decisions(finding_id,decision,note,reviewed_at)
                         VALUES(?,'confirmed','旧系统裁定','2026-01-01')""", (fid,))
    if proof == "named":
        confirm(db, fid)
    with db.connect() as c:
        before = [tuple(r) for r in c.execute("SELECT * FROM rule_findings")]
    ev = client.get(f"/api/findings/{fid}/evidence").json()
    assert ev["human_status"] == "human_confirmed" and ev["is_customer_formal"]
    assert ev["review_provenance"] == {
        "missing": "unverified", "legacy": "legacy_record", "named": "direct",
    }[proof]
    label = {"missing": "历史标记·无法核实", "legacy": "历史裁定记录", "named": "有人工裁定"}[proof]
    assert label in ev["human_status_label"]
    assert label in human_cell(db, job)
    assert label in client.get(f"/api/jobs/{job}/findings").json()[0]["human_status_label"]
    queue = client.get(f"/api/jobs/{job}/review-queue?review_status=all").json()
    assert label in queue["items"][0]["human_status_label"]
    for counts in (
        client.get(f"/api/jobs/{job}").json(), client.get(f"/api/jobs/{job}/counts").json()["counts"],
        client.get("/api/jobs").json()[0], client.get("/api/overview").json()["jobs"][0],
    ):
        assert counts["formal_finding_count"] == counts["human_confirmed_count"] == 1
        assert counts["verified_human_confirmed_count"] == int(proof == "named")
        assert counts["unverified_human_confirmed_count"] == int(proof == "missing")
        assert counts["legacy_record_human_confirmed_count"] == int(proof == "legacy")
    with db.connect() as c:
        assert [tuple(r) for r in c.execute("SELECT * FROM rule_findings")] == before
        assert c.execute("SELECT COUNT(*) FROM finding_reviews").fetchone()[0] == int(proof == "named")


def test_machine_result_is_not_manual_inheritance_requires_the_same_proof(case):
    db, client = case
    first, fid = scan(db)
    counts = client.get(f"/api/jobs/{first}").json()
    assert counts["formal_finding_count"] == 1 and counts["verified_human_confirmed_count"] == 0
    assert human_cell(db, first) == "unreviewed"
    confirm(db, fid)
    second, copied = scan(db)
    ev = client.get(f"/api/findings/{copied}/evidence").json()
    assert ev["review_provenance"] == "inherited"
    assert ev["verified_review_event_id"] == ev["review_origin_event_id"]
    assert "同证据继承裁定" in human_cell(db, second)
    with db.connect() as c:
        c.execute("UPDATE rule_findings SET evidence_fingerprint='unrelated' WHERE id=?", (copied,))
    assert "无法核实" in human_cell(db, second)
    assert client.get(f"/api/jobs/{second}").json()["verified_human_confirmed_count"] == 0
