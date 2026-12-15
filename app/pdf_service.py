"""M3 service layer: orchestrates PDF extraction, OCR, comparison, and persistence.

This module provides a single entry point `process_document_pdf` that:
1. Loads PDF bytes (from cache or caller-supplied).
2. Runs integrity check (PDF-001~003).
3. Extracts text layer + metadata.
4. Falls back to OCR for blank/scanned pages.
5. Persists results to policy_documents + pdf_extractions tables.
6. Runs three-way comparison and produces PDF-004~007 findings.

OCR-failure policy (V3.0 §9.5): OCR failures do NOT auto-flag findings;
instead the document is marked ocr_status='failed' and findings are deferred
to human review.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from app.db import Database, utc_now
from app.pdf import (
    PdfExtractionResult,
    compute_pdf_hash,
    detect_pdf_integrity,
    extract_pdf_text,
    save_pdf_to_cache,
)
from app.pdf.compare import compare_three_way, comparison_to_findings
from app.pdf.attachments import (
    AttachmentClassification, attachment_findings, classify_attachment, detect_kind_from_filename,
)
from app.findings_model import legacy_review_status

logger = logging.getLogger(__name__)


@dataclass
class M3ProcessingResult:
    document_id: int
    pdf_status: str  # ok | corrupted | encrypted | blank | failed | review_required
    ocr_status: str  # ok | failed | skipped | not_needed
    page_count: int
    findings_generated: int = 0
    rule_codes: list[str] = field(default_factory=list)
    error: str = ""
    job_id: int | None = None
    snapshot_id: int | None = None


@dataclass
class AttachmentProcessingResult(AttachmentClassification):
    job_id: int | None = None
    snapshot_id: int | None = None
    attachment_id: int | None = None


@dataclass(frozen=True)
class _Scope:
    document_id: int
    job_id: int | None
    snapshot_id: int | None
    raw: str
    captured_at: str
    is_latest: bool


def _scope(conn: sqlite3.Connection, document_id: int,
           job_id: int | None, snapshot_id: int | None) -> _Scope:
    """Never infer a scan from the current document or the last-created job."""
    if job_id is None and snapshot_id is None:
        if not conn.execute("SELECT 1 FROM policy_documents WHERE id=?", (document_id,)).fetchone():
            raise ValueError("文档不存在")
        return _Scope(document_id, None, None, "{}", "", True)
    if not job_id or not snapshot_id:
        raise ValueError("绑定巡检任务须同时提供 job_id 和 snapshot_id")
    row = conn.execute(
        """SELECT s.raw_json, s.captured_at, d.last_seen_job_id
           FROM document_snapshots s JOIN scan_jobs j ON j.id=s.job_id
           JOIN policy_documents d ON d.id=s.document_id
           WHERE s.id=? AND s.job_id=? AND s.document_id=? AND j.deleted_at IS NULL""",
        (snapshot_id, job_id, document_id),
    ).fetchone()
    if row is None:
        raise ValueError("任务、文档与快照不匹配或任务已删除")
    try:
        if not isinstance(json.loads(row["raw_json"]), dict):
            raise ValueError
    except (ValueError, TypeError) as exc:
        raise ValueError("快照内容无效") from exc
    return _Scope(document_id, job_id, snapshot_id, row["raw_json"],
                  row["captured_at"], row["last_seen_job_id"] == job_id)


def process_document_pdf(
    db: Database,
    *,
    document_id: int,
    pdf_payload: bytes,
    job_id: int | None = None,
    snapshot_id: int | None = None,
    cache_dir: Path | None = None,
    page_title: str = "",
    page_document_number: str = "",
    page_issuing_agency: str = "",
    page_authored_date: str | None = None,
    body_text: str = "",
    run_ocr: bool = True,
    run_compare: bool = True,
) -> M3ProcessingResult:
    """End-to-end PDF processing for one document.

    Steps:
    1. Compute hash, cache PDF (if cache_dir supplied).
    2. Integrity check → PDF-001/002/003 findings.
    3. Text-layer extraction → persist to policy_documents.pdf_text.
    4. OCR fallback when text layer is empty.
    5. Three-way comparison → PDF-004~007 findings.
    """
    with db.connect() as conn:
        scope = _scope(conn, document_id, job_id, snapshot_id)
    if job_id is not None:
        # Do not compare against caller text or today's document in a historical scan.
        raw = json.loads(scope.raw)
        page_title = raw.get("title") or ""
        page_document_number = raw.get("page_document_number") or ""
        page_issuing_agency = raw.get("issuing_agency") or ""
        page_authored_date = raw.get("authored_date")
        body_text = raw.get("body_text") or ""

    # 1. Hash + cache
    pdf_hash = compute_pdf_hash(pdf_payload)
    pdf_path = ""
    if cache_dir is not None:
        try:
            pdf_path = str(save_pdf_to_cache(pdf_payload, cache_dir, pdf_hash))
        except Exception as exc:
            logger.warning("save_pdf_to_cache failed: %s", exc)

    # 2. Integrity
    integrity = detect_pdf_integrity(pdf_payload)
    pdf_status = integrity if integrity in ("ok", "corrupted", "encrypted", "blank") else "failed"

    findings_to_emit: list[dict[str, Any]] = []
    rule_codes: list[str] = []

    if integrity == "zero_pages":
        pdf_status = "blank"
    if integrity in ("corrupted", "encrypted", "blank", "zero_pages", "not_pdf", "failed"):
        # Map to PDF-001/002/003
        rule_map = {"corrupted": "PDF-001", "encrypted": "PDF-002", "blank": "PDF-003", "zero_pages": "PDF-003"}
        if integrity in rule_map:
            rule_codes.append(rule_map[integrity])
            findings_to_emit.append({
                "rule_code": rule_map[integrity],
                "category": "pdf_integrity",
                "severity": "high",
                "detail": f"PDF integrity={integrity}",
                "page_value": "", "body_value": "", "pdf_value": integrity,
                "page_number": 1,
                "machine_status": "suspected",
                "allow_customer_output": True,
            })
        # Persist status and short-circuit (no text extraction for corrupted/encrypted).
        created = _persist_pdf(db, scope, findings_to_emit, pdf_hash=pdf_hash,
                               pdf_path=pdf_path, pdf_status=pdf_status)
        return M3ProcessingResult(
            document_id=document_id, pdf_status=pdf_status, ocr_status="skipped",
            page_count=0, findings_generated=created, job_id=job_id, snapshot_id=snapshot_id,
            rule_codes=rule_codes, error=integrity,
        )

    # 3. Text-layer extraction
    extraction = extract_pdf_text(pdf_payload)
    full_text = extraction.full_text
    metadata = extraction.metadata
    page_count = extraction.page_count

    # 4. OCR fallback when text layer is empty/blank
    ocr_status = "not_needed"
    ocr_text = ""
    ocr_confidence = 0.0
    review_reason = ""
    if extraction.status == "needs_ocr":
        # OCR is evidence for a reviewer, not automatic authorisation to close
        # findings. A failed page must not be concealed by a readable cover.
        pdf_status = "review_required"
        ocr_status = "skipped"
        review_reason = "ocr_not_requested"
        if run_ocr:
            ocr_status = "failed"
            review_reason = "ocr_incomplete"
            try:
                from app.ocr import ocr_pdf
                ocr_result = ocr_pdf(pdf_payload, max_pages=page_count)
                available = {p.page_number: p for p in ocr_result.pages if p.text.strip()}
                recovered = []
                needed = [p for p in extraction.pages if p.requires_ocr]
                for page in needed:
                    match = available.get(page.page_number)
                    if match is not None:
                        page.text = match.text
                        page.char_count = len(match.text)
                        page.source_type = "ocr"
                        page.confidence = max(0.0, min(1.0, match.confidence / 100))
                        recovered.append(match)
                if recovered:
                    ocr_text = "\n".join(p.text for p in recovered)
                    ocr_confidence = sum(p.confidence for p in recovered) / len(recovered)
                    full_text = "\n".join(p.text for p in extraction.pages)
                if needed and len(recovered) == len(needed) and ocr_result.status == "ok":
                    ocr_status = "ok"
                    review_reason = "ocr_text_requires_review"
                elif ocr_result.error == "tesseract_not_installed":
                    review_reason = ocr_result.error
            except Exception as exc:
                logger.warning("OCR failed for doc %s: %s", document_id, exc)
    elif extraction.status == "ok" and full_text.strip():
        pdf_status = "ok"
    else:
        pdf_status = "review_required"
        review_reason = "text_unavailable"

    # 5. Three-way comparison → PDF-004~007 findings
    # Absence is not a pass: compare_three_way also marks absent fields as matches.
    passed: list[str] = []
    if extraction.status == "ok" and full_text.strip():
        passed.extend(("PDF-001", "PDF-002", "PDF-003"))
    if run_compare and passed:
        result = compare_three_way(
            document_id=document_id,
            page_title=page_title,
            page_document_number=page_document_number,
            page_issuing_agency=page_issuing_agency,
            page_authored_date=page_authored_date,
            body_text=body_text,
            pdf_full_text=full_text,
            pdf_metadata=metadata,
        )
        by_field = {"document_number": "PDF-004", "title": "PDF-005",
                    "date": "PDF-006", "issuing_agency": "PDF-007"}
        if passed:
            for item in result.fields:
                if (item.is_match and item.pdf_value and item.page_value and item.body_value
                        and item.field_name in by_field):
                    passed.append(by_field[item.field_name])
        new_findings = comparison_to_findings(result)
        for f in new_findings:
            rule_codes.append(f["rule_code"])
        findings_to_emit.extend(new_findings)

    created = _persist_pdf(
        db, scope, findings_to_emit, pdf_hash=pdf_hash, pdf_path=pdf_path,
        pdf_status=pdf_status, extraction=extraction, full_text=full_text, ocr_text=ocr_text,
        ocr_status=ocr_status, ocr_confidence=ocr_confidence, passed=passed,
    )
    return M3ProcessingResult(
        document_id=document_id,
        pdf_status=pdf_status,
        ocr_status=ocr_status,
        page_count=page_count,
        findings_generated=created,
        job_id=job_id,
        snapshot_id=snapshot_id,
        rule_codes=rule_codes, error=review_reason,
    )


def _persist_pdf(
    db: Database, scope: _Scope, findings: list[dict[str, Any]], *,
    pdf_hash: str, pdf_path: str, pdf_status: str, extraction: PdfExtractionResult | None = None,
    full_text: str = "", ocr_text: str = "", ocr_status: str = "skipped",
    ocr_confidence: float = 0.0, passed: list[str] | None = None,
) -> int:
    """Commit pages, document projection, finding and evidence as one unit."""
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        current = _scope(conn, scope.document_id, scope.job_id, scope.snapshot_id)
        if (scope.raw, scope.captured_at) != (current.raw, current.captured_at):
            raise ValueError("解析期间快照已变更，请重新提交")
        # A late response for an older scan must not replace a newer document's cache.
        if current.is_latest:
            now = utc_now()
            conn.execute(
                """UPDATE policy_documents SET pdf_hash=?, pdf_path=?, pdf_text=?, ocr_text=?,
                   ocr_status=?, ocr_confidence=?, pdf_page_count=?, pdf_metadata_json=?,
                   pdf_status=?, pdf_extracted_at=? WHERE id=?""",
                (pdf_hash, pdf_path, full_text, ocr_text, ocr_status, ocr_confidence,
                 extraction.page_count if extraction else 0,
                 json.dumps(extraction.metadata if extraction else {}, ensure_ascii=False),
                 "pending" if pdf_status == "review_required" else pdf_status, now, scope.document_id),
            )
            # No stale pages from a previous, longer (or now unreadable) PDF.
            conn.execute("DELETE FROM pdf_extractions WHERE document_id=?", (scope.document_id,))
            for page in extraction.pages if extraction else ():
                conn.execute(
                    """INSERT INTO pdf_extractions(document_id,page_number,text,bbox_json,
                       source_type,confidence,char_count,extracted_at) VALUES(?,?,?,?,?,?,?,?)""",
                    (scope.document_id, page.page_number, page.text,
                     json.dumps(page.bbox_items, ensure_ascii=False), page.source_type,
                     page.confidence, page.char_count, now),
                )
        return _emit_findings(conn, scope, findings, content_hash=pdf_hash,
                              status=pdf_status, passed=passed or [])


def _emit_findings(
    conn: sqlite3.Connection, scope: _Scope, findings: list[dict[str, Any]], *,
    content_hash: str, status: str, passed: list[str], attachment_id: int | None = None, url: str = "",
) -> int:
    """Replay the same evidence once. New evidence never inherits human approval."""
    if scope.job_id is None:
        return 0  # Standalone analysis must not contribute to any scan's counts.
    from app.repository import refresh_job_counts

    now = utc_now()
    created = 0
    source = "attachment" if attachment_id is not None else "pdf"
    object_key = f"att:{attachment_id}" if attachment_id is not None else "pdf"
    identity = f":{object_key}" if attachment_id is not None else ""
    metadata = {
        "job_id": scope.job_id, "snapshot_id": scope.snapshot_id,
        "attachment_id": attachment_id, "source_type": source, "source_url": url,
        "content_hash": content_hash, "snapshot_sha256": hashlib.sha256(scope.raw.encode()).hexdigest(),
    }
    # Retiring the old over-broad ATT-003 pass on a byte-identical replay
    # must not invalidate an already signed ATT-001/002 for that same proof.
    checked_at = now
    if attachment_id is not None and status == "ok" and passed == ["ATT-001", "ATT-002"]:
        previous = conn.execute(
            """SELECT checked_at,rule_codes_json FROM m3_scoped_checks
               WHERE job_id=? AND document_id=? AND object_key=? AND snapshot_id=?
                 AND captured_at=? AND snapshot_hash=? AND content_hash=? AND status='ok'""",
            (scope.job_id, scope.document_id, object_key, scope.snapshot_id, scope.captured_at,
             metadata["snapshot_sha256"], content_hash),
        ).fetchone()
        if previous and previous["rule_codes_json"] == json.dumps([*passed, "ATT-003"]):
            checked_at = previous["checked_at"]
    # This is the per-run evidence, not the mutable document/attachment display cache.
    conn.execute(
        """INSERT INTO m3_scoped_checks(job_id,document_id,snapshot_id,captured_at,
           snapshot_hash,object_key,content_hash,checked_at,status,rule_codes_json)
           VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(job_id,document_id,object_key) DO UPDATE SET
           snapshot_id=excluded.snapshot_id,captured_at=excluded.captured_at,
           snapshot_hash=excluded.snapshot_hash,content_hash=excluded.content_hash,
           checked_at=excluded.checked_at,status=excluded.status,rule_codes_json=excluded.rule_codes_json
           WHERE snapshot_id<>excluded.snapshot_id OR snapshot_hash<>excluded.snapshot_hash
              OR captured_at<>excluded.captured_at OR content_hash<>excluded.content_hash
              OR status<>excluded.status OR rule_codes_json<>excluded.rule_codes_json""",
        (scope.job_id, scope.document_id, scope.snapshot_id, scope.captured_at,
         metadata["snapshot_sha256"], object_key, content_hash, checked_at, status, json.dumps(passed)),
    )
    changed = False
    raw = json.loads(scope.raw)
    site_scope = raw.get("source_site") or raw.get("district") or ""
    for code in passed:
        # Retire only a proven prior failure of this exact object, not another attachment.
        cursor = conn.execute(
            """UPDATE rule_findings SET is_current=0,superseded_at=?
               WHERE job_id=? AND document_id=? AND stable_key=? AND COALESCE(is_current,1)=1""",
            (now, scope.job_id, scope.document_id, f"{scope.document_id}:{code}{identity}"),
        )
        changed |= cursor.rowcount > 0
    for f in findings:
        code = f["rule_code"]
        key = f"{scope.document_id}:{code}{identity}"
        fingerprint = hashlib.sha256(
            json.dumps([f, metadata], ensure_ascii=False, sort_keys=True).encode()
        ).hexdigest()
        prior = conn.execute(
            """SELECT id,evidence_fingerprint FROM rule_findings
               WHERE job_id=? AND document_id=? AND stable_key=?
               AND COALESCE(is_current,1)=1 AND superseded_by IS NULL AND superseded_at IS NULL""",
            (scope.job_id, scope.document_id, key),
        ).fetchone()
        if prior and prior["evidence_fingerprint"] == fingerprint:
            continue
        machine = f.get("machine_status", "suspected")
        evidence = f.get("pdf_value", "")
        cur = conn.execute(
            """INSERT INTO rule_findings(
               job_id,document_id,rule_code,category,severity,review_status,detail,
               page_value,body_value,evidence,created_at,machine_status,human_status,
               allow_customer_output,rule_version,is_current,stable_key,lineage_key,
               evidence_json,evidence_fingerprint,site_scope)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (scope.job_id, scope.document_id, code, f["category"], f["severity"],
             legacy_review_status(machine, "unreviewed"), f["detail"], f.get("page_value", ""),
             f.get("body_value", ""), evidence, now, machine, "unreviewed",
             0, "1.0.0", 1, key, key,
             json.dumps([metadata], ensure_ascii=False), fingerprint, site_scope),
        )
        finding_id = cur.lastrowid
        if prior:
            conn.execute(
                "UPDATE rule_findings SET is_current=0,superseded_by=?,superseded_at=? WHERE id=?",
                (finding_id, now, prior["id"]),
            )
        conn.execute(
            "INSERT INTO finding_snapshots(finding_id,raw_json,captured_at) VALUES(?,?,?)",
            (finding_id, scope.raw, scope.captured_at),
        )
        conn.execute(
            """INSERT INTO finding_evidence(
               finding_id,evidence_type,source_type,source_url,field_name,
               raw_value,normalized_value,excerpt,page_number,bbox,confidence,created_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            (finding_id, "field", source, url, code, evidence, evidence, f["detail"][:200],
             None if attachment_id else f.get("page_number") or 1, f.get("bbox_json", "[]"), 0.7, now),
        )
        created += 1
    if created or changed:
        refresh_job_counts(conn, scope.job_id)
    return created


def process_attachment(
    db: Database, *, document_id: int, url: str, filename: str,
    expected_kind: str, payload: bytes | None, fetch_error: str = "",
    job_id: int | None = None, snapshot_id: int | None = None,
    attachment_id: int | None = None,
) -> AttachmentProcessingResult:
    """Identify an attachment by its stable record and the scan's declared link."""
    if not url.strip():
        raise ValueError("缺少附件 URL")
    content_hash = hashlib.sha256(payload).hexdigest() if payload is not None else ""
    with db.connect() as conn:
        scope = _scope(conn, document_id, job_id, snapshot_id)
        if job_id is not None:
            links = json.loads(scope.raw).get("related_links")
            if not isinstance(links, list) or not any(
                isinstance(link, dict) and link.get("url") == url
                and link.get("kind") in {"附件", "attachment"} for link in links
            ):
                raise ValueError("附件不在该任务的文档快照中")
            # A supplied file name/type must not reinterpret an explicitly declared link.
            declared = detect_kind_from_filename(urlsplit(url).path)
            if declared:
                if expected_kind and expected_kind != declared:
                    raise ValueError("附件类型与快照链接声明不匹配")
                expected_kind = declared
    # Parse outside the SQLite writer lock, then revalidate the exact captured evidence.
    result = classify_attachment(
        url=url, filename=filename, expected_kind=expected_kind, payload=payload, fetch_error=fetch_error,
    )
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        current = _scope(conn, document_id, job_id, snapshot_id)
        if (scope.raw, scope.captured_at) != (current.raw, current.captured_at):
            raise ValueError("解析期间快照已变更，请重新提交")
        row = conn.execute(
            "SELECT id FROM attachment_records WHERE document_id=? AND url=?",
            (document_id, url),
        ).fetchone()
        if attachment_id is not None and (not row or row["id"] != attachment_id):
            raise ValueError("附件编号与文档或 URL 不匹配")
        if not row or current.is_latest:
            # Unlike REPLACE, an upsert preserves the attachment id across retries.
            conn.execute(
                """INSERT INTO attachment_records(document_id,url,filename,expected_kind,
                   detected_kind,status,content_hash,size_bytes,checked_at,notes)
                   VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(document_id,url) DO UPDATE SET
                   filename=excluded.filename,expected_kind=excluded.expected_kind,
                   detected_kind=excluded.detected_kind,status=excluded.status,
                   content_hash=excluded.content_hash,size_bytes=excluded.size_bytes,
                   checked_at=excluded.checked_at,notes=excluded.notes""",
                (document_id, url, filename, expected_kind, result.detected_kind,
                 "pending" if result.status == "review_required" else result.status,
                 content_hash, len(payload or b""), utc_now(), result.notes),
            )
        if not row:
            row = conn.execute(
                "SELECT id FROM attachment_records WHERE document_id=? AND url=?",
                (document_id, url),
            ).fetchone()
        attachment_id = row["id"]
        findings = attachment_findings([{
            "url": url, "filename": filename, "expected_kind": expected_kind,
            "status": result.status, "notes": result.notes, "detected_kind": result.detected_kind,
        }])
        passed = ["ATT-001"] if result.status == "ok" else []
        if passed and (expected_kind or detect_kind_from_filename(filename)):
            # A matching file type cannot prove that the named policy matches
            # the file's subject. Do not retire ATT-003 or sign off its proof.
            passed.append("ATT-002")
        _emit_findings(conn, scope, findings, content_hash=content_hash, status=result.status,
                       passed=passed, attachment_id=attachment_id, url=url)
    return AttachmentProcessingResult(
        result.status, result.detected_kind, result.notes, job_id, snapshot_id, attachment_id,
    )
