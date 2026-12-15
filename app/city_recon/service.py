"""Transactional, immutable batch evidence; disputes are events, never edits to historical projections."""
from __future__ import annotations

import hmac
import json
import os
import sqlite3

from fastapi import HTTPException

from app.auth.service import AuthService
from app.db import utc_now
from .bridge import bridge
from .runner import from_batch
from .engine import reconcile
from .model import Batch, Project, clock, dump, sha


def enabled():
    return os.getenv("POLICY_CITY_RECON") == "1"


def audit(conn, user, action, subject, **detail):
    AuthService._audit(conn, actor_user_id=user.id or None, actor_username=user.username,
                       action="city." + action, resource_type="city_reconciliation",
                       resource_id=str(subject), detail=detail)


def _frozen(conn, table, number):
    stored = conn.execute(f"SELECT * FROM {table} WHERE id=?", (number,)).fetchone()
    if not stored:
        raise HTTPException(404, "未找到冻结记录")
    if sha(stored["body"]) != stored["digest"]:
        raise HTTPException(409, "封存摘要不符，已停止展示及导出")
    return stored, json.loads(stored["body"])


def freeze(conn, project: Project, user):
    conn.execute("BEGIN IMMEDIATE")
    if project.purpose == "项目核查" and os.getenv("POLICY_CITY_PROJECTS") != "1":
        raise HTTPException(403, "本环境仅允许独立演练项目")
    try:
        pid = conn.execute("INSERT INTO city_projects VALUES(NULL,?,?,?,?,?,?,?)",
                           (project.city, project.version, project.purpose, dump(project),
                            sha(project), user.username, utc_now())).lastrowid
    except sqlite3.IntegrityError:
        raise HTTPException(409, "标准已冻结，请使用新版本号") from None
    audit(conn, user, "freeze", pid, digest=sha(project))
    return {"project_id": pid, "digest": sha(project)}


def verify_source(batch, project, digest):
    if batch.standard_digest and batch.standard_digest != digest:
        raise ValueError("证据包绑定的项目版本与当前选择不一致")
    if project.purpose != "项目核查":
        return
    key = os.getenv("POLICY_CITY_COLLECTOR_KEY", "").encode()
    if os.getenv("POLICY_CITY_PROJECTS") != "1" or len(key) < 32:
        raise HTTPException(403, "项目采集器未授权；仅演练可用")
    if not batch.standard_digest or not project.approval or not project.review_after or not project.freshness_seconds:
        raise ValueError("项目核查需审批编号、观察窗和标准摘要，未配置可先用演练")
    data = batch.model_dump(mode="json", exclude={"operator_seal"})
    signature = hmac.digest(key, dump(data).encode(), "sha256").hex()
    if not hmac.compare_digest(signature, batch.operator_seal or ""):
        raise HTTPException(403, "来源签章缺失或包体已更改；不能用手工选样证明未同步")
    # Store only the authenticated receipt hash, never a transferable signature.
    batch.operator_seal = None


def build(conn, batch: Batch, user):
    conn.execute("BEGIN IMMEDIATE")
    stored, raw = _frozen(conn, "city_projects", batch.project_id)
    project = Project.model_validate(raw)
    if clock(batch.cutoff) > clock(utc_now()):
        raise ValueError("核验截止时间不能晚于现在")
    verify_source(batch, project, stored["digest"])
    legacy = bridge(conn, project, batch)
    if not any((batch.baseline, batch.originals, batch.recheck)):
        raise ValueError("本批无任何可复查的目录")
    batch = from_batch(project, batch)
    proof = reconcile(project, batch)
    previous = conn.execute("""SELECT b.id FROM city_batches b JOIN city_reviews r ON r.batch_id=b.id
        WHERE b.project_id=? AND b.cutoff<? AND r.decision='accept'
        ORDER BY b.cutoff DESC, b.id DESC LIMIT 1""",
        (batch.project_id,clock(batch.cutoff).isoformat())).fetchone()
    old = load(conn, previous["id"])["rows"] if previous else []
    keys = {r["key"]: r for r in old}
    current = {r["key"] for r in proof["rows"]}
    urls = {r["url"] for r in old if r["url"]}
    prior = {r["url"]:r for r in old if r["url"] and r["status"] in {"待核实","未核验","等待同步","待确认项目时点"}}
    for row in proof["rows"]:
        if row["version_id"] and (row["issue"] or row["may_close"]):
            prior_date = _publication(conn, row["key"])
            if prior_date and clock(prior_date) != clock(row["published"]):
                proof["counts"][row["status"]] -= 1
                proof["counts"]["待核实"] += 1
                reason = "同版原发公开时间与先前核验记录不同，须核实更正依据，不能自动报缺或销号"
                row.update(status="待核实", issue="", may_close=False, reason=reason, advice=reason,
                           primary_date_conflict=True)
        row["priority"] = ("上批待核" if row["url"] in prior else "仍需跟踪" if row["key"] in keys
                           else "版本或身份变化" if row["url"] in urls else "本批新见")
    proof["previous_id"] = previous["id"] if previous else None
    proof["absent_since"] = [dict(key=r["key"],title=r["title"],url=r["url"]) for r in old
                             if r["key"] not in current]
    if batch.mode == "incremental":
        proof["rows"].sort(key=lambda r: r["priority"] == "仍需跟踪")
    proof.update(legacy=legacy, project=raw, standard_digest=stored["digest"],
                 capture=batch.model_dump(mode="json"), engine="city-reconciliation/1.1")
    body = dump(proof)
    digest = sha(body)
    try:
        num = conn.execute("INSERT INTO city_batches VALUES(NULL,?,?,?,?,?,?)",
                           (batch.project_id, clock(batch.cutoff).isoformat(), body, digest,
                            user.username, utc_now())).lastrowid
    except sqlite3.IntegrityError:
        raise HTTPException(409, "该批证据已封存，请查历史批次") from None
    audit(conn, user, "submit", num, digest=digest)
    return {"id": num, "digest": digest}


def load(conn, num, *, raw=False):
    stored, report = _frozen(conn, "city_batches", num)
    decision = conn.execute("SELECT * FROM city_reviews WHERE batch_id=?", (num,)).fetchone()
    if decision and stored["digest"] != decision["digest"]:
        raise HTTPException(409, "核签与批次证据不能对应")
    report.update(id=num, submitted=stored["actor"], created=stored["created"], digest=stored["digest"],
                  decision=dict(decision) if decision else None, cutoff=stored["cutoff"],
                  project_id=stored["project_id"])
    if not raw:
        report.pop("capture")
        approved = decision and decision["decision"] == "accept"
        for row in report["rows"]:
            if row["issue"] and not approved:
                row.update(issue="", status="待核实", reason="双目录未见同版，尚无独立核签，不出正式问题")
                report["counts"]["待核实"] += 1
                report["counts"]["确认未同步"] -= 1
            row.pop("may_close")
    return report


def _add_event(conn, duty, num, user, action, note):
    conn.execute("INSERT INTO city_events VALUES(NULL,?,?,?,?,?,?)",
                 (duty, num, user.username, action, note, utc_now()))


def _publication(conn, duty):
    rec = conn.execute("""SELECT published FROM city_observations
        WHERE duty=? AND phase='originals' AND published IS NOT NULL ORDER BY batch_id LIMIT 1""",
        (duty,)).fetchone()
    if rec:
        return rec["published"]
    # Existing frozen cases predate the precise event log. Never overwrite them to backfill.
    case = conn.execute("SELECT first_batch FROM city_cases WHERE duty=?", (duty,)).fetchone()
    if case:
        _, old = _frozen(conn, "city_batches", case["first_batch"])
        return next((r["published"] for r in old["rows"] if r["key"]==duty), None)
    return None


def _record_times(conn, report, row, prior):
    duty = row["key"]
    decisive = row["issue"] or row["may_close"]
    phases = row["phase_times"]
    last = dict(conn.execute("""SELECT phase,MAX(acquired) FROM city_observations
                                WHERE duty=? GROUP BY phase""", (duty,)).fetchall())
    if decisive:
        # Also check inside the signing transaction: another reviewer may have signed since build.
        published = _publication(conn, duty)
        if published and clock(row["published"]) != clock(published):
            raise HTTPException(409,"同版公开时间有变化，请先核实更正依据")
        if set(phases) != {"baseline","originals","recheck"}:
            raise HTTPException(409,"未取得三阶段的实际采集时间，不改变事项")
    for phase, window in phases.items():
        # Non-decisive rows must not advance the case cutoff by replaying an old observation.
        # On migration an old cutoff is a conservative upper bound, not a proven observation.
        bound = last.get(phase) or (prior["checked"] if prior and not last else None)
        if bound and clock(window["start"]) <= clock(bound):
            raise HTTPException(409,"同一事项的取证倒序、重叠或同刻，变更截止时间不能替代重新取证")
    for stage, times in phases.items():
        stamp = row["published"] if stage == "originals" and decisive else None
        conn.execute("INSERT INTO city_observations VALUES(?,?,?,?,?)",
                     (duty, report["id"], stage, clock(times["end"]).isoformat(), stamp))


def _update_case(conn, report, row, user):
    duty, num, when = row["key"], report["id"], report["cutoff"]
    case = conn.execute("SELECT * FROM city_cases WHERE duty=?", (duty,)).fetchone()
    stamp = conn.execute("SELECT checked FROM city_watermarks WHERE duty=?", (duty,)).fetchone()
    if stamp and clock(when) <= clock(stamp["checked"]):
        raise HTTPException(409, "同一事项已有更新核验记录，请勿倒序签收")
    if row["version_id"]:
        _record_times(conn, report, row, stamp)
        conn.execute("""INSERT INTO city_watermarks(duty,checked) VALUES(?,?)
                     ON CONFLICT(duty) DO UPDATE SET checked=excluded.checked""", (duty, when))
    if case and clock(when) <= clock(case["last_seen"]):
        raise HTTPException(409, "有更新或同截止时点的签收记录，不能倒序覆盖")
    if row["issue"] and not case:
        conn.execute("INSERT INTO city_cases VALUES(?,?,?,?,?,'open',?,?,?,?)",
                     (duty, report["project"]["city"], report["project"]["purpose"], when, when,
                      num, num, row["title"], row["issuer"]))
        kind = "发现"
    elif not case:
        return
    else:
        status, kind = case["status"], "保留原状态"
        if row["issue"]:
            status, kind = "open", ("仍未同步" if status == "open" else "重新发现")
        elif status == "open" and row["may_close"] and row["status"] == "已收录":
            status, kind = "closed", "同版补收销号"
        conn.execute("UPDATE city_cases SET status=?,last_seen=?,latest_batch=? WHERE duty=?",
                     (status, when, num, duty))
    _add_event(conn, duty, num, user, kind, row["reason"])


def sign(conn, num, payload, user):
    conn.execute("BEGIN IMMEDIATE")
    report = load(conn, num, raw=True)
    if report["digest"] != payload.digest or report["decision"]:
        raise HTTPException(409, "摘要变化或该批已签，不能覆盖")
    if report["submitted"] == user.username:
        raise HTTPException(403, "须由另一账号独立核签")
    if payload.decision == "accept":
        if report.get("engine") != "city-reconciliation/1.1":
            raise HTTPException(409, "旧版未签收的证据缺少时间核验，请重新取证；已签历史保持原样")
        scope = report["project"]
        if scope["purpose"] == "项目核查" and os.getenv("POLICY_CITY_PROJECTS") != "1":
            raise HTTPException(403, "已停用项目写入")
        # Replaying a signed capture under another project version is not a new independent observation.
        tokens = set()
        for stage in ("baseline", "originals", "recheck"):
            for source in report["capture"][stage]:
                if source["mode"] == "historical":
                    continue
                tokens.add("run:" + source["receipt"])
                for page in source["pages"]:
                    tokens.add("request:" + page["request_id"])
                    tokens.add("response:" + sha([source["source"], page["fetched"], page["response_sha"]]))
        try:
            conn.executemany("INSERT INTO city_receipts VALUES(?,?,?)",
                             [(scope["purpose"], token, num) for token in tokens])
        except sqlite3.IntegrityError:
            raise HTTPException(409, "目录回执已由其他批次使用，请独立重新取证") from None
        for row in report["rows"]:
            _update_case(conn, report, row, user)
    conn.execute("INSERT INTO city_reviews VALUES(?,?,?,?,?,?)",
                 (num, user.username, payload.decision, payload.digest, payload.note, utc_now()))
    audit(conn, user, payload.decision, num, digest=payload.digest)
    return {"id": num, "decision": payload.decision}


def annotate(conn, num, payload, user):
    conn.execute("BEGIN IMMEDIATE")
    report = load(conn, num)
    if (not report["decision"] or report["decision"]["decision"] != "accept" or not any(
            r["key"] == payload.key for r in report["rows"]) or not conn.execute(
            "SELECT 1 FROM city_cases WHERE duty=?", (payload.key,)).fetchone()):
        raise HTTPException(404, "本批无此已签问题")
    _add_event(conn, payload.key, num, user, payload.kind, payload.note)
    audit(conn, user, "annotate", num, key=payload.key, kind=payload.kind)
    return {"id": num, "key": payload.key}


def index(conn):
    projects = [dict(r) for r in conn.execute(
        "SELECT id,city,version,purpose,digest,actor,created FROM city_projects ORDER BY id DESC")]
    batches = [dict(r) for r in conn.execute(
        """SELECT b.id,b.project_id,b.actor,b.cutoff,b.created,r.decision,p.city,p.version,p.purpose
           FROM city_batches b JOIN city_projects p ON p.id=b.project_id
           LEFT JOIN city_reviews r ON r.batch_id=b.id ORDER BY b.id DESC""")]
    cases = [dict(r) for r in conn.execute("SELECT * FROM city_cases ORDER BY last_seen DESC")]
    return {"projects": projects, "batches": batches, "cases": cases}
