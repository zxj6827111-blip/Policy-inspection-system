"""Offline real SQLite regression: trusted outcomes, lineage, and policy gating."""

from __future__ import annotations

from datetime import date

import pytest

from app.db import Database, utc_now
from app.domain import Finding, PolicyListItem, PolicyRecord
from app.findings_model import EFFECTIVE_FINDING_SQL, OPEN_PROBLEM_RULE, is_effective_finding
from app.jobs import JobManager
from app.repository import Repository
from app.review_batch import batch_review, cluster_findings
from app.review_dual import assign_dual_review, submit_dual_review
from app.rule_degradation import evaluate_rule_degradation
from app.rule_effect import compute_rule_effectiveness, snapshot_rule_effectiveness
from app.rules import WorkdayCalendar, evaluate_record


@pytest.fixture
def db(tmp_path):
    db = Database(tmp_path / "trust.db")
    db.initialize()
    return db


def job(db, base=None):
    return db.create_job(["测试区"], "incremental" if base else "full", {}, baseline_job_id=base)


def finish(db, jid):
    db.update_job(jid, status="completed", coverage_status="complete",
                  completion_kind=db.get_job(jid)["mode"], finished_at=utc_now())


def rows(db, sql="SELECT * FROM rule_findings", *params):
    with db.connect() as conn:
        return [dict(row) for row in conn.execute(sql, params)]


def doc(key="x", body="沪测〔2024〕2号", site="站点甲"):
    return PolicyRecord(
        "测试区", "测试文件", f"https://example.invalid/{key}", source_site=site,
        page_document_number="沪测〔2024〕1号", body_text=body, header_detected=True,
    )


def put(db, jid, record):
    return Repository(db).save_record(jid, record, evaluate_record(record, [], WorkdayCalendar()))


def review(db, ids, human):
    return batch_review(db, finding_ids=ids, decision=human, reviewer_id=17, reviewer_username="测试")


def active(db):
    return rows(db, f"SELECT f.* FROM rule_findings f WHERE {EFFECTIVE_FINDING_SQL}")


def ledger(db):
    return rows(db, f"SELECT f.* FROM rule_findings f WHERE {OPEN_PROBLEM_RULE}")


def test_machine_retries_are_idempotent_and_never_review(db):
    jid, repo = job(db), Repository(db)
    for i in range(6):
        did = put(db, jid, doc())
    assert len(rows(db)) == 1
    assert db.get_job(jid)["human_confirmed_count"] == 0
    assert db.get_job(jid)["formal_finding_count"] == 1
    assert rows(db, "SELECT * FROM finding_reviews") == rows(db, "SELECT * FROM review_decisions") == []
    assert is_effective_finding({"is_current": None})
    assert not is_effective_finding({"is_current": 0})
    assert not is_effective_finding({"is_current": "0"})
    nxt = job(db, jid)
    assert len(repo.copy_baseline_findings(jid, nxt, did)) == 1
    assert repo.copy_baseline_findings(jid, nxt, did) == []
    assert len(active(db)) == 2 and len(ledger(db)) == 1
    assert db.get_job(nxt)["finding_count"] == 1
    assert rows(db, "SELECT source_snapshot_id FROM document_snapshots WHERE job_id=?", nxt)[0]["source_snapshot_id"]
    assert rows(db, "SELECT * FROM rule_observations WHERE job_id=? AND outcome='pass'", nxt) == []
    assert repo.reconcile_rectifications(nxt, did)["closed"] == 0


def test_same_job_superseded_cannot_reappear(db):
    jid, repo = job(db), Repository(db)
    did = put(db, jid, doc())
    put(db, jid, doc(body="沪测〔2024〕1号"))
    assert len(rows(db)) == 1 and rows(db)[0]["is_current"] == 0
    assert db.get_job(jid)["finding_count"] == 0
    assert review(db, [1], "human_confirmed").skipped == 1
    assert cluster_findings(db, job_id=jid) == {}
    nxt = job(db, jid)
    assert not repo.copy_baseline_findings(jid, nxt, did)
    assert not active(db) and not ledger(db)


def test_history_changes_never_mint_reviews(db):
    j1 = job(db)
    put(db, j1, doc())
    review(db, [1], "human_dismissed")
    assert db.get_job(j1)["formal_finding_count"] == 0
    j2 = job(db, j1)
    put(db, j2, doc())
    new = ledger(db)[0]
    assert (new["human_status"], new["review_origin_id"], new["review_origin_event_id"]) == (
        "human_dismissed", 1, 1,
    )
    assert len(rows(db, "SELECT * FROM finding_reviews")) == 1
    assert len(rows(db, "SELECT * FROM review_decisions")) == 1
    assert compute_rule_effectiveness(db)[0]["reviewed_count"] == 1
    assert db.get_job(j2)["formal_finding_count"] == 0
    j3 = job(db)
    for i in range(3):
        put(db, j3, doc(body="沪测〔2024〕3号"))
    row = ledger(db)[0]
    assert row["manual_recheck"] and row["human_status"] == "unreviewed" and not row["review_origin_id"]
    assert db.get_job(j3)["formal_finding_count"] == 0
    review(db, [row["id"]], "human_confirmed")
    assert db.get_job(j3)["human_confirmed_count"] == db.get_job(j3)["formal_finding_count"] == 1
    assert ledger(db)[0]["review_origin_id"] is None


@pytest.mark.parametrize("kind", ["insufficient", "not_run", "other_site", "multiple", "collection_error"])
def test_missing_evidence_not_pass_or_closure(db, kind):
    repo = Repository(db)
    a, b = job(db), job(db)
    did = put(db, a, doc())
    if kind == "not_run":
        repo.save_record(b, doc(body="沪测〔2024〕1号"), [])
    elif kind == "other_site":
        put(db, b, doc(body="沪测〔2024〕1号", site="站点乙"))
    elif kind == "multiple":
        put(db, b, doc(body="沪测〔2024〕1号\n沪测〔2024〕2号"))
    elif kind == "collection_error":
        repo.note_unavailable(b, did, "collection_error")
    else:
        put(db, b, doc(body=""))
    assert ledger(db)[0]["job_id"] == a
    assert repo.reconcile_rectifications(b, did)["closed"] == 0
    assert not rows(db, "SELECT * FROM finding_transitions")
    if kind in {"insufficient", "not_run", "collection_error"}:
        assert rows(db, "SELECT outcome FROM rule_observations WHERE job_id=? AND rule_code='DOC-001'", b) == [
            {"outcome": kind},
        ]


def test_full_then_full_exactly_one_close_and_return(db):
    a = job(db)
    did = put(db, a, doc())
    for _ in range(2):
        b = job(db)
        put(db, b, doc(body="沪测〔2024〕1号"))
        finish(db, b)
        assert Repository(db).reconcile_rectifications(b, did)["closed"] == 0
    assert len(rows(db, "SELECT * FROM finding_transitions")) == 1
    assert not ledger(db) and active(db)[0]["job_id"] == a
    c = job(db)
    put(db, c, doc())
    assert ledger(db)[0]["job_id"] == c
    put(db, job(db), doc(body="沪测〔2024〕1号"))
    assert len(rows(db, "SELECT * FROM finding_transitions")) == 2


def test_deleted_job_is_not_latest_or_closer(db):
    a, b, c = job(db), job(db), job(db)
    put(db, a, doc())
    put(db, b, doc())
    db.update_job(b, status="completed")
    db.delete_job(b, "tester")
    assert ledger(db)[0]["job_id"] == a
    assert review(db, [2], "human_confirmed").skipped == 1
    put(db, c, doc(body="沪测〔2024〕1号"))
    finish(db, c)
    assert ledger(db) == []
    db.update_job(c, status="completed")
    db.delete_job(c, "tester")
    assert ledger(db)[0]["job_id"] == a


def test_date_order_does_not_close_unchecked_timeliness(db):
    a, b = job(db), job(db)
    record = doc(body="")
    record.authored_date, record.published_date = date(2024, 2, 1), date(2024, 6, 1)
    put(db, a, record)
    record.published_date = date(2024, 1, 1)
    put(db, b, record)
    assert {r["rule_code"] for r in ledger(db)} == {"DATE-001", "DATE-002"}


def test_multiple_attachment_objects_survive_reuse(db):
    a, repo = job(db), Repository(db)
    attachments = [Finding("ATT-001", "附件", "high", "pending", "附件缺失", page_value=url)
                   for url in ("a.pdf", "b.pdf")]
    did = repo.save_record(a, doc(), [*attachments, attachments[0]])
    assert len(ledger(db)) == 2
    b = job(db, a)
    for i in range(2):
        repo.copy_baseline_findings(a, b, did)
    assert len(ledger(db)) == 2 and len(active(db)) == 4
    assert db.get_job(b)["finding_count"] == 2


@pytest.mark.parametrize("original_auto", [0, 1])
def test_actual_verdict_threshold_policy_and_authorized_restore(db, original_auto):
    a = job(db)
    with db.connect() as conn:
        conn.execute("UPDATE rule_versions SET auto_confirm_allowed=? WHERE rule_id='DOC-001'", (original_auto,))
    for i in range(10):
        put(db, a, doc(i))
    ids = [r["id"] for r in active(db)]
    review(db, ids, "needs_more_evidence")
    stat = compute_rule_effectiveness(db, job_id=a)[0]
    assert stat["reviewed_count"] == 0 and stat["precision"] is None and stat["needs_more_count"] == 10
    assert evaluate_rule_degradation(db, job_id=a)["degraded"] == 0
    review(db, ids, "human_dismissed")
    assert evaluate_rule_degradation(db, job_id=a)["degraded"] == 1
    b = job(db)
    put(db, b, doc("blocked"))
    assert db.get_job(b)["formal_finding_count"] == 0
    row = rows(db, "SELECT * FROM rule_findings WHERE job_id=?", b)[0]
    assert row["machine_status"] == "suspected" and row["review_status"] == "pending"
    review(db, [row["id"]], "human_confirmed")
    assert db.get_job(b)["formal_finding_count"] == 1
    review(db, ids, "human_confirmed")
    assert evaluate_rule_degradation(db, job_id=a)["restored"] == 1
    db.initialize()
    rv = rows(db, "SELECT * FROM rule_versions WHERE rule_id='DOC-001'")[0]
    assert (rv["auto_confirm_allowed"], rv["allow_customer_output"], rv["degraded"]) == (original_auto, 1, 0)


def test_site_version_and_pending_dual_review_not_pooled(db):
    a = job(db)
    for site in ("站点甲", "站点乙"):
        for i in range(8):
            put(db, a, doc(f"{site}-{i}", site=site))
    ids = [r["id"] for r in active(db)]
    review(db, ids[1:], "human_dismissed")
    assign_dual_review(db, finding_ids=[ids[0]], first_reviewer_id=1, first_reviewer_username="a",
                       second_reviewer_id=2, second_reviewer_username="b")
    submit_dual_review(db, finding_id=ids[0], reviewer_id=1, reviewer_username="a", round_num=1,
                       decision="human_dismissed")
    assert sorted(r["reviewed_count"] for r in compute_rule_effectiveness(db)) == [7, 8]
    assert evaluate_rule_degradation(db)["degraded"] == 0
    assert snapshot_rule_effectiveness(db, job_id=a)["rules"] == 2
    assert len(rows(db, "SELECT * FROM rule_effect_snapshots")) == 2


def test_progress_retry_does_not_double_count(db):
    a = job(db)
    did = put(db, a, doc())
    manager = JobManager(db)
    item = PolicyListItem("测试区", 1, 0, "测试文件", doc().url, source_site="站点甲", source_key="test")
    for i in range(3):
        Repository(db).record_scan_item(a, item, detail_status="checked_complete", document_id=did)
        manager._advance_progress(a, "站点甲", 1, 0, skipped=False, finding_delta=1)
    current = db.get_job(a)
    for field in ("finding_count", "finding_total_count", "formal_finding_count", "examined_count",
                  "processed_count", "batch_examined_count"):
        assert current[field] == 1


@pytest.mark.parametrize("resolved", [False, True])
@pytest.mark.asyncio
async def test_resume_after_interruption_during_link_check(db, resolved):
    from app.config import resolve_target
    from app.domain import RelatedLink

    class FakeCollector:
        def __init__(self, record, fail=False):
            self.record = record
            self.fail = fail
            self.visits = 0

        async def estimated_total(self):
            return 1

        async def iter_items(self, district, page, index):
            yield PolicyListItem(district, 1, 0, self.record.title, self.record.url)

        async def open_item(self, item):
            self.visits += 1
            return self.record

        async def check(self, kind, url, link):
            if self.fail:
                raise RuntimeError("isolated-interruption")
            return dict(kind=kind, url=url, source_area="附件", source_page_url=self.record.url,
                        status_code=200, result="ok")

    manager = JobManager(db)
    target = resolve_target("municipal_putuo")

    async def run(jid, body, fail=False):
        record = doc(body=body, site=target.label)
        record.related_links = [RelatedLink("附件", f"{record.url}/example.pdf")]
        fake = FakeCollector(record, fail)
        db.update_job(jid, status="running")
        await manager._scan_target(jid, db.get_job(jid), target, 0, 0, fake, fake, WorkdayCalendar(), {})
        manager._validate_complete_coverage(jid)
        return fake.visits

    a = job(db)
    with pytest.raises(RuntimeError, match="isolated-interruption"):
        await run(a, "沪测〔2024〕2号", fail=True)
    assert db.get_job(a)["examined_count"] == 0
    assert db.get_job(a)["finding_count"] == 1
    new_body = "沪测〔2024〕1号" if resolved else "沪测〔2024〕2号"
    await run(a, new_body)
    expected = int(not resolved)
    assert db.get_job(a)["examined_count"] == 1
    assert db.get_job(a)["finding_count"] == db.get_job(a)["formal_finding_count"] == expected
    assert db.get_job(a)["human_confirmed_count"] == 0
    b = job(db, a)
    assert await run(b, new_body) == expected
    assert db.get_job(b)["finding_count"] == db.get_job(b)["formal_finding_count"] == expected
    assert db.get_job(b)["human_confirmed_count"] == 0


def test_untraceable_status_cannot_become_a_decision(db):
    a = job(db)
    put(db, a, doc())
    with db.connect() as conn:
        conn.execute("UPDATE rule_findings SET human_status='human_confirmed' WHERE job_id=?", (a,))
    b = job(db)
    put(db, b, doc())
    assert ledger(db)[0]["human_status"] == "unreviewed"
    assert db.get_job(b)["formal_finding_count"] == 0
    assert compute_rule_effectiveness(db)[0]["reviewed_count"] == 0


def test_wrong_input_cannot_supply_a_pass(db):
    a = job(db)
    put(db, a, doc())
    passed = evaluate_record(doc(body="沪测〔2024〕1号"), [], WorkdayCalendar())
    with pytest.raises(ValueError, match="快照"):
        Repository(db).save_record(job(db), doc(body=""), passed)
    assert len(ledger(db)) == 1
    assert not rows(db, "SELECT * FROM finding_transitions")


def test_separate_site_degrades_and_requires_its_own_recovery(db):
    a = job(db)
    for site in ("站点甲", "站点乙"):
        for i in range(10):
            put(db, a, doc(f"{site}-{i}", site=site))
    ids = [row["id"] for row in active(db) if row["site_scope"] == "站点甲"]
    review(db, ids, "human_dismissed")
    assert evaluate_rule_degradation(db)["degraded"] == 1
    b = job(db)
    for i in range(10):
        put(db, b, doc(f"extra-{i}", site="站点乙"))
    review(db, [row["id"] for row in active(db) if row["job_id"] == b], "human_confirmed")
    report = evaluate_rule_degradation(db, job_id=b)
    assert report["restored"] == 0
    assert report["verdicts"][0]["blocked_sites"] == ["站点甲"]
    review(db, ids, "human_confirmed")
    assert evaluate_rule_degradation(db, job_id=a)["restored"] == 1


def effective_closures(db):
    return rows(db, "SELECT * FROM effective_finding_closures ORDER BY document_id,rule_code")


@pytest.mark.parametrize("base_mode", ["full", "incremental"])
@pytest.mark.parametrize("retry_outcome", ["insufficient", "not_run", "collection_error", "not_applicable", "hit"])
def test_pass_retry_retracts_only_this_object_and_can_close_again(db, base_mode, retry_outcome):
    a = job(db)
    did = put(db, a, doc())
    other = put(db, a, doc("other"))
    finish(db, a)
    b = job(db, a if base_mode == "incremental" else None)
    good = doc(body="沪测〔2024〕1号")
    put(db, b, good)
    put(db, b, doc("other", body="沪测〔2024〕1号"))
    assert not effective_closures(db) and len(ledger(db)) == 2
    finish(db, b)
    assert len(effective_closures(db)) == 2 and not ledger(db)

    # A fresh attempt supersedes a former pass. A failed attempt may not
    # have a page to save, which is why note_unavailable is also exercised.
    if retry_outcome == "insufficient":
        put(db, b, doc(body=""))
    elif retry_outcome == "not_run":
        Repository(db).save_record(b, good, [])
    elif retry_outcome == "hit":
        put(db, b, doc())
    else:
        Repository(db).note_unavailable(b, did, retry_outcome)
    assert [r["document_id"] for r in effective_closures(db)] == [other]
    assert [(r["document_id"], r["job_id"]) for r in ledger(db)] == [
        (did, b if retry_outcome == "hit" else a),
    ]
    assert Repository(db).reconcile_rectifications(b, did)["closed"] == 0
    assert len(rows(db, "SELECT * FROM finding_closure_events WHERE event='withdrawn'")) == 1
    assert len(rows(db, "SELECT * FROM finding_transitions WHERE kind='closed'")) == 2
    put(db, b, doc())
    assert [r["job_id"] for r in ledger(db)] == [b]
    for _ in range(2):
        put(db, b, good)
    assert len(effective_closures(db)) == 2 and not ledger(db)
    assert len(rows(db, "SELECT * FROM finding_transitions WHERE kind='closed'")) == 2
    assert [r["event"] for r in rows(db, """
        SELECT e.event FROM finding_closure_events e
        JOIN finding_transitions t ON t.id=e.transition_id WHERE t.document_id=? ORDER BY e.id""", did)
    ] == ["observed_pass", "withdrawn", "observed_pass"]


@pytest.mark.parametrize("override", [
    {"status": "pending"}, {"status": "running"}, {"status": "failed"}, {"status": "partial"},
    {"status": "stopped"}, {"coverage_status": "partial"}, {"finished_at": None},
    {"finished_at": "not-a-date"}, {"completion_kind": "full"}, {"completion_kind": ""},
])
def test_closure_requires_complete_job_and_positive_proof(db, override):
    a = job(db)
    put(db, a, doc())
    finish(db, a)
    b = job(db, a)
    put(db, b, doc(body="沪测〔2024〕1号"))
    finish(db, b)
    assert not ledger(db)
    db.update_job(b, **override)
    assert [row["job_id"] for row in ledger(db)] == [a]
    assert not effective_closures(db)
    finish(db, b)
    assert len(effective_closures(db)) == 1
    db.delete_job(b, "tester")
    assert not effective_closures(db)
    assert [row["job_id"] for row in ledger(db)] == [a]


@pytest.mark.parametrize("damage", [
    "UPDATE document_snapshots SET raw_json='{}' WHERE job_id=?",
    "UPDATE document_snapshots SET source_snapshot_id=1 WHERE job_id=?",
    "UPDATE document_snapshots SET captured_at='1999-10-01' WHERE job_id=?",
    "UPDATE rule_observations SET observed_at='1999-10-01' WHERE job_id=?",
    "UPDATE rule_observations SET rule_version='stale' WHERE job_id=?",
    "UPDATE rule_observations SET site_scope='stale' WHERE job_id=?",
    "UPDATE rule_observations SET snapshot_hash='stale' WHERE job_id=?",
    "DELETE FROM rule_observations WHERE job_id=?",
])
def test_stale_or_unbound_proof_cannot_close(db, damage):
    a = job(db)
    did = put(db, a, doc())
    finish(db, a)
    b = job(db)
    put(db, b, doc(body="沪测〔2024〕1号"))
    finish(db, b)
    assert len(effective_closures(db)) == 1
    with db.connect() as conn:
        conn.execute(damage, (b,))
    assert not effective_closures(db)
    assert [r["job_id"] for r in ledger(db)] == [a]
    assert Repository(db).reconcile_rectifications(b, did)["closed"] == 0
    assert not effective_closures(db)


def test_only_one_proven_complete_closure_per_incident(db):
    a, b, c = job(db), job(db), job(db)
    put(db, a, doc())
    finish(db, a)
    for checking in (b, c):
        put(db, checking, doc(body="沪测〔2024〕1号"))
    assert not effective_closures(db)
    finish(db, b)
    finish(db, c)
    assert [r["job_id"] for r in effective_closures(db)] == [b]
    put(db, b, doc(body=""))
    assert [r["job_id"] for r in effective_closures(db)] == [c]
    assert not ledger(db)
    put(db, c, doc(body=""))
    assert not effective_closures(db)
    assert [r["job_id"] for r in ledger(db)] == [a]


def test_unproven_legacy_label_remains_history_not_a_closure(db):
    a, b = job(db), job(db)
    did = put(db, a, doc())
    finish(db, a)
    finish(db, b)
    with db.connect() as conn:
        conn.execute(
            """INSERT INTO finding_transitions(
               job_id, baseline_job_id, document_id, stable_key, rule_code, kind, recorded_at
               ) VALUES(?,?,?,?,?,'closed',?)""",
            (b, a, did, f"{did}:DOC-001", "DOC-001", utc_now()),
        )
    db.initialize()
    assert not effective_closures(db)
    assert [r["job_id"] for r in ledger(db)] == [a]
    assert len(rows(db, "SELECT * FROM finding_transitions")) == 1
    assert rows(db, "SELECT * FROM finding_closure_events") == []


def test_export_tracks_retry_and_completion_without_rewriting_history(db, monkeypatch, tmp_path):
    from openpyxl import load_workbook
    from app.exporter import export_job

    monkeypatch.setattr("app.exporter.EXPORT_DIR", tmp_path)
    a, b = job(db), job(db)
    put(db, a, doc())
    finish(db, a)
    good = doc(body="沪测〔2024〕1号")
    put(db, b, good)

    def exported():
        book = load_workbook(export_job(db, b), read_only=True)
        try:
            return [r[3] for r in list(book["本期整改销号"].values)[1:] if r[3]]
        finally:
            book.close()

    assert exported() == []
    finish(db, b)
    assert exported() == ["DOC-001"]
    put(db, b, doc(body=""))
    assert exported() == []
    put(db, b, doc())
    assert exported() == []
    put(db, b, good)
    assert exported() == ["DOC-001"]
    assert len(rows(db, "SELECT * FROM finding_transitions")) == 1


def test_same_document_another_rule_still_passes_when_body_disappears(db):
    a, b = job(db), job(db)
    record = doc()
    record.authored_date, record.published_date = date(2024, 1, 1), date(2024, 3, 1)
    put(db, a, record)
    finish(db, a)
    record.published_date = date(2024, 1, 2)
    record.body_text = "沪测〔2024〕1号"
    put(db, b, record)
    finish(db, b)
    assert {r["rule_code"] for r in effective_closures(db)} == {"DATE-001", "DOC-001"}
    record.body_text = ""
    put(db, b, record)
    assert [r["rule_code"] for r in effective_closures(db)] == ["DATE-001"]
    assert [r["rule_code"] for r in ledger(db)] == ["DOC-001"]
    assert len(rows(db, "SELECT * FROM finding_transitions")) == 2
