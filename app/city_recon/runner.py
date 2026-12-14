"""Ordered offline collection boundary. Decode frozen responses, never execute script or fetch URLs.

Adapters receive a frozen source from the project roster, never discovered outbound links.
Missing input stays a named coverage gap. Each stage is materialized before the next starts.
"""
from __future__ import annotations

import json
import re
from collections.abc import Callable
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from app.config import SCAN_TARGETS
from app.domain import SafetyPause
from app.huaian_collector import HuaianCollector
from app.jiangsu_policy import compact
from app.suqian_collector import parse_szfwj_list_page, suqian_list_item
from .model import TARGETS, Batch, Capture, Entry, Listing, Project, Source, sha


def parse_directory(source: str, payload: str, page: int):
    """R4.2 public list formats or a typed independent origin directory. Preserve every index row."""
    target = SCAN_TARGETS.get(source)
    try:
        page_count = None
        if source in TARGETS["淮安市"]:
            collector = HuaianCollector(None, None, target)
            value = json.loads(payload)["value"]
            total = int(value["total"])
            items = [collector._item_from_record(v, page, i) for i, v in enumerate(value["list"])]
        elif source == "suqian_zcwj":
            wrapper = re.fullmatch(r"\s*handleZcsdList\(\s*(\[.*\])\s*\)\s*;?\s*", payload, re.S)
            if not wrapper:
                raise ValueError("宿迁目录不是预期的 JSONP 数据")
            records = json.loads(wrapper[1])
            total, page_count = len(records), 1
            items = [suqian_list_item(v, page, i, target) for i, v in enumerate(records)]
        elif source == "suqian_szfwj":
            meta = re.search(r"createPageHTML\('page_div',\s*(\d+),\s*(\d+),\s*'xxgk_list',\s*'shtml',\s*(\d+)\)", payload)
            if not meta or int(meta[2]) != page:
                raise ValueError("市政府原站页码或声明量不可还原")
            total, page_count = int(meta[3]), int(meta[1])
            items = parse_szfwj_list_page(payload, page, target)
        else:
            # Frozen transcript from a reviewed origin adapter. Not a municipal outbound-link crawl.
            raw = json.loads(payload)
            if raw["source"] != source or raw["page"] != page:
                raise ValueError("原站目录来源或页码不符")
            return [Listing.model_validate(v) for v in raw["items"]], int(raw["total"]), int(raw["pages"])
        return [Listing(id=sha(i.stable_id), title=i.title, url=i.url) for i in items], total, page_count
    except (KeyError, TypeError, AttributeError, SafetyPause) as exc:
        raise ValueError(f"{source} 第 {page} 页结构异常，不能确认清单") from exc


def parse_html(row: Entry, raw: str):
    """Extract visible public headers and substantive body; never infer a primary from a citation."""
    dom = BeautifulSoup(raw, "html.parser")
    for node in dom.select("script, style, iframe, template, [hidden], [aria-hidden=true]"):
        node.decompose()
    name = dom.select_one("meta[name=ArticleTitle]")
    if not name or compact(name.get("content", "")) != compact(row.title):
        raise ValueError("标题与目录不一致")
    data = {}
    for header in dom.select("tr th,tr td.c1"):
        value = header.find_next_sibling("td")
        if value:
            label = compact(header.get_text()).rstrip(":")
            if label in {"发布机构","发文日期","文号"}:
                actual = value.get_text(strip=True)
                if label in data and data[label] != actual:
                    raise ValueError("同页表头冲突")
                data[label] = actual
    for label, field in (("发布机构", "issuer"), ("发文日期", "authored"), ("文号", "number")):
        actual = data.get(label, "")
        declared = getattr(row, field)
        if actual and declared and compact(str(declared)) != compact(actual):
            raise ValueError("目录或登记的机关、文号、成文日期与原件不一致")
        if actual and not declared:
            setattr(row, field, getattr(Entry.model_validate({**row.model_dump(), field: actual}), field))
    article = dom.select_one("#zoomcon, #zoom, .wz3, .article-content-body, .article-body")
    if not article:
        raise ValueError("原件未解析")
    content = article.get_text("\n", strip=True)
    if row.number and not data.get("文号") and not any(
            compact(row.number) == compact(s) for s in content.splitlines()[:5]):
        raise ValueError("无本件文号表头或题头证据")
    if row.text and compact(row.text) != compact(content):
        raise ValueError("摘要正文与原件不一致")
    row.text = content
    row.detail_sha = sha(raw)
    if row.main_file and row.main_file not in {urljoin(row.final_url or row.url, a["href"].strip())
                                              for a in dom.select("a[href]")}:
        raise ValueError("原页不含该主附件入口")


def materialize(source: Source, capture: Capture):
    for page in capture.pages:
        if page.raw_directory is not None:
            raw = page.raw_directory
            page.raw_directory = None  # retain digest + independent row listing, not executable markup
            try:
                if page.response_sha and page.response_sha != sha(raw):
                    raise ValueError("目录摘要不符")
                page.response_sha = sha(raw)
                listing, total, pages = parse_directory(source.key, raw, page.page)
                if not isinstance(listing, list):
                    raise ValueError("目录格式异常")
                if capture.declared != total or (pages is not None and pages != capture.page_count):
                    raise ValueError("声明量或页数变化")
                page.listing = listing
                page._parsed_list = True
            except (ValueError, TypeError):
                page.parsed = False
        for row in page.rows:
            if row.raw_html is not None:
                raw = row.raw_html
                row.raw_html = None
                try:
                    if row.detail_sha and row.detail_sha != sha(raw):
                        raise ValueError("原件摘要不符")
                    parse_html(row, raw)
                    row._parsed_html = True
                except (ValueError, TypeError):
                    row.detail_sha = None
    return capture


def ordered(project: Project, batch: Batch, provider: Callable[[str, Source], Capture | None]):
    """Baseline, independent origins, independent repeat. Do not use links to seed the second stage."""
    result = batch.model_copy(deep=True, update={"baseline": [], "originals": [], "recheck": []})
    for stage in ("baseline", "originals", "recheck"):
        for source in project.registry.values():
            if (source.role == "aggregate") != (stage != "originals"):
                continue
            capture = provider(stage, source)
            if capture is None:
                continue
            if capture.source != source.key:
                raise ValueError("回执与计划入口不符")
            getattr(result, stage).append(materialize(source, capture.model_copy(deep=True)))
    return result


def from_batch(project, batch):
    supplied = {}
    for stage in ("baseline", "originals", "recheck"):
        for cap in getattr(batch, stage):
            key = (stage, cap.source)
            src = project.registry.get(cap.source)
            if key in supplied or not src or (src.role == "aggregate") != (stage != "originals"):
                raise ValueError("重复栏目、未登记来源或采集角色不符")
            supplied[key] = cap
    return ordered(project, batch, lambda stage, source: supplied.get((stage, source.key)))
