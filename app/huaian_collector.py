from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta, timezone
from math import ceil
from urllib import robotparser
from urllib.parse import urljoin, urlparse

from playwright.async_api import Browser, Page

from app.collector import BrowserCollector, comparable_title, is_attachment_url
from app.config import ScanTarget
from app.domain import DetailInspection, ItemReviewRequired, PolicyListItem, PolicyRecord, RelatedLink, SafetyPause
from app.jiangsu_policy import regional_signature_date, secondary_role
from app.rules import extract_declared_document_numbers
from app.safety import SafetyController


HUAIAN_API_URL = "https://www.huaian.gov.cn/search/zcwj.do"
HUAIAN_ROOT_DEPT_ID = "0000000064a8f16d0164ad1d9d730006"
HUAIAN_HOST = "www.huaian.gov.cn"
HUAIAN_PAGE_SIZE = 100
HUAIAN_MAX_EMPTY_PAGES = 1
# 县区文件栏目使用各县区独立政府域名（全量列表实测固定集合）。
HUAIAN_COUNTY_HOSTS = frozenset({
    "www.zghy.gov.cn",     # 淮阴区（页面所在站点，不等同发文机关）
    "www.jinhu.gov.cn",    # 金湖县
    "www.zghaq.gov.cn",    # 淮安区
    "www.xuyi.gov.cn",     # 盱眙县
    "www.hongze.gov.cn",   # 洪泽区（政府主站）
    "www.lianshui.gov.cn", # 涟水县
    "www.haqjp.gov.cn",    # 清江浦区
})
# 淮安详情页自有表头口径：无“公开属性/成文日期”字段，成文日期从正文落款提取。
HUAIAN_METADATA_LABELS = ("索引号", "发布机构", "文号", "公开日期")
HUAIAN_DETAIL_LABELS = (
    "索引号", "发布机构", "文号", "公开日期", "失效日期", "主题分类", "体裁分类", "名称", "关键词", "内容概述", "时效说明",
)
_REQUIRED_URL_FIELDS = ("id", "title", "path", "domain", "release_time")


def is_huaian_trusted_host(host: str) -> bool:
    """本域、*.huaian.gov.cn 子域以及县区独立政府域名视为可信；其余视为外链。"""
    host = (host or "").lower()
    if host == HUAIAN_HOST or host.endswith(".huaian.gov.cn"):
        return True
    return host in HUAIAN_COUNTY_HOSTS


def _trusted_detail_url(url: str) -> bool:
    parsed = urlparse(url)
    return (parsed.scheme in {"https", "http"} and parsed.username is None
            and parsed.password is None and is_huaian_trusted_host(parsed.netloc))


def parse_huaian_date(value: str | int | None) -> date | None:
    """Public list uses Unix seconds or milliseconds; display dates use local civil time."""
    local = timezone(timedelta(hours=8))
    raw = str(value or "").strip()
    try:
        if re.fullmatch(r"[0-9]{10}(?:[0-9]{3})?", raw):
            # Truncate milliseconds without float rounding across midnight.
            return datetime.fromtimestamp(int(raw[:10]), tz=local).date()
        if not re.match(r"^\d{4}-\d\d-\d\d(?:[ T]|$)", raw):
            return None
        moment = datetime.fromisoformat(raw)
        return moment.astimezone(local).date() if moment.tzinfo else moment.date()
    except (ValueError, OverflowError, OSError):
        return None


def normalize_label(value: str) -> str:
    """清理标签中的普通/全角空格及零宽字符。"""
    return re.sub(r"[\s\u3000\u200b\u200c\u200d\u2060\ufeff]+", "", value or "")


# 县区站点字段常带零宽空格等不可见字符，统一清理。
_INVISIBLE_RE = re.compile(r"[\u200b\u200c\u200d\u2060\ufeff]")


def clean_field(value: str | None) -> str:
    return _INVISIBLE_RE.sub("", value or "").strip()


async def extract_huaian_table_values(page: Page) -> dict[str, str]:
    """淮安详情页元数据表按行读取标签/值，跳过隐藏行。

    兼容三套元数据模板：
    - 主站/子域: table.wk1（标签/值单元格相邻配对）
    - 县区站: table.xxgk_table（tdlab 标签 + 后续 td 值，标签含全角空格）
    - 官网移动版 /xxgk/m/: .meta-data dd（label + .display-block）
    """
    rows = page.locator("table.wk1 tr, table.xxgk_table tr")
    if not await rows.count():
        rows = page.locator(".meta-data dd")
        if not await rows.count():
            return {}
    pairs = await rows.evaluate_all(
        """trs => trs.map(tr => {
            const style = window.getComputedStyle(tr);
            if (style.display === 'none' || style.visibility === 'hidden' || !tr.getClientRects().length) return null;
            if (tr.tagName === 'DD') {
                return [{label: tr.querySelector('label')?.innerText,
                         value: tr.querySelector('.display-block')?.innerText}];
            }
            const cells = Array.from(tr.querySelectorAll('td'));
            const out = [];
            for (let i = 0; i < cells.length; i++) {
                const label = (cells[i].innerText || '').trim();
                // 标签单元格：主站 .wz1 或县区站 .tdlab
                if (!label || !cells[i].classList.contains('wz1') && !cells[i].classList.contains('tdlab')) continue;
                const next = cells[i + 1];
                const value = next ? (next.innerText || '').trim() : '';
                out.push({label, value});
                i += 1;
            }
            return out;
        })"""
    )
    values: dict[str, str] = {}
    for row in pairs:
        if not row:
            continue
        for pair in row:
            label = normalize_label(str(pair.get("label") or "")).rstrip("：:")
            if not label:
                continue
            value = clean_field(pair.get("value"))
            if label not in values:
                values[label] = value
            elif label in (*HUAIAN_METADATA_LABELS, "时效说明", "失效日期") and comparable_title(values[label]) != comparable_title(value):
                raise ItemReviewRequired(f"淮安可见表头“{label}”的取值冲突", "detail_metadata")
    return values


class HuaianCollector(BrowserCollector):
    """淮安市政策文件库三类栏目共用的安全采集器（zfwjKey 区分来源）。"""

    def __init__(
        self,
        browser: Browser,
        safety: SafetyController,
        target: ScanTarget,
        *,
        page_size: int = HUAIAN_PAGE_SIZE,
    ):
        super().__init__(browser, safety)
        self.target = target
        self.list_url = target.list_url
        self.zfwj_key = target.channel_id or "市政府文件"
        self.page_size = int(page_size)
        self._declared_total_count: int | None = None
        self._current_page = 1
        self._current_records: list[dict] = []
        self._seen_identities: set[str] = set()

    @property
    def rendered_hosts(self) -> set[str]:
        return {HUAIAN_HOST}

    async def check_robots(self) -> None:
        assert self.page
        response = await self.safe_goto(self.page, f"https://{HUAIAN_HOST}/robots.txt")
        content_type = ((await response.header_value("content-type")) if response else "") or ""
        if not response or response.status != 200 or "text/plain" not in content_type.lower():
            # robots.txt 未发布或被替换为普通页面时，不应阻断主扫描。
            self._robots = None
            return
        text = await self.page.locator("body").inner_text()
        parser = robotparser.RobotFileParser(f"https://{HUAIAN_HOST}/robots.txt")
        parser.parse(text.splitlines())
        self._robots = parser
        self.ensure_allowed(self.list_url)

    def ensure_allowed(self, url: str) -> None:
        if self._robots and urlparse(url).netloc.lower() == HUAIAN_HOST:
            if not self._robots.can_fetch("*", url):
                raise SafetyPause(f"robots.txt 禁止自动访问目标路径：{urlparse(url).path}")

    def _record_identity(self, record: dict) -> str:
        record_id = record.get("id")
        if record_id is not None and str(record_id).strip() != "":
            return f"{self.target.key}|id:{record_id}"
        raw_url = str(record.get("link") or record.get("path") or "").strip()
        if not raw_url:
            raise SafetyPause("淮安市官网列表记录缺少稳定身份（id/path），采集器需要更新")
        return f"{self.target.key}|url:{urljoin(record.get('domain') or self.list_url, raw_url)}"

    def _item_from_record(self, record: dict, page_number: int, item_index: int) -> PolicyListItem:
        title = str(record.get("title") or "").strip()
        path = str(record.get("path") or "").strip()
        domain = str(record.get("domain") or "").strip()
        link = str(record.get("link") or "").strip()
        if not title or not (link or path):
            raise SafetyPause("淮安市官网列表记录缺少标题或详情地址，采集器需要更新")
        url = urljoin(domain, link or path)
        # 外链记录（非本域/子域/县区可信域）保留在列表计数中，但不打开详情。
        trusted = _trusted_detail_url(url)
        published = parse_huaian_date(str(record.get("release_time") or ""))
        identity = self._record_identity(record)
        return PolicyListItem(
            district="淮安市",
            page_number=page_number,
            item_index=item_index,
            title=title,
            url=url,
            published_date=published,
            source_site=self.target.label,
            source_key=self.target.key,
            source_channel_id=self.target.channel_id,
            stable_id=identity,
            api_record_id=str(record.get("id") or ""),
            doc_flag="" if trusted else "external",
        )

    async def _fetch_page(self, page_number: int, *, allow_total_change: bool = False) -> list[dict]:
        assert self.context
        self.ensure_allowed(HUAIAN_API_URL)
        await self.safety.before_request()
        response = None
        try:
            response = await self.context.request.post(
                HUAIAN_API_URL,
                form={
                    "q": "",
                    "sortField": "release_time",
                    "pageSize": str(self.page_size),
                    "pageNo": str(page_number),
                    "rootDeptId": HUAIAN_ROOT_DEPT_ID,
                    "searchModel": "precise",
                    "searchField": "title",
                    "timeRange": "",
                    "zctagid": "",
                    "orgKey": "",
                    "yearKey": "",
                    "zfwjKey": self.zfwj_key,
                    "xqKey": "",
                    "highlightSize": "60",
                },
                timeout=45_000,
                fail_on_status_code=False,
            )
            status = response.status
            text = await response.text()
            self.safety.after_request(status, text[:3000])
            if status >= 400:
                raise SafetyPause(f"淮安市官网列表接口返回 HTTP {status}")
            try:
                payload = await response.json()
            except Exception as exc:
                raise SafetyPause(
                    "淮安市官网列表接口数据结构发生变化（JSON 解析失败），采集器需要更新"
                ) from exc
            value = payload.get("value") if isinstance(payload, dict) else None
            if not isinstance(value, dict):
                raise SafetyPause("淮安市官网列表接口数据结构发生变化，采集器需要更新")
            raw_total, records = value.get("total"), value.get("list")
            if not isinstance(records, list) or not re.fullmatch(r"[0-9]+", str(raw_total)):
                raise SafetyPause("淮安市官网列表未声明有效总量或记录，不能确认覆盖")
            total = int(raw_total)
            if any(not isinstance(row, dict) for row in records) or (not total and records):
                raise SafetyPause("淮安市官网列表接口数据结构发生变化，采集器需要更新")
            if self._declared_total_count is None:
                self._declared_total_count = total
            if total != self._declared_total_count:
                if not allow_total_change:
                    raise SafetyPause(
                        f"淮安市官网列表总量在扫描期间发生变化：{self._declared_total_count} -> {total}"
                    )
                self._declared_total_count = total
            if self._declared_total_count is not None and self._declared_total_count > 0:
                declared_pages = ceil(self._declared_total_count / self.page_size)
                if page_number <= declared_pages:
                    expected_rows = self.page_size if page_number < declared_pages else (
                        self._declared_total_count - self.page_size * (declared_pages - 1)
                    )
                    if len(records) != expected_rows:
                        raise SafetyPause(
                            f"淮安市官网列表第 {page_number} 页条数异常："
                            f"应为 {expected_rows} 条，实际 {len(records)} 条"
                        )
            self._current_page = page_number
            self._current_records = records
            return records
        except SafetyPause:
            raise
        except Exception as exc:
            self.safety.after_request(None, error=exc)
            raise
        finally:
            if response:
                await response.dispose()

    async def select_district(self, _district: str) -> None:
        await self._fetch_page(1)

    async def estimated_total(self) -> int:
        return self._declared_total_count or 0

    def observed_total_count(self) -> int | None:
        return self._declared_total_count

    @property
    def _declared_total_pages(self) -> int:
        if not self._declared_total_count:
            return 0
        return ceil(self._declared_total_count / self.page_size)

    async def fetch_list_page(self, page_number: int) -> list[PolicyListItem]:
        """供快照发现按页拉取；快照模式允许总量在扫描期间变化，按稳定身份幂等处理。"""
        records = await self._fetch_page(page_number, allow_total_change=True)
        return [self._item_from_record(record, page_number, index) for index, record in enumerate(records)]

    async def discover_head_pages(self, max_pages: int = 2) -> list[PolicyListItem]:
        found: list[PolicyListItem] = []
        last_page = self._declared_total_pages or max_pages
        for page_number in range(1, min(max(1, max_pages), last_page) + 1):
            found.extend(await self.fetch_list_page(page_number))
        return found

    async def iter_items(self, district: str, start_page: int = 1, start_item_index: int = -1):
        self._seen_identities = set()
        page_number = max(1, int(start_page))
        empty_streak = 0
        declared_pages = (
            ceil(self._declared_total_count / self.page_size)
            if self._declared_total_count and self._declared_total_count > 0
            else 0
        )
        while True:
            if page_number != self._current_page:
                await self._fetch_page(page_number)
            records = list(self._current_records or [])
            if not records:
                if self._declared_total_count and page_number <= declared_pages:
                    raise SafetyPause(f"淮安市官网列表第 {page_number} 页在声明范围内为空，已暂停")
                empty_streak += 1
                if empty_streak >= HUAIAN_MAX_EMPTY_PAGES:
                    break
                page_number += 1
                continue
            empty_streak = 0
            identities = [self._record_identity(record) for record in records]
            if len(set(identities)) != len(identities):
                raise SafetyPause(f"淮安市官网列表同一页出现重复记录：{self.target.label}")
            for index, record in enumerate(records):
                if page_number == start_page and index <= start_item_index:
                    self._seen_identities.add(identities[index])
                    continue
                identity = identities[index]
                if identity in self._seen_identities:
                    raise SafetyPause(
                        f"淮安市官网列表出现跨页重复记录，已暂停：{identity} @ page={page_number}"
                    )
                self._seen_identities.add(identity)
                yield self._item_from_record(record, page_number, index)
            if declared_pages and page_number >= declared_pages:
                break
            page_number += 1

    async def open_item(self, item: PolicyListItem) -> DetailInspection:
        if item.doc_flag == "external":
            raise ItemReviewRequired("淮安列表指向非本站来源，未打开详情", "detail_scope")
        return await self.open_detail_url(item.district, item.url, item.title)

    async def open_detail_url(self, _district: str, url: str, fallback_title: str) -> DetailInspection:
        if not _trusted_detail_url(url):
            raise ItemReviewRequired("淮安详情来源未核实，未打开详情", "detail_scope")
        assert self.context
        page = await self.context.new_page()
        try:
            response = await self.safe_goto(page, url)
            await page.wait_for_timeout(1000)
            if not response or not 200 <= response.status < 300:
                status = response.status if response else "未知"
                raise ItemReviewRequired(f"淮安详情页 HTTP {status}，未能核实", "detail_load")
            if not _trusted_detail_url(page.url) or not self._same_link_target(page.url, url):
                raise ItemReviewRequired("淮安详情页跳转，未核实是否原记录", "detail_redirect")
            detail = await self._parse_huaian_detail(page, fallback_title)
            if detail.record and fallback_title and comparable_title(detail.record.title) != comparable_title(fallback_title):
                raise ItemReviewRequired("淮安列表与详情标题不对应，需核实原记录", "detail_identity")
            if detail.record:
                await self._precheck_detail_links(page, detail.record.related_links)
            return detail
        finally:
            await page.close()

    def _detail_link_scopes(self) -> dict[str, str]:
        return {
            "详情页正文": ".wz3, .nr-zw, .nr-wz3, .list-rr > .nr, #artical.artical",
            "详情页侧栏": "#podecipDiv, #wh.wh",
        }

    def _classify_scoped_link(self, source_area: str, label: str, context: str, url: str) -> str:
        # Do not infer a document from an unqualified citation or entire section title.
        name = comparable_title(label)
        if name in {"首页", "返回首页", "网站首页", "网站地图", "联系我们", "站点地图"}:
            return ""
        if url and (
            not url.startswith(("https://", "http://"))
            or urlparse(url).path.rstrip("/").split("/")[-1].lower() in {
                "", "index.htm", "index.html", "index.shtml", "index_o.html"
            }
        ):
            return ""
        if is_attachment_url(url) or name.startswith("附件"):
            return "附件"
        prefix = comparable_title(context).rstrip(":")
        if prefix.endswith(("政策原文", "文件原文", "查看原文", "相关原文")) or name in {"政策原文", "文件原文"}:
            return "政策原文"
        if prefix.endswith(("政策解读", "相关解读")) or _is_interpretation(name):
            return "政策解读"
        if source_area == "详情页侧栏" and name:
            return "关联阅读"
        return ""

    async def _parse_huaian_detail(self, page: Page, fallback_title: str) -> DetailInspection:
        text = (await page.locator("body").inner_text()).strip()
        if any(marker in text[:300] for marker in (
            "页面不存在", "内容不存在", "访问出错", "系统错误", "您访问的页面", "JFE Forbidden"
        )):
            raise ItemReviewRequired("淮安详情页返回错误页，未取得正文", "detail_load")

        values = await extract_huaian_table_values(page)
        meta = await page.locator("meta[name=ArticleTitle], meta[name=ColumnName], meta[name=PubDate]").evaluate_all(
            "els => els.map(el => [el.name, el.content.trim()])"
        )
        meta = dict(meta)
        title = values.get("名称") or meta.get("ArticleTitle")
        if not title:
            for selector in (".nr-bt, .list-rr > .bt, .wk > .bt", "h1"):
                headings = page.locator(selector)
                if await headings.count():
                    title = clean_field(await headings.first.inner_text())
                    if title:
                        break
        title = title or fallback_title
        interpretation = _is_interpretation(title) or _is_interpretation(meta.get("ColumnName", ""))
        repost = bool(re.match(r"^[（(【\[]?(转载|转发自|转自)", title.strip()))
        has_table = any(label in values for label in HUAIAN_METADATA_LABELS)
        # An interpretation may use exactly the same disclosure grid as the
        # original. The original's document number is not mandatory here.
        header = has_table and not (interpretation or repost)
        missing = [label for label in HUAIAN_METADATA_LABELS if not values.get(label)] if header else []
        invalid = []
        published = parse_huaian_date(values.get("公开日期"))
        if header and values.get("公开日期") and not published:
            invalid.append("公开日期（格式无效）")
        if not has_table:
            block = page.locator(".nr-time, .list-rr > p")
            visible_date = (await block.first.inner_text()).strip() if await block.count() else ""
            match = re.search(r"(?:发布日期|发布时间|时间)\s*[:：]\s*(\d{4}-\d\d-\d\d)", visible_date)
            published = parse_huaian_date(match[1] if match else meta.get("PubDate", ""))

        body_text = ""
        nonlinks = ""
        has_image = False
        for selector in (".wz3", ".nr-zw", ".nr-wz3", ".list-rr > .nr", "#artical.artical"):
            container = page.locator(selector)
            if await container.count():
                # Never use the whole page as document text. A PDF filename is
                # not the text of that PDF, nor proof of its declared number.
                parts = await container.evaluate_all("""els => els.filter(el =>
                    el.getClientRects().length && getComputedStyle(el).visibility !== 'hidden'
                ).map(el => {
                    const copy = el.cloneNode(true);
                    copy.querySelectorAll('a, script, style, noscript').forEach(node => node.remove());
                    return {
                        text: el.innerText.trim(),
                        nonlinks: copy.textContent.trim(),
                        image: !!el.querySelector('img[src]:not([src*="fileTypeImages/"])')
                    };
                })""")
                if parts:
                    body_text = "\n".join(row["text"] for row in parts).strip()
                    nonlinks = "".join(row.get("nonlinks", row["text"]) for row in parts)
                    has_image = any(row["image"] for row in parts)
                    if body_text or has_image:
                        break
        links = await self._extract_huaian_detail_links(page, page.url, title)
        if not re.sub(r"(?:政策解读|政策原文|关联阅读|附件|下载|[:\s\d、.])+", "", comparable_title(nonlinks)):
            body_text = ""
        reasons: list[str] = []
        if not body_text:
            if has_image:
                reasons.append("图像正文，未完成文字识别")
            elif any(link.kind == "附件" for link in links):
                reasons.append("仅定位到附件入口，未解析附件正文")
            elif not (has_table or links):
                raise ItemReviewRequired("淮安详情模板或正文未识别", "detail_metadata")
            else:
                reasons.append("正文未读取")
        if interpretation:
            reasons.append("政策解读，不能按原发文件判定元数据")
        elif repost:
            reasons.append("转载，需核对原发文件")
        elif not has_table:
            reasons.append("无可确认的原发文件表头")
        elif sum(k in values for k in HUAIAN_METADATA_LABELS) < 2:
            reasons.append("原发文件表头证据不足，单个标签不能确认模板")
        # Unrendered links carry manual_review in their own check_result. They
        # must not suppress independent, well-evidenced checks on the article.
        if reasons and any(not link.visible for link in links):
            reasons.append("存在仅声明未呈现的关联链接")
        record = PolicyRecord(
            district="淮安市", title=title, url=page.url,
            source_id=clean_field(values.get("索引号")),
            source_site=self.target.label, issuing_agency=clean_field(values.get("发布机构")),
            page_document_number=clean_field(values.get("文号")),
            published_date=published, authored_date=regional_signature_date(body_text, values.get("发布机构") or "", "淮安市", require_outer=True),
            effectiveness=clean_field(values.get("时效说明")),
            body_text=body_text, body_document_numbers=extract_declared_document_numbers(body_text),
            related_links=links, topic_category=clean_field(values.get("主题分类")),
            header_detected=header, missing_metadata_fields=[*missing, *invalid],
        )
        return DetailInspection(
            record=record, header_detected=header, missing_fields=missing, invalid_fields=invalid,
            review_reason="；".join(reasons),
        )

    async def _extract_huaian_detail_links(self, page: Page, url: str, title: str = "") -> list[RelatedLink]:
        links: list[RelatedLink] = []
        for area, selector in self._detail_link_scopes().items():
            for link in await self._extract_visible_links_from_locator(page.locator(selector), url, area):
                _label_reverse_link(link, title)
                self._add_related_link(links, link)

        # "podecip" is a data-only association declaration. If the website did not
        # render its controls we can retain the identity, not claim it was visible
        # or reachable. Never evaluate the source script and never infer reciprocity.
        scripts = await page.locator("script:not([src])").evaluate_all(
            "els => els.map(el => el.textContent).filter(t => t.includes('podecip'))"
        )
        for source in scripts:
            match = re.search(r"\bvar\s+podecip\s*=\s*(\[.*?\])\s*;", source, re.S)
            if not match:
                continue
            try:
                entries = json.loads(match[1])
            except (ValueError, RecursionError):
                raise ItemReviewRequired("淮安关联阅读数据未能解析", "detail_links")
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                name, href = entry.get("name"), entry.get("url")
                if not isinstance(name, str) or not isinstance(href, str) or not name.strip() or not href.strip():
                    continue
                target = urljoin(url, href.strip())
                if target == url or any(self._same_link_target(link.url, target) for link in links):
                    continue
                area = "详情页侧栏"
                kind = self._classify_scoped_link(area, name, "", target)
                if not kind:
                    continue
                link = RelatedLink(kind, target, source_area=area, link_text=name.strip(),
                                   source_page_url=url, visible=False, interaction_type="declared")
                _label_reverse_link(link, title)
                link.check_result = self._link_error_result(
                    link, "not_rendered", "仅见关联地址声明，未呈现可核实控件，未访问", result="review_required"
                )
                self._add_related_link(links, link)
        return links


def _is_interpretation(title: str) -> bool:
    name = comparable_title(title)
    if re.match(r"^[（(【\[]?(转载|转发自|转自)", name):
        return False
    return secondary_role(name) or bool(re.search(
        r"一图读懂|(?:政策|图文|文字)解读(?:$|[:《(]|[A-Za-z0-9])|图解[《:：]|》的?解读", name
    ))


def _label_reverse_link(link: RelatedLink, title: str) -> None:
    # A sidebar is not necessarily a back-link: leave unrelated readings neutral.
    if link.kind != "关联阅读" or not _is_interpretation(title):
        return
    subject = re.search(r"《(.+?)》", comparable_title(title))
    if subject and len(subject[1]) >= 4 and subject[1] in comparable_title(link.link_text):
        link.kind = "政策原文"
