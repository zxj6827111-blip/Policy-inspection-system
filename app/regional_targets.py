"""Visible regional targets from that job's evidence, not today's mutable document."""

from __future__ import annotations

from collections import defaultdict
import hashlib
import json
import re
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
    from app.regional_coverage import receipts
    sealed = receipts(conn, job_id)
    result = []
    for doc in conn.execute(
        """SELECT s.* FROM document_snapshots s JOIN scan_jobs j ON j.id=s.job_id
           WHERE j.deleted_at IS NULL AND s.job_id=? AND s.document_id IN (
             SELECT document_id FROM regional_selections WHERE job_id=? UNION
             SELECT document_id FROM scan_item_results WHERE job_id=?
             AND (target_key GLOB 'huaian_*' OR target_key GLOB 'suqian_*'))
           ORDER BY s.document_id""", (job_id, job_id, job_id)
    ):
        doc_id = doc["document_id"]
        try:
            raw = json.loads(doc["raw_json"])
        except (TypeError, ValueError):
            continue
        if not isinstance(raw, dict) or not isinstance(raw.get("related_links"), list):
            continue
        digest = hashlib.sha256(doc["raw_json"].encode()).hexdigest()
        candidates = set()
        seen = set()
        document_rows = []
        for index, link in enumerate(raw["related_links"]):
            if not isinstance(link, dict):
                continue
            visible = link.get("visible", True)
            if visible is not True and not (visible is False and link.get("interaction_type") == "declared"):
                continue
            key = (visible,) + tuple(str(link.get(k, "")) for k in (
                "kind", "url", "source_area", "source_page_url", "link_text"
            ))
            row = anchors[doc_id].get(key)
            proof = sealed.get((doc_id,index), {})
            partial = not row or not row["source_page_url"] or not row["source_area"] or row["source_page_url"] != raw.get("url")
            if key in seen and not proof:
                partial = True  # don't use one receipt for another identical control
            seen.add(key)
            if partial:
                row = dict(source_area=key[3], link_kind=key[1], original_url=key[2], link_text=key[5],
                           status_code=None, review_status="", evidence="", page_title="", error_type="缺少同控件回执",
                           id=None, checked_at="")
                proof = {}
            status = row["status_code"]
            transient = status in {401, 403, 408, 429, 493} or (isinstance(status, int) and status >= 500)
            file_received = row["link_kind"] == "附件" and row["evidence"].startswith("download_size=")
            state = "待核"
            if partial:
                state = "未执行"
            elif not visible:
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
            verified = (proof.get("status") == "已核对" and not transient and visible
                        and state in {"取得文件响应", "仅链接可达"} and
                        bool(re.fullmatch(r"[a-f0-9]{64}", proof.get("content_hash", ""))))
            content_status = "已核对" if verified else ("未执行" if partial else "待核")
            if verified and proof.get("main_text_sha256"):
                candidates.add(proof["content_hash"])
            document_rows.append(dict(
                anchor_index=index, content_status=content_status,
                content_hash=proof.get("content_hash", ""), candidate=bool(verified and proof.get("main_text_sha256")),
                content_detail=proof.get("evidence","无同快照内容证据"),
                document_id=doc_id, snapshot_id=doc["id"], snapshot_sha256=digest,
                source_site=raw.get("source_site", ""), title=raw.get("title", ""), url=raw.get("url", ""),
                rule_code="JS-LINK-TRACE", label=row["link_kind"], status=state, evidence=detail,
                advice=proof.get("advice") if verified else note + proof.get("advice", ""),
                reference_url="", target_url=row["original_url"], check_id=row["id"], checked_at=row["checked_at"],
            ))
        ambiguous = len(candidates) != 1 or any(
            r["label"] == "附件" and r["content_status"] != "已核对" for r in document_rows)
        for row in document_rows:
            if row.pop("candidate"):
                if ambiguous:
                    row["content_status"] = "待核"
                    row["advice"] = "多份附件内容不同或缺证，不能认定唯一主文。"
                else:
                    row["main_verified"] = True
                    row["content_detail"] += "；主附件依据已核，不替代 HTML 正文检查"
            row["advice"] = f"内容：{row['content_status']}；{row['advice']}"
            row["evidence"] += f"；入口 {row['anchor_index']+1}；{row['content_detail']}"
            result.append(row)
    return result


def regional_checks(conn: sqlite3.Connection, job_id: int) -> list[dict]:
    """Supplementary evidence only. Never infer the result from a mutable document or HTTP 200."""
    from app.db import utc_now
    from app.task_snapshot import snapshot_fields

    checks = []
    now = utc_now()
    # M3's scope includes immutable evidence. "ok" by itself, or another run's
    # last attachment status, cannot certify a check on this version of the document.
    for item in conn.execute(
        """SELECT m.*, s.id AS doc_snapshot_id, s.raw_json, s.captured_at AS doc_captured_at, a.url AS target
           FROM m3_scoped_checks m JOIN scan_jobs j ON j.id=m.job_id
           LEFT JOIN document_snapshots s ON s.document_id=m.document_id AND s.job_id=m.job_id
           LEFT JOIN attachment_records a ON a.document_id=m.document_id AND 'att:' || a.id=m.object_key
           WHERE m.job_id=? AND j.deleted_at IS NULL AND EXISTS (
               SELECT 1 FROM scan_item_results i WHERE i.job_id=m.job_id
               AND COALESCE(i.document_id,i.reused_document_id)=m.document_id
               AND (i.target_key GLOB 'huaian_*' OR i.target_key GLOB 'suqian_*'))
           ORDER BY m.document_id,m.object_key""", (job_id,)
    ):
        snap = snapshot_fields(item["raw_json"])
        key = item["object_key"]
        pdf = key == "pdf"
        bound = (snap["snapshot_status"] == "available"
                 and item["snapshot_id"] == item["doc_snapshot_id"]
                 and item["captured_at"] == item["doc_captured_at"]
                 and item["snapshot_hash"] == snap["snapshot_sha256"]
                 and item["captured_at"] <= item["checked_at"] <= now
                 and (pdf or (key.startswith("att:") and bool(item["target"]))))
        try:
            passed = json.loads(item["rule_codes_json"])
        except (TypeError, ValueError):
            passed = []
        allowed = {f"PDF-{n:03d}" for n in range(1, 8)} if pdf else {"ATT-001", "ATT-002"}
        verified = []
        if (bound and item["status"] == "ok" and isinstance(passed, list)
                and re.fullmatch("[a-f0-9]{64}", item["content_hash"])):
            verified = sorted({code for code in passed if isinstance(code, str) and code in allowed})
        state = "仅列明项目已核" if verified else ("待核" if bound else "未判定")
        explanation = "仅代表列明规则，不代表全文或附件名称与内容一致。"
        if not bound:
            explanation = "核验记录与任务快照未能对应，请重新核查。"
        elif not verified:
            explanation = "未取得可用通过证据，须核实原件并查看对应问题或补证。"
        checks.append(dict(
            document_id=item["document_id"], title=snap["title"], source_site=snap["source_site"],
            url=snap["url"] if bound else "", snapshot_sha256=snap["snapshot_sha256"] or "",
            rule_code="JS-DOC-TRACE", label="PDF 核验" if pdf else "附件核验", status=state,
            evidence=f"对象 {key}；处理状态 {item['status']}；核实通过：{'、'.join(verified) or '无'}",
            advice=explanation, reference_url="", target_url=(item["target"] or "") if bound else "",
            checked_at=item["checked_at"], content_hash=item["content_hash"] if bound else "",
        ))
    # Only the OCR queue receipt is scoped to this task, not a particular set of PDF bytes.
    # Do not use the current policy_documents.ocr_text or queue success as proof of a text match.
    for item in conn.execute(
        """SELECT q.id,q.document_id,q.requested_at,q.status,q.pages_processed,q.pages_total,s.raw_json
           FROM ocr_queue q JOIN scan_jobs j ON j.id=q.job_id
           JOIN document_snapshots s ON s.document_id=q.document_id AND s.job_id=q.job_id
           WHERE q.job_id=? AND j.deleted_at IS NULL AND EXISTS (
               SELECT 1 FROM scan_item_results i WHERE i.job_id=q.job_id
               AND COALESCE(i.document_id,i.reused_document_id)=q.document_id
               AND (i.target_key GLOB 'huaian_*' OR i.target_key GLOB 'suqian_*'))
           ORDER BY q.document_id,q.id""", (job_id,)
    ):
        snap = snapshot_fields(item["raw_json"])
        checks.append(dict(
            document_id=item["document_id"], title=snap["title"], source_site=snap["source_site"],
            url=snap["url"], snapshot_sha256=snap["snapshot_sha256"] or "", rule_code="JS-OCR-TRACE",
            label="OCR 队列", status="仅队列记录" if item["status"] == "ok" else "待核",
            evidence=(f"队列 #{item['id']}：{item['status']}；处理页数 {item['pages_processed']}/{item['pages_total']}"),
            advice="记录时间为提交时间；队列状态不代表 PDF 识别文本及内容已核实。",
            reference_url="", target_url="", checked_at=item["requested_at"], content_hash="",
        ))
    return checks
