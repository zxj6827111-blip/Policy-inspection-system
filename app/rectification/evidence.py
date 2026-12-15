"""Proof references for the human rectification workflow. Never fetch a client URL."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime
from typing import Any

from app.findings_model import EFFECTIVE_FINDING_SQL
from app.migrations.m3 import M3_RULE_VERSIONS
from app.rules import RULE_VERSIONS
from app.signed_rectification import COMPLETED_JOB_SQL

SPECIALIST_VERSIONS = {code: version for code, version, *_ in M3_RULE_VERSIONS}

ERROR = "RECT-003：需提供本轮反馈后、同一问题的真实复查快照与原文；销号时证据须与通过时一致"


def _original(conn: sqlite3.Connection, task: dict) -> sqlite3.Row | None:
    if task.get("finding_id") is None:
        return None
    finding = conn.execute(
        f"""SELECT f.* FROM rule_findings f
            WHERE f.id=? AND f.document_id=? AND f.rule_code=? AND {EFFECTIVE_FINDING_SQL}""",
        (task["finding_id"], task["document_id"], task["rule_code"]),
    ).fetchone()
    if not finding:
        raise ValueError("关联问题不存在、已失效或与整改文档/规则不匹配")
    return finding


def validate_target(conn: sqlite3.Connection, document_id: int,
                    finding_id: int | None, rule_code: str) -> None:
    if not conn.execute("SELECT 1 FROM policy_documents WHERE id=?", (document_id,)).fetchone():
        raise ValueError("整改文档不存在")
    _original(conn, {"document_id": document_id, "finding_id": finding_id, "rule_code": rule_code})


def _fresh_snapshot(conn: sqlite3.Connection, task: dict, now: str) -> sqlite3.Row | None:
    # Reopening/returning for rework clears feedback_uploaded_at, invalidating earlier proofs.
    feedback = task.get("feedback_uploaded_at")
    if not feedback:
        # Older versions recorded the upload in history only.
        row = conn.execute(
            """SELECT to_status,created_at FROM rectification_status_history WHERE task_id=?
               AND to_status IN ('feedback_uploaded','reopened','assigned','failed')
               ORDER BY id DESC LIMIT 1""", (task["id"],),
        ).fetchone()
        if not row or row["to_status"] != "feedback_uploaded":
            return None
        feedback = row["created_at"]
    # Check completion AFTER choosing the newest capture. A later failed or
    # unfinished recheck must not silently resurrect an older positive result.
    row = conn.execute(
        f"""SELECT s.*,tj.finished_at,{COMPLETED_JOB_SQL} AS is_complete
           FROM document_snapshots s JOIN scan_jobs tj ON tj.id=s.job_id
           WHERE s.document_id=? AND tj.deleted_at IS NULL
           ORDER BY s.captured_at DESC,s.id DESC LIMIT 1""",
        (task["document_id"],),
    ).fetchone()
    if not row or not row["is_complete"] or row["source_snapshot_id"] is not None:
        return None
    if (datetime.fromisoformat(feedback) < datetime.fromisoformat(row["captured_at"])
            <= datetime.fromisoformat(row["finished_at"]) <= datetime.fromisoformat(now)):
        return row
    return None


def _object_key(task: dict, original: sqlite3.Row | None) -> str:
    if task["rule_code"].startswith("PDF-"):
        if original and original["stable_key"] != f"{task['document_id']}:{task['rule_code']}":
            raise ValueError(ERROR)
        return "pdf"
    if task["rule_code"].startswith("ATT-"):
        prefix = f"{task['document_id']}:{task['rule_code']}:att:"
        key = (original["stable_key"] or "") if original else ""
        if not key.startswith(prefix) or not key[len(prefix):].isdigit():
            raise ValueError(ERROR)
        return f"att:{key[len(prefix):]}"
    return ""


def _proof_context(conn: sqlite3.Connection, task: dict, now: str) -> dict:
    original = _original(conn, task)
    snapshot = _fresh_snapshot(conn, task, now)
    if (not snapshot or not task["rule_code"].strip()
            or (original and original["job_id"] >= snapshot["job_id"])):
        raise ValueError(ERROR)
    if any(isinstance(e, dict) and e.get("snapshot_id") == snapshot["id"]
           for e in json.loads(task["before_evidence_json"] or "[]")):
        raise ValueError(ERROR)
    raw = json.loads(snapshot["raw_json"])
    if not isinstance(raw, dict):
        raise ValueError(ERROR)
    code = task["rule_code"]
    site = raw.get("source_site") or raw.get("district") or ""
    version = RULE_VERSIONS.get(code) or SPECIALIST_VERSIONS.get(code)
    if (not version or not site or version != task["rule_version"]
            or (original and (original["rule_version"] != version or original["site_scope"] != site))):
        raise ValueError(ERROR)
    doc_id, job_id = task["document_id"], snapshot["job_id"]
    object_key = _object_key(task, original)
    digest = hashlib.sha256(snapshot["raw_json"].encode()).hexdigest()
    proof = {
        "task_id": task["id"], "document_id": doc_id, "rule_code": code,
        "finding_id": task["finding_id"], "snapshot_id": snapshot["id"],
        "captured_at": snapshot["captured_at"], "job_id": job_id, "snapshot_sha256": digest,
        "rule_version": version, "site_scope": site,
    }
    if object_key:
        check = conn.execute(
            """SELECT * FROM m3_scoped_checks WHERE document_id=? AND job_id=? AND object_key=?
               AND snapshot_id=? AND snapshot_hash=? AND captured_at=? AND status='ok'""",
            (doc_id, job_id, object_key, snapshot["id"], digest, snapshot["captured_at"]),
        ).fetchone()
        if (not check or not check["content_hash"] or code not in json.loads(check["rule_codes_json"])
                or not (snapshot["captured_at"] <= check["checked_at"] <= now)):
            raise ValueError(ERROR)
        proof.update(object_key=object_key, content_sha256=check["content_hash"],
                     checked_at=check["checked_at"])
        return {"proof": proof, "fields": [check["content_hash"]]}
    if conn.execute(
        f"""SELECT 1 FROM rule_findings f WHERE f.job_id=? AND f.document_id=?
            AND f.rule_code=? AND {EFFECTIVE_FINDING_SQL}""",
        (job_id, doc_id, code),
    ).fetchone():
        raise ValueError(ERROR)
    observation = conn.execute(
        "SELECT * FROM rule_observations WHERE job_id=? AND document_id=? AND rule_code=?",
        (job_id, doc_id, code),
    ).fetchone()
    if observation and (
        observation["site_scope"] != site or observation["rule_version"] != version
        or observation["snapshot_hash"] != digest
        or not (datetime.fromisoformat(snapshot["captured_at"])
                <= datetime.fromisoformat(observation["observed_at"])
                <= datetime.fromisoformat(snapshot["finished_at"]))
    ):
        raise ValueError(ERROR)
    outcome = observation["outcome"] if observation else "missing"
    if outcome == "pass":
        proof["observation"] = outcome
    else:
        # Explicitly manual issuer work only. A linked finding can never be
        # converted into a manual exception when the engine did not run.
        if (original or outcome not in {"not_run", "missing"} or not code.startswith(("ORG-", "AGENCY-"))
                or conn.execute(
                    f"""SELECT 1 FROM rule_findings f WHERE f.document_id=? AND f.rule_code=?
                        AND {EFFECTIVE_FINDING_SQL} LIMIT 1""", (doc_id, code),
                ).fetchone()):
            raise ValueError(ERROR)
        proof.update(verification_mode="manual_issuer", observation=outcome)
    fields = ("body_text", "title", "issuing_agency", "page_document_number",
              "authored_date", "published_date", "disclosure_attribute", "topic_category")
    if code.startswith(("ORG-", "AGENCY-")):
        fields = ("issuing_agency",)
    elif code.startswith("DOC-"):
        fields = ("page_document_number",)
    elif code.startswith("DATE-"):
        fields = ("authored_date", "published_date")
    texts = [raw[k] for k in fields if isinstance(raw.get(k), str) and raw[k].strip()]
    if not texts:
        raise ValueError(ERROR)
    return {"proof": proof, "fields": texts}


def verified_proof(conn: sqlite3.Connection, task: dict, evidence: Any, now: str) -> list[dict]:
    """Canonicalize references afresh at review AND at signoff, failing closed."""
    if not isinstance(evidence, list) or not evidence:
        return []
    try:
        context = _proof_context(conn, task, now)
        proof = context["proof"]
        accepted = []
        for entry in evidence:
            if not isinstance(entry, dict):
                return []
            for key in ("task_id", "document_id", "rule_code", "finding_id", "snapshot_id"):
                if type(entry.get(key)) is not type(proof[key]) or entry.get(key) != proof[key]:
                    return []
            if (proof.get("verification_mode") == "manual_issuer"
                    and entry.get("verification_mode") != "manual_issuer"):
                return []
            if any(entry.get(k, v) != v for k, v in proof.items()):
                return []
            excerpt = entry.get("excerpt")
            if not isinstance(excerpt, str) or not excerpt.strip():
                return []
            if proof.get("object_key"):
                if excerpt != proof["content_sha256"]:
                    return []
            elif proof["rule_code"].startswith(("DOC-", "DATE-", "ORG-", "AGENCY-")):
                if excerpt.strip() not in context["fields"]:
                    return []
            elif not any(excerpt.strip() == field or (len(excerpt.strip()) >= 4 and excerpt.strip() in field)
                         for field in context["fields"]):
                return []
            accepted.append({**proof, "excerpt": excerpt.strip()})
        return accepted
    except (ValueError, TypeError, KeyError):
        return []


def proof_template(conn: sqlite3.Connection, task: dict[str, Any], now: str) -> dict | None:
    """Expose only a same-task evidence reference, not other scans' contents."""
    try:
        proof = _proof_context(conn, task, now)["proof"]
        return {**proof, "excerpt": proof.get("content_sha256", "")}
    except (ValueError, TypeError, KeyError):
        return None
