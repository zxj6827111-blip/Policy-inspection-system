from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
import uuid
from collections import Counter
from datetime import datetime
from functools import lru_cache
from pathlib import Path

from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from chinese_calendar import is_workday

from app.config import EXPORT_DIR, SCAN_TARGETS, ensure_directories, resolve_target
from app.db import Database
from app.rules import DOC_NUMBER_RE, WorkdayCalendar, normalize_document_number
from app.findings_model import EFFECTIVE_FINDING_SQL, is_customer_formal_problem
from app import regional_coverage as coverage
from app.regional_targets import regional_checks, regional_targets
from app.task_snapshot import (
    UNKNOWN, finding_rows, regional_link_reviews, regional_policy_checks, snapshot_fields,
)


HEAD_FILL = PatternFill("solid", fgColor="1F4E78")
ALERT_FILL = PatternFill("solid", fgColor="FCE4D6")
LARGE_SHEET_ROW_THRESHOLD = 5_000
EXPORT_CACHE_VERSION = 11

_WORKDAY_CALENDAR = WorkdayCalendar(provider=is_workday)
_FALLBACK_WORKDAY_CALENDAR = WorkdayCalendar()
_EXPORT_LOCKS: dict[int, threading.Lock] = {}
_EXPORT_LOCKS_GUARD = threading.Lock()


def _excel_date(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(value).date()
    except (TypeError, ValueError):
        return value


def _workday_count(detail: str):
    match = re.search(r"相隔\s*(\d+)\s*个工作日", detail or "")
    return int(match.group(1)) if match else None


def _document_number_parts(value: str) -> tuple[str, int | None, int | None, str]:
    if value == UNKNOWN:
        return "", None, None, UNKNOWN
    normalized = normalize_document_number(value or "")
    match = DOC_NUMBER_RE.search(normalized)
    if not match:
        return "", None, None, normalized
    return match.group(1), int(match.group(2)), int(match.group(3)), normalized


@lru_cache(maxsize=32_768)
def _cached_timeliness(authored, published) -> tuple[int | None, str]:
    if not authored or not published:
        return None, "待复核"
    if published < authored:
        return 0, "日期倒置"
    try:
        count = _WORKDAY_CALENDAR.count_between(authored, published)
    except NotImplementedError:
        count = _FALLBACK_WORKDAY_CALENDAR.count_between(authored, published)
    return count, "超期" if count > 20 else "合规"


def _timeliness(authored, published) -> tuple[int | None, str]:
    return _cached_timeliness(authored, published)


def _human_status_cell(finding: dict) -> str:
    # Unreviewed machine findings are not human approvals. Retain the old raw
    # state in the API while flagging unverifiable legacy labels in the file.
    if finding["review_provenance"] == "none":
        return finding.get("human_status") or ""
    return finding["human_status_label"]


def _format_sheet(sheet, *, lightweight: bool = False) -> None:

    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions
    for cell in sheet[1]:
        cell.fill = HEAD_FILL
        cell.font = Font(color="FFFFFF", bold=True)
        cell.alignment = Alignment(horizontal="center", vertical="center")
    for column in range(1, sheet.max_column + 1):
        values = [str(sheet.cell(row, column).value or "") for row in range(1, min(sheet.max_row, 100) + 1)]
        width = min(max(max((len(v) for v in values), default=8) + 2, 10), 48)
        sheet.column_dimensions[get_column_letter(column)].width = width
    if lightweight:
        return
    for row in sheet.iter_rows(min_row=2):
        for cell in row:
            cell.alignment = Alignment(vertical="top", wrap_text=True)
            if isinstance(cell.value, (datetime,)):
                cell.number_format = "yyyy-mm-dd hh:mm:ss"
            elif hasattr(cell.value, "year") and hasattr(cell.value, "month") and hasattr(cell.value, "day"):
                cell.number_format = "yyyy-mm-dd"
            elif isinstance(cell.value, int):
                cell.number_format = "0"


_UNMAPPED = re.compile(
    r"(?:(?:https?:)?//(?:www\.)?suqian\.gov\.cn)?/zcwjk/unresolved/"
    r"([^\s/?#\"'<>]*?)(?:\.shtml|(?=[\s/?#\"'<>]|$))",
    re.IGNORECASE,
)


def _export_text(value: str) -> str:
    value = ILLEGAL_CHARACTERS_RE.sub("�", value).replace("\ufffe", "�").replace("\uffff", "�")
    if "unresolved" in value.lower():
        value = _UNMAPPED.sub(lambda m: f"未映射（库存编号：{m[1] or '未知'}）", value.replace(r"\/", "/"))
    return value


def _link_target(value: str) -> str | None:
    """链接列只对真实链接设超链接；带说明后缀的证据列取开头的 URL 作为跳转目标。"""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text.startswith(("http://", "https://")) or "未映射（库存编号：" in text:
        return None
    if not re.search(r"[\s；;，,。]", text):
        return text
    match = re.match(r"https?://[^\s；;，,。]+", text)
    return match.group(0) if match else None


def _write_sheet(workbook: Workbook, name: str, headers: list[str], rows: list[tuple]) -> None:
    sheet = workbook.create_sheet(name)
    sheet.append(headers)
    for row_index, row in enumerate(rows, 2):
        # 网页及复核文字必须按文本导出，不能让公式、错误常量或非法 XML 字符破坏工作簿。
        safe_row = [
            _export_text(value) if isinstance(value, str) else value for value in row
        ]
        sheet.append(safe_row)
        for column, value in enumerate(safe_row, 1):
            if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@", "#")):
                sheet.cell(row_index, column).data_type = "s"
    lightweight = len(rows) > LARGE_SHEET_ROW_THRESHOLD
    if lightweight:
        # 大表逐格套样式会使 2 万余行明细导出卡住数分钟；保留链接、表头、筛选和冻结即可。
        link_column = len(headers)
        for row_index in range(2, sheet.max_row + 1):
            cell = sheet.cell(row_index, link_column)
            target = _link_target(cell.value)
            if target:
                cell.hyperlink = target
                cell.style = "Hyperlink"
    else:
        alert_sheet = name in {"超期与日期问题", "文号与机构问题", "外链问题", "元数据问题",
                               "本期整改销号", "PDF 与附件问题", "异常归档问题", "重复数据问题",
                               "双渠道对账差异", "阅办联动问题", "媒体资源问题", "政策解读问题",
                               "整改任务跟踪"}
        for row in sheet.iter_rows(min_row=2):
            for cell in row:
                target = _link_target(cell.value)
                if (target
                        and (name not in {"关联待核", "关联核查", "专项核验"}
                             or headers[cell.column-1] == "原页链接"
                             or (name != "关联核查" and cell.column == len(headers)))):
                    cell.hyperlink = target
                    cell.style = "Hyperlink"
                if alert_sheet:
                    cell.fill = ALERT_FILL
    _format_sheet(sheet, lightweight=lightweight)
    if name in {"核查范围", "问题汇总"} and any("本轮选样" in str(row[4]) for row in rows):
        sheet.column_dimensions["E"].width = 74
        for i, row in enumerate(rows, 2):
            sheet.row_dimensions[i].height = max(70, min(330, 20 * (len(str(row[4])) // 31 + 1)))


def _export_cache_paths(job_id: int, *, formal_only: bool = False) -> tuple[Path, Path]:
    suffix = "客户正式问题" if formal_only else "当前结果"
    stem = EXPORT_DIR / f"政策巡检结果_任务{job_id}_{suffix}"
    return stem.with_suffix(".xlsx"), stem.with_suffix(".json")


def _export_input_signature(job: sqlite3.Row, **collections) -> str:
    """Hash actual ordered input values, not lossy row counts, lengths or MAX dates."""
    digest = hashlib.sha256()

    def add(value) -> None:
        digest.update(json.dumps(value, sort_keys=True, ensure_ascii=False, default=str).encode())
        digest.update(b"\n")

    add([EXPORT_CACHE_VERSION, dict(job)])
    for name, rows in collections.items():
        add(name)
        for row in rows:
            add(dict(row))
    return digest.hexdigest()


def _file_digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _cached_export_matches(output: Path, metadata_path: Path, signature: str) -> bool:
    try:
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        return (
            isinstance(metadata, dict)
            and metadata.get("version") == EXPORT_CACHE_VERSION
            and metadata.get("signature") == signature
            and metadata.get("xlsx_sha256") == _file_digest(output)
        )
    except (OSError, ValueError):
        return False


def _write_cache_metadata(metadata_path: Path, signature: str, xlsx_digest: str) -> None:
    temporary = metadata_path.with_name(f".{metadata_path.name}.{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_text(
            json.dumps({"version": EXPORT_CACHE_VERSION, "signature": signature,
                        "xlsx_sha256": xlsx_digest}, ensure_ascii=False),
            encoding="utf-8",
        )
        temporary.replace(metadata_path)
    finally:
        temporary.unlink(missing_ok=True)


def _export_lock(job_id: int) -> threading.Lock:
    with _EXPORT_LOCKS_GUARD:
        return _EXPORT_LOCKS.setdefault(job_id, threading.Lock())


def export_job(db: Database, job_id: int) -> Path:
    with _export_lock(job_id):
        return _export_job_locked(db, job_id)


def download_bytes(db: Database, job_id: int, *, formal_only: bool = False) -> tuple[str, bytes]:
    """Pin the response to one revision even when the next review replaces the cached file."""
    with _export_lock(job_id):
        path = _export_job_locked(db, job_id, formal_only=formal_only)
        return path.name, path.read_bytes()


def _save_export(workbook: Workbook, output: Path, metadata_path: Path, signature: str) -> Path:
    temporary_output = output.with_name(f".{output.stem}.{uuid.uuid4().hex}.xlsx")
    try:
        workbook.save(temporary_output)
        xlsx_digest = _file_digest(temporary_output)
        temporary_output.replace(output)
        _write_cache_metadata(metadata_path, signature, xlsx_digest)
        return output
    finally:
        temporary_output.unlink(missing_ok=True)


def _export_job_locked(db: Database, job_id: int, *, formal_only: bool = False) -> Path:
    ensure_directories()
    with db.connect() as conn:
        # One SQLite read transaction: the workbook, review decisions and cache
        # signature must never come from different concurrent revisions.
        conn.execute("BEGIN")
        job = conn.execute(
            "SELECT * FROM scan_jobs WHERE id=? AND deleted_at IS NULL", (job_id,)
        ).fetchone()
        if not job:
            raise ValueError("扫描任务不存在")
        output, metadata_path = _export_cache_paths(job_id, formal_only=formal_only)
        findings = finding_rows(conn, f"f.job_id=? AND {EFFECTIVE_FINDING_SQL}", (job_id,))
        findings.sort(key=lambda r: (r["district"], r["document_id"], r["id"]))
        documents = {}
        for raw in conn.execute(
            """SELECT id,document_id,captured_at,raw_json,source_snapshot_id
               FROM document_snapshots WHERE job_id=? ORDER BY document_id""",
            (job_id,),
        ):
            documents[raw["document_id"]] = {
                "snapshot_id": raw["id"], "source_snapshot_id": raw["source_snapshot_id"],
                "document_id": raw["document_id"], "captured_at": raw["captured_at"],
                **snapshot_fields(raw["raw_json"]),
            }
        unverified = snapshot_fields(None)

        def rows(query: str) -> list[dict]:
            return [dict(row) for row in conn.execute(query, (job_id,))]

        def attach(record: dict, doc: dict) -> None:
            record.update({key: doc[key] for key in ("district", "source_id", "source_site", "title", "url")})

        links = rows(
            """SELECT * FROM link_checks WHERE job_id=? AND visible=1 AND review_status='confirmed'
               AND TRIM(COALESCE(source_area,''))!='' AND TRIM(COALESCE(source_page_url,''))!=''
               AND result IN ('broken','error') ORDER BY document_id,id"""
        )
        link_reviews = regional_link_reviews(conn, job_id)
        policy_checks = regional_policy_checks(conn, job_id)
        targets = regional_targets(conn, job_id)
        selected = coverage.selections(conn, job_id)
        summary = coverage.summaries(selected, policy_checks, targets)
        checks = regional_checks(conn, job_id)
        pending_by_doc = Counter(link["document_id"] for link in link_reviews)
        for link in links:
            attach(link, documents.get(link["document_id"], unverified))
            link["document_url"] = link.pop("url")
        item_results = rows(
            """SELECT s.*,COALESCE(s.document_id,s.reused_document_id) AS effective_document_id
               FROM scan_item_results s WHERE s.job_id=?
               ORDER BY s.source_label,s.page_number,s.item_index,s.id"""
        )
        regional_dates = rows(
            """SELECT o.document_id, o.outcome, o.snapshot_hash FROM rule_observations o
               JOIN document_snapshots d USING (document_id, job_id)
               WHERE o.job_id=? AND o.rule_code='DATE-001' AND o.snapshot_hash<>''
               ORDER BY o.document_id"""
        )
        events = rows("SELECT * FROM job_events WHERE job_id=? ORDER BY id")
        action_rows = rows(
            """SELECT district,action,COUNT(*) count FROM scan_job_documents
               WHERE job_id=? GROUP BY district,action ORDER BY district,action"""
        )
        closed_transitions = rows(
            """SELECT c.*,e.recorded_at AS effective_at
               FROM effective_finding_closures c JOIN finding_closure_events e ON e.id=c.closure_event_id
               WHERE c.job_id=? ORDER BY c.document_id,c.id"""
        )

        # Archive observations can identify a scan. M4 pair records are global:
        # a document's presence in the job does not make them findings of that job.
        archive_rows_raw = rows(
            """SELECT af.*, ao.job_id AS observation_job
               FROM archive_findings af
               LEFT JOIN archive_observations ao ON ao.document_id=af.document_id
                 AND ao.id=COALESCE(af.second_observation_id, af.first_observation_id)
               WHERE ao.job_id=?1 OR (ao.job_id IS NULL AND af.document_id IN (
                   SELECT document_id FROM scan_job_documents WHERE job_id=?1
               )) ORDER BY af.document_id, af.id"""
        )
        duplicate_rows_raw = rows(
            """WITH scope AS (SELECT document_id FROM scan_job_documents WHERE job_id=?)
               SELECT * FROM duplicate_pairs WHERE document_id_a IN scope OR document_id_b IN scope
               ORDER BY id"""
        )
        recon_rows_raw = rows(
            """WITH scope AS (SELECT document_id FROM scan_job_documents WHERE job_id=?)
               SELECT * FROM reconciliation_matches
               WHERE municipal_document_id IN scope OR district_document_id IN scope ORDER BY id"""
        )
        for entry in archive_rows_raw:
            attach(entry, documents.get(entry["document_id"], unverified))
            if entry["observation_job"] != job_id:
                entry["global_reference"] = True
        for entry in duplicate_rows_raw:
            for side in ("a", "b"):
                doc = documents.get(entry[f"document_id_{side}"], unverified)
                for key in ("source_id", "source_site", "title", "url"):
                    entry[f"{key}_{side}"] = doc[key]
            entry["global_reference"] = True
        for entry in recon_rows_raw:
            for side in ("municipal", "district"):
                doc = documents.get(entry[f"{side}_document_id"], unverified)
                for key in ("source_id", "source_site", "title"):
                    entry[f"{side}_{key}"] = doc[key]
            entry["global_reference"] = True
        for entry in archive_rows_raw + duplicate_rows_raw + recon_rows_raw:
            if entry.get("global_reference"):
                entry["notes"] = "全局参考，未绑定本任务，不计入本次正式问题。" + entry["notes"]

        reading_rows_raw = rows(
            """SELECT * FROM reading_linkage_checks WHERE job_id=? AND rule_code!=''
               ORDER BY document_id,id"""
        )
        media_rows_raw = rows(
            """SELECT * FROM media_checks WHERE job_id=? AND rule_code!=''
               ORDER BY document_id,id"""
        )
        interp_rows_raw = rows(
            """SELECT ic.*, pi.document_id, pi.interpretation_type, pi.interpretation_url,
                      pi.title AS interp_title
               FROM interpretation_checks ic JOIN policy_interpretations pi ON pi.id=ic.interpretation_id
               WHERE ic.job_id=? AND ic.rule_code!='' ORDER BY pi.document_id,ic.id"""
        )
        for entry in reading_rows_raw + media_rows_raw + interp_rows_raw:
            attach(entry, documents.get(entry["document_id"], unverified))
        for entry in interp_rows_raw:
            entry["doc_title"] = entry.pop("title")
        rect_rows_raw = rows(
            f"""SELECT rt.* FROM rectification_tasks rt JOIN rule_findings f
                  ON f.id=rt.finding_id AND f.document_id=rt.document_id AND f.rule_code=rt.rule_code
                WHERE f.job_id=? AND {EFFECTIVE_FINDING_SQL} ORDER BY rt.document_id,rt.id"""
        )
        by_finding_id = {f["id"]: f for f in findings}
        for entry in rect_rows_raw:
            title = entry["title"]
            attach(entry, by_finding_id[entry["finding_id"]])
            entry["doc_title"], entry["title"] = entry["title"], title

        signature = _export_input_signature(
            job, scope=[{'formal_only': formal_only}], selection=selected, policy_checks=policy_checks, targets=targets,
            findings=findings, documents=documents.values(), items=item_results, scoped_ledger=checks,
            actions=action_rows, regional_dates=regional_dates, links=links, link_reviews=link_reviews, transitions=closed_transitions, events=events,
            archive=archive_rows_raw, duplicates=duplicate_rows_raw, reconciliation=recon_rows_raw,
            reading=reading_rows_raw, media=media_rows_raw, interpretation=interp_rows_raw,
            rectifications=rect_rows_raw,
            rectification_history=rows(
                f"""SELECT h.* FROM rectification_status_history h
                    JOIN rectification_tasks rt ON rt.id=h.task_id
                    JOIN rule_findings f ON f.id=rt.finding_id AND f.document_id=rt.document_id
                        AND f.rule_code=rt.rule_code
                    WHERE f.job_id=? AND {EFFECTIVE_FINDING_SQL} ORDER BY h.id"""
            ),
            specialist_checks=rows(
                """SELECT * FROM m3_scoped_checks WHERE job_id=? ORDER BY document_id,object_key"""
            ),
            decisions=rows("""SELECT r.* FROM review_decisions r JOIN rule_findings f
                              ON f.id=r.finding_id WHERE f.job_id=? ORDER BY r.id"""),
            reviews=rows("""SELECT r.* FROM finding_reviews r JOIN rule_findings f
                            ON f.id=r.finding_id WHERE f.job_id=? ORDER BY r.id"""),
        )
        if _cached_export_matches(output, metadata_path, signature):
            return output

    # 问题汇总仅统计客户正式问题；明细表仍输出全部 finding（含 AGENCY 线索）。
    formal_findings = [f for f in findings if f.get("is_customer_formal")]

    workbook = Workbook()
    workbook.remove(workbook.active)
    # Keep every list occurrence, but count a formal finding once: an actual
    # inspection takes precedence over reuses of the same destination.
    selected_values = json.loads(job["districts_json"])
    sources = []
    for value in selected_values:
        try:
            label = resolve_target(value).label
        except ValueError:
            label = value
        if label not in sources:
            sources.append(label)
    for source in summary:
        if source not in sources:
            sources.append(source)
    owner_by_revision = {}
    for item in item_results:
        doc_id = item["effective_document_id"]
        if doc_id is None:
            continue
        version = (doc_id, documents.get(doc_id, unverified)["snapshot_sha256"])
        previous = owner_by_revision.get(version)
        if previous is None or (
            item["detail_status"].startswith("checked_")
            and not previous["detail_status"].startswith("checked_")
        ):
            owner_by_revision[version] = item
    categories: dict[tuple[str, str], int] = {}
    issues_by_item: dict[int, list[dict]] = {}
    for finding in formal_findings:
        doc_id = finding["document_id"]
        version = (doc_id, finding["snapshot_sha256"])
        item = owner_by_revision.get(version)
        if item is None:
            # A specialist/legacy finding may lack a list occurrence. Preserve
            # it without inventing a page position, source or a successful scan.
            item = {
                "id": -finding["id"], "effective_document_id": doc_id,
                "source_label": finding["source_site"] or finding["district"],
                "channel_id": "", "page_number": None, "item_index": None,
                "listed_date": None, "title": finding["title"], "url": finding["url"],
                "source_id": finding["source_id"], "topic_category": "",
                "disclosure_attribute": "", "authored_date": finding["authored_date"],
                "page_document_number": finding["page_document_number"],
                "published_date": finding["published_date"], "issuing_agency": finding["issuing_agency"],
                "missing_fields_json": "[]", "detail_status": "无列表项记录",
                "baseline_job_id": None, "header_detected": None, "reason": "仅有问题记录，未核实列表位置",
            }
            owner_by_revision[version] = item
            item_results.append(item)
        issues_by_item.setdefault(item["id"], []).append(finding)
        source = item["source_label"] or finding["source_site"] or finding["district"] or UNKNOWN
        if source not in sources:
            sources.append(source)
        key = (source, finding["category"])
        categories[key] = categories.get(key, 0) + 1
    coverage_label = "完整" if job["coverage_status"] == "complete" else "未完成"
    remaining = max(int(job["estimated_total"]) - int(job["examined_count"]), 0)
    totals_by_district = json.loads(job["total_by_district_json"] or "{}")
    examined_by_district = json.loads(job["examined_by_district_json"] or "{}")
    actions_by_district: dict[str, dict[str, int]] = {}
    for row in action_rows:
        actions_by_district.setdefault(row["district"], {})[row["action"]] = int(row["count"])
    if len(sources) == 1:
        source = sources[0]
        totals_by_district.setdefault(source, int(job["estimated_total"]))
        examined_by_district.setdefault(source, int(job["examined_count"]))
    # 尚未开始或中途暂停时也应明确标明“列表未完成”，不能按无问题结案。
    local_coverage = {
        r.label: {"checked": 0, "review": 0, "out_of_scope": 0, "displayed": 0} for r in SCAN_TARGETS.values()
        if r.key.startswith(("huaian_", "suqian_")) and r.label in sources
    }
    pending_findings = Counter(
        f["source_site"] for f in findings
        if not f.get("is_customer_formal") and f.get("ui_bucket") in {
            "suspected", "collection_error", "insufficient_data"
        }
    )
    pending_by_source = Counter(documents[r["document_id"]]["source_site"] for r in link_reviews)
    scoped_pending = Counter(r["source_site"] for r in checks if r["status"] in {"待核", "未判定"})
    response_only = Counter(
        r["source_site"] for r in targets if r["status"] in {"仅链接可达", "取得文件响应"}
    )
    for entry in item_results:
        if not str(entry.get("target_key") or "").startswith(("huaian_", "suqian_")):
            continue
        if entry["page_number"] == 0 and entry["item_index"] < 0:
            continue
        counts = local_coverage.setdefault(
            entry["source_label"], {"checked": 0, "review": 0, "out_of_scope": 0, "displayed": 0}
        )
        if entry["detail_status"] in ("checked_complete", "checked_incomplete", "content_missing"):
            counts["checked"] += 1
        elif entry["detail_status"] == "content_displayed":
            counts["checked"] += 1
            counts["displayed"] += 1
        elif entry["detail_status"] in ("exception", "detail_review"):
            counts["review"] += 1
        elif entry["detail_status"] == "out_of_scope":
            counts["out_of_scope"] += 1
    summary_rows = []
    for source in sources:
        source_categories = [
            (category, count) for (name, category), count in sorted(categories.items()) if name == source
        ]
        if not source_categories:
            source_categories = [("无已发现问题", 0)]
        source_total = int(totals_by_district.get(source, 0))
        source_examined = int(examined_by_district.get(source, 0))
        source_actions = actions_by_district.get(source, {})
        source_processed = int(source_actions.get("processed", 0))
        source_skipped = int(source_actions.get("skipped", 0))
        source_remaining = max(source_total - source_examined, 0)
        label = coverage_label
        if source in local_coverage:
            counts = local_coverage[source]
            source_processed = counts["checked"]
            source_skipped = max(source_examined - source_processed, 0)
            details = summary.get(source, {})
            label = (f"列表{coverage_label}；详情待核 {counts['review']} 条；"
                     f"正文以图片/PDF展示（显示问题） {counts['displayed']} 条；"
                     f"范围外（上级来源，不纳入本级核验） {counts['out_of_scope']} 条；"
                     + details.get("summary","选样台账不可还原，未推定全项通过"))
            if pending_by_source[source]:
                label += f"；关联链接待核 {pending_by_source[source]} 项"
            if pending_findings[source]:
                label += f"；问题线索待复核 {pending_findings[source]} 项"
            if response_only[source]:
                label += f"；取得关联响应 {response_only[source]} 项（不代表全文核实）"
            if scoped_pending[source]:
                label += f"；附件/PDF/OCR 记录待核 {scoped_pending[source]} 项"
            if (details.get("pending", True) or counts["review"] or pending_by_source[source] or pending_findings[source]
                    or response_only[source] or scoped_pending[source]
                    or source_remaining or coverage_label != "完整") and (
                source_categories == [("无已发现问题", 0)]
            ):
                source_categories = [("暂无正式问题，仍有待核", 0)]
        for category, count in source_categories:
            summary_rows.append((
                source, category, count, job["status"], label, source_examined,
                source_processed, source_skipped, source_total, source_remaining,
                job["pause_reason"] or job["last_error"],
            ))
    if formal_only or local_coverage or policy_checks:
        # 不从分类工作表往回推：同一裁定来源、同一任务快照、一条有效问题一行。
        _write_sheet(
            workbook, "客户正式问题",
            ["任务ID", "问题ID", "扫描来源", "文件标题", "发文字号", "规则", "问题类别", "问题详情",
             "页面值", "对照值", "证据", "人工复核", "采集时间", "原页链接"],
            [(job_id, f["id"], f["source_site"] or f["district"], f["title"], f["page_document_number"],
              f["rule_code"], f["category"], f["detail"], f["page_value"], f["body_value"], f["evidence"],
              f["human_status_label"], f["snapshot_captured_at"], f["url"]) for f in formal_findings],
        )
    if formal_only:
        # 只发问题与范围，不附采集日志、用户备注、未核线索或隐藏的明细表。
        _write_sheet(
            workbook, "核查范围",
            ["扫描来源", "类别", "客户正式问题数", "任务状态", "覆盖情况", "列表条目", "详情检查",
             "复用/跳过", "预计条目", "预计剩余", "任务ID", "范围说明"],
            [(*row[:10], job_id, "仅列本任务当前正式问题。未核实不等于通过；结果不是法律效力认定。")
             for row in summary_rows],
        )
        return _save_export(workbook, output, metadata_path, signature)
    _write_sheet(
        workbook, "问题汇总",
        ["扫描来源", "问题类型", "客户正式问题数", "扫描状态", "扫描完整度", "已覆盖", "详情检查", "复用/跳过",
         "预计总数", "预计剩余", "暂停/未完成原因"], summary_rows,
    )

    if local_coverage or policy_checks:
        workbook.move_sheet("问题汇总", offset=-1)
        workbook.active = workbook["问题汇总"]
        _write_sheet(
            workbook, "复核明细",
            ["任务ID", "问题ID", "来源", "文件标题", "发文字号", "规则", "问题详情", "页面值", "对照值",
             "证据", "机器状态", "人工复核", "是否客户正式问题", "复核备注", "快照状态", "快照SHA256", "原页链接"],
            [(job_id, f["id"], f["source_site"] or f["district"], f["title"], f["page_document_number"],
              f["rule_code"], f["detail"], f["page_value"], f["body_value"], f["evidence"],
              f["machine_status"], f["human_status_label"], "是" if f["is_customer_formal"] else "否",
              f["review_note"], f["snapshot_status"], f["snapshot_sha256"], f["url"]) for f in findings],
        )
        _write_sheet(
            workbook, "文件核查",
            ["任务ID", "来源", "文件标题", "规则", "核查项", "核查状态", "原始证据", "建议", "依据链接",
             "快照SHA256", "原页链接"],
            [(job_id, r["source_site"], r["title"], r["rule_code"], r["label"], r["status"],
              r["evidence"], r["advice"], r["reference_url"], r["snapshot_sha256"], r["url"])
             for r in policy_checks],
        )

        if selected:
            _write_sheet(
                workbook, "选样对账",
                ["来源","页码","序位","原题","归档状态","原因","目录摘要","快照摘要","选样时间","原页链接"],
                [(s["source_label"],s["page_number"],s["item_index"],s["title"],coverage.status(s),s["reason"],
                  s["list_digest"],s["snapshot_hash"],s["selected_at"],
                  "" if "/zcwjk/unresolved/" in s["url"] else s["url"]) for s in selected],
            )
        _write_sheet(
            workbook, "关联核查",
            ["任务ID", "文件ID", "快照ID", "文件标题", "类型", "响应核查", "目标地址（仅文本）", "证据", "仍需核实",
             "检查时间", "快照SHA256", "原页链接","内容核对","内容SHA256","控件序位"],
            [(job_id, r["document_id"], r["snapshot_id"], r["title"], r["label"], r["status"],
              r["target_url"], r["evidence"], r["advice"], r["checked_at"], r["snapshot_sha256"], r["url"],
              r["content_status"], r["content_hash"], r["anchor_index"]+1) for r in targets],
        )

        if checks:
            _write_sheet(
                workbook, "专项核验",
                ["任务ID", "文件ID", "文件标题", "类别", "核验状态", "检查依据", "核验范围", "核验或提交时间",
                 "目标地址（仅文本）", "本次内容SHA256", "快照SHA256", "原页链接"],
                [(job_id, r["document_id"], r["title"], r["label"], r["status"], r["evidence"], r["advice"],
                  r["checked_at"], r["target_url"], r["content_hash"], r["snapshot_sha256"], r["url"])
                 for r in checks],
            )

    date_rows = [(f["source_site"] or f["district"] or UNKNOWN, f["district"], f["source_id"], f["title"], _excel_date(f["authored_date"]),
                  _excel_date(f["published_date"]), _workday_count(f["detail"]),
                  "日期倒置" if f["rule_code"] == "DATE-002" else "超期", f["page_document_number"],
                  "页面" if f["page_document_number"] != UNKNOWN else "未知", f["rule_code"], f["detail"], f["review_status"],
                  f.get("machine_status") or "", _human_status_cell(f), f.get("rule_version") or "",
                  "是" if f.get("is_customer_formal") else "否", f["url"])
                 for f in findings if f["category"] == "日期问题"]
    _write_sheet(workbook, "超期与日期问题", ["栏目名称", "区县", "文件ID", "标题", "成文日期", "发布日期", "工作日差", "时效状态", "文号", "文号来源", "规则", "问题详情", "复核状态", "机器状态", "人工状态", "规则版本", "是否客户正式问题", "链接"], date_rows)

    doc_rows = []
    for finding in findings:
        if finding["category"] not in {"文号问题", "机构问题"}:
            continue
        number_type, number_year, number_index, combined = _document_number_parts(finding["page_document_number"])
        doc_rows.append((finding["source_site"] or finding["district"] or UNKNOWN, finding["district"], finding["source_id"], finding["title"],
                         _excel_date(finding["authored_date"]), number_type, number_year, number_index, combined,
                         "页面" if finding["page_document_number"] != UNKNOWN else "未知", finding["issuing_agency"], finding["body_value"], finding["rule_code"],
                         finding["detail"], finding["evidence"], finding["review_status"],
                         finding.get("machine_status") or "", _human_status_cell(finding),
                         finding.get("rule_version") or "",
                         "是" if finding.get("is_customer_formal") else "否", finding["url"]))
    _write_sheet(workbook, "文号与机构问题", ["栏目名称", "区县", "文件ID", "标题", "成文日期", "文号类型", "文号年份", "文号编号", "组合文号", "文号来源", "发文机构", "正文值", "问题类型", "问题详情", "证据", "复核状态", "机器状态", "人工状态", "规则版本", "是否客户正式问题", "链接"], doc_rows)

    link_rows = [
        (
            r["source_site"] or r["district"] or UNKNOWN, r["district"], r["title"], r["link_kind"], r["source_area"],
            r["link_text"], r["source_page_url"], r["original_url"], r["final_url"], r["status_code"],
            r["result"], r["error_type"], r["evidence"], r["redirect_chain_json"], r["page_title"],
            r["checked_at"], r["document_url"],
        )
        for r in links
    ]
    _write_sheet(
        workbook, "外链问题",
        ["来源", "区县", "文件标题", "关联类型", "页面位置", "控件文字", "控件所在页面", "原始URL",
         "最终URL", "状态码", "检查结果", "错误类型", "错误证据", "重定向链", "页面标题", "检查时间", "文件链接"],
        link_rows,
    )

    status_names = {
        "checked_complete": "表头完整，已检查",
        "checked_incomplete": "表头不完整，已记录问题",
        "no_header_pass": "无表头 PASS",
        "reused_baseline_detail": "基线复用（有表头）",
        "reused_baseline_no_header": "基线复用（无表头 PASS）",
        "reused_current_detail": "当期 URL 复用（有表头）",
        "reused_current_no_header": "当期 URL 复用（无表头 PASS）",
        "exception": "采集异常，待核验",
        "detail_review": "仅保留页面和链接，待人工核验",
        "content_missing": "已检查，正文缺失问题",
        "content_displayed": "已检查，正文以图片/PDF展示（显示问题）",
        "out_of_scope": "范围外（上级来源，不纳入本级核验）",
    }
    date_review_docs = {f["document_id"] for f in findings if f["rule_code"] == "JS-DATE-003"}
    # 地方任务以实际采集时的观察结论为准，不以当前日历补出历史超期或合规结论。
    regional_date_codes = {
        r["document_id"]: r["outcome"] for r in regional_dates
        if r["snapshot_hash"] == documents.get(r["document_id"], {}).get("snapshot_sha256")
    }
    all_rows = []
    metadata_rows = []
    for item_result in item_results:
        doc_findings = issues_by_item.get(item_result["id"], [])
        if doc_findings:
            # A listing can be stale or abbreviated; never display a later
            # document number or agency beside an earlier issue.
            snapshot = doc_findings[0]
            item_result = dict(item_result)
            for field in ("title", "source_id", "url", "authored_date", "published_date",
                          "issuing_agency", "page_document_number"):
                item_result[field] = snapshot[field]
        issue_codes = "、".join(finding["rule_code"] for finding in doc_findings)
        issue_details = "；".join(
            f"{finding['detail']}【{finding['human_status_label']}】"
            if finding["review_provenance"] in ("unverified", "legacy_record") else finding["detail"]
            for finding in doc_findings
        )
        try:
            missing_fields = json.loads(item_result["missing_fields_json"] or "[]")
        except json.JSONDecodeError:
            missing_fields = ["缺失字段记录格式异常"]
        authored = _excel_date(item_result["authored_date"])
        published = _excel_date(item_result["published_date"])
        if item_result["effective_document_id"] in date_review_docs:
            workdays, time_status = None, "日期口径待核"
        elif item_result["detail_status"] in ("exception", "detail_review") or any(
            "日期" in field or "时间" in field for field in missing_fields
        ):
            workdays, time_status = None, "待复核"
        else:
            workdays, time_status = _timeliness(authored, published)
            if item_result["source_label"] in local_coverage and time_status in {"超期", "合规"}:
                outcome = regional_date_codes.get(item_result["effective_document_id"])
                if (outcome, time_status) not in {("hit", "超期"), ("pass", "合规")}:
                    workdays, time_status = None, "待复核"
        number_type, number_year, number_index, combined = _document_number_parts(item_result["page_document_number"])
        header_state = "无表头" if not item_result["header_detected"] else "表头不完整" if missing_fields else "表头完整"
        if item_result["header_detected"] is None or item_result["detail_status"] == "exception":
            header_state = "未知"
        position = item_result["item_index"]
        reason = item_result["reason"]
        pending_links = pending_by_doc[item_result["effective_document_id"]]
        if pending_links:
            reason += f"；关联链接 {pending_links} 项待核（非已确认问题，详见关联待核）"
        all_rows.append((
            item_result["source_label"], item_result["channel_id"], item_result["page_number"],
            position + 1 if position is not None else None, _excel_date(item_result["listed_date"]), item_result["title"],
            header_state, item_result["source_id"], item_result["topic_category"], item_result["disclosure_attribute"],
            authored, item_result["page_document_number"], published, item_result["issuing_agency"],
            "、".join(missing_fields), workdays, time_status, number_type, number_year, number_index, combined,
            issue_codes, issue_details, len(doc_findings), status_names.get(item_result["detail_status"], item_result["detail_status"]),
            item_result["baseline_job_id"] or "", reason,
            "" if "/zcwjk/unresolved/" in item_result["url"] else item_result["url"],
        ))
        for problem in doc_findings:
            if problem["category"] != "元数据问题" and not problem["rule_code"].startswith("META-"):
                continue
            metadata_detail = (
                "、".join(missing_fields) or problem["detail"]
                if problem["rule_code"] == "META-001"
                else problem["detail"]
            )
            metadata_rows.append((
                item_result["source_label"], item_result["channel_id"], problem["title"], problem["source_id"],
                metadata_detail,
                status_names.get(item_result["detail_status"], item_result["detail_status"]),
                item_result["reason"], problem["url"],
            ))
    _write_sheet(
        workbook, "全量明细",
        ["来源 Sheet", "栏目 ID", "列表页码", "列表序号", "列表发布日期", "标题", "表头状态", "索引号", "主题分类",
         "公开属性", "成文日期", "发文字号", "发布日期", "公开主体", "缺失/无效字段", "工作日差", "时效状态",
         "文号类型", "文号年份", "文号编号", "组合文号", "问题类型", "问题详情", "问题数", "处理结果",
         "基线任务 ID", "处理说明", "链接"],
        all_rows,
    )
    _write_sheet(
        workbook, "元数据问题",
        ["来源 Sheet", "栏目 ID", "标题", "索引号", "缺失/无效字段", "处理结果", "处理说明", "链接"],
        metadata_rows,
    )

    if link_reviews:
        # 待核不是确认断链。未判定的目标 URL 不附可点击链接；仅回到采集原页。
        def text_cell(value):
            return "'" + value if value.startswith("=") else value

        _write_sheet(
            workbook, "关联待核",
            ["文件标题", "类型", "原页区域", "链接文字", "待核目标", "待核原因", "是否客户正式问题", "原页链接"],
            [(text_cell(documents[row["document_id"]]["title"]), row["link_kind"], row["source_area"],
              text_cell(row["link_text"]), text_cell(row["original_url"]),
              "已声明但未呈现，未访问" if row["error_type"] == "not_rendered" else text_cell(row["error_type"] or "尚未核实"),
              "否", documents[row["document_id"]]["url"]) for row in link_reviews],
        )

    # 增量复查后「上期报过、本期不再命中」的问题。没有这张表，「问题不见了」
    # 就分不清是真整改还是本轮根本没重开详情。
    closure_rows = [
        (r["source_site"] or r["district"] or UNKNOWN, r["district"], r["title"], r["rule_code"], r["category"],
         r["severity"], r["detail"], r["before_value"], r["baseline_job_id"], r["effective_at"],
         r["document_url"])
        for r in closed_transitions
    ]
    _write_sheet(
        workbook, "本期整改销号",
        ["来源", "区县", "文件标题", "规则", "问题类别", "严重度", "上期问题", "上期页面值",
         "上期任务 ID", "销号时间", "文件链接"],
        closure_rows,
    )

    pdf_rows = [
        (f["source_site"] or f["district"] or UNKNOWN, f["district"], f["source_id"], f["title"],
         f["rule_code"], f["category"], f["detail"], f["page_value"], f["body_value"],
         f["evidence"], f.get("evidence_json") or "", f["review_status"],
         f.get("machine_status") or "", _human_status_cell(f), f.get("rule_version") or "",
         "是" if f.get("is_customer_formal") else "否", f["url"])
        for f in findings if f["category"] in ("pdf_integrity", "pdf_compare", "attachment")
    ]
    _write_sheet(workbook, "PDF 与附件问题",
                 ["来源", "区县", "文件ID", "标题", "规则", "规则类别", "问题详情", "页面值", "正文值", "PDF值",
                  "证据", "复核状态", "机器状态", "人工状态", "规则版本", "是否客户正式问题", "链接"],
                 pdf_rows)

    archive_rows = [
        (r.get("source_site") or r.get("district") or UNKNOWN, r.get("district", ""), r.get("source_id", ""),
         r.get("title", ""), r.get("rule_code", ""), r.get("severity", ""),
         r.get("status", ""), r.get("exclusion_reason", ""),
         r.get("machine_status", ""), r.get("human_status", ""), r.get("rule_version", ""),
         "是" if not r.get("global_reference") and is_customer_formal_problem(
             rule_code=r.get("rule_code", ""), machine_status=r.get("machine_status", ""),
             human_status=r.get("human_status", ""),
             allow_customer_output=bool(r.get("allow_customer_output") or 0),
         ) else "否",
         r.get("evidence_json", ""), r.get("notes", ""), r.get("url", ""))
        for r in archive_rows_raw
    ]
    _write_sheet(workbook, "异常归档问题",
                 ["来源", "区县", "文件ID", "标题", "规则", "严重级别", "状态", "排除原因",
                  "机器状态", "人工状态", "规则版本", "是否客户正式问题", "证据", "备注", "链接"],
                 archive_rows)

    duplicate_rows = [
        (r.get("source_site_a") or UNKNOWN, r.get("source_id_a", ""), r.get("title_a", ""),
         r.get("source_id_b", ""), r.get("title_b", ""),
         r.get("duplicate_type", ""), r.get("similarity_score", 0),
         "是" if r.get("is_normal") else "否", r.get("status", ""),
         r.get("exclusion_reason", ""),
         r.get("machine_status", ""), r.get("human_status", ""), r.get("rule_version", ""),
         "是" if not r.get("global_reference") and is_customer_formal_problem(
             rule_code=r.get("duplicate_type", ""), machine_status=r.get("machine_status", ""),
             human_status=r.get("human_status", ""),
             allow_customer_output=bool(r.get("allow_customer_output") or 0),
         ) else "否",
         r.get("evidence_json", ""), r.get("notes", ""),
         r.get("url_a", ""), r.get("url_b", ""))
        for r in duplicate_rows_raw
    ]
    _write_sheet(workbook, "重复数据问题",
                 ["来源", "文件A ID", "文件A标题", "文件B ID", "文件B标题", "重复类型", "相似度", "是否正常重复",
                  "状态", "排除原因", "机器状态", "人工状态", "规则版本", "是否客户正式问题", "证据", "备注",
                  "文件A链接", "文件B链接"],
                 duplicate_rows)

    recon_rows = [
        (r.get("municipal_source_site") or UNKNOWN,
         r.get("municipal_source_id", ""), r.get("municipal_title", ""),
         r.get("district_source_id", ""), r.get("district_title", ""),
         r.get("match_status", ""),
         r.get("title_match"), r.get("doc_number_match"), r.get("date_match"),
         r.get("body_match"), r.get("attachment_match"),
         r.get("similarity_score", 0), r.get("status", ""),
         r.get("machine_status", ""), r.get("human_status", ""), r.get("rule_version", ""),
         "是" if not r.get("global_reference") and is_customer_formal_problem(
             rule_code=r.get("match_status", ""), machine_status=r.get("machine_status", ""),
             human_status=r.get("human_status", ""),
             allow_customer_output=bool(r.get("allow_customer_output") or 0),
         ) else "否",
         r.get("evidence_json", ""), r.get("notes", ""))
        for r in recon_rows_raw
    ]
    _write_sheet(workbook, "双渠道对账差异",
                 ["来源", "市级文件ID", "市级文件标题", "区级文件ID", "区级文件标题", "匹配状态",
                  "标题一致", "文号一致", "日期一致", "正文一致", "附件一致", "相似度", "状态",
                  "机器状态", "人工状态", "规则版本", "是否客户正式问题", "证据", "备注"],
                 recon_rows)

    reading_rows = [
        (r.get("source_site") or r.get("district") or UNKNOWN, r.get("district", ""), r.get("source_id", ""),
         r.get("title", ""), r.get("button_label", ""),
         "是" if r.get("button_present") else "否",
         "是" if r.get("clickable") else "否",
         r.get("target_url", ""), r.get("http_status"), r.get("page_status", ""),
         r.get("page_title", ""), r.get("rule_code", ""),
         r.get("machine_status", ""), r.get("human_status", ""), r.get("rule_version", ""),
         "是" if is_customer_formal_problem(
             rule_code=r.get("rule_code", ""), machine_status=r.get("machine_status", ""),
             human_status=r.get("human_status", ""),
             allow_customer_output=bool(r.get("allow_customer_output") or 0),
         ) else "否",
         r.get("evidence_json", ""), r.get("notes", ""), r.get("url", ""))
        for r in reading_rows_raw
    ]
    _write_sheet(workbook, "阅办联动问题",
                 ["来源", "区县", "文件ID", "标题", "按钮文字", "按钮存在", "可点击", "目标URL", "HTTP状态",
                  "页面状态", "页面标题", "规则", "机器状态", "人工状态", "规则版本", "是否客户正式问题",
                  "证据", "备注", "链接"],
                 reading_rows)

    media_rows = [
        (r.get("source_site") or r.get("district") or UNKNOWN, r.get("district", ""), r.get("source_id", ""),
         r.get("title", ""), r.get("media_type", ""), r.get("media_url", ""),
         r.get("source_area", ""), r.get("http_status"), r.get("status", ""),
         r.get("content_type", ""), r.get("detected_kind", ""), r.get("size_bytes", 0),
         r.get("rule_code", ""),
         r.get("machine_status", ""), r.get("human_status", ""), r.get("rule_version", ""),
         "是" if is_customer_formal_problem(
             rule_code=r.get("rule_code", ""), machine_status=r.get("machine_status", ""),
             human_status=r.get("human_status", ""),
             allow_customer_output=bool(r.get("allow_customer_output") or 0),
         ) else "否",
         r.get("evidence_json", ""), r.get("notes", ""), r.get("url", ""))
        for r in media_rows_raw
    ]
    _write_sheet(workbook, "媒体资源问题",
                 ["来源", "区县", "文件ID", "标题", "媒体类型", "媒体URL", "来源区域", "HTTP状态", "状态",
                  "内容类型", "检测类型", "大小字节", "规则", "机器状态", "人工状态", "规则版本",
                  "是否客户正式问题", "证据", "备注", "链接"],
                 media_rows)

    interp_rows = [
        (r.get("source_site") or r.get("district") or UNKNOWN, r.get("district", ""), r.get("source_id", ""),
         r.get("doc_title", ""), r.get("interpretation_type", ""),
         r.get("interpretation_url", ""), r.get("interp_title", ""),
         r.get("link_status", ""), r.get("http_status"),
         r.get("image_status", ""), r.get("video_status", ""),
         r.get("rule_code", ""),
         r.get("machine_status", ""), r.get("human_status", ""), r.get("rule_version", ""),
         "是" if is_customer_formal_problem(
             rule_code=r.get("rule_code", ""), machine_status=r.get("machine_status", ""),
             human_status=r.get("human_status", ""),
             allow_customer_output=bool(r.get("allow_customer_output") or 0),
         ) else "否",
         r.get("evidence_json", ""), r.get("notes", ""))
        for r in interp_rows_raw
    ]
    _write_sheet(workbook, "政策解读问题",
                 ["来源", "区县", "原政策文件ID", "原政策标题", "解读类型", "解读URL", "解读标题",
                  "链接状态", "HTTP状态", "图片状态", "视频状态", "规则", "机器状态", "人工状态",
                  "规则版本", "是否客户正式问题", "证据", "备注"],
                 interp_rows)

    rect_rows = [
        (r.get("source_site") or r.get("district") or UNKNOWN, r.get("district", ""), r.get("source_id", ""),
         r.get("doc_title", ""), r.get("rule_code", ""), r.get("title", ""),
         r.get("responsible_unit", ""), r.get("responsible_person", ""),
         _excel_date(r.get("deadline")),
         r.get("status", ""), r.get("priority", ""), r.get("recurrence_count", 0),
         r.get("machine_status", ""), r.get("human_status", ""), r.get("rule_version", ""),
         "是" if is_customer_formal_problem(
             rule_code=r.get("rule_code", ""), machine_status=r.get("machine_status", ""),
             human_status=r.get("human_status", ""),
             allow_customer_output=bool(r.get("allow_customer_output") or 0),
         ) else "否",
         r.get("description", ""), r.get("notes", ""), r.get("url", ""))
        for r in rect_rows_raw
    ]
    _write_sheet(workbook, "整改任务跟踪",
                 ["来源", "区县", "文件ID", "标题", "规则", "任务标题", "责任单位", "责任人", "截止时间",
                  "状态", "优先级", "复发次数", "机器状态", "人工状态", "规则版本", "是否客户正式问题",
                  "描述", "备注", "链接"],
                 rect_rows)

    run_rows = [(job["id"], "任务汇总", job["mode"], job["status"], coverage_label, job["completion_kind"],
                 job["created_at"], job["started_at"], job["finished_at"], job["examined_count"],
                 job["processed_count"], job["skipped_count"], job["estimated_total"], remaining,
                 job["access_count"], job["retry_count"], job["rest_count"], job["resumed_count"],
                 job["current_district"], job["current_page"], job["pause_reason"], job["last_error"],
                 job["safety_json"], "", "")]
    run_rows.extend((job["id"], event["event_type"], job["mode"], job["status"], coverage_label,
                     job["completion_kind"], event["created_at"], "", "", "", "", "", "", "", "", "", "", "",
                     "", "", event["message"], "", event["details_json"], event["url"], event["id"]) for event in events)
    incomplete = [f["id"] for f in findings if f["snapshot_status"] != "available"]
    if incomplete:
        run_rows.append((
            job_id, "历史快照待核实", *([None] * 18),
            f"共 {len(incomplete)} 条问题的快照缺失、不完整或无效；未用当前页面补写。"
            f"问题 ID（前 100 条）：{incomplete[:100]}",
        ))
    unverified_reviews = [f["id"] for f in findings if f["review_provenance"] == "unverified"]
    if unverified_reviews:
        run_rows.append((
            job_id, "人工标记待核实", *([None] * 18),
            f"共 {len(unverified_reviews)} 条人工标记缺少可对应的裁定记录。沿用原正式问题数，"
            f"不作为已核实人工裁定。问题 ID（前 100 条）：{unverified_reviews[:100]}",
        ))
    _write_sheet(workbook, "扫描运行记录", ["任务ID", "记录类型", "模式", "状态", "扫描完整度", "结束类型", "记录时间", "开始时间", "结束时间", "已覆盖", "详情检查", "复用/跳过", "预计总数", "预计剩余", "访问次数", "重试次数", "强休息次数", "恢复次数", "当前区县", "当前页", "说明", "最后错误", "参数/详情", "URL", "事件ID"], run_rows)

    return _save_export(workbook, output, metadata_path, signature)
