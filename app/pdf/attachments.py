"""M3 attachment checks: ATT-001 missing, ATT-002 mismatch, ATT-003 name/content mismatch.

These rules operate on `attachment_records` rows stored in the DB (one per
declared attachment URL on a policy detail page). The collector records the
declared URL + filename + expected kind; this module classifies the status
after the attachment bytes have been fetched (or after fetch failure).
"""

from __future__ import annotations

import io
import os
import posixpath
import re
import zipfile
from dataclasses import dataclass
from typing import Any
from xml.etree import ElementTree as ET

from app.pdf import detect_pdf_integrity


# File-extension → expected kind
_EXT_KIND = {
    ".pdf": "pdf",
    ".doc": "doc",
    ".docx": "docx",
    ".xls": "xls",
    ".xlsx": "xlsx",
    ".zip": "archive",
    ".rar": "archive",
    ".jpg": "image",
    ".jpeg": "image",
    ".png": "image",
    ".gif": "image",
}

# File-magic bytes → detected kind
_MAGIC = [
    (b"%PDF", "pdf"),
    (b"PK\x03\x04", "docx/xlsx/zip"),  # office open xml or zip
    (b"\xd0\xcf\x11\xe0", "doc/xls"),  # ole2 (legacy office)
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"GIF8", "image/gif"),
    (b"Rar!\x1a\x07", "archive/rar"),
]


@dataclass
class AttachmentClassification:
    status: str  # ok (format only) | review_required | missing | mismatch | broken | encrypted
    detected_kind: str = ""
    notes: str = ""


def detect_kind_from_payload(payload: bytes | None) -> str:
    if not payload:
        return ""
    for magic, kind in _MAGIC:
        if payload.startswith(magic):
            return kind
    return ""


def detect_kind_from_filename(filename: str) -> str:
    if not filename:
        return ""
    ext = os.path.splitext(filename)[1].lower()
    return _EXT_KIND.get(ext, "")


# Inspect only in memory; never unpack files, follow links or run Office automation.
_MAX_BYTES = 32 * 1024 * 1024
_OFFICE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PACKAGE = "http://schemas.openxmlformats.org/package/2006/"
_PARTS = {
    "word/document.xml": ("docx", "wordprocessingml.document", "wordprocessingml", "document"),
    "xl/workbook.xml": ("xlsx", "spreadsheetml.sheet", "spreadsheetml", "workbook"),
}


def _pending(reason: str, kind: str = "") -> AttachmentClassification:
    return AttachmentClassification("review_required", kind, reason)


def _xml(zf: zipfile.ZipFile, name: str) -> ET.Element:
    if zf.getinfo(name).file_size > 8 * 1024 * 1024:
        raise ValueError("large_xml")
    raw = zf.read(name)
    if b"<!DOCTYPE" in raw or b"<!ENTITY" in raw or b"\0" in raw:
        raise ValueError("unsupported_xml")
    return ET.fromstring(raw)


def _office(zf: zipfile.ZipFile) -> AttachmentClassification:
    """Validate the OPC entry point and document structure, not just a directory name."""
    types = _xml(zf, "[Content_Types].xml")
    links = _xml(zf, "_rels/.rels")
    rel = "{" + _PACKAGE + "relationships}"
    ct = "{" + _PACKAGE + "content-types}"
    if types.tag != ct + "Types" or links.tag != rel + "Relationships":
        raise ValueError("invalid_package")
    targets = [r.get("Target", "").lstrip("/") for r in links.findall(rel + "Relationship")
               if r.get("Type") == _OFFICE + "/officeDocument" and r.get("TargetMode", "Internal") == "Internal"]
    if len(targets) != 1 or targets[0] not in _PARTS:
        return _pending("office_main_part_unverified", "archive/zip")
    path = targets[0]
    kind, mime, schema, tag = _PARTS[path]
    content_types = [e.get("ContentType") for e in types.findall(ct + "Override")
                     if e.get("PartName") == "/" + path]
    if content_types != ["application/vnd.openxmlformats-officedocument." + mime + ".main+xml"]:
        return _pending("office_type_unverified", kind)
    doc = _xml(zf, path)
    ns = "{http://schemas.openxmlformats.org/" + schema + "/2006/main}"
    if doc.tag != ns + tag:
        raise ValueError("invalid_document_root")
    if kind == "docx":
        if doc.find(ns + "body") is None:
            raise ValueError("missing_word_body")
    else:
        links = _xml(zf, "xl/_rels/workbook.xml.rels")
        destinations = {r.get("Id"): r.get("Target", "") for r in links.findall(rel + "Relationship")
                        if r.get("Type") == _OFFICE + "/worksheet" and r.get("TargetMode", "Internal") == "Internal"}
        sheets = doc.findall(f"{ns}sheets/{ns}sheet")
        if links.tag != rel + "Relationships" or not sheets:
            raise ValueError("missing_sheets")
        checked = set()
        for sheet in sheets:
            target = destinations[sheet.attrib["{" + _OFFICE + "}id"]]
            part = posixpath.normpath(posixpath.join("xl", target)).lstrip("/")
            if part in checked or not part.startswith("xl/worksheets/"):
                raise ValueError("unverified_sheet")
            checked.add(part)
            tree = _xml(zf, part)
            if tree.tag != ns + "worksheet" or tree.find(ns + "sheetData") is None:
                raise ValueError("missing_sheet_data")
    return AttachmentClassification("ok", kind, "office_structure_verified")


def _zip(payload: bytes) -> AttachmentClassification:
    kind = "archive/zip"
    if b"PK\x05\x06" not in payload[-65557:]:
        return _pending("zip_incomplete", kind)
    try:
        with zipfile.ZipFile(io.BytesIO(payload)) as zf:
            entries = zf.infolist()
            names = set(zf.namelist())
            if (not any(not entry.is_dir() and entry.file_size for entry in entries)
                    or len(entries) > 2048 or len(names) != len(entries)
                    or sum(e.file_size for e in entries) > 64 * 1024 * 1024
                    or any(e.flag_bits & 1 or e.compress_type not in (0, 8) for e in entries)
                    or any(name.lower().endswith("vbaproject.bin") for name in names)):
                return _pending("archive_structure_unverified", kind)
            if zf.testzip() is not None:
                return AttachmentClassification("broken", kind, "archive_crc_error")
            if "[Content_Types].xml" in names or any(n.startswith(("word/", "xl/")) for n in names):
                return _office(zf)
            return AttachmentClassification("ok", kind, "zip_crc_verified")
    except Exception:
        # A parser limitation is not proof that a named policy is wrong.
        return _pending("archive_or_office_unreadable", kind)


def _inspect(payload: bytes, detected: str) -> AttachmentClassification:
    if detected == "pdf":
        if not payload.rstrip().endswith(b"%%EOF"):
            return _pending("pdf_incomplete", detected)
        integrity = detect_pdf_integrity(payload)
        if integrity == "ok":
            return AttachmentClassification("ok", detected, "pdf_readable_text_layer")
        if integrity == "encrypted":
            return AttachmentClassification("encrypted", detected, "pdf_encrypted")
        if integrity in {"corrupted", "zero_pages", "blank"}:
            return AttachmentClassification("broken", detected, "pdf_" + integrity)
        return _pending("pdf_" + integrity, detected)
    if detected == "docx/xlsx/zip":
        return _zip(payload)
    if detected.startswith("image/"):
        from PIL import Image
        try:
            with Image.open(io.BytesIO(payload)) as image:
                if image.width * image.height > 16_000_000 or getattr(image, "n_frames", 1) != 1:
                    return _pending("image_unverified", detected)
                image.verify()
            with Image.open(io.BytesIO(payload)) as image:
                image.load()
        except Exception:
            return _pending("image_unreadable", detected)
        return AttachmentClassification("ok", detected, "image_decoded")
    return _pending("format_has_no_verified_parser", detected)


def classify_attachment(
    *,
    url: str,
    filename: str,
    expected_kind: str,
    payload: bytes | None,
    fetch_error: str = "",
) -> AttachmentClassification:
    """Only an explicit missing response establishes ATT-001; file headers are hints."""
    if fetch_error.strip():
        if re.match(r"^(?:http(?:/\d(?:\.\d)?)?\s*[:=]?\s*|status(?:_code)?\s*[:=]\s*)?"
                    r"(404|410)(?:\s|:|$)", fetch_error.strip(), re.I):
            return AttachmentClassification("missing", notes=fetch_error)
        return _pending(fetch_error)
    if not payload:
        return _pending("payload_unavailable" if payload is None else "empty_payload")
    if len(payload) > _MAX_BYTES:
        return _pending("payload_exceeds_inspection_limit")
    detected = detect_kind_from_payload(payload)
    declared = expected_kind or detect_kind_from_filename(filename)
    if not detected:
        if payload.startswith((b"PK", b"%PD")):
            return _pending("file_header_incomplete")
        if payload.lstrip().startswith(b"<") or declared in {"doc", "xls", "archive"}:
            return _pending("unexpected_response_or_unsupported_format")
        return AttachmentClassification("broken", notes="unknown_magic_bytes")
    result = _inspect(payload, detected)
    if result.status != "ok":
        return result
    kind = result.detected_kind.split("/")[0]
    if declared and declared != kind:
        return AttachmentClassification("mismatch", result.detected_kind,
                                        f"declared={declared}; detected={result.detected_kind}")
    return result


def attachment_findings(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Convert classified attachment records to ATT-001~003 findings."""
    findings: list[dict[str, Any]] = []
    for r in records:
        status = r.get("status", "")
        if status == "ok":
            continue
        rule_code = {
            "missing": "ATT-001",
            "mismatch": "ATT-002",
            # ATT-003 needs independent name/content evidence, not a decoder failure.
        }.get(status, "")
        if not rule_code:
            continue
        findings.append({
            "rule_code": rule_code,
            "category": "attachment",
            "severity": "high" if rule_code in ("ATT-001", "ATT-002") else "medium",
            "detail": f"附件 {r.get('url','')} status={status} notes={r.get('notes','')}",
            "page_value": r.get("filename", ""),
            "body_value": r.get("expected_kind", ""),
            "pdf_value": r.get("detected_kind", ""),
            "machine_status": "suspected",
            "allow_customer_output": True,
        })
    return findings
