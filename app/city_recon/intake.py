"""Collector-side adapter for approved, fresh, independently acquired transcripts.

This module is not an HTTP signing endpoint. Run only inside an authorized producer. A transport
delivers policy-approved response envelopes, never URLs from users, discovery links or SQL.
No web requests, retries, network credentials, background jobs or permission changes here.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import hmac
from typing import Protocol

from .model import Batch, Capture, Entry, Listing, Page, Project, Source, dump, sha
from .runner import parse_directory


@dataclass(frozen=True)
class RawPage:
    request_id: str
    request_url: str
    fetched: str
    status: int
    response: str
    number: int
    last: bool
    truncated: bool = False


@dataclass(frozen=True)
class Transcript:
    receipt: str
    observed: str
    channel: str
    mode: str
    query: str
    robots: str
    access: str
    cached: bool
    pages: tuple[RawPage, ...]
    # Only details already bound to this response. No on-demand fetch from result URLs.
    # Keys are the stable directory ID from parse_directory(), never a fuzzy title.
    details: dict[str, dict] = field(default_factory=dict)


class AuthorizedSource(Protocol):
    def collect(self, stage: str, source: Source) -> Transcript | None:
        """Return this phase's own evidence or None for an unapproved/missing channel."""
        ...


def adapt(source: Source, receipt: Transcript):
    """Bind every listing, even failed or unmapped rows. Never drop them to make counts agree."""
    total = pages = None
    values = []
    for raw in receipt.pages:
        parsed = (receipt.robots == "allowed" and receipt.access == "ok"
                  and raw.status == 200 and not raw.truncated)
        listing: list[Listing] = []
        if parsed:
            try:
                listing, declared, expected = parse_directory(source.key,raw.response,raw.number)
                if total is None:
                    total = declared
                    pages = expected
                if declared != total or expected != pages:
                    parsed = False
            except (TypeError, ValueError):
                parsed = False
        rows = []
        for item in listing:
            detail = receipt.details.get(item.id,{})
            if {"id","url","title"} & detail.keys():
                raise ValueError("详情不得改写原始目录号、入口或题名")
            if "/unresolved/" in (item.url or ""):
                detail = {}
            rows.append(Entry(**item.model_dump(exclude={"raw_fields"}), **detail))
        values.append(Page(page=raw.number,last=raw.last,request_id=raw.request_id,
                           request_url=raw.request_url,http=raw.status,fetched=raw.fetched,
                           raw_directory=raw.response if parsed else None,response_sha=sha(raw.response),
                           listing=listing,truncated=raw.truncated,parsed=parsed,rows=rows))
    return Capture(source=source.key,receipt=receipt.receipt,observed=receipt.observed,
                   channel=receipt.channel,mode=receipt.mode,query=receipt.query,
                   robots=receipt.robots,access=receipt.access,cached=receipt.cached,
                   declared=total,page_count=pages if pages is not None else len(values),pages=values)


def collect_signed(project: Project, project_id: int, cutoff: str, producer: AuthorizedSource,
                   secret: bytes, *, mode="full") -> Batch:
    """Bounded ordered pull. Sign one canonical envelope only inside a trusted collector process."""
    if len(secret)<32 or not project_id or project.purpose!="项目核查":
        raise ValueError("须在授权采集环境绑定已冻结的实际项目和独立签发密钥")
    if not (project.review_after and project.approval and project.freshness_seconds):
        raise ValueError("核验范围未批准，禁止发起实际项目采集")
    scope=sha(project)
    batch=Batch(project_id=project_id,standard_digest=scope,cutoff=cutoff,mode=mode,
                baseline=[],originals=[],recheck=[])
    for stage in ("baseline","originals","recheck"):
        for source in project.registry.values():
            if (source.role=="aggregate") != (stage!="originals"):
                continue
            receipt=producer.collect(stage,source.model_copy(deep=True))
            if receipt is None:
                continue
            cap=adapt(source,receipt)
            getattr(batch,stage).append(cap)
    if sha(project)!=scope:
        raise ValueError("取证期间项目范围变化，拒绝签发")
    encoded=dump(batch.model_dump(mode="json",exclude={"operator_seal"})).encode()
    batch.operator_seal=hmac.digest(secret,encoded,"sha256").hex()
    return batch
