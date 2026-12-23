"""Backfill Suqian job 66: split CONTENT-001 into no-text problems and image/PDF display markers.

Rules:
- CONTENT-001 (category 内容问题, formal): page has no body text and no inline image/PDF.
- CONTENT-002 (category 显示问题, formal): body is directly displayed as image or PDF.

For every current CONTENT-001 finding in the target job, probe the live detail page with the
same image/PDF checks as the collector. Image/PDF pages get a new CONTENT-002 row and the old
CONTENT-001 row is superseded. The remaining CONTENT-001 rows keep formal status and are
rewritten with the detailed no-text subtype. Always archives the pre-change rows first.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.collector import desktop_chrome_user_agent  # noqa: E402
from app.domain import PolicyRecord  # noqa: E402
from app.findings_model import legacy_review_status  # noqa: E402
from app.jiangsu_policy import body_kind  # noqa: E402
from app.repository import refresh_job_counts  # noqa: E402
from app.rules import (  # noqa: E402
    _CONTENT_MISSING_DETAILS,
    _content_display_detail,
)
from app.suqian_collector import (  # noqa: E402
    _SZ_BODY,
    _ZC_BODY,
    _body_has_image,
    _body_has_pdf,
)

EXPECTED_CONTENT = 71
EXPECTED_SCOPE = 351
REASON_MISSING = "详情页无正文文字，已记录 CONTENT-001"
REASON_DISPLAY = "详情页正文以图片/PDF形式展示，已记录 CONTENT-002（显示问题）"


def _hash(value) -> str:
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True).encode()
    ).hexdigest()


def _record_from_snapshot(raw_json: str) -> PolicyRecord:
    raw = json.loads(raw_json)
    for key in ("published_date", "authored_date"):
        if raw.get(key):
            from datetime import date
            raw[key] = date.fromisoformat(raw[key])
    from app.domain import RelatedLink
    raw["related_links"] = [RelatedLink(**item) for item in raw.get("related_links", [])]
    return PolicyRecord(**raw)


def _select_body_selector(source_site: str) -> str:
    return _SZ_BODY if "市政府文件" in (source_site or "") else _ZC_BODY


async def _live_probe(rows: list[dict]) -> dict[int, dict]:
    from playwright.async_api import async_playwright

    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        context = await browser.new_context(
            locale="zh-CN", service_workers="block",
            user_agent=desktop_chrome_user_agent(browser),
        )
        sem = asyncio.Semaphore(4)

        async def probe(row: dict) -> dict:
            async with sem:
                page = await context.new_page()
                try:
                    selector = _select_body_selector(row["source_site"])
                    last_error = None
                    for _attempt in range(2):
                        try:
                            response = await page.goto(row["url"], wait_until="domcontentloaded", timeout=45_000)
                            if not response or response.status >= 400:
                                raise RuntimeError(f"HTTP {response.status if response else '无响应'}")
                            await page.wait_for_timeout(1000)
                            has_image = await _body_has_image(page, selector)
                            has_pdf = await _body_has_pdf(page, selector)
                            return {
                                "did": int(row["document_id"]),
                                "url": row["url"],
                                "body_has_image": bool(has_image),
                                "body_has_pdf": bool(has_pdf),
                            }
                        except Exception as exc:
                            last_error = exc
                    raise RuntimeError(f"probe failed for document {row['document_id']}: {last_error}")
                finally:
                    await page.close()

        try:
            results = await asyncio.gather(*(probe(row) for row in rows))
        finally:
            await context.close()
            await browser.close()
    return {int(item["did"]): item for item in results}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default=str(ROOT / "data" / "policy_inspector.db"))
    parser.add_argument("--job-id", type=int, default=66)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument(
        "--classification",
        help="Optional JSON file mapping did -> {body_has_image, body_has_pdf}; otherwise live probe.",
    )
    args = parser.parse_args()

    conn = sqlite3.connect(args.db, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    job_id = args.job_id
    job = conn.execute("SELECT * FROM scan_jobs WHERE id=? AND deleted_at IS NULL", (job_id,)).fetchone()
    if not job or job["status"] != "completed":
        raise SystemExit(f"job #{job_id} is not a completed non-deleted job")

    findings = conn.execute(
        """SELECT f.*, d.url, d.title, d.source_site, d.content_hash,
                  s.raw_json, s.captured_at
           FROM rule_findings f
           JOIN policy_documents d ON d.id=f.document_id
           JOIN document_snapshots s ON s.job_id=f.job_id AND s.document_id=f.document_id
           WHERE f.job_id=? AND f.rule_code='CONTENT-001' AND f.is_current=1
           ORDER BY f.id""",
        (job_id,),
    ).fetchall()
    if job_id == 66 and len(findings) != EXPECTED_CONTENT:
        raise SystemExit(f"expected {EXPECTED_CONTENT} current CONTENT-001 rows, got {len(findings)}")

    if args.classification:
        payload = json.loads(Path(args.classification).read_text(encoding="utf-8"))
        if isinstance(payload, list):
            classification = {int(item["did"]): item for item in payload}
        else:
            classification = {int(key): item for key, item in payload.items()}
    else:
        classification = asyncio.run(_live_probe([dict(row) for row in findings]))

    missing = [int(row["document_id"]) for row in findings if int(row["document_id"]) not in classification]
    if missing:
        raise SystemExit(f"classification missing documents: {missing}")
    display_rows = []
    missing_rows = []
    for row in findings:
        info = classification[int(row["document_id"])]
        has_image = bool(info.get("body_has_image"))
        has_pdf = bool(info.get("body_has_pdf"))
        if has_image or has_pdf:
            display_rows.append((row, has_image, has_pdf))
        else:
            missing_rows.append(row)

    summary = {
        "job_id": job_id,
        "current_content_001": len(findings),
        "no_text_problem_CONTENT_001": len(missing_rows),
        "image_or_pdf_display_CONTENT_002": len(display_rows),
        "dry_run": not args.apply,
    }
    if not args.apply:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    archive_dir = ROOT / "data" / "backups"
    archive_dir.mkdir(parents=True, exist_ok=True)
    archive_path = archive_dir / f"repair_suqian_content_split_{stamp}.json"
    archive = {
        "created_at": datetime.now(timezone.utc).isoformat(),
        "job_id": job_id,
        "classification": classification,
        "content_001_findings": [dict(row) for row in findings],
        "item_results": [
            dict(row) for row in conn.execute(
                "SELECT * FROM scan_item_results WHERE job_id=? AND detail_status IN ('content_missing','content_displayed')",
                (job_id,),
            )
        ],
    }
    archive_path.write_text(json.dumps(archive, ensure_ascii=False, indent=2), encoding="utf-8")

    now = datetime.now(timezone.utc).isoformat()
    new_finding_ids = []
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            """INSERT OR IGNORE INTO rule_versions(
                rule_id,version,effective_from,effective_to,config_hash,description,allow_customer_output,
                auto_confirm_allowed,degraded
            ) VALUES(?,?,?,?,?,?,?,?,?)""",
            ("CONTENT-002", "1.0.0", now, None, "",
             "正文以图片或PDF形式直接展示（显示问题）", 1, 1, 0),
        )
        conn.execute(
            """UPDATE rule_versions SET allow_customer_output=1, auto_confirm_allowed=1, degraded=0
               WHERE rule_id='CONTENT-002' AND version='1.0.0'"""
        )
        conn.execute(
            """UPDATE rule_versions SET allow_customer_output=1, auto_confirm_allowed=1, degraded=0
               WHERE rule_id='CONTENT-001' AND version='1.0.0'"""
        )

        # 5 true no-text rows: keep formal, align detail/evidence with current rule.
        for row in missing_rows:
            doc_id = int(row["document_id"])
            body_state = body_kind(_record_from_snapshot(row["raw_json"]))
            detail = _CONTENT_MISSING_DETAILS.get(body_state, _CONTENT_MISSING_DETAILS["无可核验正文"])
            page_value = "无正文文字"
            body_value = "正文未以文字呈现"
            evidence = row["url"]
            evidence_fields = [
                {"field_name": "正文状态", "raw_value": body_state, "source_type": "page",
                 "source_url": row["url"]},
                {"field_name": "URL", "raw_value": row["url"], "source_type": "page"},
            ]
            fingerprint = _hash([
                row["stable_key"], row["rule_version"], row["content_hash"], detail,
                page_value, body_value, evidence, evidence_fields,
            ])
            conn.execute(
                """UPDATE rule_findings SET detail=?, page_value=?, body_value=?, evidence=?,
                   evidence_json=?, evidence_fingerprint=? WHERE id=?""",
                (detail, page_value, body_value, evidence,
                 json.dumps(evidence_fields, ensure_ascii=False), fingerprint, row["id"]),
            )
            conn.execute("DELETE FROM finding_evidence WHERE finding_id=?", (row["id"],))
            for item in evidence_fields:
                conn.execute(
                    """INSERT INTO finding_evidence(
                        finding_id,evidence_type,source_type,source_url,field_name,
                        raw_value,normalized_value,excerpt,confidence,created_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                    (
                        row["id"], item.get("evidence_type", "field"),
                        item.get("source_type", "page"), item.get("source_url", row["url"]),
                        item.get("field_name", ""), item.get("raw_value", ""),
                        item.get("raw_value", ""), str(item.get("raw_value", ""))[:500],
                        float(row["confidence"] or 0.95), now,
                    ),
                )

        # 66 image/PDF rows: create CONTENT-002 display problem and supersede CONTENT-001.
        for row, has_image, has_pdf in display_rows:
            doc_id = int(row["document_id"])
            page_value, detail = _content_display_detail(has_image, has_pdf)
            evidence = row["url"]
            evidence_fields = [
                {"field_name": "正文状态", "raw_value": page_value, "source_type": "page",
                 "source_url": row["url"]},
                {"field_name": "URL", "raw_value": row["url"], "source_type": "page"},
            ]
            stable_key = f"{doc_id}:CONTENT-002"
            version = "1.0.0"
            fingerprint = _hash([
                stable_key, version, row["content_hash"], detail,
                page_value, "正文未以文字呈现", evidence, evidence_fields,
            ])
            cur = conn.execute(
                """INSERT INTO rule_findings(
                    job_id,document_id,rule_code,category,severity,review_status,detail,
                    page_value,body_value,evidence,created_at,
                    machine_status,human_status,rule_version,confidence,allow_customer_output,evidence_json,
                    lineage_key,stable_key,evidence_fingerprint,review_origin_id,review_origin_event_id,
                    site_scope,manual_recheck
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    job_id, doc_id, "CONTENT-002", "显示问题", "medium",
                    legacy_review_status("confirmed_by_rule", "unreviewed"), detail,
                    page_value, "正文未以文字呈现", evidence, now,
                    "confirmed_by_rule", "unreviewed", version, 0.95, 1,
                    json.dumps(evidence_fields, ensure_ascii=False),
                    stable_key, stable_key, fingerprint, None, None,
                    row["source_site"] or "宿迁市", 0,
                ),
            )
            new_id = int(cur.lastrowid)
            new_finding_ids.append(new_id)
            conn.execute(
                "INSERT INTO finding_snapshots VALUES (?,?,?)",
                (new_id, row["raw_json"], row["captured_at"] or now),
            )
            for item in evidence_fields:
                conn.execute(
                    """INSERT INTO finding_evidence(
                        finding_id,evidence_type,source_type,source_url,field_name,
                        raw_value,normalized_value,excerpt,confidence,created_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                    (
                        new_id, item.get("evidence_type", "field"),
                        item.get("source_type", "page"), item.get("source_url", row["url"]),
                        item.get("field_name", ""), item.get("raw_value", ""),
                        item.get("raw_value", ""), str(item.get("raw_value", ""))[:500],
                        0.95, now,
                    ),
                )
            conn.execute(
                "UPDATE rule_findings SET is_current=0, superseded_by=?, superseded_at=? WHERE id=?",
                (new_id, now, row["id"]),
            )
            snapshot_hash = hashlib.sha256(row["raw_json"].encode()).hexdigest()
            conn.execute(
                """UPDATE rule_observations SET outcome='not_applicable'
                   WHERE job_id=? AND document_id=? AND rule_code='CONTENT-001'""",
                (job_id, doc_id),
            )
            conn.execute(
                """INSERT INTO rule_observations(
                    job_id,document_id,rule_code,rule_version,site_scope,outcome,observed_at,snapshot_hash
                ) VALUES(?,?,?,?,?,?,?,?)
                ON CONFLICT(job_id,document_id,rule_code) DO UPDATE SET
                    rule_version=excluded.rule_version, site_scope=excluded.site_scope,
                    outcome=excluded.outcome, observed_at=excluded.observed_at,
                    snapshot_hash=excluded.snapshot_hash""",
                (job_id, doc_id, "CONTENT-002", version, row["source_site"] or "宿迁市",
                 "hit", now, snapshot_hash),
            )

        display_urls = [row["url"] for row, _img, _pdf in display_rows]
        missing_urls = [row["url"] for row in missing_rows]
        for urls, status, reason in (
            (display_urls, "content_displayed", REASON_DISPLAY),
            (missing_urls, "content_missing", REASON_MISSING),
        ):
            for index in range(0, len(urls), 150):
                chunk = urls[index:index + 150]
                marks = ",".join("?" for _ in chunk)
                conn.execute(
                    f"""UPDATE scan_item_results SET detail_status=?, reason=?
                        WHERE job_id=? AND url IN ({marks})""",
                    (status, reason, job_id, *chunk),
                )
                conn.execute(
                    f"""UPDATE generation_items SET detail_status=?
                        WHERE job_id=? AND url IN ({marks})""",
                    (status, job_id, *chunk),
                )

        stats = json.loads(job["generation_stats_json"] or "{}")
        item_counts = conn.execute(
            """SELECT COUNT(*) total,
               SUM(detail_status IN ('checked_complete','checked_incomplete','no_header_pass',
                                     'content_missing','content_displayed')) processed
               FROM scan_item_results WHERE job_id=? AND NOT (page_number=0 AND item_index<0)""",
            (job_id,),
        ).fetchone()
        examined = int(item_counts["total"])
        processed = int(item_counts["processed"] or 0)
        conn.execute(
            """UPDATE scan_jobs SET generation_stats_json=?, examined_count=?, processed_count=?,
               skipped_count=? WHERE id=?""",
            (json.dumps(stats, ensure_ascii=False), examined, processed,
             examined - processed, job_id),
        )
        counts = refresh_job_counts(conn, job_id)

        content_001 = conn.execute(
            "SELECT COUNT(*) FROM rule_findings WHERE job_id=? AND rule_code='CONTENT-001' AND is_current=1",
            (job_id,),
        ).fetchone()[0]
        content_002 = conn.execute(
            "SELECT COUNT(*) FROM rule_findings WHERE job_id=? AND rule_code='CONTENT-002' AND is_current=1",
            (job_id,),
        ).fetchone()[0]
        item_statuses = {
            row["detail_status"]: int(row["c"])
            for row in conn.execute(
                "SELECT detail_status, COUNT(*) c FROM scan_item_results WHERE job_id=? GROUP BY detail_status",
                (job_id,),
            )
        }
        if job_id == 66:
            if content_001 != len(missing_rows) or content_002 != len(display_rows):
                raise SystemExit(f"unexpected content counts: {content_001} / {content_002}")
            if item_statuses.get("content_missing") != len(missing_rows):
                raise SystemExit(f"unexpected content_missing statuses: {item_statuses}")
            if item_statuses.get("content_displayed") != len(display_rows):
                raise SystemExit(f"unexpected content_displayed statuses: {item_statuses}")
            if item_statuses.get("out_of_scope") != EXPECTED_SCOPE or item_statuses.get("detail_review") != 1:
                raise SystemExit(f"unexpected non-content statuses: {item_statuses}")
        conn.commit()
    except Exception:
        conn.rollback()
        raise

    summary.update({
        "archive": str(archive_path),
        "new_CONTENT_002_findings": len(new_finding_ids),
        "item_statuses": item_statuses,
        "current_CONTENT_001": content_001,
        "current_CONTENT_002": content_002,
        "job_counts": {key: counts.get(key) for key in (
            "finding_count", "finding_total_count", "formal_finding_count", "suspected_count",
            "hint_count", "insufficient_data_count", "collection_error_count",
        )},
        "processed_count": processed,
        "skipped_count": examined - processed,
    })
    conn.close()
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
