from __future__ import annotations

import asyncio
import html
import inspect
import ipaddress
import json
import re
import socket
import unicodedata
from contextlib import suppress
from datetime import date
from pathlib import Path
from typing import Any
from urllib import robotparser
from urllib.parse import parse_qs, urljoin, urlparse

import httpx
from playwright.async_api import Browser, BrowserContext, Page, TimeoutError as PlaywrightTimeout

from app import regional_content
from app.config import DISTRICT_SITE_IDS, TARGET_URL
from app.domain import CooldownPause, ItemReviewRequired, PolicyListItem, PolicyRecord, RelatedLink, SafetyPause
from app.rules import extract_authored_date, extract_declared_document_numbers
from app.safety import RISK_TEXT, SafetyController


DATE_VALUE_RE = re.compile(r"(?:19|20)\d{2}-\d{1,2}-\d{1,2}")
SOURCE_ID_RE = re.compile(r"(?:/|id=)(\d{5,})(?:\.html|&|$)")
TUN_FAKE_IP_NETWORK = ipaddress.ip_network("198.18.0.0/15")
# 市级平台区县列表接口偶发慢响应：单次等待与 safe_goto 的页面超时对齐，并在
# _click_list_response 里按共享安全节奏重试，避免一次翻页超时把整任务打成 failed。
LIST_RESPONSE_TIMEOUT_SECONDS = 45.0
LOCAL_HOST_SUFFIXES = (".localhost", ".local", ".internal", ".lan", ".home", ".corp")

DETAIL_METADATA_READY = """() => {
    const text = document.body?.innerText || '';
    return text.includes('发布日期') && (text.includes('发文单位') || text.includes('发布机构'));
}"""

RELATED_CLICK_SELECTOR = "a[href], button, [role=button], [onclick], [data-url], [data-href]"
LIST_RELATED_TRIGGER_SELECTOR = '.tag-image[alt="政策解读"], .tag-image[alt="阅办联动"]'
LIST_POPOVER_ITEM_SELECTOR = ".ant-popover .tag-popover-item.clickable:visible"

# 详情页按区域取可见链接。普陀实测有 21/22 篇的附件长在通用名单之外
# （`ul.uli14.attachments`、`div.pdf-content`），列在此处的容器整条遍历而不是只取第一个，
# 因为 `.content` 这类通用名会先命中页头/统计脚本的空壳 div。
DETAIL_LINK_AREA_SELECTORS = [
    (
        "详情页正文",
        "article, .article-content, .Article_content, .article_content, .policy-content,"
        " .TRS_Editor, .content, .article, .detail-content, .pages_content, .zw, #ivs_content,"
        " .attachments, .attachment-list, .attachment-actions, .pdf-content, .pdf-box",
    ),
    ("详情页侧栏", "aside, .right, .side, .related, .relates, .interpret, .policy-interpret"),
    ("详情页标题区", ".policy-detail-header, .detail-header, .detail-title, .article-title, h1"),
]
# 正文文本抽取用窄口径：只认页面主体，不复用上面那组宽名单，避免把附件/侧栏容器当正文
DETAIL_BODY_TEXT_SELECTOR = "article, .article-content, .policy-content, .TRS_Editor"
VISIBLE_LINKS_JS = """els => els.map((el, index) => {
    const style = window.getComputedStyle(el);
    const rects = el.getClientRects();
    const ownText = (el.innerText || el.textContent || '').trim();
    const itemText = (el.closest('li')?.innerText || '').trim();
    const nestedAlt = (el.querySelector('img[alt]')?.getAttribute('alt') || '').trim();
    const text = ownText
        || (el.getAttribute('aria-label') || '').trim()
        || (el.getAttribute('title') || '').trim()
        || (el.getAttribute('alt') || '').trim()
        || itemText
        || nestedAlt;
    const section = el.closest('section, aside, article, .aside-card, .related, .relates, .interpret, .policy-interpret');
    const context = (section?.querySelector('h1, h2, h3, h4, .title, .aside-title')?.innerText || '').trim();
    const rawHref = el.href || el.getAttribute('href') || el.dataset?.url || el.dataset?.href || '';
    const isScriptHref = rawHref.trim().toLowerCase().startsWith('javascript:');
    let href = '';
    if (rawHref && !isScriptHref) {
        try { href = new URL(rawHref, document.baseURI).href; } catch { href = rawHref; }
    }
    return {
        index,
        text,
        context,
        href,
        visible: style.display !== 'none' && style.visibility !== 'hidden' && rects.length > 0,
    };
}).filter(x => x.visible && (x.href || x.text || x.context))"""


# Only used by collectors which explicitly opt into scoped verification. Keep the
# paragraph prefix (e.g. 政策原文：) separate from adjacent links and page headings.
SCOPED_LINKS_JS = """els => (""" + VISIBLE_LINKS_JS + """)(els).map(item => {
    const a = els[item.index];
    const prefix = a.previousSibling;
    const label = prefix && prefix.nodeType === 3 ? prefix.textContent.trim().slice(-24) : '';
    item.context = label || item.context;
    return item;
})"""


def comparable_title(value: str) -> str:
    """忽略网页渲染带来的换行、空白、全半角和 HTML 实体编码差异，仍保留文字顺序校验。"""
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", html.unescape(value or "")))


class UnsafeLinkDestination(RuntimeError):
    """关联外链不满足公网访问约束，必须记录但绝不能实际请求。"""


class UncheckableLinkDestination(UnsafeLinkDestination):
    """mailto:/tel: 等非网页地址：没有可核验的页面，但不构成站点缺陷。"""


# 部分政务站（实测伊金霍洛旗）对非浏览器 UA 直接返回 403/550。httpx 默认带
# python-httpx/x 标识，会把「我们被站点拒了」误报成「附件打不开」进客户报表。
LINK_CHECK_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


def desktop_chrome_user_agent(browser: Browser) -> str:
    """Playwright 无头默认 UA 带 HeadlessChrome，上海市政策文件库会直接返回 403。"""
    version = str(getattr(browser, "version", "") or "")
    major = version.split(".")[0] if version else "131"
    return (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        f"(KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36"
    )


async def _settle_route(route, action: str, *args) -> None:
    # 路由经常已被浏览器侧结算（下载接管、弹窗、页面关闭），重复处理会抛
    # "Route is already handled!"，被 playwright 打成整段 traceback 刷满日志。
    with suppress(Exception):
        await getattr(route, action)(*args)


def destination_addresses_are_public(
    hostname: str, addresses: list[ipaddress.IPv4Address | ipaddress.IPv6Address], *, literal: bool
) -> bool:
    normalized = hostname.rstrip(".").lower()
    if not normalized or normalized == "localhost" or normalized.endswith(LOCAL_HOST_SUFFIXES):
        return False
    if not literal and "." not in normalized:
        return False
    if not addresses:
        return False
    return all(
        address.is_global or (not literal and address in TUN_FAKE_IP_NETWORK)
        for address in addresses
    )


def parse_iso_date(value: str) -> date | None:
    match = DATE_VALUE_RE.search(value or "")
    if not match:
        return None
    try:
        return date.fromisoformat(match.group(0))
    except ValueError:
        return None


def extract_labeled_value(text: str, label: str) -> str:
    pattern = re.compile(re.escape(label) + r"\s*[:：]?\s*([^\n]+)")
    match = pattern.search(text)
    return match.group(1).strip() if match else ""


def policy_list_item_from_api(record: dict, district: str, page_number: int, item_index: int) -> PolicyListItem:
    business_id = str(record.get("businessId") or "").strip()
    site_id = str(record.get("siteId") or DISTRICT_SITE_IDS.get(district, "")).strip()
    if not business_id or not site_id:
        raise SafetyPause("列表公开接口缺少 businessId 或 siteId，采集器需要更新")
    return PolicyListItem(
        district=district,
        page_number=page_number,
        item_index=item_index,
        title=str(record.get("title") or "").strip(),
        url=f"https://www.shanghai.gov.cn/zhengce/detail?businessId={business_id}&siteId={site_id}",
        published_date=parse_iso_date(str(record.get("publishDate") or record.get("displayDate") or "")),
    )


def is_attachment_url(url: str) -> bool:
    parsed = urlparse(url)
    candidates = [parsed.path]
    query = parse_qs(parsed.query)
    candidates.extend(query.get("filename", []))
    candidates.extend(query.get("pathname", []))
    return any(value.lower().endswith((".pdf", ".doc", ".docx", ".xls", ".xlsx")) for value in candidates)


OFFICE_SUFFIX_KINDS = {
    ".pdf": "pdf",
    ".docx": "ooxml",
    ".xlsx": "ooxml",
    ".pptx": "ooxml",
    ".doc": "ole2",
    ".xls": "ole2",
    ".ppt": "ole2",
}


def _payload_magic_kind(payload: bytes) -> str:
    if payload.startswith(b"PK\x03\x04"):
        return "ooxml"
    if payload.startswith(b"\xd0\xcf\x11\xe0"):
        return "ole2"
    if payload.startswith(b"%PDF"):
        return "pdf"
    return "unknown"


def attachment_payload_error(url: str, content_type: str, payload: bytes) -> tuple[str, str]:
    if not payload:
        return "empty_file", "附件响应为空"
    prefix = payload[:2048].lstrip().lower()
    if "html" in (content_type or "").lower() or prefix.startswith((b"<!doctype", b"<html")):
        return "html_error", "返回 HTML 页面，不是附件文件"
    parsed = urlparse(url)
    query = parse_qs(parsed.query)
    candidates = [parsed.path, *query.get("filename", []), *query.get("pathname", [])]
    suffix = next((Path(value).suffix.lower() for value in candidates if Path(value).suffix), "")
    if not suffix:
        return "", f"download_size={len(payload)}"
    declared = OFFICE_SUFFIX_KINDS.get(suffix)
    if not declared:
        # 不认识的扩展名不做判定，避免凭空造出新的"附件失效"
        return "", f"download_size={len(payload)}"
    body_kind = _payload_magic_kind(payload)
    invalid_type = "invalid_office_file" if declared in {"ooxml", "ole2"} else "invalid_pdf"
    if body_kind == "unknown":
        return invalid_type, f"{suffix} 文件头无效"
    if declared != body_kind:
        # 实测普陀 7 条都是这种：后缀 .doc 里装的是 docx/PDF。文件能下载、Office 打得开，
        # 属于命名与内容不一致，不是附件失效，不能当成"打不开"报给客户。
        return (
            "attachment_type_mismatch",
            f"后缀 {suffix} 与内容类型（{body_kind}）不一致，文件本身可下载",
        )
    return "", f"download_size={len(payload)}"


def classify_related_link(label: str, url: str) -> str:
    normalized = re.sub(r"\s+", "", label or "")
    if "政策解读" in normalized:
        return "政策解读"
    if "阅办联动" in normalized:
        return "阅办联动"
    if is_attachment_url(url) or "附件" in normalized:
        return "附件"
    return ""


def is_district_list_response(response, site_id: str) -> bool:
    if not response.url.endswith("/gwk/policy/page"):
        return False
    try:
        payload = json.loads(response.request.post_data or "{}")
    except (TypeError, json.JSONDecodeError):
        return False
    return payload.get("siteIdList") == [site_id]


class BrowserCollector:
    def __init__(self, browser: Browser, safety: SafetyController):
        self.browser = browser
        self.safety = safety
        self.context: BrowserContext | None = None
        self.page: Page | None = None
        self._robots: robotparser.RobotFileParser | None = None
        self._current_records: list[dict] = []
        self._estimated_total = 0

    async def __aenter__(self) -> "BrowserCollector":
        # 导航拦截必须覆盖页面发出的请求；禁用 Service Worker，避免其绕过 route 安全校验。
        self.context = await self.browser.new_context(
            locale="zh-CN", service_workers="block",
            user_agent=desktop_chrome_user_agent(self.browser),
        )
        self.page = await self.context.new_page()
        return self

    async def __aexit__(self, *_args) -> None:
        if self.context:
            await self.context.close()

    @property
    def rendered_hosts(self) -> set[str]:
        return {urlparse(TARGET_URL).netloc.lower()}

    async def safe_goto(self, page: Page, url: str):
        self.ensure_allowed(url)
        last_error: Exception | None = None
        for attempt in range(self.safety.config.max_retries + 1):
            await self.safety.before_request()
            try:
                response = await page.goto(url, wait_until="domcontentloaded", timeout=45_000)
                await page.wait_for_timeout(1200)
                visible = (await page.locator("body").inner_text())[:3000]
                status = response.status if response else None
                self.safety.after_request(status, visible)
                if response and urlparse(url).netloc.lower() == urlparse(TARGET_URL).netloc.lower():
                    if urlparse(response.url).netloc.lower() != urlparse(url).netloc.lower():
                        raise SafetyPause(f"目标站发生异常跨域重定向：{response.url}")
                return response
            except SafetyPause:
                raise
            except Exception as exc:
                last_error = exc
                self.safety.after_request(None, error=exc)
                if attempt < self.safety.config.max_retries:
                    await self.safety.retry_wait(attempt + 1)
        raise last_error or RuntimeError("页面访问失败")

    async def check_rendered_link(self, kind: str, url: str, related: RelatedLink | None = None) -> dict:
        assert self.context
        if related and related.source_page_url:
            source_page = await self.context.new_page()
            try:
                await self.safe_goto(source_page, related.source_page_url)
                if self._detail_link_scopes():
                    return await self._check_scoped_detail_link(source_page, related)
                candidates = source_page.locator(RELATED_CLICK_SELECTOR)
                locator = (
                    candidates.nth(related.element_index)
                    if related.element_index >= 0
                    else candidates.filter(has_text=related.link_text or related.kind).first
                )
                return await self._check_related_click(source_page, locator, related)
            finally:
                await source_page.close()
        if kind == "附件":
            return await self._check_browser_attachment(kind, url)
        page = await self.context.new_page()
        try:
            response = await self.safe_goto(page, url)
            body_text = (await page.locator("body").inner_text()).strip()
            title = await page.title()
            business_error = any(
                marker in body_text for marker in ("页面不存在", "内容不存在", "访问出错", "系统错误")
            )
            empty = not body_text
            status_code = response.status if response else None
            content_type = (await response.header_value("content-type") if response else "") or ""
            is_attachment = kind == "附件" or any(
                marker in content_type.lower()
                for marker in ("application/pdf", "application/msword", "officedocument", "application/vnd.ms-")
            )
            redirect_chain: list[str] = []
            if response:
                request = response.request
                while request:
                    redirect_chain.append(request.url)
                    request = request.redirected_from
                redirect_chain.reverse()
            return {
                "kind": kind, "url": url, "final_url": page.url,
                "status_code": status_code,
                "result": "broken" if (empty and not is_attachment) or business_error or (status_code is not None and status_code >= 400) else "ok",
                "error_type": ("empty_page" if empty and not is_attachment else "business_error" if business_error
                               else "http_error" if status_code is not None and status_code >= 400 else ""),
                "page_title": title, "redirect_chain": redirect_chain or [page.url],
            }
        finally:
            await page.close()

    async def _check_browser_attachment(self, kind: str, url: str, related: RelatedLink | None = None) -> dict:
        assert self.context
        self.ensure_allowed(url)
        await self.safety.before_request()
        try:
            response = await self.context.request.get(
                url,
                headers={"Range": "bytes=0-65535"},
                timeout=45_000,
                fail_on_status_code=False,
                max_redirects=0,
            )
            status = response.status
            content_type = response.headers.get("content-type", "")
            payload = await response.body()
            visible = payload[:3000].decode("utf-8", errors="ignore")
            self.safety.after_request(status, visible, enforce_risk=False)
            content_length = response.headers.get("content-length", "")
            location = response.headers.get("location", "")
            if 300 <= status < 400:
                return {
                    "kind": kind,
                    "url": url,
                    "final_url": urljoin(url, location) if location else url,
                    "status_code": status,
                    "result": "broken",
                    "error_type": "redirect_requires_review" if location else "redirect_without_location",
                    "page_title": "",
                    "redirect_chain": [url, urljoin(url, location)] if location else [url],
                }
            payload_error, evidence = attachment_payload_error(url, content_type, payload)
            empty = content_length == "0" or payload_error == "empty_file"
            review_required = status in {403, 429} or payload_error == "attachment_type_mismatch"
            ok = status in {200, 206} and not payload_error
            if ok and related and self._detail_link_scopes():
                regional_content.capture_attachment(
                    related, payload, status=status, headers=response.headers, url=response.url,
                )
            return {
                "kind": kind,
                "url": url,
                "final_url": response.url,
                "status_code": status,
                "result": "ok" if ok else "review_required" if review_required else "broken",
                "error_type": (
                    "" if ok else payload_error if payload_error == "attachment_type_mismatch"
                    else "access_restricted" if review_required else "empty_file" if empty
                    else "http_error" if status >= 400 else payload_error or "unexpected_status"
                ),
                "page_title": "",
                "redirect_chain": [url],
                "review_status": "manual_review" if review_required else "confirmed",
                "evidence": evidence,
            }
        except SafetyPause:
            raise
        except Exception as exc:
            self.safety.after_request(None, error=exc)
            raise
        finally:
            if "response" in locals():
                await response.dispose()

    def _with_link_metadata(self, result: dict[str, Any], related: RelatedLink) -> dict[str, Any]:
        result.setdefault("kind", related.kind)
        result.setdefault("url", related.url)
        result.update(
            source_area=related.source_area,
            link_text=related.link_text,
            source_page_url=related.source_page_url,
            interaction_type=related.interaction_type,
            visible=related.visible,
            review_status=result.get("review_status", "manual_review" if result.get("result") == "review_required" else "confirmed"),
            evidence=result.get("evidence", ""),
        )
        return result

    def _link_error_result(
        self, related: RelatedLink, error_type: str, evidence: str = "", *, result: str = "error"
    ) -> dict[str, Any]:
        return self._with_link_metadata(
            {
                "kind": related.kind,
                "url": related.url,
                "final_url": "",
                "status_code": None,
                "result": result,
                "error_type": error_type,
                "page_title": "",
                "redirect_chain": [],
                "evidence": evidence,
            },
            related,
        )

    def _detail_link_scopes(self) -> dict[str, str]:
        """A nonempty map opts in: extraction, precheck and reopened pages use identical scopes."""
        return {}

    def _classify_scoped_link(self, source_area: str, label: str, context: str, url: str) -> str:
        return classify_related_link(f"{context} {label}", url)

    async def _extract_visible_links_from_locator(
        self,
        container,
        source_page_url: str,
        source_area: str,
        *,
        allowed_kinds: set[str] | None = None,
    ) -> list[RelatedLink]:
        try:
            scoped = bool(self._detail_link_scopes())
            anchors = await container.locator(RELATED_CLICK_SELECTOR).evaluate_all(
                SCOPED_LINKS_JS if scoped else VISIBLE_LINKS_JS
            )
        except Exception as exc:
            if scoped:
                raise ItemReviewRequired(f"{source_area}关联链接提取失败，需复核", "detail_links") from exc
            return []
        links: list[RelatedLink] = []
        for anchor in anchors:
            raw_href = str(anchor.get("href") or "").strip()
            href = urljoin(source_page_url, raw_href) if raw_href else ""
            label = str(anchor.get("text") or "").strip()
            context = str(anchor.get("context") or "").strip()
            kind = (
                self._classify_scoped_link(source_area, label, context, href)
                if scoped else classify_related_link(f"{context} {label}".strip(), href)
            )
            if not kind or (allowed_kinds and kind not in allowed_kinds) or (href and href == source_page_url):
                continue
            links.append(
                RelatedLink(
                    kind,
                    href,
                    source_area=source_area,
                    link_text=label or context or kind,
                    source_page_url=source_page_url,
                    interaction_type="click",
                    visible=True,
                    element_index=int(anchor.get("index", -1)),
                )
            )
        return links

    async def _visible_list_popover_items(self, page: Page, trigger, *, force_open: bool = False):
        items = page.locator(LIST_POPOVER_ITEM_SELECTOR)
        if not force_open and await items.count() and await items.first.is_visible():
            return items
        if force_open:
            existing_items = items
            with suppress(Exception):
                await page.keyboard.press("Escape")
            if await existing_items.count():
                with suppress(Exception):
                    await existing_items.first.wait_for(state="hidden", timeout=1_500)
            await page.wait_for_timeout(200)
        await trigger.scroll_into_view_if_needed(timeout=5_000)
        await trigger.click(timeout=5_000)
        # Ant Popover 会复用浮层节点；等待内容完成切换，避免读取到上一个图标的条目。
        await page.wait_for_timeout(400)
        items = page.locator(LIST_POPOVER_ITEM_SELECTOR)
        await items.first.wait_for(state="visible", timeout=5_000)
        return items

    async def _extract_and_check_list_popovers(
        self, page: Page, container, source_page_url: str
    ) -> list[RelatedLink]:
        """市级列表的图标先展开弹层，弹层条目才是真正需要检查的可见链接。"""
        triggers = container.locator(LIST_RELATED_TRIGGER_SELECTOR)
        links: list[RelatedLink] = []
        for trigger_index in range(await triggers.count()):
            trigger = triggers.nth(trigger_index)
            if not await trigger.is_visible():
                continue
            kind = classify_related_link((await trigger.get_attribute("alt")) or "", "")
            if not kind:
                continue
            try:
                popover_items = await self._visible_list_popover_items(page, trigger, force_open=True)
                item_texts = [
                    (await popover_items.nth(index).inner_text()).strip()
                    for index in range(await popover_items.count())
                ]
            except (PlaywrightTimeout, asyncio.TimeoutError) as exc:
                related = RelatedLink(
                    kind,
                    "",
                    source_area="列表页",
                    link_text=kind,
                    source_page_url=source_page_url,
                    interaction_type="popover_click",
                    visible=True,
                    element_index=trigger_index,
                )
                related.check_result = self._link_error_result(
                    related,
                    "popover_not_opened",
                    f"点击{kind}图标后未显示可点击条目：{exc}",
                    result="review_required",
                )
                self._add_related_link(links, related)
                continue
            except Exception as exc:
                related = RelatedLink(
                    kind,
                    "",
                    source_area="列表页",
                    link_text=kind,
                    source_page_url=source_page_url,
                    interaction_type="popover_click",
                    visible=True,
                    element_index=trigger_index,
                )
                related.check_result = self._link_error_result(
                    related,
                    "popover_error",
                    f"{type(exc).__name__}: {exc}",
                    result="review_required",
                )
                self._add_related_link(links, related)
                continue

            for item_index, item_text in enumerate(item_texts):
                if not item_text:
                    continue
                related = RelatedLink(
                    kind,
                    "",
                    source_area="列表页",
                    link_text=item_text,
                    source_page_url=source_page_url,
                    interaction_type="popover_click",
                    visible=True,
                    element_index=item_index,
                )
                try:
                    popover_items = await self._visible_list_popover_items(
                        page, trigger, force_open=item_index > 0
                    )
                    locator = popover_items.nth(item_index)
                    related.check_result = await self._check_related_click(page, locator, related)
                    if related.check_result.get("error_type") == "click_no_response":
                        popover_items = await self._visible_list_popover_items(
                            page, trigger, force_open=True
                        )
                        related.check_result = await self._check_related_click(
                            page, popover_items.nth(item_index), related
                        )
                    resolved_url = str(
                        related.check_result.get("url") or related.check_result.get("final_url") or ""
                    ).strip()
                    if resolved_url:
                        related.url = resolved_url
                        related.check_result["url"] = resolved_url
                except SafetyPause:
                    raise
                except Exception as exc:
                    related.check_result = self._link_error_result(
                        related,
                        "popover_click_error",
                        f"{type(exc).__name__}: {exc}",
                        result="review_required",
                    )
                self._add_related_link(links, related)

            with suppress(Exception):
                keyboard = getattr(page, "keyboard", None)
                if keyboard:
                    await keyboard.press("Escape")
        return links

    def _add_related_link(self, links: list[RelatedLink], related: RelatedLink) -> None:
        identity = (
            related.kind,
            related.url,
            related.source_area,
            related.link_text,
            related.source_page_url,
        )
        existing = {
            (link.kind, link.url, link.source_area, link.link_text, link.source_page_url)
            for link in links
        }
        if identity not in existing:
            links.append(related)

    async def _ensure_click_target_allowed(self, url: str) -> None:
        if not url:
            return
        parsed = urlparse(url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise UnsafeLinkDestination(f"关联链接不是可检查的 HTTP(S) 地址：{url}")
        if parsed.username or parsed.password or (parsed.port and parsed.port not in {80, 443}):
            raise UnsafeLinkDestination(f"关联链接包含不安全的认证信息或端口：{url}")
        hostname = parsed.hostname or ""
        if parsed.netloc.lower() == urlparse(TARGET_URL).netloc.lower():
            self.ensure_allowed(url)
            return
        is_literal = False
        try:
            literal = ipaddress.ip_address(hostname.strip("[]"))
            addresses = [literal]
            is_literal = True
        except ValueError:
            try:
                info = await asyncio.to_thread(socket.getaddrinfo, hostname, None, type=socket.SOCK_STREAM)
                addresses = list({ipaddress.ip_address(item[4][0]) for item in info})
            except (OSError, ValueError) as exc:
                raise UnsafeLinkDestination(f"关联链接域名无法安全解析：{hostname}（地址 {url}）") from exc
        if not destination_addresses_are_public(hostname, addresses, literal=is_literal):
            raise UnsafeLinkDestination(
                f"关联链接解析到本机、内网或非公网地址，已拒绝点击：{hostname}（地址 {url}）"
            )

    def _status_from_responses(self, responses: list, target_url: str, final_url: str = "") -> int | None:
        candidates = [final_url, target_url]
        for candidate in candidates:
            if not candidate:
                continue
            for response in reversed(responses):
                if response.url == candidate:
                    return response.status
        return responses[-1].status if responses else None

    async def _classify_rendered_page(
        self, page: Page, related: RelatedLink, responses: list
    ) -> tuple[dict[str, Any], str]:
        body_text = (await page.locator("body").inner_text()).strip()
        title = await page.title()
        status_code = self._status_from_responses(responses, related.url, page.url)
        business_error = any(marker in body_text for marker in ("页面不存在", "内容不存在", "访问出错", "系统错误"))
        risk_page = status_code in {403, 429} or any(marker in body_text for marker in RISK_TEXT)
        if self._detail_link_scopes() and (status_code in {401, 493} or "JFE Forbidden" in body_text[:500]):
            risk_page = True
        empty = not body_text and related.kind != "附件"
        if risk_page:
            result = "review_required"
            error_type = "access_restricted"
        elif empty:
            result = "broken"
            error_type = "empty_page"
        elif business_error:
            result = "broken"
            error_type = "business_error"
        elif status_code is not None and status_code >= 400:
            result = "broken"
            error_type = "http_error"
        else:
            result = "ok"
            error_type = ""
        if result == "ok" and self._detail_link_scopes():
            proof = await self._capture_scoped_response(related, responses, page)
        else:
            proof = {}
        return (
            self._with_link_metadata(
                {
                    **proof,
                    "kind": related.kind,
                    "url": related.url or page.url,
                    "final_url": page.url,
                    "status_code": status_code,
                    "result": result,
                    "error_type": error_type,
                    "page_title": title,
                    "redirect_chain": [response.url for response in responses] or [page.url],
                },
                related,
            ),
            body_text,
        )

    @staticmethod
    async def _capture_scoped_response(related: RelatedLink, responses: list, page=None) -> dict:
        # Optional evidence failure never turns an accessible link into a broken one.
        try:
            size = await asyncio.wait_for(
                regional_content.capture_response(related, responses, page), timeout=4,
            )
            if related.kind == "附件" and size:
                return {"evidence": f"download_size={size}"}
        except SafetyPause:
            raise
        except Exception:
            regional_content.reset_capture(related)
        return {}

    async def _classify_download(self, download, related: RelatedLink) -> dict[str, Any]:
        failure = await download.failure()
        path = await download.path()
        file_path = Path(path) if path else None
        size = file_path.stat().st_size if file_path else 0
        scoped = bool(self._detail_link_scopes()) and related.kind == "附件"
        limit = regional_content.MAX_ATTACHMENT if scoped and size <= regional_content.MAX_ATTACHMENT else 65536
        payload = b""
        if file_path and size:
            with file_path.open("rb") as stream:
                payload = stream.read(limit)
        if scoped and not failure and len(payload) == size:
            regional_content.capture_attachment(
                related, payload, status=None, headers={}, url=download.url, downloaded=True,
            )
        payload = payload[:65536]
        payload_error, evidence = attachment_payload_error(download.url or related.url, "", payload)
        mismatch = payload_error == "attachment_type_mismatch"
        ok = not failure and not payload_error
        return self._with_link_metadata(
            {
                "kind": related.kind,
                "url": related.url or download.url,
                "final_url": download.url,
                "status_code": None,
                "result": "ok" if ok else "review_required" if mismatch else "broken",
                "error_type": "" if ok else "download_failed" if failure else payload_error,
                "page_title": "",
                "redirect_chain": [download.url],
                "review_status": "manual_review" if mismatch else "confirmed",
                "evidence": failure or evidence,
            },
            related,
        )

    async def _check_related_click(self, page: Page, locator, related: RelatedLink) -> dict[str, Any]:
        assert self.context
        try:
            await self._ensure_click_target_allowed(related.url)
        except UnsafeLinkDestination as exc:
            return self._link_error_result(related, "unsafe_destination", str(exc))

        source_url = page.url
        responses = []
        navigation_failure: Exception | None = None
        blocked_url = ""
        popup_task = None
        download_task = None
        route_registered = False

        def capture(response) -> None:
            if response.request.resource_type in {"document", "xhr", "fetch"}:
                responses.append(response)

        async def guard_document_navigation(route) -> None:
            nonlocal navigation_failure, blocked_url
            if urlparse(route.request.url).scheme not in {"http", "https"}:
                await _settle_route(route, "continue_")
                return
            if navigation_failure is not None:
                await _settle_route(route, "abort", "blockedbyclient")
                return
            try:
                await self._ensure_click_target_allowed(route.request.url)
            except (UnsafeLinkDestination, SafetyPause) as exc:
                navigation_failure = exc
                # 点击式链接的 related.url 常常是空的（前台是 JS 触发），被拦下的真实地址
                # 只在 route.request.url 里；不落这个字段，问题表就会输出一行没有链接地址的记录。
                blocked_url = route.request.url
                await _settle_route(route, "abort", "blockedbyclient")
                return
            await _settle_route(route, "continue_")

        def finish_navigation_failure() -> dict[str, Any] | None:
            if navigation_failure is None:
                return None
            self.safety.after_request(
                None, error=navigation_failure, enforce_risk=False, count_failure=False
            )
            if isinstance(navigation_failure, SafetyPause):
                raise navigation_failure
            result = self._link_error_result(
                related, "unsafe_destination", str(navigation_failure), result="error"
            )
            if not result.get("url"):
                result["url"] = blocked_url
                result["final_url"] = blocked_url
            return result

        self.context.on("response", capture)
        await self.safety.before_request()
        try:
            await self.context.route("**/*", guard_document_navigation)
            route_registered = True
            popup_task = asyncio.create_task(self.context.wait_for_event("page", timeout=5_000))
            download_task = asyncio.create_task(page.wait_for_event("download", timeout=5_000))
            await locator.scroll_into_view_if_needed(timeout=5_000)
            await locator.click(timeout=10_000)
            await page.wait_for_timeout(800)
            blocked_result = finish_navigation_failure()
            if blocked_result:
                return blocked_result
            if page.url == source_url:
                await asyncio.wait(
                    {popup_task, download_task}, timeout=3, return_when=asyncio.FIRST_COMPLETED
                )
                blocked_result = finish_navigation_failure()
                if blocked_result:
                    return blocked_result

            download = None
            if download_task.done() and not download_task.cancelled():
                with suppress(Exception):
                    download = download_task.result()
            if download:
                result = await self._classify_download(download, related)
                self.safety.after_request(None, "", enforce_risk=False)
                return result

            popup = None
            if popup_task.done() and not popup_task.cancelled():
                with suppress(Exception):
                    popup = popup_task.result()
            if popup:
                try:
                    await popup.wait_for_load_state("domcontentloaded", timeout=15_000)
                    await popup.wait_for_timeout(800)
                    blocked_result = finish_navigation_failure()
                    if blocked_result:
                        return blocked_result
                    result, visible = await self._classify_rendered_page(popup, related, responses)
                    self.safety.after_request(result.get("status_code"), visible[:3000], enforce_risk=False)
                    return result
                finally:
                    await popup.close()

            if page.url != source_url:
                blocked_result = finish_navigation_failure()
                if blocked_result:
                    return blocked_result
                result, visible = await self._classify_rendered_page(page, related, responses)
                self.safety.after_request(result.get("status_code"), visible[:3000], enforce_risk=False)
                with suppress(Exception):
                    await page.go_back(wait_until="domcontentloaded", timeout=10_000)
                    await page.wait_for_timeout(500)
                return result

            status_code = self._status_from_responses(responses, related.url)
            if status_code is not None:
                result = self._with_link_metadata(
                    {
                        "kind": related.kind,
                        "url": related.url or (responses[-1].url if responses else related.source_page_url),
                        "final_url": related.url or (responses[-1].url if responses else related.source_page_url),
                        "status_code": status_code,
                        "result": "review_required" if status_code in {403, 429} else "ok" if status_code < 400 else "broken",
                        "error_type": "access_restricted" if status_code in {403, 429} else "" if status_code < 400 else "http_error",
                        "page_title": "",
                        "redirect_chain": [response.url for response in responses],
                        "review_status": "manual_review" if status_code in {403, 429} else "confirmed",
                    },
                    related,
                )
                if self._detail_link_scopes() and result["result"] == "ok" and related.kind == "附件":
                    result.update(await self._capture_scoped_response(related, responses))
                self.safety.after_request(status_code, "", enforce_risk=False)
                return result

            self.safety.after_request(None, "", enforce_risk=False)
            # 点击没接到响应 ≠ 附件打不开：实测普陀重开详情后这类记录里，独立请求取全是
            # 200/206 带真实字节。先用浏览器自身的请求上下文直接取一次拿 HTTP 证据。
            probed = None
            if related.url and (related.kind == "附件" or not self._detail_link_scopes()):
                with suppress(Exception):
                    probed = await self._check_browser_attachment(related.kind, related.url, related)
            return self._finalize_click_probe(related, probed)
        except (PlaywrightTimeout, asyncio.TimeoutError, httpx.TimeoutException) as exc:
            blocked_result = finish_navigation_failure()
            if blocked_result:
                return blocked_result
            self.safety.after_request(None, error=exc, enforce_risk=False, count_failure=False)
            return self._link_error_result(related, "timeout", str(exc), result="review_required")
        except SafetyPause:
            raise
        except Exception as exc:
            blocked_result = finish_navigation_failure()
            if blocked_result:
                return blocked_result
            self.safety.after_request(None, error=exc, enforce_risk=False, count_failure=False)
            return self._link_error_result(related, "click_error", f"{type(exc).__name__}: {exc}", result="review_required")
        finally:
            if route_registered:
                with suppress(Exception):
                    await self.context.unroute("**/*", guard_document_navigation)
            self.context.remove_listener("response", capture)
            for task in (popup_task, download_task):
                if task is None:
                    continue
                if not task.done():
                    task.cancel()
                with suppress(Exception, asyncio.CancelledError):
                    await task
                if task is popup_task and task.done() and not task.cancelled():
                    with suppress(Exception):
                        pending_popup = task.result()
                        if pending_popup and not pending_popup.is_closed():
                            await pending_popup.close()

    def _finalize_click_probe(self, related: RelatedLink, probed: dict | None) -> dict[str, Any]:
        """点击无响应的收尾：只有拿到 HTTP 证据才允许判失效，否则只能交人工复核。

        生产实测有 2 条 click_no_response 判失效的附件，直连取都是 200 带真实字节；
        没有状态码却写 broken 会直接进客户可见的问题表。
        """
        if probed and probed.get("status_code") is not None:
            return self._with_link_metadata(probed, related)
        return self._link_error_result(
            related,
            "click_no_response",
            "点击后未出现跳转、下载或网络响应，直连复验也未取到 HTTP 证据",
            result="review_required",
        )

    async def _precheck_links_in_container(self, page: Page, container, links: list[RelatedLink]) -> None:
        candidates = container.locator(RELATED_CLICK_SELECTOR)
        for related in links:
            if related.check_result is not None:
                continue
            try:
                locator = candidates.nth(related.element_index) if related.element_index >= 0 else candidates.filter(has_text=related.link_text).first
                related.check_result = await self._check_related_click(page, locator, related)
                if not related.url:
                    related.url = str(
                        related.check_result.get("url") or related.check_result.get("final_url") or ""
                    ).strip()
                    if related.url:
                        related.check_result["url"] = related.url
            except SafetyPause:
                raise
            except Exception as exc:
                related.check_result = self._link_error_result(
                    related, "click_error", f"{type(exc).__name__}: {exc}", result="review_required"
                )

    async def check_robots(self) -> None:
        assert self.page
        response = await self.safe_goto(self.page, "https://www.shanghai.gov.cn/robots.txt")
        content_type = ((await response.header_value("content-type")) if response else "") or ""
        if not response or response.status != 200 or "text/plain" not in content_type.lower():
            # robots.txt 未发布或被替换为普通页面时，不应阻断主扫描；403/429 等风控状态已由 safe_goto 暂停。
            self._robots = None
            return
        text = await self.page.locator("body").inner_text()
        parser = robotparser.RobotFileParser("https://www.shanghai.gov.cn/robots.txt")
        parser.parse(text.splitlines())
        self._robots = parser
        self.ensure_allowed(TARGET_URL)

    def ensure_allowed(self, url: str) -> None:
        if not self._robots:
            return
        target_host = urlparse(TARGET_URL).netloc.lower()
        if urlparse(url).netloc.lower() == target_host and not self._robots.can_fetch("*", url):
            raise SafetyPause(f"robots.txt 禁止自动访问目标路径：{urlparse(url).path}")

    async def select_district(self, district: str) -> None:
        assert self.page
        await self.safe_goto(self.page, TARGET_URL)
        trigger = self.page.get_by_role("button", name=re.compile("全部区域"))
        if await trigger.count() != 1:
            raise SafetyPause("页面结构已变化：无法定位区县选择器")
        await trigger.click()
        button = self.page.get_by_role("button", name=district, exact=True)
        if await button.count() != 1:
            raise SafetyPause(f"页面结构已变化：无法定位 {district}")
        site_id = DISTRICT_SITE_IDS.get(district)
        if not site_id:
            raise SafetyPause(f"未配置区县站点标识：{district}")
        response = await self._click_list_response(site_id, button.click)
        await self._load_list_response(response, district)
        await self.page.locator(".district-toggle-btn").filter(has_text=district).wait_for(timeout=10_000)

    async def _load_list_response(self, response, district: str) -> None:
        if response.status in {403, 429}:
            raise CooldownPause(f"列表接口触发风控状态：HTTP {response.status}")
        try:
            payload = await response.json()
            data = payload["data"]
            records = data["records"]
            total = int(data["totalCount"])
        except (KeyError, TypeError, ValueError) as exc:
            raise SafetyPause("列表公开接口数据结构已变化，采集器需要更新") from exc
        if not isinstance(records, list):
            raise SafetyPause("列表公开接口 records 字段异常，采集器需要更新")
        if any(str(record.get("siteId") or "") != DISTRICT_SITE_IDS[district] for record in records):
            raise SafetyPause(f"区县筛选结果与目标不一致：{district}")
        self._current_records = records
        self._estimated_total = total

    async def _click_list_response(self, site_id: str, click):
        """Click a list filter/pagination control and wait for /gwk/policy/page.

        Transient response timeouts are retried with the shared safety backoff.
        Persistent failures reach SafetyController's consecutive-failure limit
        and become CooldownPause (auto-resume) instead of failing the job. A
        matching response arriving during backoff is consumed without clicking
        again, so a slow page cannot be skipped by a second click.
        """
        assert self.page
        loop = asyncio.get_running_loop()
        last_error: Exception | None = None
        for attempt in range(self.safety.config.max_retries + 1):
            await self.safety.before_request()
            response_future: asyncio.Future = loop.create_future()

            def capture(response) -> None:
                if not response_future.done() and is_district_list_response(response, site_id):
                    response_future.set_result(response)

            self.page.on("response", capture)
            try:
                try:
                    await click()
                    response = await asyncio.wait_for(
                        asyncio.shield(response_future),
                        timeout=LIST_RESPONSE_TIMEOUT_SECONDS,
                    )
                except (asyncio.TimeoutError, TimeoutError):
                    timeout_error = PlaywrightTimeout(
                        f'Timeout {int(LIST_RESPONSE_TIMEOUT_SECONDS * 1000)}ms exceeded '
                        'while waiting for event "response"'
                    )
                    last_error = timeout_error
                    self.safety.after_request(None, error=timeout_error)
                    if attempt >= self.safety.config.max_retries:
                        raise timeout_error
                    await self.safety.retry_wait(attempt + 1)
                    if not response_future.done():
                        continue
                    response = response_future.result()
                except SafetyPause:
                    raise
                except Exception as exc:
                    last_error = exc
                    self.safety.after_request(None, error=exc)
                    if attempt >= self.safety.config.max_retries:
                        raise
                    await self.safety.retry_wait(attempt + 1)
                    continue
                await self.page.wait_for_timeout(500)
                try:
                    visible = (await self.page.locator("body").inner_text())[:3000]
                except Exception:
                    visible = ""
                self.safety.after_request(response.status, visible)
                return response
            finally:
                self.page.remove_listener("response", capture)
        raise last_error or RuntimeError("列表接口无响应")

    async def _click_and_observe(self, page: Page, click, wait_ms: int) -> None:
        statuses: list[int] = []

        def capture(response) -> None:
            if response.request.resource_type in {"document", "xhr", "fetch"}:
                statuses.append(response.status)

        page.on("response", capture)
        await self.safety.before_request()
        finished = False
        try:
            await click()
            await page.wait_for_timeout(wait_ms)
            visible = (await page.locator("body").inner_text())[:3000]
            status = next((value for value in statuses if value in {403, 429}), statuses[-1] if statuses else 200)
            self.safety.after_request(status, visible)
            finished = True
        except SafetyPause:
            finished = True
            raise
        except Exception as exc:
            self.safety.after_request(None, error=exc)
            finished = True
            raise
        finally:
            page.remove_listener("response", capture)
            if not finished:
                self.safety.after_request(None, error=RuntimeError("点击访问未正常结束"))

    async def estimated_total(self) -> int:
        return self._estimated_total

    async def iter_items(self, district: str, start_page: int = 1, start_item_index: int = -1):
        assert self.page
        await self.select_district(district)
        current_page = 1
        while current_page < start_page:
            if not await self._next_page():
                return
            current_page += 1
        while True:
            items = self.page.locator(".policy-list-item")
            count = await items.count()
            if count == 0 or not self._current_records:
                raise SafetyPause("页面结构已变化或列表为空：无法定位政策条目")
            if count != len(self._current_records):
                raise SafetyPause("列表页面与公开接口记录数不一致，采集器需要更新")
            for index in range(count):
                if current_page == start_page and index <= start_item_index:
                    continue
                api_item = policy_list_item_from_api(self._current_records[index], district, current_page, index)
                rendered_title = (await items.nth(index).locator("h3").inner_text()).strip()
                if comparable_title(rendered_title) != comparable_title(api_item.title):
                    raise SafetyPause(
                        f"列表数据校验失败：第 {current_page} 页第 {index + 1} 条标题不一致"
                        f"（接口：{api_item.title[:80]}；页面：{rendered_title[:80]}）"
                    )
                api_item.related_links = await self._extract_visible_links_from_locator(
                    items.nth(index),
                    self.page.url,
                    "列表页",
                    allowed_kinds={"政策解读", "阅办联动"},
                )
                for related in await self._extract_and_check_list_popovers(
                    self.page, items.nth(index), self.page.url
                ):
                    self._add_related_link(api_item.related_links, related)
                yield api_item
            if not await self._next_page():
                return
            current_page += 1

    async def iter_records(self, district: str, start_page: int = 1, start_item_index: int = -1, max_documents: int = 0):
        yielded = 0
        async for item in self.iter_items(district, start_page, start_item_index):
            if max_documents and yielded >= max_documents:
                return
            record = await self.open_item(item)
            yielded += 1
            yield item.page_number, record

    async def open_item(self, item: PolicyListItem) -> PolicyRecord:
        record = await self._open_item(item)
        for related in item.related_links:
            self._add_related_link(record.related_links, related)
        return record

    async def _open_item(self, item_data: PolicyListItem) -> PolicyRecord:
        assert self.page and self.context
        list_url = self.page.url
        items = self.page.locator(".policy-list-item")
        item = items.nth(item_data.item_index)
        if item_data.related_links:
            await self._precheck_links_in_container(self.page, item, item_data.related_links)
        detail_page: Page | None = None
        responses = []

        def capture(response) -> None:
            if response.request.resource_type == "document":
                responses.append(response)

        self.context.on("response", capture)
        await self.safety.before_request()
        finished = False
        try:
            title_link = item.locator("h3")
            if await title_link.count() != 1:
                raise SafetyPause("政策条目缺少唯一标题点击区域，采集器需要更新")
            async with self.context.expect_page(timeout=10_000) as popup:
                await title_link.click()
            detail_page = await popup.value
            await detail_page.wait_for_load_state("domcontentloaded")
        except PlaywrightTimeout:
            if self.page.url != list_url:
                detail_page = self.page
            else:
                self.safety.after_request(None, error=RuntimeError("详情页未打开"))
                finished = True
                self.context.remove_listener("response", capture)
                raise ItemReviewRequired("政策条目点击后未打开详情页", "detail_open")
        except Exception as exc:
            self.safety.after_request(None, error=exc)
            finished = True
            self.context.remove_listener("response", capture)
            raise
        try:
            await detail_page.wait_for_timeout(1000)
            visible = (await detail_page.locator("body").inner_text())[:3000]
            matching = [response for response in responses if response.url == detail_page.url]
            status = matching[-1].status if matching else (responses[-1].status if responses else None)
            if status is None:
                raise ItemReviewRequired("未捕获到详情页导航响应", "detail_open")
            self.safety.after_request(status, visible)
            finished = True
            await self._wait_for_detail_metadata(detail_page)
            record = await self._parse_detail(detail_page, item_data.district, item_data.title)
            await self._precheck_detail_links(detail_page, record.related_links)
        except SafetyPause:
            finished = True
            raise
        except Exception as exc:
            if not finished:
                self.safety.after_request(None, error=exc)
                finished = True
            raise
        finally:
            self.context.remove_listener("response", capture)
            if not finished:
                self.safety.after_request(None, error=RuntimeError("详情访问未正常结束"))
            if detail_page is not self.page:
                await detail_page.close()
            elif self.page.url != list_url:
                await self.safe_goto(self.page, list_url)
        return record

    async def open_detail_url(self, district: str, url: str, fallback_title: str) -> PolicyRecord:
        """收尾复测时直接打开已记录的详情链接，不依赖列表页当前排序。"""
        assert self.context
        page = await self.context.new_page()
        try:
            await self.safe_goto(page, url)
            await self._wait_for_detail_metadata(page)
            record = await self._parse_detail(page, district, fallback_title)
            await self._precheck_detail_links(page, record.related_links)
            return record
        finally:
            await page.close()

    async def _wait_for_detail_metadata(self, page: Page) -> None:
        """给动态详情页一次受限重载机会，避免瞬时慢加载中断整个任务。"""
        try:
            await page.wait_for_function(DETAIL_METADATA_READY, timeout=20_000)
            return
        except PlaywrightTimeout:
            retry_url = page.url

        await self.safe_goto(page, retry_url)
        try:
            await page.wait_for_function(DETAIL_METADATA_READY, timeout=20_000)
        except PlaywrightTimeout as exc:
            raise ItemReviewRequired("详情页动态内容两次加载后仍不完整", "detail_metadata") from exc

    async def _extract_detail_links(self, page: Page, url: str) -> list[RelatedLink]:
        links: list[RelatedLink] = []
        for source_area, selector in DETAIL_LINK_AREA_SELECTORS:
            for locator in await page.locator(selector).all():
                for related in await self._extract_visible_links_from_locator(locator, url, source_area):
                    self._add_related_link(links, related)
        return links

    @staticmethod
    def _same_link_target(actual: str, expected: str) -> bool:
        # A fragment is client-side. Keep the entire query and path; a different
        # document on the same site must never be accepted as the requested file.
        real = actual.partition("#")[0]
        want = expected.partition("#")[0]
        return bool(real and (real == want or (want.startswith("http://") and real == "https://" + want[7:])))

    async def _check_scoped_detail_link(self, page: Page, related: RelatedLink) -> dict[str, Any]:
        """Never use an index relative to a sub-container against the entire page."""
        def review(code: str, reason: str) -> dict:
            return self._link_error_result(related, code, reason, result="review_required")

        regional_content.reset_capture(related)
        scope = self._detail_link_scopes().get(related.source_area)
        if not scope or not self._same_link_target(page.url, related.source_page_url):
            return review("source_scope_mismatch", "来源页或区域已变化，未点击")
        if not related.visible or not related.url or not related.url.lower().startswith(("https://", "http://")):
            return review("unverified_target", "未找到可核验的目标地址，未点击")
        try:
            candidates = page.locator(scope).locator(RELATED_CLICK_SELECTOR)
            anchors = await candidates.evaluate_all(SCOPED_LINKS_JS)

            def matches(row: dict) -> bool:
                label = row.get("text") or row.get("context") or related.kind
                return (self._same_link_target(row.get("href") or "", related.url)
                        and comparable_title(label) == comparable_title(related.link_text))

            hits = [row["index"] for row in anchors if matches(row)]
            if len(hits) != 1 or related.element_index not in (-1, hits[0]):
                return review("ambiguous_target", "区域内控件位置、名称与地址未唯一对应，未点击")
            # Pin the verified element. A live nth() locator can re-resolve to
            # another node after rendering, even between scrolling and clicking.
            handle = await candidates.nth(hits[0]).element_handle(timeout=2000)
            if not handle:
                return review("target_changed", "原控件已消失，未点击")
            try:
                current = await handle.evaluate("el => (" + SCOPED_LINKS_JS + ")([el])")
                if not current or not matches(current[0]):
                    return review("target_changed", "原控件已改变，未点击")
                result = await self._check_related_click(page, handle, related)
            finally:
                with suppress(Exception):
                    await handle.dispose()
        except SafetyPause:
            raise
        except Exception as exc:
            return review("target_check_error", f"关联目标未核实：{type(exc).__name__}")
        if result.get("result") == "error":
            # Failure to validate a destination (including DNS) is not proof
            # of a broken attachment and must not enter the confirmed export.
            result.update(result="review_required", review_status="manual_review")
        if result.get("result") not in {"ok", "broken"}:
            return result
        final = result.get("final_url") or ""
        status = result.get("status_code")
        reason = ""
        if not self._same_link_target(final, related.url):
            reason = "响应落点与已定位地址不符"
        elif status in {401, 403, 429, 493} or (isinstance(status, int) and status >= 500):
            reason = "目标访问受限或暂不可用"
        elif result["result"] == "ok":
            if related.kind == "附件":
                if not str(result.get("evidence") or "").startswith("download_size="):
                    reason = "仅定位到附件，未取得可校验的文件字节"
                else:
                    result["evidence"] += "；本项仅核验文件响应，未据此判断正文"
            elif not isinstance(status, int) or not 200 <= status < 300 or not any(
                self._same_link_target(url, related.url) for url in result.get("redirect_chain", [])
            ):
                reason = "未取得目标地址的成功响应"
            elif comparable_title(result.get("page_title") or "") in {"首页", "网站首页"}:
                reason = "目标疑似导航页"
            else:
                result["evidence"] = "本项仅核验链接可达，未据此判断目标正文及反向关联"
        elif status is None:
            reason = "缺少目标响应证据"
        if reason:
            result.update(result="review_required", error_type="unverified_target",
                          review_status="manual_review", evidence=reason)
        return result

    async def _precheck_detail_links(self, page: Page, links: list[RelatedLink]) -> None:
        if self._detail_link_scopes():
            for related in links:
                if related.check_result is None:
                    related.check_result = await self._check_scoped_detail_link(page, related)
            return
        for source_area, selector in DETAIL_LINK_AREA_SELECTORS:
            area_links = [link for link in links if link.source_area == source_area]
            if not area_links:
                continue
            for locator in await page.locator(selector).all():
                await self._precheck_links_in_container(page, locator, area_links)

    async def _parse_detail(self, page: Page, district: str, fallback_title: str) -> PolicyRecord:
        url = page.url
        main = page.locator("main")
        text = await main.inner_text() if await main.count() else await page.locator("body").inner_text()
        headings = page.locator("h1")
        title = (await headings.first.inner_text()).strip() if await headings.count() else fallback_title
        agency = extract_labeled_value(text, "发文单位") or extract_labeled_value(text, "发布机构")
        document_number = extract_labeled_value(text, "文号")
        published = parse_iso_date(extract_labeled_value(text, "发布日期"))
        body_locator = page.locator("article, .article-content, .policy-content, .TRS_Editor")
        body_text = text
        if await body_locator.count():
            body_text = await body_locator.first.inner_text()
        links = await self._extract_detail_links(page, url)
        if not agency or not published:
            raise ItemReviewRequired("详情页缺少发文机构或发布日期", "detail_metadata")
        source_match = SOURCE_ID_RE.search(url)
        query_source_id = (parse_qs(urlparse(url).query).get("businessId") or [""])[0]
        return PolicyRecord(
            district=district,
            title=title,
            url=url,
            source_id=query_source_id or (source_match.group(1) if source_match else ""),
            issuing_agency=agency,
            page_document_number=document_number,
            published_date=published,
            authored_date=extract_authored_date(body_text, agency),
            body_text=body_text,
            body_document_numbers=extract_declared_document_numbers(body_text),
            related_links=links,
            source_site="市级平台",
        )

    async def _next_page(self) -> bool:
        assert self.page
        next_button = self.page.locator('li[title="下一页"] button')
        if await next_button.count() != 1 or await next_button.is_disabled():
            return False
        site_id = next(iter({str(record.get("siteId") or "") for record in self._current_records}), "")
        if not site_id:
            raise SafetyPause("无法确定当前区县站点标识，采集器需要更新")
        response = await self._click_list_response(site_id, next_button.click)
        district = next(name for name, configured_id in DISTRICT_SITE_IDS.items() if configured_id == site_id)
        await self._load_list_response(response, district)
        return True


class LinkChecker:
    def __init__(
        self, safety: SafetyController, target_allowed_check=None, resolver=None, rendered_checker=None,
        rendered_hosts: set[str] | None = None,
    ):
        self.safety = safety
        self.target_allowed_check = target_allowed_check
        self.resolver = resolver
        self.rendered_checker = rendered_checker
        self.rendered_hosts = {host.lower() for host in (rendered_hosts or {urlparse(TARGET_URL).netloc})}
        self.client: httpx.AsyncClient | None = None

    async def __aenter__(self):
        self.client = httpx.AsyncClient(
            follow_redirects=False, timeout=30, headers={"User-Agent": LINK_CHECK_USER_AGENT},
        )
        return self

    async def __aexit__(self, *_args):
        if self.client:
            await self.client.aclose()

    async def _ensure_allowed(self, url: str) -> None:
        parsed = urlparse(url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise UncheckableLinkDestination(f"关联链接不是可检查的 HTTP(S) 地址：{url}")
        if parsed.username or parsed.password or (parsed.port and parsed.port not in {80, 443}):
            raise UnsafeLinkDestination(f"关联链接包含不安全的认证信息或端口：{url}")
        if parsed.netloc.lower() == urlparse(TARGET_URL).netloc.lower() and self.target_allowed_check:
            self.target_allowed_check(url)
            return
        await self._validate_public_destination(parsed.hostname or "", url)

    async def _validate_public_destination(self, hostname: str, url: str = "") -> None:
        is_literal = False
        try:
            literal = ipaddress.ip_address(hostname.strip("[]"))
            addresses = [literal]
            is_literal = True
        except ValueError:
            try:
                if self.resolver:
                    resolved = self.resolver(hostname)
                    if asyncio.iscoroutine(resolved):
                        resolved = await resolved
                    addresses = [ipaddress.ip_address(value) for value in resolved]
                else:
                    info = await asyncio.to_thread(socket.getaddrinfo, hostname, None, type=socket.SOCK_STREAM)
                    addresses = list({ipaddress.ip_address(item[4][0]) for item in info})
            except (OSError, ValueError) as exc:
                raise UnsafeLinkDestination(f"关联链接域名无法安全解析：{hostname}（地址 {url}）") from exc
        if not destination_addresses_are_public(hostname, addresses, literal=is_literal):
            raise UnsafeLinkDestination(
                f"关联链接解析到本机、内网或非公网地址，已拒绝访问：{hostname}（地址 {url}）"
            )

    async def _call_rendered_checker(self, kind: str, url: str, related: RelatedLink | None) -> dict:
        assert self.rendered_checker
        try:
            signature = inspect.signature(self.rendered_checker)
            positional = [
                parameter for parameter in signature.parameters.values()
                if parameter.kind in {parameter.POSITIONAL_ONLY, parameter.POSITIONAL_OR_KEYWORD}
            ]
            has_varargs = any(parameter.kind == parameter.VAR_POSITIONAL for parameter in signature.parameters.values())
            if has_varargs or len(positional) >= 3:
                return await self.rendered_checker(kind, url, related)
        except (TypeError, ValueError):
            pass
        return await self.rendered_checker(kind, url)

    @staticmethod
    def _with_related_metadata(result: dict, related: RelatedLink | None) -> dict:
        if not related:
            return result
        enriched = dict(result)
        enriched.setdefault("source_area", related.source_area)
        enriched.setdefault("link_text", related.link_text)
        enriched.setdefault("source_page_url", related.source_page_url)
        enriched.setdefault("interaction_type", related.interaction_type)
        enriched.setdefault("visible", related.visible)
        enriched.setdefault("review_status", "confirmed")
        enriched.setdefault("evidence", "")
        return enriched

    @staticmethod
    def _needs_direct_confirmation(result: dict) -> bool:
        """判定这条 broken 够不够格直接报给客户。

        没有 HTTP 状态码就没有证据：`click_no_response` 这类只是浏览器那次点击没接到
        响应（实测伊金霍洛旗 7 条里 7 条用独立客户端取都是 200/206）；5xx 则是站点瞬态。
        两者都必须换一种请求姿势复验一次；404/410 这类有状态的仍不触发，不白打站点流量。
        """
        if result.get("result") != "broken":
            return False
        status = result.get("status_code")
        return not isinstance(status, int) or status >= 500

    async def check(self, kind: str, url: str, related: RelatedLink | None = None) -> dict:
        if related and related.check_result:
            return self._with_related_metadata(related.check_result, related)
        result = {"kind": kind, "url": url, "result": "error", "error_type": ""}
        if self.rendered_checker and urlparse(url).netloc.lower() in self.rendered_hosts:
            try:
                rendered = self._with_related_metadata(
                    await self._call_rendered_checker(kind, url, related), related
                )
            except SafetyPause:
                raise
            except (PlaywrightTimeout, asyncio.TimeoutError, httpx.TimeoutException) as exc:
                # 页面内附件检查也可能超时；这是单条外链的不确定结果，不能中断整个政策扫描任务。
                self.safety.after_request(None, error=exc, count_failure=False)
                result.update(
                    result="review_required", error_type="timeout", final_url="", redirect_chain=[],
                    review_status="manual_review",
                )
                return self._with_related_metadata(result, related)
            except Exception as exc:
                self.safety.after_request(None, error=exc, count_failure=False)
                result.update(
                    result="review_required", error_type="rendered_check_error", final_url="", redirect_chain=[],
                    review_status="manual_review",
                )
                return self._with_related_metadata(result, related)
            if self._needs_direct_confirmation(rendered):
                # 浏览器请求上下文回 5xx 不足以判定附件失效：实测伊金霍洛旗会对每篇文档「第一个
                # 被检查的附件」回 550，同一 URL 稍后用独立 HTTP 客户端取是 200 带真实字节；
                # `click_no_response` 那 7 条也一样，独立客户端取全是 200/206。
                # 但复验只有在**给出结论**时才作数：它自己也没连上时保留原判，
                # 否则真失效会被这条逻辑改判成"没结论"，从客户报表里悄悄消失。
                confirmed = await self._check_direct(kind, url, related)
                decisive = confirmed.get("result") == "ok" or (
                    confirmed.get("result") == "broken" and not self._needs_direct_confirmation(confirmed)
                )
                if decisive:
                    return confirmed
            return rendered
        return await self._check_direct(kind, url, related)

    async def _check_direct(self, kind: str, url: str, related: RelatedLink | None) -> dict:
        result = {"kind": kind, "url": url, "result": "error", "error_type": ""}
        if self.client is None:
            async with self:
                return await self._check_direct(kind, url, related)
        for attempt in range(self.safety.config.max_retries + 1):
            try:
                current_url = url
                redirect_chain: list[str] = []
                for redirect_index in range(6):
                    await self._ensure_allowed(current_url)
                    await self.safety.before_request()
                    async with self.client.stream("GET", current_url, headers={"Range": "bytes=0-65535"}) as response:
                        chunk = await response.aread()
                        visible = chunk[:65536].decode(response.encoding or "utf-8", errors="ignore")
                        # 外链的访问限制属于链接检查结果，不应被误判为主站风控而中断整批扫描。
                        # 仍通过安全控制器完成全局节流、访问计数和事件记录。
                        self.safety.after_request(response.status_code, visible[:3000], enforce_risk=False)
                        redirect_chain.append(str(response.url))
                        if 300 <= response.status_code < 400:
                            location = response.headers.get("location")
                            if not location:
                                result.update(
                                    final_url=str(response.url), status_code=response.status_code,
                                    result="broken", error_type="redirect_without_location",
                                    redirect_chain=redirect_chain,
                                )
                                return self._with_related_metadata(result, related)
                            current_url = urljoin(str(response.url), location)
                            continue
                        content_type = response.headers.get("content-type", "").lower()
                        plain_text = re.sub(r"<[^>]+>", "", visible).strip() if "html" in content_type else visible.strip()
                        business_error = any(marker in plain_text for marker in ("页面不存在", "内容不存在", "访问出错", "系统错误"))
                        risk_page = response.status_code in {403, 429} or any(marker in plain_text for marker in RISK_TEXT)
                        empty = not chunk or ("html" in content_type and not plain_text)
                        ok = 200 <= response.status_code < 400 and not empty and not business_error and not risk_page
                        result.update(
                            final_url=str(response.url), status_code=response.status_code,
                            result="ok" if ok else "review_required" if risk_page else "broken",
                            error_type=("empty_page" if empty else "access_restricted" if risk_page else "business_error" if business_error
                                        else "http_error" if response.status_code >= 400 else ""),
                        )
                        if risk_page:
                            result["review_status"] = "manual_review"
                        result["redirect_chain"] = redirect_chain
                        title = re.search(r"<title[^>]*>(.*?)</title>", visible, re.I | re.S)
                        result["page_title"] = re.sub(r"\s+", " ", title.group(1)).strip() if title else ""
                        if response.status_code >= 500 and attempt < self.safety.config.max_retries:
                            break
                        return self._with_related_metadata(result, related)
                else:
                    result.update(
                        final_url=current_url, result="broken", error_type="too_many_redirects",
                        redirect_chain=redirect_chain,
                    )
                    return self._with_related_metadata(result, related)
            except UncheckableLinkDestination:
                # 「附件」写成邮件地址不是失效链接：只作内部待复核记录，不能中断整批扫描。
                result.update(
                    result="review_required", error_type="unsupported_scheme", final_url="",
                    redirect_chain=[], review_status="manual_review",
                )
                return self._with_related_metadata(result, related)
            except UnsafeLinkDestination:
                result.update(result="error", error_type="unsafe_destination", final_url="", redirect_chain=[])
                return self._with_related_metadata(result, related)
            except SafetyPause:
                raise
            except httpx.TimeoutException as exc:
                self.safety.after_request(None, error=exc, count_failure=False)
                result["result"] = "review_required"
                result["error_type"] = "timeout"
                result["review_status"] = "manual_review"
            except httpx.ConnectError as exc:
                self.safety.after_request(None, error=exc, count_failure=False)
                message = str(exc).lower()
                if "certificate" in message or "ssl" in message:
                    result["error_type"] = "certificate"
                elif "name or service" in message or "getaddrinfo" in message or "nodename" in message:
                    result["error_type"] = "dns"
                else:
                    result["error_type"] = "connection"
            except httpx.RequestError as exc:
                self.safety.after_request(None, error=exc, count_failure=False)
                result["result"] = "review_required"
                result["error_type"] = "transport"
                result["review_status"] = "manual_review"
            if attempt < self.safety.config.max_retries:
                await self.safety.retry_wait(attempt + 1)
        return self._with_related_metadata(result, related)
