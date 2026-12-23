"""Read existing R4.2 *selected* receipts. Never upgrade them to full directory snapshots."""
from __future__ import annotations

from collections import defaultdict
import json

from app.config import SCAN_TARGETS
from app.regional_coverage import selections, status
from app.regional_targets import regional_checks, regional_targets
from app.task_snapshot import finding_rows, regional_policy_checks
from .model import Batch, Capture, Entry, Page, Project, sha


def _day(value):
    return str(value) + "T00:00:00+08:00" if value else None


def bridge(conn, project: Project, batch: Batch):
    existing = []
    for stage, job in (("baseline", batch.prior_job), ("originals", batch.origin_job),
                       ("recheck", batch.followup_job)):
        if job is None:
            continue
        header = conn.execute("SELECT * FROM scan_jobs WHERE id=? AND deleted_at IS NULL", (job,)).fetchone()
        if not header or not header["finished_at"]:
            raise ValueError(f"R4.2 作业 #{job} 未归档或不可读取")
        sources = {s.key: s for s in project.registry.values()
                   if s.key in SCAN_TARGETS and (s.role == "aggregate") == (stage != "originals")}
        latest = {r["document_id"]: r["raw_json"] for r in conn.execute(
            "SELECT * FROM document_snapshots WHERE job_id=?", (job,))}
        candidate = [r for r in selections(conn, job)
                     if r["target_key"] in sources and not status(r).startswith("范围外")]
        if not candidate:
            raise ValueError(f"R4.2 作业 #{job} 缺该城市、阶段独立选样清册")
        pages = defaultdict(lambda: defaultdict(list))
        linked = {}
        for r in candidate:
            target, doc = r["target_key"], r["document_id"]
            raw = latest.get(doc, "")
            payload = json.loads(raw) if (status(r).startswith("已归档") and raw and
                                          sha(raw) == r["snapshot_hash"]) else {}
            if payload.get("url") != r["url"] or payload.get("source_site") != SCAN_TARGETS[target].label:
                payload = {}
            if payload:
                linked[doc] = sha(raw)
            entry = Entry(id=sha(r["identity"]), title=payload.get("title") or r["title"] or "未映射",
                          url=r["url"] or None, detail_sha=sha(raw) if payload else None,
                          http=200 if payload else None, role="收录" if stage != "originals" else "原发",
                          issuer=payload.get("issuing_agency") or None,
                          number=payload.get("page_document_number") or None,
                          authored=payload.get("authored_date") or None, published=_day(payload.get("published_date")),
                          text=payload.get("body_text") or "", source_record=f"R4.2 #{job} 记录 {doc} · {status(r)}")
            pages[target][r["page_number"]].append(entry)
        for key, group in pages.items():
            src = sources[key]
            receipt = f"r42-{job}-{key}"
            getattr(batch, stage).append(Capture(
                source=key, receipt=receipt, observed=header["finished_at"],
                channel=SCAN_TARGETS[key].channel_id or key, mode="historical", robots="unknown",
                access="ok", cached=True, query="选样", note=f"R4.2 作业 #{job}，非新访问或全量证明",
                pages=[Page(page=i, request_id=f"{receipt}-{i}", request_url=src.url, last=False,
                            parsed=True, truncated=True, rows=entries) for i, entries in sorted(group.items())]))
        checks = regional_policy_checks(conn, job) + regional_targets(conn, job) + regional_checks(conn, job)
        issues = finding_rows(conn, "f.job_id=?", (job,))
        def bound(row):
            return row.get("document_id") in linked and linked[row["document_id"]] == row.get("snapshot_sha256")
        existing.append(dict(job=job, stage=stage, archived=len(linked),
                             checks=[r for r in checks if bound(r)],
                             issues=[{k: r.get(k) for k in ("id", "document_id", "rule_code", "title", "url",
                                      "detail", "evidence", "snapshot_sha256", "human_status_label")}
                                     for r in issues if bound(r) and r["is_effective"] and r["is_customer_formal"]]))
    return existing
