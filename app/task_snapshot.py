"""Same-version projections shared by task reports, lists and evidence.

Never repair a historical page with a later value from policy_documents.
A superseded finding without its own archived revision is unverifiable even
when this job has a newer snapshot for the same document.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3

from app.findings_model import enrich_finding_row, is_effective_finding

UNKNOWN = "未知（无可核实快照）"
_FIELDS = (
    "district", "source_id", "source_site", "title", "url", "issuing_agency",
    "page_document_number", "published_date", "authored_date", "body_text",
)


def snapshot_fields(raw: str | None, *, body: bool = False) -> dict:
    try:
        doc = json.loads(raw) if raw else None
    except (ValueError, TypeError):
        doc = None
    if not isinstance(doc, dict) or not doc:
        status = "missing" if raw is None or doc == {} else "invalid"
        doc = {}
    else:
        status = "available"
    result = {}
    for key in _FIELDS:
        value = doc.get(key)
        if not isinstance(value, str) and not (
            key.endswith("_date") and key in doc and value is None
        ):
            if status == "available":
                status = "partial"
            value = None if key.endswith("_date") else "" if key in ("url", "body_text") else UNKNOWN
        if key != "body_text" or body:
            result[key] = value
    result["title"] = result["title"] or UNKNOWN
    result["snapshot_status"] = status
    result["snapshot_sha256"] = hashlib.sha256(raw.encode()).hexdigest() if raw else None
    return result


def finding_rows(
    conn: sqlite3.Connection,
    condition: str,
    params: tuple = (),
    *,
    body: bool = False,
    limit: int | None = None,
) -> list[dict]:
    """condition is internal SQL for alias f. Only values in params come from requests."""
    cursor = conn.execute(
        f"""SELECT f.*,COALESCE(r.note,'') AS review_note,
               fs.raw_json AS revision_json, fs.captured_at AS revision_time,
               ds.raw_json AS document_json, ds.captured_at AS document_time
            FROM rule_findings f
            JOIN scan_jobs j ON j.id=f.job_id AND j.deleted_at IS NULL
            LEFT JOIN review_decisions r ON r.finding_id=f.id
            LEFT JOIN finding_snapshots fs ON fs.finding_id=f.id
            LEFT JOIN document_snapshots ds ON ds.job_id=f.job_id AND ds.document_id=f.document_id
                AND fs.finding_id IS NULL
            WHERE {condition} ORDER BY f.id DESC LIMIT ?""",
        (*params, limit if limit is not None else -1),
    )
    rows = []
    for row in cursor:
        item = dict(row)
        current = is_effective_finding(item)
        revision = item.pop("revision_json")
        document = item.pop("document_json")
        if not current:
            document = None
        revision_time = item.pop("revision_time")
        document_time = item.pop("document_time")
        item["is_effective"] = current
        item["snapshot_source"] = (
            "finding" if revision is not None else "document" if document is not None else "none"
        )
        item["snapshot_captured_at"] = (
            revision_time if revision is not None else document_time if document is not None else None
        )
        item.update(snapshot_fields(revision if revision is not None else document, body=body))
        rows.append(enrich_finding_row(item))
    return rows
