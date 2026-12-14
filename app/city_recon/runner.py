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
from .publication import publication_evidence, directory_evidence
from .model import TARGETS, Batch, Capture, Entry, Listing, Project, Source, sha


def _count(value):
    if not re.fullmatch("[0-9]{1,7}", str(value)) or int(value)>1000000:
        raise ValueError("目录数值必须为有效非负整数")
    return int(value)


def parse_directory(source: str, payload: str, page: int):
    """R4.2 public list formats or a typed independent origin directory. Preserve every index row."""
    target = SCAN_TARGETS.get(source)
    try:
        page_count = None
        fields = []
        if source in TARGETS["淮安市"]:
            collector = HuaianCollector(None, None, target)
            raw = json.loads(payload)
            value = raw["value"]
            for envelope in (raw, value):
                if (str(envelope.get("success", True)).lower() not in {"true","1"}
                        or str(envelope.get("code", 200)) not in {"0","200"}
                        or str(envelope.get("status", 200)).lower() not in {"0","200","ok","success"}
                        or envelope.get("error")):
                    raise ValueError("接口响应标注失败，不能以列表字段证明完整")
                if envelope.get("zfwjKey", collector.zfwj_key) != collector.zfwj_key:
                    raise ValueError("响应栏目与本次目录不符")
            if not isinstance(value["list"],list):
                raise ValueError("响应不是有效目录")
            total = _count(value["total"])
            for key in ("pageNo","page","currentPage"):
                if key in value and _count(value[key]) != page:
                    raise ValueError("淮安目录页码冲突")
            for key in ("pages","pageCount","totalPage","totalPages"):
                if key in value:
                    if page_count is not None and _count(value[key]) != page_count:
                        raise ValueError("淮安目录总页数互相冲突")
                    page_count = _count(value[key])
            items = [collector._item_from_record(v, page, i) for i, v in enumerate(value["list"])]
            fields = [{k:str(v[k]) for k in ("release_time", "zfwjKey") if v.get(k) is not None}
                      for v in value["list"]]
        elif source == "suqian_zcwj":
            wrapper = re.fullmatch(r"\s*handleZcsdList\(\s*(\[.*\])\s*\)\s*;?\s*", payload, re.S)
            if not wrapper:
                raise ValueError("宿迁目录不是预期的 JSONP 数据")
            records = json.loads(wrapper[1])
            total, page_count = len(records), 1
            items = [suqian_list_item(v, page, i, target) for i, v in enumerate(records)]
            fields = [{k:str(v[k]) for k in ("C_WJBH","C_FWRQ","PUBLISHED_TIME","C_SX","CHANNEL_ID")
                       if v.get(k) is not None} for v in records]
        elif source == "suqian_szfwj":
            meta = re.search(r"createPageHTML\('page_div',\s*(\d+),\s*(\d+),\s*'xxgk_list',\s*'shtml',\s*(\d+)\)", payload)
            if not meta or int(meta[2]) != page:
                raise ValueError("市政府原站页码或声明量不可还原")
            total, page_count = int(meta[3]), int(meta[1])
            items = parse_szfwj_list_page(payload, page, target)
        else:
            # Frozen transcript from a reviewed origin adapter. Not a municipal outbound-link crawl.
            raw = json.loads(payload)
            if (raw["source"] != source or _count(raw["page"]) != page
                    or not isinstance(raw["items"],list) or raw.get("success",True) is not True
                    or str(raw.get("code",200)) not in {"0","200"} or raw.get("error")):
                raise ValueError("原站目录来源、响应或页码不符")
            return [Listing.model_validate(v) for v in raw["items"]], _count(raw["total"]), _count(raw["pages"])
        projected = [Listing(id=sha(i.stable_id), title=i.title, url=i.url,
                             raw_fields=fields[n] if fields else {})
                     for n,i in enumerate(items)]
        return projected, total, page_count
    except (KeyError, TypeError, AttributeError, SafetyPause) as exc:
        raise ValueError(f"{source} 第 {page} 页结构异常，不能确认清单") from exc


def parse_html(row: Entry, raw: str):
    """Extract visible public headers and substantive body; never infer a primary from a citation."""
    dom = BeautifulSoup(raw, "html.parser")
    for node in dom.select("script, style, iframe, template, [hidden], [aria-hidden=true]"):
        node.decompose()
    names = [compact(node.get("content", "")) for node in dom.select("meta[name]")
             if node["name"].strip().lower() == "articletitle"]
    visible = [compact(node.get_text()) for node in dom.select("h1, .article-title")
               if compact(node.get_text()) and not node.find_parent(id=["zoomcon", "zoom"])]
    if not names or set(names + visible) != {compact(row.title)}:
        raise ValueError("原件标题冲突或与目录不一致")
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
    row._pub_error = publication_evidence(dom, article, row)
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
        for index,row in enumerate(page.rows):
            if row.raw_html is not None:
                raw = row.raw_html
                row.raw_html = None
                try:
                    if row.detail_sha and row.detail_sha != sha(raw):
                        raise ValueError("原件摘要不符")
                    parse_html(row, raw)
                    row._parsed_html = True
                except (ValueError, TypeError) as exc:
                    row._parse_error = (str(exc)[:100] if type(exc) is ValueError else "详情原件无法核实")
                    row.detail_sha = None
            if page._parsed_list and index < len(page.listing):
                listed = page.listing[index]
                if (row.id, row.title, row.url) == (listed.id, listed.title, listed.url):
                    issue = directory_evidence(row, listed.raw_fields, capture.channel, page.fetched)
                    row._pub_error = "；".join(filter(None, (row._pub_error, issue)))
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
