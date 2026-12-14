"""Visible regional targets from that job's evidence, not today's mutable document."""

from __future__ import annotations

from collections import defaultdict
import hashlib
import json
import sqlite3


def regional_targets(conn: sqlite3.Connection, job_id: int) -> list[dict]:
    """Article role, anchor, location and original URL must all agree, even on retries."""
    anchors = defaultdict(dict)
    for row in conn.execute(
        """SELECT * FROM link_checks WHERE job_id=? AND (visible=1 OR (
           visible=0 AND interaction_type='declared' AND error_type='not_rendered'
           AND result='review_required' AND review_status='manual_review')) ORDER BY id""", (job_id,)
    ):
        key = (row["visible"], row["link_kind"], row["original_url"], row["source_area"],
               row["source_page_url"], row["link_text"])
        anchors[row["document_id"]][key] = row
    if not anchors:
        return []
    result = []
    for doc in conn.execute(
        """SELECT s.* FROM document_snapshots s JOIN scan_jobs j ON j.id=s.job_id
           WHERE j.deleted_at IS NULL AND s.job_id=? AND s.document_id IN (
             SELECT document_id FROM scan_item_results WHERE job_id=?
             AND (target_key GLOB 'huaian_*' OR target_key GLOB 'suqian_*'))
           ORDER BY s.document_id""", (job_id, job_id)
    ):
        doc_id = doc["document_id"]
        if doc_id not in anchors:
            continue
        try:
            raw = json.loads(doc["raw_json"])
        except (TypeError, ValueError):
            continue
        if not isinstance(raw, dict) or not isinstance(raw.get("related_links"), list):
            continue
        digest = hashlib.sha256(doc["raw_json"].encode()).hexdigest()
        for link in raw["related_links"]:
            if not isinstance(link, dict):
                continue
            visible = link.get("visible", True)
            if visible is not True and not (visible is False and link.get("interaction_type") == "declared"):
                continue
            key = (visible,) + tuple(str(link.get(k, "")) for k in (
                "kind", "url", "source_area", "source_page_url", "link_text"
            ))
            row = anchors[doc_id].pop(key, None)
            if not row or not row["source_page_url"] or not row["source_area"]:
                continue
            status = row["status_code"]
            transient = status in {401, 403, 408, 429, 493} or (isinstance(status, int) and status >= 500)
            file_received = row["link_kind"] == "附件" and row["evidence"].startswith("download_size=")
            state = "待核"
            if not visible:
                state = "已声明未呈现"
            elif not transient and row["review_status"] == "confirmed":
                if row["result"] == "ok":
                    if file_received:
                        state = "取得文件响应"
                    elif row["link_kind"] != "附件" and isinstance(status, int) and 200 <= status < 300:
                        state = "仅链接可达"
                elif status in {404, 410} and row["result"] in {"broken", "error"}:
                    state = "链接响应异常"
            note = "仅核对文件响应，内容、格式及完整性须另核。" if row["link_kind"] == "附件" else (
                "须另核对解读对象、发布时间及回链。" if row["link_kind"] == "政策解读" else "须另核对目标内容和业务可用性。"
            )
            if state in {"待核", "已声明未呈现"}:
                note = "目标未核实，不作断链结论。" + note
            detail = "；".join(str(v) for v in (
                row["source_area"], row["link_text"], f"HTTP {status}" if status else "",
                row["page_title"], row["error_type"], row["evidence"],
            ) if v)
            result.append(dict(
                document_id=doc_id, snapshot_id=doc["id"], snapshot_sha256=digest,
                source_site=raw.get("source_site", ""), title=raw.get("title", ""), url=raw.get("url", ""),
                rule_code="JS-LINK-TRACE", label=row["link_kind"], status=state, evidence=detail, advice=note,
                reference_url="", target_url=row["original_url"], check_id=row["id"], checked_at=row["checked_at"],
            ))
    return result
