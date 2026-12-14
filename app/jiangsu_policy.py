"""Bounded Jiangsu document checks. No online fetch or automatic legal judgement."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
import re
import unicodedata

from app.config import SCAN_TARGETS
from app.domain import PolicyRecord
from app.huaian_repeals import ORDER_REFERENCES, REPEALS as HA_REPEALS
from app.suqian_repeals import REPEALS as SQ_REPEALS


LABELS = {
    "JS-LIST-001": "列表与详情文号",
    "JS-LIST-002": "列表与详情发文日期",
    "JS-LIST-003": "列表与详情时效标识",
    "JS-DATE-003": "发文日期与正文落款",
    "JS-LIFE-001": "原件时效标识与已公布处置",
    "JS-LIFE-002": "清单所列旧件的后续援引",
    "JS-LINK-001": "附件或解读锚文本与正文归属",
    "JS-ORDER-001": "规章公布日期跨来源核对",
    "JS-ORDER-002": "政府令编号与网页文号字段",
}
REGIONAL_SITES = {t.label: t for t in SCAN_TARGETS.values() if t.collector_type in {"huaian", "suqian"}}


def regional(record: PolicyRecord) -> bool:
    site = REGIONAL_SITES.get(record.source_site)
    return bool(site and site.district == record.district)


def compact(s: str) -> str:
    return re.sub(r"[\s\u200b\u200c\u200d\u2060\ufeff]+", "", unicodedata.normalize("NFKC", s or ""))


def secondary_role(title: str) -> bool:
    t = compact(title)
    return bool(re.match(r"^[（(【\[]?(?:转载|转发自|转自|图解|解读|政策问答|问答|一图读懂|一图看懂)", t)
                or re.search(r"(?:政策|图文|文字|视频|音频|动漫|专家|部门|媒体)解读(?:$|[:《(]|[A-Za-z0-9])"
                             r"|图解[《:]|》的?(?:解读|政策问答|图解)|答记者问$", t))


def _date(value: str) -> date | None:
    m = re.fullmatch(r"((?:19|20)\d{2})[年./-](\d{1,2})[月./-](\d{1,2})日?", compact(value))
    try:
        return date(*map(int, m.groups())) if m else None
    except ValueError:
        return None


def signature_dates(text: str, issuing_agency: str = "") -> list[date]:
    """Only an adjacent signature block counts, not a date somewhere near an authority name."""
    lines = [compact(line) for line in (text or "").splitlines() if compact(line)]
    institution = compact(issuing_agency)
    signatory = re.compile(r"(?:[\u4e00-\u9fff]{2,25}(?:人民政府(?:办公室)?|管理委员会|管理局|委员会|局|中心|办公室)"
                           r"|(?:市长|县长|区长):?[\u4e00-\u9fff·]{2,9})")
    found = []
    for i, line in enumerate(lines):
        joint = bool(institution and line.endswith(institution)
                     and signatory.fullmatch(line[:-len(institution)].rstrip("、")))
        role = re.fullmatch(r"(?:市长|县长|区长):?[\u4e00-\u9fff·]{2,9}", line)
        # A correctly formatted signature on a quoted letter is not the issuer of this file.
        # For a disclosed agency require its own name (including genuine joint signatures),
        # an unambiguous 市政府 abbreviation or a named mayor signing a government order.
        owner = institution.replace("人民政府", "政府")
        matched = bool(institution and line.replace("人民政府", "政府") == owner)
        if not (matched or role or joint or (not institution and signatory.fullmatch(line))):
            continue
        lead = "".join(lines[max(0, i - 2):i])
        if re.search(r"(?:抄送|报送|原文如下|原文摘录|历史来函|原文落款|引用原文|落款示例|来函摘录)[:：]?$", lead):
            continue
        if i and re.fullmatch(r"(?:附件|附录|附表)(?:[一二三四五六七八九十0-9]+)?[:：]?", lines[i - 1]):
            continue
        if line.startswith(("根据", "引用", "附件", "转发", "原文", "参见", "抄送", "报送", "原发文机关")):
            continue
        # Dates split over inline spans are common in the WPS export.
        for n in range(i + 1, min(i + 8, len(lines))):
            candidate = "".join(lines[i + 1:n + 1])
            if len(candidate) > 14:
                break
            if n + 1 < len(lines) and re.search(r"月\d$", candidate) and re.fullmatch(r"\d日", lines[n + 1]):
                continue
            stamp = _date(candidate)
            if stamp:
                if stamp not in found:
                    found.append(stamp)
                break
    return found


def regional_signature_date(text: str, issuing_agency: str = "") -> date | None:
    dates = signature_dates(text, issuing_agency)
    return dates[0] if len(dates) == 1 else None


def _norm_num(raw: str) -> str:
    value = compact(raw)
    # A bracket around an entire citation is not the bracket surrounding its year.
    value = re.sub(r"[〔﹝\[【(]((?:19|20)\d{2})[〕﹞\]】)](?=\d{1,4}号)", r"〔\1〕", value)
    return re.sub(r"〕0+(\d+号)", r"〕\1", value)


def own_number(raw: str) -> str:
    """Never salvage just the first number of a multi-document header."""
    v = _norm_num(raw)
    if not re.fullmatch(r"[\u4e00-\u9fff]{1,12}〔(?:19|20)\d{2}〕\d{1,4}号", v):
        return ""
    return "" if v.startswith(("根据", "参照", "依据", "参考", "附件", "转发", "文号", "引用")) else v


def _state(value: str) -> str:
    v = compact(value).strip("。.")
    if v in {"有效", "现行有效", "继续有效", "有效期内"}:
        return "有效"
    if v in {"失效", "已失效", "宣布失效"}:
        return "失效"
    if v in {"废止", "已废止", "予以废止"}:
        return "废止"
    return ""


_ORDER = re.compile(r"([\u4e00-\u9fff]{2,15}?市人民政府令)第(\d{1,4})号")
_ANNOUNCED = re.compile(r"[(（]((?:19|20)\d{2}年\d{1,2}月\d{1,2}日)(?:市人民)?政府令第(\d+)号公布"
                        r"((?:19|20)\d{2}年\d{1,2}月\d{1,2}日)起?施行[)）]")


def order_number(record: PolicyRecord) -> str:
    m = _ORDER.search(compact(record.body_text)[:150])
    return m.group(0) if m and m[1] == record.district + "人民政府令" else ""


@dataclass
class Audit:
    rows: list[dict] = field(default_factory=list)
    outcomes: dict[str, str] = field(default_factory=dict)
    date_conflict: bool = False
    order: str = ""
    signatures: list[date] = field(default_factory=list)

    def note(self, code, status, evidence, advice, url="", *, label="", hit=False, passed=False):
        self.rows.append(dict(rule_code=code, label=label or LABELS.get(code, code),
                              status=status, evidence=evidence, reference_url=url, advice=advice))
        if code in LABELS:
            if hit:
                self.outcomes[code] = "hit"
            elif passed:
                self.outcomes.setdefault(code, "pass")
            else:
                self.outcomes.setdefault(code, "insufficient")


def _list_fields(r: PolicyRecord, audit: Audit):
    pairs = (
        ("JS-LIST-001", own_number(r.listed_document_number), own_number(r.page_document_number)),
        ("JS-LIST-002", _date(r.listed_issue_date), r.authored_date if r.source_site == SCAN_TARGETS["suqian_zcwj"].label else None),
        ("JS-LIST-003", _state(r.listed_effectiveness), _state(r.effectiveness)),
    )
    for code, listed, actual in pairs:
        if not (listed and actual):
            continue
        if code == "JS-LIST-002" and audit.date_conflict:
            continue  # The signature conflict includes this value; one underlying issue.
        conflict = listed != actual
        audit.note(code, "待核" if conflict else "已核对", f"列表：{listed}；详情：{actual}",
                   "核对列表和详情是否指同一版本，再修正错误字段。" if conflict else "仅确认同名字段一致。",
                   hit=conflict, passed=not conflict)


def _links(r: PolicyRecord, audit: Audit):
    number = own_number(r.page_document_number)
    title = compact(r.title)
    if not number or len(title) < 6:
        return
    for link in r.related_links:
        if (link.kind not in {"附件", "政策解读"} or not link.visible
                or link.source_page_url != r.url or not link.source_area
                or not link.url.lower().startswith(("http://", "https://"))):
            continue
        # Require the full parent title, not a substring or the name of an attached form.
        label = re.sub(r"\.(?:pdf|docx?|xlsx?|ofd)$", "", compact(link.link_text), flags=re.I)
        clean = re.sub(r"^(?:附件\d*[:、.]?|政策解读:|一图读懂|图解:?)", "", label)
        clean = re.sub(r"(?:的?政策解读|的解读)$", "", clean)
        m = re.fullmatch(r"(.*?)[《]?" + re.escape(title) + r"[》]?(.*?)", clean)
        if not m or bool(m[1]) == bool(m[2]):
            continue
        other = own_number((m[1] or m[2]).strip("()《》:"))
        if other and other != number:
            audit.note("JS-LINK-001", "待核", f"详情：{number}；{link.source_area}可见{link.kind}：{link.link_text}",
                       "核对控件所指文件、版本与文号；锚文本不等于已阅读附件或解读。", link.url, hit=True)


def _orders(r: PolicyRecord, audit: Audit):
    if not audit.order:
        return
    incoming = compact(r.page_document_number)
    if r.issuing_agency != r.district + "人民政府":
        audit.note("JS-ORDER-002", "未判定", f"正文：{audit.order}；公开部门：{r.issuing_agency}",
                   "可能为转载，不按原发件判断文号缺失和公开时效。")
    elif incoming not in {audit.order, audit.order.partition("令")[2]}:
        audit.note("JS-ORDER-002", "待核", f"页面文号：{incoming or '空白'}；正文令号：{audit.order}",
                   "核对网站对政府令字段是否另有填报口径，不据空白自动认定违规。", hit=True)
    else:
        audit.note("JS-ORDER-002", "已核对", audit.order, "仅确认令号一致。", passed=True)
    announcement = _ANNOUNCED.search(compact(r.body_text)[:200])
    for ref in ORDER_REFERENCES:
        if not (ref["district"] == r.district and ref["title"] == compact(r.title)
                and audit.order == f"{r.district}人民政府令第{ref['order']}号"):
            continue
        evidence = (f"{audit.order}；市政府规章 PDF 第 {ref['page']} 页明确标注公布日 {ref['announced']}，"
                    f"施行日 {ref['effective']}；SHA256={ref['sha256']}")
        if not announcement or int(announcement[2]) != ref["order"] or not _date(announcement[1]):
            audit.note("JS-ORDER-001", "未判定", evidence, "本页无同令号明确公布日期；审议、签署、公开日均不替代。", ref["url"])
            continue
        announced = _date(announcement[1]).isoformat()
        mismatch = announced != ref["announced"]
        audit.note("JS-ORDER-001", "待核" if mismatch else "已核对",
                   f"本页明确标注公布日 {announced}；{evidence}",
                   "回查正式公报和原令，核对两处‘公布’日期，不推定哪一方错误。" if mismatch else "仅确认公布日期一致。",
                   ref["url"], hit=mismatch, passed=not mismatch)


_NEGATIVE = re.compile(
    r"废止|失效|失去效力|不再|原依据|原引用|原规定|取消|清理|修订|修正|修改|停止|替代|不得|不能|并非|未依据|非依据"
    r"|过去|原来|历史|原按|以往|此前|当时|曾经|曾按|曾依|曾根|曾适用|原系|曾是|原先|原有|举例|示例|培训|样例|附录|案例|彼时"
)
_ACTIVE = re.compile(r"(?:根据|依据|按照|依照|遵照|执行|沿用|适用)(?:《[^《》]{2,130}》)?[（(：:]?$")


def _lifecycle(r: PolicyRecord, audit: Audit):
    current = own_number(r.page_document_number)
    actual_title = compact(r.title)
    text = _norm_num(r.body_text)
    bound = "JS-LIFE-001"
    for catalog in HA_REPEALS + SQ_REPEALS:
        if catalog["district"] != r.district:
            continue
        ref = catalog["url"]
        source = (f"处置依据 {catalog['number']}，公开 {catalog['published']}，引用核查界线 {catalog['start']}"
                  f"（不代替法定日期），SHA256={catalog['sha256']}")
        decision = current == catalog["number"]
        for kind, number, title in catalog["items"]:
            action = "宣布失效" if kind == "宣布失效文件" else "废止"
            detail = f"{kind}｜{action}｜{number}《{title}》；{source}"
            if decision:
                # A current decision row must independently contain the title AND number.
                # A truncated page or a similarly named notice must not inherit the registry as its own text.
                confirmed = (actual_title == compact(catalog["title"])
                             and re.search(re.escape(_norm_num(title)) + r"[》]?\(?" + re.escape(number), text)
                             and action in text)
                audit.note("JS-LIFE-INDEX", "清单收录" if confirmed else "未判定", detail,
                           "仅核对处置清单，未对被列文件本身作出违规认定。" if confirmed
                           else "当前页证据不全，请核实原决定及附件，不作为命中。", ref,
                           label="处置清单逐件对照")
                continue
            if current == number:
                if actual_title != compact(title):
                    audit.note(bound, "未判定", detail, "文号相同但标题不同，先核对版本和对象。", ref)
                    continue
                state = _state(r.effectiveness)
                audit.note(bound, "待核" if state == "有效" else "已核对" if state == action[-2:] else "未判定",
                           f"原页时效标识：{r.effectiveness or '未提供'}；{detail}",
                           "核查旧件状态标识、处置生效时间及后续变动，勿直接作法律判断。" if state != action[-2:]
                           else "旧件状态标识与处置清单一致，仅核对该项。", ref,
                           hit=state == "有效", passed=state == action[-2:])
                continue
            if number not in text:
                continue
            # A mention alone is not an operative citation. Evaluate all occurrences,
            # including a later operative sentence after a historical quotation.
            snippets = []
            for m in re.finditer(re.escape(number), text):
                left = re.split(r"[。！？；]", text[max(0, m.start() - 180):m.start()])[-1]
                right = re.split(r"[。！？；]", text[m.end():m.end() + 130])[0]
                snippet = left + number + right
                stated_title = re.search(r"《([^《》]{2,130})》[(（]?$", left)
                # A quoted title that contradicts the registered one is an identity ambiguity.
                if stated_title and compact(stated_title[1]) != compact(title):
                    continue
                # “历史” in a verified title (e.g. 历史文化名城) isn't a historical-use cue.
                # Mask only its inner text for negation, keeping the full evidence intact.
                context = snippet
                if stated_title:
                    context = snippet[:stated_title.start(1)] + snippet[stated_title.end(1):]
                # "根据宿政…" is a verb followed by a complete number, while "新宿政…"
                # is a different prefix even if a suffix says 仍有效. No substring matches.
                active = _ACTIVE.search(left)
                boundary = not left or left[-1] in "(（、:：,，》"
                if (not _NEGATIVE.search(context)
                        and (active or (boundary and re.match(r"^[)）]?(?:继续执行|仍有效|继续有效|仍适用)", right)))):
                    snippets.append(snippet)
            after = bool(current and r.authored_date and str(r.authored_date.year) in current and not audit.date_conflict
                         and r.authored_date.isoformat() > catalog["start"]
                         and r.published_date and r.published_date >= r.authored_date)
            if snippets and after:
                audit.note("JS-LIFE-002", "待核", f"本件日期 {r.authored_date}，援引：{snippets[0]}；{detail}",
                           "逐条核实适用期、过渡条款、后续修订及当前依据，不据提及判定违法。", ref, hit=True)
            else:
                audit.note("JS-LIFE-002", "未判定", detail,
                           "未同时证明清单界线后成文和继续适用；仅为提及或时期不明，不自动报错。", ref)


def run_checks(record: PolicyRecord) -> Audit:
    audit = Audit()
    audit.signatures = signature_dates(record.body_text, record.issuing_agency)
    audit.order = order_number(record)
    dated_header = record.source_site == SCAN_TARGETS["suqian_zcwj"].label
    dates = "、".join(map(str, audit.signatures))
    date_value = record.authored_date if dated_header else None
    detail = f"详情发文日：{date_value or '无独立取值'}；正文落款：{dates or '未提取'}"
    if record.listed_issue_date:
        detail += f"；列表发文日：{record.listed_issue_date}"
    audit.date_conflict = len(audit.signatures) > 1 or bool(
        date_value and audit.signatures and date_value not in audit.signatures
    )
    if audit.date_conflict:
        inverted = bool(date_value and record.published_date and record.published_date < date_value)
        audit.note("JS-DATE-003", "待核", detail,
                   "并入日期倒置项，核对落款。" if inverted else "先核实原件日期，不据现有字段推定超期、错年。",
                   hit=not inverted)
    elif date_value and audit.signatures:
        audit.note("JS-DATE-003", "已核对", detail, "仅确认详情与落款一致。", passed=True)
    elif not dated_header and len(audit.signatures) == 1:
        audit.note("JS-DATE-003", "提取落款", detail, "不以其他时间替代落款日期。")
    else:
        audit.note("JS-DATE-003", "未判定", detail, "未提取可独立核对的落款。")
    _list_fields(record, audit)
    _links(record, audit)
    _orders(record, audit)
    _lifecycle(record, audit)
    return audit
