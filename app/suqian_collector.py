from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta, timezone
from urllib import robotparser
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup
from playwright.async_api import Browser, Page

from app.collector import BrowserCollector, classify_related_link, extract_labeled_value, is_attachment_url, parse_iso_date
from app.config import ScanTarget
from app.domain import (
    DetailInspection,
    ItemReviewRequired,
    PolicyListItem,
    PolicyRecord,
    RelatedLink,
    SafetyPause,
)
from app.jiangsu_policy import regional_signature_date
from app.rules import extract_declared_document_numbers
from app.safety import SafetyController


SUQIAN_LIST_URL = "https://www.suqian.gov.cn/zcwjk/zcwj/zqt_zcsd_list_data.shtml"
SUQIAN_HOST = "www.suqian.gov.cn"
SUQIAN_MAX_PAYLOAD_BYTES = 20 * 1024 * 1024
# 宿迁 JSONP 列表中各 CHANNEL_ID 对应的站内栏目路径前缀（实测映射）。
SUQIAN_CHANNEL_PREFIXES = {
    "4d79b50ea5684d4b8b63643a46ff6071": "xqbmzc",  # 县区部门政策
    "ea5a76d7d10b413e877769583af8ba3f": "zcwj",    # 市级政策文件
    "c7b7132d5d1648d2b053fd3a8cab52bf": "suyu",    # 宿豫
    # 直接比对 /zcwjk/zcwj/list_{30,44,292}.shtml 的公开 href 与 JSONP 条目，
    # 不按机关名猜路径。这里是同站地方栏目，不是独立县区站点。
    "06f3b56d874a41e79653e1a92e32ad47": "sucq",
    "5d648aa2e13f42c0b22a3d3623d525f1": "shuyx",
    "fad307633e094b3fa4e4118ab3fe98f0": "sihx",
    "5bcc4e7820c24153969074a0f96ee796": "siyx",
    "f205499c4c3f406ca6c338f0b83a1eb9": "hbxq",
    "281e7a5a29bc4c059957186d1a4d7ff3": "jjkfq",
    "4b96ae3965c2477ca348a8474ed04f38": "yanghe",
    "5ce274dfd9504b7e9bea3fe62c59baa8": "ssipac",
}
# 这些频道包含上级来源，不等于已逐篇认定发文层级。无详情地址仍列未核。
SUQIAN_REFERENCE_CHANNELS = frozenset({
    "08e0206d8f1642baaca6db6bde9ccf0d", "8bc36c0ce35a4006aa9211ba6d950757",
    "8dd8f56a15b441c8a4f3f59f48c1021f", "f8caf00282104e9d9d5432d737828655",
})
SUQIAN_BASE_URL = "https://www.suqian.gov.cn/zcwjk/"
# 宿迁详情页自有表头口径：无“公开属性”字段；详情页表格无索引号行（索引号取列表接口 C_SYH）。
SUQIAN_METADATA_LABELS = ("发布机构", "文号", "发文日期", "发布日期")
SUQIAN_DETAIL_LABELS = ("发布机构", "文号", "发文日期", "有效性", "名称", "主题分类", "附件下载")


def normalize_label(value: str) -> str:
    """清理标签中的普通/全角空格及零宽字符。"""
    return re.sub(r"[\s\u3000\u200b\u200c\u200d\u2060\ufeff]+", "", value or "")


def suqian_detail_url(record: dict) -> str:
    """按 CHANNEL_ID 映射站内栏目路径；未知频道视为站外记录（返回空字符串）。"""
    channel_id = str(record.get("CHANNEL_ID") or "").strip()
    prefix = SUQIAN_CHANNEL_PREFIXES.get(channel_id)
    if not prefix:
        return ""
    raw_url = str(record.get("URL") or "").strip()
    if not re.fullmatch(r"\d{6}/[A-Za-z0-9_-]+\.shtml", raw_url):
        return ""
    return SUQIAN_BASE_URL + prefix + "/" + raw_url


def parse_suqian_timestamp(value: object) -> date | None:
    """宿迁列表接口使用毫秒时间戳，按北京时区（UTC+8）解释以与详情页日期一致。"""
    if not re.fullmatch(r"[0-9]{12,13}", str(value or "").strip()):
        return None
    try:
        seconds = int(value) / 1000
    except (TypeError, ValueError):
        return None
    try:
        return datetime.fromtimestamp(seconds, tz=timezone(timedelta(hours=8))).date()
    except (OverflowError, OSError, ValueError):
        return None


def suqian_identity(target_key: str, record: dict) -> str:
    metadata_id = str(record.get("MANUSCRIPT_METADATA_ID") or "").strip()
    if metadata_id:
        return f"{target_key}|id:{metadata_id}"
    raw_url = str(record.get("URL") or "").strip()
    if not raw_url:
        raise SafetyPause("宿迁市官网列表记录缺少稳定身份（MANUSCRIPT_METADATA_ID/URL），采集器需要更新")
    return f"{target_key}|url:{SUQIAN_BASE_URL}{raw_url}"


def suqian_list_item(record: dict, page_number: int, item_index: int, target: ScanTarget) -> PolicyListItem:
    title = str(record.get("TITLE") or "").strip()
    if not title:
        raise SafetyPause("宿迁市官网列表记录缺少标题，采集器需要更新")
    url = suqian_detail_url(record)
    if not url:
        # 站外记录（县区/上级机构）：保留列表计数，标记跳过详情。
        url = f"{SUQIAN_BASE_URL}unresolved/{record.get('MANUSCRIPT_METADATA_ID') or item_index}.shtml"
    published = parse_suqian_timestamp(record.get("PUBLISHED_TIME"))
    return PolicyListItem(
        district="宿迁市",
        page_number=page_number,
        item_index=item_index,
        title=title,
        url=url,
        published_date=published,
        source_site=target.label,
        source_key=target.key,
        source_channel_id=str(record.get("CHANNEL_ID") or "").strip(),
        stable_id=suqian_identity(target.key, record),
        api_record_id=str(record.get("MANUSCRIPT_METADATA_ID") or ""),
        doc_flag="" if urlparse(url).netloc.lower() == SUQIAN_HOST and "/unresolved/" not in url else "external",
    )


_INVISIBLE = re.compile(r"[\u200b\u200c\u200d\u2060\ufeff]")
_RELATED = "aside, .zcjd, #zcjd, #xggj, #xggj1, .policy-interpretation, .related-links"
_ZC_BODY = "#zoomcon, .article-content-body"
_SZ_BODY = "#zoomcon, .article-content .article .article-body"


def _visible_value(value: str) -> str:
    return _INVISIBLE.sub("", value or "").strip()


def _require_detail_url(url: str, *, government: bool) -> None:
    parts = urlparse(url)
    if government:
        expected = r"/cnsq/szfwj"
    else:
        expected = r"/zcwjk/(?:" + "|".join(SUQIAN_CHANNEL_PREFIXES.values()) + ")"
    if (parts.scheme != "https" or parts.netloc.lower() != SUQIAN_HOST
            or not re.fullmatch(expected + r"/\d{6}/[A-Za-z0-9_-]+\.shtml", parts.path)):
        raise ItemReviewRequired("宿迁详情地址不属已核验栏目，未访问或未采信", "detail_scope")


async def _body(page: Page, selector: str) -> str:
    # 不能把整页（含文号标签、导航、其他文件）混入正文。
    for scope in (selector, ".textNew"):
        loc = page.locator(scope)
        if await loc.count():
            text = _visible_value(await loc.first.inner_text())
            if text:
                return text
    return ""


async def _body_has_image(page: Page, selector: str) -> bool:
    """正文区域是否存在已加载的可见内容图片（排除 16px 图标和破图）。

    大图在 domcontentloaded 后可能仍在加载；短暂轮询，避免把尚未加载完的
    扫描件误判为“无正文”。
    """
    for scope in (selector, ".textNew"):
        loc = page.locator(scope)
        if await loc.count():
            has_image = await loc.first.locator("img").evaluate_all(
                """async els => {
                    const loaded = el => {
                        if (!el.complete || el.naturalWidth < 100 || el.naturalHeight < 100) return false;
                        const rect = el.getBoundingClientRect();
                        const style = getComputedStyle(el);
                        return rect.width >= 100 && rect.height >= 100
                            && style.display !== 'none' && style.visibility !== 'hidden';
                    };
                    if (!els.length) return false;
                    const deadline = Date.now() + 5000;
                    while (Date.now() < deadline) {
                        if (els.some(loaded)) return true;
                        if (els.every(el => el.complete)) return false;
                        await new Promise(resolve => setTimeout(resolve, 200));
                    }
                    return els.some(loaded);
                }"""
            )
            if has_image:
                return True
    return False


async def _body_has_pdf(page: Page, selector: str) -> bool:
    """正文区域是否直接嵌入 PDF 阅读器/文档对象（不是普通附件下载链接）。"""
    for scope in (selector, ".textNew"):
        loc = page.locator(scope)
        if await loc.count():
            has_pdf = await loc.first.locator("iframe, embed, object").evaluate_all(
                """els => els.some(el => {
                    const type = (el.getAttribute('type') || '').toLowerCase();
                    const src = (el.getAttribute('src') || el.getAttribute('data') || '').toLowerCase();
                    const style = getComputedStyle(el);
                    return style.display !== 'none' && style.visibility !== 'hidden'
                        && (type.includes('pdf') || src.includes('pdf'));
                })"""
            )
            if has_pdf:
                return True
    return False


class _SuqianBase(BrowserCollector):
    def _detail_link_scopes(self) -> dict[str, str]:
        government = self.target.key == "suqian_szfwj"
        return {
            "详情页附件": "table.table_content, #fujian, span.fujian" if government else
                          "#fujian, span.fujian, .table_ysj table",
            "详情页正文": (_SZ_BODY if government else _ZC_BODY) + ", .textNew",
            "详情页关联": _RELATED,
        }

    def _classify_scoped_link(self, source_area: str, label: str, context: str, url: str) -> str:
        title = normalize_label(label)
        if title in {"首页", "返回首页", "更多", "更多>>", "上一条", "下一条", "返回"}:
            return ""
        if url and (urlparse(url).path in {"", "/"} or urlparse(url).path.endswith("/index.shtml")):
            return ""
        if is_attachment_url(url) or "文件下载" in title:
            return "附件"
        if re.search("政策解读|政策简明问答|文字解读|图文解读|图解政策|一图读懂", title):
            return "政策解读"
        if source_area == "详情页关联" and "政策解读" in context:
            return "政策解读"
        return classify_related_link(title, url)

    async def _scoped_links(self, page: Page, url: str) -> list[RelatedLink]:
        links = []
        seen = set()
        for area, selector in self._detail_link_scopes().items():
            container = page.locator(selector)
            if not await container.count():
                continue
            # 公共方法自行选取后代链接，禁止再传入 a 节点导致二次查询为空。
            for link in await self._extract_visible_links_from_locator(container, url, area):
                # 相同 URL 的不同锚文也可能是指向错件的证据，不能仅按 URL 折叠。
                specific = re.search(r"〔|﹝|【|《|[（(\[]\s*(?:19|20)\d{2}", link.link_text)
                identity = (link.kind, link.url, link.link_text if specific or not link.url else "")
                if identity not in seen:
                    links.append(link)
                    seen.add(identity)
        return links

    async def _open(self, url: str, title: str, *, government: bool) -> DetailInspection:
        _require_detail_url(url, government=government)
        assert self.context
        page = await self.context.new_page()
        try:
            response = await self.safe_goto(page, url)
            if not response or response.status >= 400:
                status = f"HTTP {response.status}" if response else "无响应"
                raise ItemReviewRequired(f"宿迁详情页不可用：{status}", "detail_load")
            _require_detail_url(page.url, government=government)
            if urlparse(url).path != urlparse(page.url).path:
                raise ItemReviewRequired("宿迁详情跳转到其他文件，未采信", "detail_identity")
            await page.wait_for_timeout(1000)
            parse = self._parse_szfwj_detail if government else self._parse_suqian_detail
            detail = await parse(page, title)
            if detail.record is None:
                raise ItemReviewRequired("宿迁未识别政策模板，详情未核验", "detail_template")
            await self._precheck_detail_links(page, detail.record.related_links)
            return detail
        finally:
            await page.close()


class SuqianCollector(_SuqianBase):
    """宿迁市政策文件库采集器：单发 JSONP 全量列表，详情页表格按标签提取。"""

    def __init__(self, browser: Browser, safety: SafetyController, target: ScanTarget):
        super().__init__(browser, safety)
        self.target = target
        self.list_url = target.list_url or "https://www.suqian.gov.cn/zcwjk/index.shtml"
        self._records: list[dict] = []
        self._total_count: int | None = None
        # 列表接口提供索引号（C_SYH），详情页表格无该行，按 URL 传递。
        self._source_ids: dict[str, str] = {}
        # 仅按本次列表中的完整详情 URL 关联。不能按同名、发文机关或同一文件名猜测。
        self._listing: dict[str, dict[str, str]] = {}

    @property
    def rendered_hosts(self) -> set[str]:
        return {SUQIAN_HOST}

    async def check_robots(self) -> None:
        assert self.page
        response = await self.safe_goto(self.page, f"https://{SUQIAN_HOST}/robots.txt")
        content_type = ((await response.header_value("content-type")) if response else "") or ""
        if response and response.status == 493:
            raise SafetyPause("宿迁官网响应 HTTP 493，未取得访问条件，列表未核验")
        if not response or response.status != 200 or "text/plain" not in content_type.lower():
            # robots.txt 未发布或被替换为普通页面时，不应阻断主扫描。
            self._robots = None
            return
        text = await self.page.locator("body").inner_text()
        parser = robotparser.RobotFileParser(f"https://{SUQIAN_HOST}/robots.txt")
        parser.parse(text.splitlines())
        self._robots = parser
        self.ensure_allowed(self.list_url)

    def ensure_allowed(self, url: str) -> None:
        if self._robots and urlparse(url).netloc.lower() == SUQIAN_HOST:
            if not self._robots.can_fetch("*", url):
                raise SafetyPause(f"robots.txt 禁止自动访问目标路径：{urlparse(url).path}")

    async def _fetch_list(self) -> list[dict]:
        assert self.context
        self.ensure_allowed(SUQIAN_LIST_URL)
        await self.safety.before_request()
        response = None
        try:
            response = await self.context.request.get(
                SUQIAN_LIST_URL,
                timeout=120_000,
                fail_on_status_code=False,
            )
            status = response.status
            payload_bytes = await response.body()
            if len(payload_bytes) > SUQIAN_MAX_PAYLOAD_BYTES:
                raise SafetyPause(f"宿迁市官网列表响应过大：{len(payload_bytes)} 字节")
            visible = payload_bytes[:3000].decode("utf-8", errors="ignore")
            self.safety.after_request(status, visible)
            if status >= 400:
                raise SafetyPause(f"宿迁市官网列表接口返回 HTTP {status}")
            text = payload_bytes.decode("utf-8", errors="ignore")
            match = re.search(r"handleZcsdList\(\s*(\[.*\])\s*\)", text, re.DOTALL)
            if not match:
                raise SafetyPause("宿迁市官网列表接口数据结构发生变化（JSONP 包裹异常），采集器需要更新")
            try:
                records = json.loads(match.group(1))
            except json.JSONDecodeError as exc:
                raise SafetyPause("宿迁市官网列表接口数据结构发生变化（JSON 解析失败），采集器需要更新") from exc
            if not isinstance(records, list):
                raise SafetyPause("宿迁市官网列表接口数据结构发生变化（非数组），采集器需要更新")
            if not records:
                raise SafetyPause("宿迁市官网列表为空，未核验，禁止按零问题完成")
            self._source_ids.clear()
            self._listing.clear()
            for record in records:
                if not isinstance(record, dict):
                    raise SafetyPause("宿迁市官网列表接口返回了非对象记录，采集器需要更新")
                url = suqian_detail_url(record)
                if url:
                    if url in self._source_ids:
                        raise SafetyPause("宿迁市官网列表同一详情 URL 重复，无法确认覆盖")
                    self._source_ids[url] = str(record.get("C_SYH") or "").strip()
                    issue = parse_suqian_timestamp(record.get("C_FWRQ"))
                    self._listing[url] = {
                        "listed_document_number": _visible_value(str(record.get("C_WJBH") or "")),
                        "listed_issue_date": issue.isoformat() if issue else "",
                        "listed_effectiveness": _visible_value(str(record.get("C_SX") or "")),
                    }
            self._records = records
            self._total_count = len(records)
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
        await self._fetch_list()

    async def estimated_total(self) -> int:
        return self._total_count or len(self._records)

    def observed_total_count(self) -> int | None:
        return self._total_count

    @property
    def _declared_total_pages(self) -> int:
        return 1 if self._records else 0

    async def fetch_list_page(self, page_number: int) -> list[PolicyListItem]:
        if int(page_number) != 1:
            return []
        records = await self._fetch_list()
        return [suqian_list_item(record, 1, index, self.target) for index, record in enumerate(records)]

    async def discover_head_pages(self, max_pages: int = 2) -> list[PolicyListItem]:
        # 单发 JSONP 列表没有分页；只取头部固定窗口做追赶，避免每轮重写全部条目。
        records = await self._fetch_list()
        limit = max(1, int(max_pages)) * 100
        return [suqian_list_item(record, 1, index, self.target) for index, record in enumerate(records[:limit])]

    async def iter_items(self, district: str, start_page: int = 1, start_item_index: int = -1):
        if not self._records:
            await self._fetch_list()
        seen: set[str] = set()
        for index, record in enumerate(self._records):
            identity = suqian_identity(self.target.key, record)
            if identity in seen:
                raise SafetyPause(f"宿迁市官网列表出现重复记录，已暂停：{identity}")
            seen.add(identity)
            if index <= start_item_index:
                continue
            yield suqian_list_item(record, 1, index, self.target)

    async def open_item(self, item: PolicyListItem) -> DetailInspection:
        if item.doc_flag == "external":
            if item.source_channel_id in SUQIAN_REFERENCE_CHANNELS:
                raise ItemReviewRequired(
                    "宿迁上级来源文件（国家级/国家部委/江苏省），不纳入本级检查范围",
                    "out_of_scope",
                )
            raise ItemReviewRequired(
                f"宿迁未映射频道或详情地址异常（{item.source_channel_id}）：仅有列表，详情未核验",
                "detail_scope",
            )
        return await self._open(item.url, item.title, government=False)

    async def open_detail_url(self, _district: str, url: str, fallback_title: str) -> DetailInspection:
        return await self._open(url, fallback_title, government=False)

    async def _parse_suqian_detail(self, page: Page, fallback_title: str) -> DetailInspection:
        text = await page.locator("body").inner_text()
        # 404/失效详情页检测：列表存在但详情打不开时走采集异常，而不是无表头 PASS。
        if any(marker in text for marker in ("页面不存在", "内容不存在", "访问出错", "系统错误", "您访问的页面")):
            raise ItemReviewRequired("详情页不存在或已失效", "detail_load")
        title_locator = page.locator("h1")
        title = (await title_locator.first.inner_text()).strip() if await title_locator.count() else ""
        if not title:
            mc_locator = page.locator("#ysj_mc")
            if await mc_locator.count():
                title = (await mc_locator.first.inner_text()).strip()
        if not title:
            title = fallback_title
        values = await self._extract_suqian_table_values(page)
        # 发布日期只取页头；正文引用以前文件的发布日期不能填充本件。
        body_text = await _body(page, _ZC_BODY)
        date_node = page.locator(".article-attr .date")
        date_text = await date_node.first.inner_text() if await date_node.count() else (
            text.partition(body_text)[0] if body_text else text
        )
        raw_published = extract_labeled_value(date_text, "发布日期")
        published = parse_iso_date(raw_published.strip()[:10]) if raw_published else None
        # 表头检测：元数据表格中的 发布机构/文号/发文日期 至少命中两项，
        # 避免仅含“发布日期”字样的普通新闻页被误判为政策详情。
        table_labels = ("发布机构", "文号", "发文日期")
        table_hits = sum(1 for label in table_labels if label in values)
        header_detected = table_hits >= 2
        if not header_detected:
            return DetailInspection(record=None, header_detected=False)

        raw_authored = values.get("发文日期", "")
        authored = parse_iso_date(raw_authored.strip()[:10]) if raw_authored else None
        missing_fields = [label for label in SUQIAN_METADATA_LABELS if not values.get(label) and label != "发布日期"]
        if not raw_published:
            missing_fields.append("发布日期")
        invalid_fields = []
        if raw_published and not published:
            invalid_fields.append("发布日期（格式无效）")
        if raw_authored and not authored:
            invalid_fields.append("发文日期（格式无效）")

        links = await self._extract_suqian_detail_links(page, page.url)
        has_image = await _body_has_image(page, _ZC_BODY)
        has_pdf = await _body_has_pdf(page, _ZC_BODY)
        record = PolicyRecord(
            district="宿迁市", title=title, url=page.url,
            source_id=self._source_ids.get(page.url, "") or values.get("索引号", ""),
            source_site=self.target.label, issuing_agency=values.get("发布机构", ""),
            page_document_number=values.get("文号", ""),
            published_date=published, authored_date=authored,
            body_text=body_text,
            body_document_numbers=extract_declared_document_numbers(body_text),
            related_links=links,
            topic_category=values.get("主题分类", ""),
            effectiveness=values.get("有效性", "") or values.get("时效", ""),
            **self._listing.get(page.url, {}),
            header_detected=True, missing_metadata_fields=[*missing_fields, *invalid_fields],
        )
        return DetailInspection(
            record=record, header_detected=True, missing_fields=missing_fields, invalid_fields=invalid_fields,
            review_reason="" if body_text else "未提取到独立正文，需人工核验，未判定通过",
            body_has_image=has_image,
            body_has_pdf=has_pdf,
        )

    async def _extract_suqian_table_values(self, page: Page) -> dict[str, str]:
        """宿迁详情页元数据表按 th/td 配对读取，避免同一行标签互相吞并。"""
        rows = page.locator(".table_ysj table tr")
        if not await rows.count():
            return {}
        pairs = await rows.evaluate_all(
            """trs => trs.map(tr => {
                const out = [];
                const ths = Array.from(tr.querySelectorAll('th'));
                for (let i = 0; i < ths.length; i++) {
                    const label = (ths[i].innerText || '').trim().replace(/[:：]+$/, '').trim();
                    const next = ths[i].nextElementSibling;
                    const value = next?.tagName === 'TD' ? (next.innerText || '').trim() : '';
                    if (label) out.push({label, value});
                }
                return out;
            })"""
        )
        values: dict[str, str] = {}
        for row in pairs:
            for pair in row:
                label = normalize_label(str(pair.get("label") or "")).rstrip("：:")
                if not label:
                    continue
                value = _visible_value(str(pair.get("value") or ""))
                if label not in values:
                    values[label] = value
        return values

    async def _extract_suqian_detail_links(self, page: Page, url: str) -> list[RelatedLink]:
        return await self._scoped_links(page, url)


# ==================== 宿迁市政府文件栏目（信息公开体系） ====================

SUQIAN_SZFWJ_BASE = "https://www.suqian.gov.cn/cnsq/szfwj/"


def parse_szfwj_list_page(html: str, page_number: int, target: ScanTarget) -> list[PolicyListItem]:
    """解析 szfwj 列表页 <li><a>标题</a> <span>日期</span></li> 结构。"""
    items: list[PolicyListItem] = []
    soup = BeautifulSoup(html, "html.parser")
    for entry in soup.select("li"):
        anchor = entry.select_one("a[href]")
        if not anchor:
            continue
        url = urljoin(SUQIAN_SZFWJ_BASE, str(anchor.get("href") or "").strip())
        if not re.fullmatch(re.escape(SUQIAN_SZFWJ_BASE) + r"\d{6}/[A-Za-z0-9_-]+\.shtml", url):
            continue
        title = _visible_value(anchor.get("title") or anchor.get_text(strip=True))
        if not title:
            raise SafetyPause("宿迁市政府文件列表条目无标题，未核验")
        stamp = anchor.find_next_sibling("span")
        published = parse_iso_date(stamp.get_text(strip=True)) if stamp else None
        index = len(items)
        items.append(
            PolicyListItem(
                district="宿迁市",
                page_number=page_number,
                item_index=index,
                title=title,
                url=url,
                published_date=published,
                source_site=target.label,
                source_key=target.key,
                source_channel_id=target.channel_id,
                stable_id=f"{target.key}|url:{url}",
            )
        )
    return items


class SuqianSzfwjCollector(_SuqianBase):
    """宿迁市政府文件栏目采集器：静态分页列表 + c1 表格详情解析。"""

    # szfwj 详情页 c1 标签实际值：名称/索引号/分类/发布机构/发文日期/文号/关键词/文件下载/时效。
    # 普通「发文日期」不证明公开时间，必须保留值单元格内的语义标签。
    SZFWJ_REQUIRED_LABELS = ("索引号", "发布机构", "文号", "发文日期")

    def __init__(self, browser: Browser, safety: SafetyController, target: ScanTarget):
        super().__init__(browser, safety)
        self.target = target
        self.list_url = target.list_url or "https://www.suqian.gov.cn/cnsq/szfwj/xxgk_list.shtml"
        self._total_count: int | None = None
        self._declared_pages: int | None = None
        self._current_page = 1
        self._current_items: list[PolicyListItem] = []
        self._seen_identities: set[str] = set()

    @property
    def rendered_hosts(self) -> set[str]:
        return {SUQIAN_HOST}

    async def check_robots(self) -> None:
        assert self.page
        response = await self.safe_goto(self.page, f"https://{SUQIAN_HOST}/robots.txt")
        content_type = ((await response.header_value("content-type")) if response else "") or ""
        if response and response.status == 493:
            raise SafetyPause("宿迁官网响应 HTTP 493，未取得访问条件，列表未核验")
        if not response or response.status != 200 or "text/plain" not in content_type.lower():
            self._robots = None
            return
        text = await self.page.locator("body").inner_text()
        parser = robotparser.RobotFileParser(f"https://{SUQIAN_HOST}/robots.txt")
        parser.parse(text.splitlines())
        self._robots = parser
        self.ensure_allowed(self.list_url)

    def ensure_allowed(self, url: str) -> None:
        if self._robots and urlparse(url).netloc.lower() == SUQIAN_HOST:
            if not self._robots.can_fetch("*", url):
                raise SafetyPause(f"robots.txt 禁止自动访问目标路径：{urlparse(url).path}")

    async def _fetch_page(self, page_number: int, *, allow_total_change: bool = False) -> list[PolicyListItem]:
        assert self.context
        page_url = (
            self.list_url
            if page_number <= 1
            else self.list_url.replace("xxgk_list.shtml", f"xxgk_list_{page_number}.shtml")
        )
        self.ensure_allowed(page_url)
        await self.safety.before_request()
        response = None
        try:
            response = await self.context.request.get(page_url, timeout=45_000, fail_on_status_code=False)
            status = response.status
            text = await response.text()
            self.safety.after_request(status, text[:3000])
            if status >= 400:
                raise SafetyPause(f"宿迁市政府文件列表接口返回 HTTP {status}")
            # 页数声明：createPageHTML('page_div', total_page, curr, 'xxgk_list', 'shtml', total_count)
            total_match = re.search(
                r"createPageHTML\([^,]*,\s*(\d+)\s*,\s*(\d+)\s*,[^)]*,\s*(\d+)\s*\)", text
            )
            if total_match:
                total_pages = int(total_match.group(1))
                total_count = int(total_match.group(3))
                changed = (
                    self._declared_pages not in (None, total_pages)
                    or self._total_count not in (None, total_count)
                )
                if (int(total_match.group(2)) != page_number or total_count <= 0
                        or (changed and not allow_total_change)):
                    raise SafetyPause("宿迁市政府文件列表页号、总量或分页不一致，未确认覆盖")
                self._total_count = total_count
                self._declared_pages = total_pages
                if page_number > total_pages:
                    raise SafetyPause(
                        f"宿迁市政府文件列表请求页码超出范围：{page_number}/{total_pages}"
                    )
            else:
                raise SafetyPause("宿迁市政府文件列表页数声明缺失，采集器需要更新")
            items = parse_szfwj_list_page(text, page_number, self.target)
            if not items:
                raise SafetyPause("宿迁市政府文件声明范围中列表为空，未确认覆盖")
            self._current_page = page_number
            self._current_items = items
            return items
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
        return self._total_count or 0

    def observed_total_count(self) -> int | None:
        return self._total_count

    @property
    def _declared_total_pages(self) -> int:
        return self._declared_pages or 0

    async def fetch_list_page(self, page_number: int) -> list[PolicyListItem]:
        return await self._fetch_page(page_number, allow_total_change=True)

    async def discover_head_pages(self, max_pages: int = 2) -> list[PolicyListItem]:
        found: list[PolicyListItem] = []
        last_page = self._declared_pages or max_pages
        for page_number in range(1, min(max(1, max_pages), last_page) + 1):
            found.extend(await self.fetch_list_page(page_number))
        return found

    async def iter_items(self, district: str, start_page: int = 1, start_item_index: int = -1):
        self._seen_identities = set()
        page_number = max(1, int(start_page))
        while True:
            if page_number != self._current_page:
                await self._fetch_page(page_number)
            items = list(self._current_items or [])
            if not items:
                if self._total_count and page_number == 1:
                    raise SafetyPause("宿迁市政府文件列表首页为空，已暂停")
                break
            identities = [item.stable_id for item in items]
            if len(set(identities)) != len(identities):
                raise SafetyPause("宿迁市政府文件列表同一页出现重复记录，已暂停")
            for item in items:
                if page_number == start_page and item.item_index <= start_item_index:
                    self._seen_identities.add(item.stable_id)
                    continue
                if item.stable_id in self._seen_identities:
                    raise SafetyPause(f"宿迁市政府文件列表出现跨页重复记录：{item.stable_id}")
                self._seen_identities.add(item.stable_id)
                yield item
            declared_pages = self._declared_pages or page_number
            if page_number >= declared_pages:
                break
            page_number += 1

    async def open_item(self, item: PolicyListItem) -> DetailInspection:
        return await self._open(item.url, item.title, government=True)

    async def open_detail_url(self, _district: str, url: str, fallback_title: str) -> DetailInspection:
        return await self._open(url, fallback_title, government=True)

    async def _parse_szfwj_detail(self, page: Page, fallback_title: str) -> DetailInspection:
        text = await page.locator("body").inner_text()
        if any(marker in text for marker in ("页面不存在", "内容不存在", "访问出错", "系统错误", "您访问的页面")):
            raise ItemReviewRequired("详情页不存在或已失效", "detail_load")
        title_locator = page.locator("#zoomtitle")
        title = (await title_locator.first.inner_text()).strip() if await title_locator.count() else ""
        if not title:
            title = fallback_title
        values = await self._extract_szfwj_table_values(page)
        header_detected = sum(label in values for label in self.SZFWJ_REQUIRED_LABELS) >= 2
        if not header_detected:
            return DetailInspection(record=None, header_detected=False)

        missing_fields = [label for label in self.SZFWJ_REQUIRED_LABELS if not values.get(label)]
        invalid_fields = []
        dates = {
            parse_iso_date(values[label][:10])
            for label in ("<publishtime>", "公开日期", "发布日期", "发布时间", "公开时间")
            if values.get(label)
        }
        published = next(iter(dates)) if len(dates) == 1 else None
        if published and "发文日期" not in values:
            missing_fields.remove("发文日期")
        if values.get("发文日期") and not parse_iso_date(values["发文日期"][:10]):
            invalid_fields.append("发文日期（格式无效）")
        body_text = await _body(page, _SZ_BODY)
        # 表格的 <publishtime> 属于公开时间，只有独立落款可提供成文日期。
        authored = regional_signature_date(body_text, values.get("发布机构", ""), "宿迁市", require_outer=True)
        links = await self._extract_szfwj_detail_links(page, page.url)
        has_image = await _body_has_image(page, _SZ_BODY)
        has_pdf = await _body_has_pdf(page, _SZ_BODY)
        record = PolicyRecord(
            district="宿迁市", title=title, url=page.url,
            source_id=values.get("索引号", ""),
            topic_category=values.get("分类", ""),
            effectiveness=values.get("时效", "") or values.get("有效性", ""),
            source_site=self.target.label, issuing_agency=values.get("发布机构", ""),
            page_document_number=values.get("文号", ""),
            published_date=published, authored_date=authored,
            body_text=body_text,
            body_document_numbers=extract_declared_document_numbers(body_text),
            related_links=links,
            header_detected=True, missing_metadata_fields=[*missing_fields, *invalid_fields],
        )
        return DetailInspection(
            record=record, header_detected=True, missing_fields=missing_fields, invalid_fields=invalid_fields,
            review_reason="" if body_text else "未提取到独立正文，需人工核验，未判定通过",
            body_has_image=has_image,
            body_has_pdf=has_pdf,
        )

    async def _extract_szfwj_table_values(self, page: Page) -> dict[str, str]:
        """szfwj 详情页 c1 标签 + 后续 td 值。"""
        label_cells = page.locator("table.table_content td.c1")
        if not await label_cells.count():
            return {}
        pairs = await label_cells.evaluate_all(
            """els => els.map(el => {
                const cells = Array.from(el.parentElement.querySelectorAll('td'));
                const idx = cells.indexOf(el);
                const next = cells[idx + 1];
                return {
                    label: (el.innerText || '').trim(),
                    published: next && !next.classList.contains('c1')
                        ? (next.querySelector('publishtime')?.innerText || '').trim() : '',
                    value: next && !next.classList.contains('c1') ? (next.innerText || '').trim() : '',
                };
            })"""
        )
        values: dict[str, str] = {}
        for pair in pairs:
            label = normalize_label(str(pair.get("label") or "")).rstrip("：:")
            if not label or label in values:
                continue
            values[label] = _visible_value(str(pair.get("value") or ""))
            if label == "发文日期" and pair.get("published"):
                values["<publishtime>"] = _visible_value(str(pair["published"]))
        return values

    async def _extract_szfwj_detail_links(self, page: Page, url: str) -> list[RelatedLink]:
        return await self._scoped_links(page, url)
