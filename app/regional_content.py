"""Minimal, target-bound content receipts for Jiangsu scoped links.

Never fetch a second copy. A capture is transient on *this* RelatedLink instance:
it is not a dataclass field, cannot alter a saved snapshot and is not restored
from earlier jobs. Transport, M3 format checks and human findings stay separate.
"""
from __future__ import annotations

import hashlib
import io
import json
import re
import zipfile
from dataclasses import dataclass, replace
from datetime import date
from typing import Any
from urllib.parse import unquote, urlsplit
from xml.etree import ElementTree as ET

from app.domain import PolicyRecord, RelatedLink
from app.jiangsu_policy import body_kind, compact, own_number, regional, secondary_role
from app.pdf.attachments import classify_attachment, detect_kind_from_filename

MAX_ATTACHMENT = 8 * 1024 * 1024
_MAX_TEXT = 160_000


@dataclass(frozen=True)
class _Capture:
    binding: tuple
    digest: str
    status_code: int | None = 200
    text: str = ""
    title: str = ""
    dates: tuple[str, ...] = ()
    backlinks: tuple[tuple[str, str], ...] = ()
    reason: str = ""


def _binding(link: RelatedLink) -> tuple:
    return (link.source_page_url, link.source_area, link.kind, link.link_text, link.url,
            link.element_index, link.visible, link.interaction_type)


def reset_capture(link: RelatedLink) -> None:
    vars(link).pop("_regional_content", None)


def _remember(link: RelatedLink, digest: str, **fields: Any) -> None:
    vars(link)["_regional_content"] = _Capture(_binding(link), digest, **fields)


def _same_url(expected: str, url: str) -> bool:
    expected, url = expected.split("#", 1)[0], url.split("#", 1)[0]
    return bool(expected and (url == expected or
                              (expected.startswith("http://") and url == "https://" + expected[7:])))


def _official(record: PolicyRecord, link: RelatedLink) -> bool:
    from app.huaian_collector import is_huaian_trusted_host

    if not regional(record) or not link.visible or not link.source_area:
        return False
    if link.source_page_url != record.url or _same_url(record.url, link.url):
        return False
    for url in (record.url, link.url):
        part = urlsplit(url)
        if part.scheme not in {"https", "http"} or part.username is not None or part.password is not None:
            return False
        if record.district == "淮安市":
            if not is_huaian_trusted_host(part.netloc):
                return False
        elif record.district != "宿迁市" or part.netloc.lower() != "www.suqian.gov.cn":
            return False
    return True


def _attachment_text(payload: bytes, kind: str) -> str:
    # First require M3's existing integrity checks (including bounded OPC/CRC,
    # XML structure, mixed image/text PDF and missing text). No OCR inference.
    checked = classify_attachment(url="", filename="", expected_kind=kind, payload=payload)
    if checked.status != "ok" or checked.detected_kind != kind:
        return ""
    if kind == "pdf":
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(payload), strict=True)
        if reader.is_encrypted or len(reader.pages) > 120:
            return ""
        pages = []
        for page in reader.pages:
            text = (page.extract_text() or "").strip()
            # A scanned page with only a page number is not readable text.
            if not re.search("[\u4e00-\u9fff]", text):
                return ""
            pages.append(text)
        return "\n".join(pages)
    ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        root = ET.fromstring(archive.read("word/document.xml"))
    # Don't treat hidden, revised, alternative, image-only or embedded text as final.
    if any(n.tag.rsplit("}", 1)[-1] in {
        "vanish", "webHidden", "del", "ins", "moveFrom", "moveTo", "altChunk", "object",
        "AlternateContent", "txbxContent", "drawing", "pict", "fldSimple", "instrText",
    } for n in root.iter()):
        return ""
    return "\n".join("".join(t.text or "" for t in p.iter(ns + "t")) for p in root.iter(ns + "p"))


def capture_attachment(link: RelatedLink, payload: bytes, *, status: int | None,
                       headers: dict[str, str], url: str, downloaded: bool = False) -> bool:
    """Consume the existing download/response only. Return true for complete bytes, not identity."""
    reset_capture(link)
    if (link.kind != "附件" or not _same_url(link.url, url)
            or not payload or len(payload) > MAX_ATTACHMENT):
        return False
    content_range = headers.get("content-range", "")
    if "html" in headers.get("content-type", "").lower():
        return False
    if downloaded and status is not None:
        return False
    if not downloaded:
        if status not in {200, 206}:
            return False
        if status == 206 or content_range:
            if content_range != f"bytes 0-{len(payload)-1}/{len(payload)}":
                return False
        if headers.get("content-length") and headers["content-length"] != str(len(payload)):
            return False
    digest = hashlib.sha256(payload).hexdigest()
    kind = detect_kind_from_filename(unquote(urlsplit(link.url).path))
    anchor_format = detect_kind_from_filename(link.link_text)
    if kind not in {"pdf", "docx"} or (anchor_format and kind != anchor_format):
        _remember(link, digest, status_code=status, reason="文件类型不明确、冲突或暂无可靠正文解析器")
        return True
    try:
        text = _attachment_text(payload, kind)
    except Exception:
        text = ""
    if not text or len(text) > _MAX_TEXT or re.search(r"\ufffd|\(cid:\d+\)|[\x00-\x08]", text):
        _remember(link, digest, status_code=status, reason="结构、文本层或完整性未核实；不以 OCR 队列回执代替正文")
    else:
        _remember(link, digest, status_code=status, text=text)
    return True


# Deliberately omit navigation, hidden fields and anchor text from the readable
# article. A headline, a link back to the original and an image alone are not a
# readable interpretation. Hash only the scoped DOM evidence, not the whole site.
_DOM = r"""() => {
  const visible = e => !!e.getClientRects().length && e.checkVisibility?.({
    checkOpacity: true, checkVisibilityCSS: true}) !== false;
  const all = sel => Array.from(document.querySelectorAll(sel)).filter(visible);
  const unique = xs => [...new Set(xs.filter(Boolean))];
  const roots = all('.wz3,.nr-zw,.nr-wz3,.list-rr > .nr,#artical.artical,#zoomcon,.article-content-body,.article-body,.textNew,article');
  const bodies = unique(roots.filter(e => !roots.some(p => p !== e && p.contains(e))).map(e => {
    const walker = document.createTreeWalker(e, NodeFilter.SHOW_TEXT);
    const chunks = [];
    while (walker.nextNode()) {
      const n = walker.currentNode;
      const p = n.parentElement;
      if (p && visible(p) && !p.closest('a,nav,footer,header,aside,h1,h2,script,style,button,[hidden],[aria-hidden=true]'))
        chunks.push(n.textContent.trim());
    }
    return chunks.join(' ').trim();
  }));
  const titles = unique(all('.nr-bt,.list-rr > .bt,.wk > .bt,.article-title,h1').map(n=>n.innerText.trim()));
  const times = unique(all('.nr-time,.article-time,.publish-time,.pub-time,.article-info').map(n=>n.innerText.trim()));
  const links = all('.wz3 a,.nr-zw a,.nr-wz3 a,.list-rr > .nr a,#artical a,#zoomcon a,.article-body a,.article-content-body a,.textNew a,article a,#wh a,#podecipDiv a,#xggj a,#xggj1 a,.related-links a')
    .map(a=>[a.href,a.innerText.trim()]);
  if (bodies.length !== 1 || bodies[0].length > 160000 || titles.length !== 1 || links.length > 100)
    return null;
  return {url:location.href,title:titles[0],text:bodies[0],times,links};
}"""


async def capture_response(link: RelatedLink, responses: list, page=None) -> int:
    """Reuse just the matching browser response. No extra GET, retry or redirect."""
    reset_capture(link)
    if link.kind not in {"附件", "政策解读"}:
        return 0
    hits = [r for r in responses if _same_url(link.url, r.url)
            and (link.kind == "附件" or r.request.resource_type == "document")]
    if len(hits) != 1:
        return 0
    response = hits[0]
    if response.status not in {200, 206}:
        return 0
    if link.kind == "附件":
        headers = response.headers
        length = headers.get("content-length", "")
        if not length.isdecimal() or not 0 < int(length) <= MAX_ATTACHMENT:
            return 0
        if headers.get("content-encoding", "identity") != "identity":
            return 0
        payload = await response.body()
        if not capture_attachment(link, payload, status=response.status, headers=headers, url=response.url):
            return 0
        proof = getattr(link, "_regional_content", None)
        return len(payload) if (proof and proof.text) else 0
    if (page is None or response.status != 200 or response.frame != page.main_frame
            or "html" not in response.headers.get("content-type", "").lower()):
        return 0
    data = await page.evaluate(_DOM)
    if not data or not _same_url(link.url, data["url"]):
        return 0
    raw = json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    if len(raw) > 1024 * 1024:
        return 0
    _remember(link, hashlib.sha256(raw).hexdigest(), text=data["text"], title=data["title"],
              dates=tuple(data["times"]), backlinks=tuple(tuple(row) for row in data["links"]))
    return 0


def _reply(status: str, evidence: str, digest: str = "", body: str = "") -> dict:
    advice = ("仅代表所列对象要素已核，不代替全文、版式或效力判断。" if status == "已核对"
              else "请核对本件原页和目标内容并补证；不凭此判错链或判定通过。")
    return dict(status=status, evidence=evidence, advice=advice, content_hash=digest, body_text=body)


def _subject_label(label: str, title: str, number: str, *, file: bool) -> bool:
    value = compact(label)
    if file:
        value = re.sub(r"\.(?:pdf|docx)$", "", value, flags=re.I)
        value = re.sub(r"^(?:附件\d*[:、.]?|文件下载:|下载:)", "", value)
        if value in {"", "PDF", "DOCX", "原文", "正文", "下载", "原文下载", "文件下载", "查看原文"}:
            return True
    elif value in {"政策解读", "文字解读", "解读"}:
        return True
    subject = rf"(?:{re.escape(title)}|《{re.escape(title)}》)"
    if not file:
        return bool(re.fullmatch(rf"(?:(?:政策|文字|图文)?解读:?)?{subject}(?:的?(?:政策|文字|图文)?解读)?", value))
    match = re.fullmatch(rf"(.*?){subject}(.*?)", value)
    if not match:
        return 0
    before, after = match.groups()
    return (not before and not after) or (not (before and after)
                                          and own_number((before or after).strip("()")) == number)


def _main_file(record: PolicyRecord, link: RelatedLink, proof: _Capture, title: str, number: str) -> dict:
    def pending(reason: str) -> dict:
        return _reply("待核", reason, proof.digest)

    issuer = compact(record.issuing_agency)
    if (len(issuer) < 3 or not _subject_label(link.link_text, title, number, file=True)
            or secondary_role(title)):
        return pending("已取得文本，发布机构或主附件控件与对象身份尚未绑定")
    lines = [compact(s) for s in proof.text.splitlines() if compact(s)]
    # Require the complete title and a *standalone* issuing number in the
    # document heading, not a quoted policy somewhere in a later paragraph.
    if lines and lines[0] in {issuer, issuer + "文件"}:
        lines.pop(0)
    numbered = [(i, own_number(s)) for i, s in enumerate(lines[:6]) if own_number(s)]
    if len(numbered) != 1 or numbered[0][1] != number:
        return pending("正文文号不唯一、未提取或与页面文号不同")
    pos = numbered[0][0]
    if pos == 0:
        lines.pop(0)
        stop = next((n for n in range(1, min(6, len(lines)+1)) if "".join(lines[:n]) == title), 0)
        if not stop:
            return pending("附件首段题名未与原文精确对应")
        lines = lines[stop:]
    elif "".join(lines[:pos]) == title:
        lines = lines[pos+1:]
    else:
        return pending("附件首段题名未与原文精确对应")
    # Require substantive text before an exact same-issuer signature; a table
    # containing references to the same number is not the original notice.
    if (issuer not in lines or any(own_number(s) for s in lines)
            or not any(re.search(r"[\u4e00-\u9fff].*[。；！？;!?]", s)
                       and body_kind(replace(record, body_text=s)) == "正文可读"
                       for s in lines[:lines.index(issuer)])):
        return pending("文号与题名相符，但未核实独立正文和发文机关署名")
    return _reply("已核对", f"文件字节及结构、主文题名、文号 {number}、机构署名 {issuer} 和正文段落相符",
                  proof.digest, proof.text)


def _interpretation(record: PolicyRecord, link: RelatedLink, proof: _Capture,
                    title: str, number: str) -> dict:
    def pending(reason: str) -> dict:
        return _reply("待核", reason, proof.digest)

    title_match = (not secondary_role(title) and secondary_role(proof.title)
                   and _subject_label(proof.title, title, number, file=False)
                   and _subject_label(link.link_text, title, number, file=False))
    if not title_match:
        return pending("解读标题或控件未明确绑定本件完整题名")
    text = compact(proof.text)
    # Only the number immediately attributed to this title counts. Do not
    # accept a different document saying "according to ..." as independent proof.
    cited = re.compile(rf"《{re.escape(title)}》\(([^()]{{5,35}})\)")
    found = cited.findall(text)
    explanation = cited.sub("", text)
    if (not found or any(own_number(raw) != number for raw in found)
            or not re.search(r"[\u4e00-\u9fff]{4,}[^。；！？]*[。；！？]", explanation)
            or body_kind(replace(record, body_text=explanation)) != "正文可读" or "\ufffd" in text):
        return pending("解读题名相符，未核实正文解读内容与紧邻题名的目标文号")
    stamps = set()
    for time in proof.dates:
        for y, m, d in re.findall(r"(?:发布(?:时间|日期)|公开日期|^时间):((?:19|20)\d{2})[-年./](\d{1,2})[-月./](\d{1,2})(?!\d)", compact(time)):
            stamps.add(date(int(y), int(m), int(d)))
    if not record.published_date or len(stamps) != 1:
        return pending("解读正文对象对应；未核实双方公开日期")
    stamp = stamps.pop()
    if stamp < record.published_date:
        return pending(f"解读正文对象对应；解读日期 {stamp} 早于原页公开日期 {record.published_date}，需复核时序")
    original = [url for url, label in proof.backlinks if compact(label) in {
        "政策原文", "相关原文", "文件原文", "查看原文", title, "《" + title + "》",
    }]
    if not original or not all(_same_url(record.url, url) for url in original):
        return pending("解读题名、文号和日期已比对；未取得唯一对应本件的原文回链")
    return _reply("已核对", f"解读可见正文、完整题名和文号 {number} 对应；"
                  f"公开日期 {record.published_date} → {stamp}；页面原文回链地址一致（可见区域摘要）",
                  proof.digest)


def content_evidence(record: PolicyRecord, link: RelatedLink, link_result: dict) -> dict:
    """Only this anchor/target/response can authenticate its separately scoped receipt."""
    if link.kind not in {"附件", "政策解读"}:
        return _reply("未判定", "该目标不属于主附件或政策解读核对范围")
    proof = getattr(link, "_regional_content", None)
    try:
        if (not _official(record, link) or not any(item is link for item in record.related_links)
                or not link_result or link_result.get("result") != "ok"
                or link_result.get("review_status") != "confirmed" or link_result.get("error_type")
                or link_result.get("visible") is not True
                or link_result.get("status_code") not in {None, 200, 206}
                or any(link_result.get(k) != getattr(link, k) for k in
                       ("kind", "url", "source_area", "source_page_url", "link_text", "interaction_type"))
                or not _same_url(link.url, link_result.get("final_url") or "")):
            return _reply("待核", "无对应的已确认原始响应，或来源、目标、控件未核实")
        if (not isinstance(proof, _Capture) or proof.binding != _binding(link)
                or proof.status_code != link_result.get("status_code")):
            return _reply("待核", "本次未取得绑定此控件的完整文件或可见解读正文")
        if proof.reason:
            return _reply("待核", proof.reason, proof.digest)
        number, title = own_number(record.page_document_number), compact(record.title)
        if (not number or len(title) < 4 or (record.listed_document_number
                                              and own_number(record.listed_document_number) != number)):
            return _reply("待核", "原件题名或文号未取得唯一、相互一致的依据", proof.digest)
        if link.kind == "附件":
            if not str(link_result.get("evidence") or "").startswith("download_size="):
                return _reply("待核", "附件缺少本次完整下载回执")
            return _main_file(record, link, proof, title, number)
        if link_result.get("status_code") != 200:
            return _reply("待核", "解读正文响应不完整")
        return _interpretation(record, link, proof, title, number)
    except (ValueError, TypeError, AttributeError):
        return _reply("待核", "来源或正文要素无法可靠解析，未采信")
