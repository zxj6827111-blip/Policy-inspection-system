"""Bounded Jiangsu document checks. No online fetch or automatic legal judgement."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
import hashlib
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


PARSER_VERSION = "js-text-4.3"
CATALOG_VERSION = "js-dispositions-2026-12-14.1"
CHINA = timezone(timedelta(hours=8))


def inspection_date(timestamp: str = "") -> date:
    # Pin to task creation, including resumed work. A new scan is required for a new cutoff.
    if timestamp:
        parsed = datetime.fromisoformat(timestamp)
        return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).astimezone(CHINA).date()
    return datetime.now(CHINA).date()


def body_kind(r: PolicyRecord) -> str:
    """Non-destructive: original text, attachment identities and snapshot remain intact."""
    def normalized(s):
        return re.sub(r"[\x00-\x1f\x7f-\x9f\u00ad\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]", "", compact(s))
    value = normalized(r.body_text)
    title = normalized(r.title)
    has_file = any(l.kind == "附件" for l in r.related_links)
    if value and title and value == title:
        return "仅标题"
    anchors = {normalized(l.link_text) for l in r.related_links
               if l.source_page_url == r.url and l.link_text}
    residue = []
    saw_title = saw_image = saw_pointer = saw_meta = False
    agency = normalized(r.issuing_agency)
    headers = {title, agency, normalized(r.page_document_number), agency + "文件" if agency else ""} - {""}
    if agency.startswith("市") and r.district:
        headers.add(normalized(r.district[:-1]) + agency)
    # Separate field-shaped spans from text before asking whether a passage is substantive.
    metadata = re.compile(r"^(?:公文标题|文件标题|标题|发文机关|发布机构|发文机构|文号|发文字号|索引号|"
                          r"公开日期|发布日期|发文日期|成文日期|落款日期|签署日期):")
    carrier = re.compile(r"^(?:(?:本|该|此|上述|相关)?(?:政策|文件|材料|公文|通知|文)?"
                         r"(?:正文|全文|原文|详情|(?:具体|详细|主要|相关|全部)?内容|解读(?:内容)?)):?")
    for line in re.split(r"[\r\n。；;！？!?]+", r.body_text):
        token = normalized(line)
        if not token:
            continue
        bare = token.strip("，。.,:、-")
        if title and bare.startswith(title):
            saw_title = True
            bare = bare[len(title):].strip("，。.,:、-")
        if not bare or token in anchors or bare in anchors:
            continue
        value_only = metadata.sub("", bare)
        if (value_only in headers or _date(value_only)
                or (own_number(value_only) and not re.search(r"适用|执行|沿用|遵照|依据|根据|按照|依照", value_only))
                or re.fullmatch(r"(?:代?(?:市|区|县)长|签发人|联系人):?[\u4e00-\u9fff·]{2,9}", value_only)
                or re.fullmatch(r"[\u4e00-\u9fff]{2,40}(?:人民政府(?:办公室)?|局|委员会|中心|办事处)(?:盖章)?", value_only)
                or re.fullmatch(r"\d{1,4}[./年月日-]?|[年月日]", value_only)
                or re.fullmatch(r"(?:第)?\d+页(?:共\d+页)?|[-—]+\d+[-—]+", value_only)):
            saw_meta = True
            continue
        # Unwrap an administrative footer only when it accounts for the entire line.
        notice = (bare[1:-1].strip("。.") if (bare[0], bare[-1]) in
                  {("(", ")"), ("【","】"), ("[","]")} else bare)
        if re.fullmatch(r"(?:(?:本页|此页|以下|下页)(?:为|系)?|无正文,?)*(?:无正文,?)?"
                        r"(?:(?:以下|此页|下页|本页)(?:为|系)?)?(?:签字|签署|签名|签章|盖章|签字盖章|签署盖章)(?:页|处)", notice):
            saw_pointer = True
            continue
        if re.fullmatch(r"(?:此页|本页|该页|此处|本件|此件|以下|本文件)?(?:无正文|暂无正文|无内容|无文本|"
                        r"无正文内容|无实质内容|正文为空|正文略|(?:暂无|尚无|无)(?:政策)?解读(?:内容)?|(?:政策)?解读略|"
                        r"略|留白|有删减|公开发布|主动公开|依申请公开|"
                        r"不予公开|不公开|予以公开|公开印发|公开方式:主动公开|可公开)", notice):
            saw_pointer = True
            continue
        if re.fullmatch(r"(?:本件|此件|该件|文件|材料|正文|全文|详情|原文|具体内容|详细内容|相关内容)?"
                        r"(?:另附|附后|见后附|另行附上|以附件为准|另见附件|见下页|见附页|请见下方)", notice):
            has_file = saw_pointer = True
            continue
        hint = carrier.sub("", notice)
        hint = re.sub(r"\((?:请)?(?:点击)?(?:查看|下载|打开|查阅|另附|附后)\)$", "", hint)
        # Bare short text is not automatically an action prompt.
        if not hint:
            hint = notice
        index = r"[0-9一二三四五六七八九十]*"
        if re.fullmatch(r"(?:\[|【|\()?(?:图片|图像|图像正文|扫描件|图片正文|图像占位)" +
                        r"[:_-]?" + index + r"(?:\]|】|\))?", hint):
            saw_image = True
            continue
        if re.fullmatch(r"(?:请)?(?:点击)?(?:详见|见|参见|查看|下载|打开|查阅)?(?:以下|下方)?"
                        r"(?:附件|文件下载|下载链接)" + index +
                        r"(?:(?:请)?(?:点击)?(?:下载|查看|查阅)|:(?:正文|原文|全文|文件|扫描件)|"
                        r"(?:详见|见|在)(?:下方|下文|下列|文末|文后))?", hint):
            has_file = saw_pointer = True
            continue
        if re.fullmatch(r"(?:请)?(?:点击)?(?:下载|关联阅读|政策解读|政策原文|打印|关闭|返回)"
                        r"[0-9一二三四五六七八九十、.:]*", hint):
            saw_pointer = True
            has_file |= "下载" in hint
            continue
        if re.fullmatch(r".{1,200}\.(?:pdf|docx?|xlsx?|ofd|jpe?g|png)", bare, re.I):
            has_file = True
            continue
        residue.append(token)
    if not residue and saw_meta and not (saw_pointer or saw_image or has_file):
        return "仅表头或署名"
    if saw_image and not residue:
        return "图像待识别"
    if not residue and saw_title and not has_file:
        return "仅标题"
    if "".join(residue) == title and title:
        return "仅标题"
    if residue:
        return "正文可读"
    return "仅附件入口" if has_file else "无可核验正文"


def signature_dates(text: str, issuing_agency: str = "", district: str = "", *,
                    require_outer=False) -> list[date]:
    """Bind a contiguous signature block to the issuer, excluding annexes and print dates."""
    lines = [compact(line) for line in (text or "").splitlines() if compact(line)]
    institution = compact(issuing_agency)
    owners = {institution, institution.replace("人民政府", "政府")} - {""}
    if institution.startswith("市") and district in {"宿迁市", "淮安市"}:
        owners.add(district[:-1] + institution)
    org = re.compile(r"[\u4e00-\u9fff]{2,32}?(?:人民政府(?:办公室)?|管理委员会|委员会|中心|办公室|局|分局|办事处)")
    civic = re.fullmatch(r"(.{1,10}?)(市|县|区)(?:人民)?政府", institution)
    role_name = re.compile(r"(代?)(市|县|区)长:?[\u4e00-\u9fff·]{2,9}")
    reject = re.compile(r"^(?:根据|引用|附件|转发|原文|参见|抄送|报送|原发文机关|依据|请|由|各|送|关于|按照)")
    dates = []
    authoritative = set()
    # A signatory is neither proof of a current policy nor a binding of a
    # generic role to a municipal order. Require an outer operative sentence,
    # a current addressee, or an explicit matching order header on collector paths.
    established = False
    embedded = re.compile(
        r"^(?:[（(【]?附件[)）】]?|(?:以下|下列|下面|上文|本段|下文|附后).{0,28}?"
        r"(?:原文|引文|引用|摘录|照录|来函|来文|引述|旧件|旧文|原件|原函|原通知|原文件)|"
        r"(?:历史|此前|以往|原有|转引|引述|引用|来文|摘录|摘引|原文|照录|旧件|原通知|转载|原函)"
        r".{0,46}(?:原文|照录|如下|摘录|旧件|来文|来函|通知|原件|批复)?)[:：]?$"
    )
    outer = re.compile(
        r"^(?:各.{1,100}|.{2,45}(?:局|委员会|政府|办公室|公司|单位|管理处)):$|"
        r"(?:同意|批准|执行|施行|公布|印发|批复|通知|决定|转发|遵照|办理|贯彻|落实|实施|复函|公告|通告|收悉|废止|"
        r"答复|予以|核准|命令|发布|报送|修订|组织|现将|现就|现作|现予|应当|不得|特此).*[。；;！!]$"
    )
    order_scope = bool(civic and civic[1] + civic[2] + "人民政府令第" in compact(text)[:160])
    for i, line in enumerate(lines):
        if re.match(r"^(?:附件|附录|附表)(?:\(?[一二三四五六七八九十0-9]+|[:：]|$)", line):
            # A linked filename in an enclosure list is not an embedded annex body.
            if (re.search(r"\.(?:docx?|xlsx?|ofd|pdf|zip|rar)$", line, re.I)
                    or re.fullmatch(r"附件:.{2,90}(?:示意图|流程图)", line)
                    or (re.match(r"^附件:1[.、]", line) and "附件1" in lines[i+1:])):
                continue
            break
        if (embedded.fullmatch(line) and not outer.search(line)) or (line.endswith(":") and
                re.search(r"原文|旧件|来文|来函|引自|照录|引用|引述|摘录|节选|其他单位|第三方|落款示例", line)):
            break
        if outer.search(line):
            established = True
        if i and re.fullmatch(
            r"(?:[（(]?此件公开发布[)）]?|.*(?:原(?:文|文件|通知|函|来函|决定|通告)|所附文件|转发材料|来函)"
            r"(?:全文|正文|内容)?(?:如下|摘录|照录)[:：]?|历史来函[:：]?)", lines[i-1]
        ):
            break
        if re.fullmatch(r"(?:起草说明|征求意见稿|原文摘编|来函原件|转载原文|历史文件|落款示例)[:：]?", line):
            break
        if re.search(r"(?:第三方意见|原文签署|原文件落款|示例签名|引用来函)[:：]?$", line):
            break
        if reject.match(line) or re.search(r"(?:抄送|报送|原文落款|引用原文|落款示例)[:：]?$", "".join(lines[max(0,i-2):i])):
            continue
        role = role_name.fullmatch(line)
        if role:
            if not civic or civic[2] != role[2] or (role[1] and not order_scope):
                continue
        elif line not in owners and not (org.fullmatch(line) and not institution):
            # Allow the authorised institution only at a full organisation boundary.
            block = []
            for other in reversed(lines[max(0, i-7):i+1]):
                if reject.match(other) or not re.fullmatch(r"[\u4e00-\u9fff、]{2,128}", other):
                    break
                if not all(org.fullmatch(part) for part in other.split("、")):
                    break
                block.insert(0, other)
            if not any(
                (not left or org.fullmatch(left.rstrip("、"))) and (not right or org.fullmatch(right.lstrip("、")))
                for part in block for owner in owners if owner in part
                for left, _, right in [part.partition(owner)]
            ):
                continue
        # Low-level callers may inspect a detached signature block, but the
        # collectors never infer an authored date from such a fragment.
        if not established and not order_scope:
            if require_outer or any(
                    not (org.fullmatch(previous) or role_name.fullmatch(previous)
                         or _date(previous) or previous.startswith("附件:"))
                    for previous in lines[:i]):
                continue
        # WPS often breaks digits and the 年/月/日 units into separate spans.
        for n in range(i + 1, min(i + 13, len(lines))):
            candidate = "".join(lines[i + 1:n + 1])
            if len(candidate) > 14:
                break
            if n + 1 < len(lines) and re.match(r"^(?:\d?日|印发|施行|公布|发布|生效|通过)", lines[n+1]):
                continue
            stamp = _date(candidate)
            if stamp:
                if (role and order_scope) or (not role and institution):
                    authoritative.add(stamp)
                if stamp not in dates:
                    dates.append(stamp)
                break
    # Conflicting dates remain useful as a manual diagnostic; a lone role
    # without an authenticated issuing authority is never a fallback date.
    return dates if len(dates) > 1 or authoritative else []


def regional_signature_date(text: str, issuing_agency: str = "", district: str = "", *,
                            require_outer=False) -> date | None:
    dates = signature_dates(text, issuing_agency, district, require_outer=require_outer)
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
        ("JS-LIST-003", _state(r.listed_effectiveness), _state(r.effectiveness)),
    )
    # 宿迁列表接口的 C_FWRQ 是后台隐藏字段，常与列表页实际显示的日期不一致；
    # 列表页可见日期与详情页“发布日期”一致，不能用 C_FWRQ 判“列表与详情发文日期”。
    if r.source_site == SCAN_TARGETS["suqian_zcwj"].label:
        audit.outcomes["JS-LIST-002"] = "not_applicable"
    for code, listed, actual in pairs:
        if not (listed and actual):
            continue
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
    r"|旧文|摘录|摘引|原文|引文|原句|来函|原通知|删除|删去|删减|删掉|表述已|不得再|禁止|严禁|请勿|切勿|并未|"
    r"(?:不|未|勿|莫|禁止|严禁)(?:再|曾|继续|直接)?(?:根据|依据|按照|依照|遵照|执行|沿用|适用)"
)
_ACTIVE = re.compile(r"(?:根据|依据|按照|依照|遵照|执行|沿用|适用)(?:《[^《》]{2,130}》)?[（(：:]?$")


def _bound_action(text, title, number, action, items=()):
    """Only accept an explicit terminal predicate or a contiguous list of document rows.

    The incoming NFKC text uses ASCII semicolons/colons. Reject an unknown row
    between a heading and the candidate instead of carrying a previous verb
    across a surviving column heading, annex boundary or narrative.
    """
    def pair(name, num):
        label = re.escape(_norm_num(name))
        return rf"(?:《{label}》|{label})\({re.escape(num)}\)"

    matches = list(re.finditer(pair(title, number), text))
    if len(matches) != 1 or text.count(number) != 1:
        return False
    m = matches[0]
    left, right = text[:m.start()], text[m.end():]
    before = re.split(r"[。；;!?！？]", left)[-1]
    following = re.split(r"[。；;!?！？]", right, maxsplit=1)[0]
    forbidden = (r"拟|提议|建议|研究是否|讨论|尚需|征求意见|草案|待审|待定|暂缓|暂不|不予|不得|不再|未予|"
                 r"部分废止|部分条|个别条|条款|条文|第[一二三四五六七八九十百0-9]+条|部分内容|"
                 r"不(?:宣布失效|废止)|取消废止|撤销废止|原计划|曾决定|有待")
    if re.search(forbidden, before):
        return False
    if action == "宣布失效":
        if following in {"宣布失效", "予以宣布失效"}:
            return not re.search(r"修改|修订|仅", before)
        # Both named documents and the closing predicate must be in this same sentence.
        if len(items) != 2:
            return False
        return bool(re.search(r"对" + "和".join(pair(t,n) for _,n,t in items) + r"两份文件宣布失效$",
                              before + m.group() + following))
    if following in {"废止", "同时废止", "予以废止"}:
        return not re.search(r"修改|修订|仅", before)
    # For a heading-led list, a trailing qualifier on this row is not a
    # whole-document disposition, even if the list itself says repeal.
    serial = r"(?:\([一二三四五六七八九十0-9]+\)|[一二三四五六七八九十0-9]+[.、])"
    if following and not re.match(serial + r"|附件\d+|本决定自", following) and not any(
            following.startswith(_norm_num(name)+"(") or following.startswith("《"+_norm_num(name)+"》(")
            for _, _, name in items):
        return False
    # Fold *only* already identifiable row shapes. A missing serial in another
    # row cannot prove that row, but does not invalidate the other identities.
    for _, _, name in items:
        label = re.escape(_norm_num(name))
        before = re.sub(rf"(?:《{label}》|{label})\([^():;。]{{1,32}}\)", "#", before)
    section = r"(?:[一二三四五六七八九十]+、(?:行政规范性文件|政策文件)\(共\d+件\))"
    header = (
        r"(?:^|[:，,、)]|附件[一二三四五六七八九十0-9]+)"
        r"(?:[\u4e00-\u9fff]{2,5}市人民政府|市(?:人民)?政府)?(?:现)?(?:决定)?"
        r"(?:(?:对|将)(?:下列|以下|部分|\d+件)(?:市政府(?:办公室)?)?"
        r"(?:行政规范性|政策|规范性)?文件(?:和政策文件)?(?:予以)?废止"
        r"|(?:予以)?废止(?:(?:下列|以下)文件|的行政规范性文件|文件目录|清单)?)"
        r":?"
    )
    return bool(re.search(header + rf"(?:{serial}|{section}|#)*$", before))

def _lifecycle(r: PolicyRecord, audit: Audit, as_of: date):
    current = own_number(r.page_document_number)
    issuer = compact(r.issuing_agency)
    city = r.district
    city_gov = {city+"人民政府", city+"政府", "市政府", "市人民政府"}
    city_office = {s + "办公室" for s in city_gov}

    def issuer_matches(number):
        return issuer in (city_office if "政办" in number else city_gov)

    actual_title = compact(r.title)
    text = _norm_num(r.body_text)
    bound = "JS-LIFE-001"
    known = {d["number"] for d in HA_REPEALS + SQ_REPEALS if d["district"] == r.district}
    if current not in known:
        for index, paragraph in enumerate(r.body_text.splitlines(), 1):
            clause = compact(paragraph)
            markers = re.findall(r"废止|失效|予以修改|作出修改|修改下列|替代|延续实施|过渡期", clause)
            if markers:
                audit.note("JS-LIFE-CANDIDATE", "待核",
                           f"{current or '文号未核'}；{r.district}／{r.issuing_agency}；第{index}行：{paragraph[:220]}；"
                           f"动作词 {'、'.join(dict.fromkeys(markers))}；时间条件与对象待核；基准日 {as_of}；"
                           f"段落摘要 {hashlib.sha256(clause.encode()).hexdigest()}",
                           "疑似处置来源：核对原文、附件、主体、动作、适用日期，人工审核后才更新版本化目录。",
                           r.url, label="处置依据候选（非问题）")
    for catalog in HA_REPEALS + SQ_REPEALS:
        if catalog["district"] != r.district:
            continue
        ref = catalog["url"]
        source = (f"处置依据 {catalog['number']}，公开 {catalog['published']}，引用核查界线 {catalog['start']}"
                  f"（不代替法定日期）；署名 {catalog.get('signed', '未单列')}；原件取证 {catalog.get('captured', '见历史登记')}；"
                  f"SHA256={catalog['sha256']}；目录 {CATALOG_VERSION}；"
                  f"{catalog.get('condition','仅作人工回查')}；核查基准日 {as_of}")
        decision = current == catalog["number"]
        start = _date(catalog["start"])
        if decision:
            for section, name in catalog.get("amendments", ()):
                seen = (issuer_matches(current) and "对《" + name + "》予以修改" in text
                        and actual_title == compact(catalog["title"]))
                audit.note("JS-LIFE-AMEND", "条款修改" if seen else "未判定",
                           f"{section} 《{name}》；{source}",
                           "仅作条款版本回查，不推定整件废止。", ref, label="修改项单列")
        for kind, number, title in catalog["items"]:
            action = "宣布失效" if kind == "宣布失效文件" else "废止"
            detail = f"{kind}｜{action}｜{number}《{title}》；{source}"
            if decision:
                # A current decision row must independently contain the title AND number.
                # A truncated page or a similarly named notice must not inherit the registry as its own text.
                confirmed = (issuer_matches(current) and actual_title == compact(catalog["title"])
                             and _bound_action(text, title, number, action, catalog["items"]))
                audit.note("JS-LIFE-INDEX", "清单收录" if confirmed else "未判定", detail,
                           "仅核对处置清单，未对被列文件本身作出违规认定。" if confirmed
                           else "当前页证据不全，请核实原决定及附件，不作为命中。", ref,
                           label="处置清单逐件对照")
                continue
            if current == number:
                if not issuer_matches(current):
                    audit.note(bound, "未判定", detail, "发文主体缺证或不符，不把转发页认作原件。", ref)
                    continue
                if not start or as_of < start:
                    audit.note(bound, "未判定", detail, "尚未到回查界线或起点待核，不提前判旧页。", ref)
                    continue
                if actual_title == compact(catalog.get("wrappers", {}).get(number, "")) and actual_title:
                    audit.note(bound, "待核", detail,
                               "核实印发通知和所附办法各自适用范围，不将通知直接判为整件废止。", ref, hit=True)
                    continue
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
                left = re.split(r"[。！？；!?;]", text[max(0, m.start() - 180):m.start()])[-1]
                right = re.split(r"[。！？；!?;]", text[m.end():m.end() + 130])[0]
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
                quoted = bool(re.search(r'[“「『"](?:[^”」』"]*)$', left))
                if (not quoted and not _NEGATIVE.search(context)
                        and (active or (boundary and re.match(r"^[)）]?(?:继续执行|仍有效|继续有效|仍适用)", right)))):
                    snippets.append(snippet)
            after = bool(current and r.authored_date and f"〔{r.authored_date.year}〕" in current
                         and not audit.date_conflict and start and as_of >= start
                         and (r.authored_date > start or (catalog.get("inclusive") and r.authored_date == start))
                         and r.published_date and r.authored_date <= r.published_date <= as_of)
            if snippets and after:
                audit.note("JS-LIFE-002", "待核", f"本件日期 {r.authored_date}，援引：{snippets[0]}；{detail}",
                           "逐条核实适用期、过渡条款、后续修订及当前依据，不据提及判定违法。", ref, hit=True)
            else:
                audit.note("JS-LIFE-002", "未判定", detail,
                           "未同时证明清单界线后成文和继续适用；仅为提及或时期不明，不自动报错。", ref)


def run_checks(record: PolicyRecord, *, as_of: date | None = None) -> Audit:
    audit = Audit()
    as_of = as_of or inspection_date()
    kind = body_kind(record)
    digest = hashlib.sha256(record.body_text.encode()).hexdigest()
    audit.note("JS-BODY", kind, f"原始正文 SHA256={digest}；解析 {PARSER_VERSION}；目录 {CATALOG_VERSION}；北京基准日 {as_of}",
               "仅代表 HTML 正文可读，不代表检查全部通过。" if kind == "正文可读" else
               "仅审已有独立表头字段；正文文号、落款、援引均未核，须另取原件。", label="正文与版本")
    if kind != "正文可读":
        if (kind == "仅表头或署名" and record.source_site == SCAN_TARGETS["suqian_zcwj"].label
                and record.authored_date):
            # A dated issuer fragment can contradict the independent header.
            # It cannot prove the body was read or produce an inferred date.
            stamps = signature_dates(record.body_text, record.issuing_agency, record.district)
            if stamps and (len(stamps) > 1 or record.authored_date not in stamps):
                audit.date_conflict = True
                inverted = bool(record.published_date and record.published_date < record.authored_date)
                audit.note("JS-DATE-003", "待核" if inverted else "不一致",
                           f"详情发文日：{record.authored_date}；署名片段：{'、'.join(map(str, stamps))}",
                           "并入日期倒置项，核对落款。" if inverted
                           else "详情页发文日期与正文落款不一致，已作为日期问题记录。",
                           hit=not inverted)
        _list_fields(record, audit)
        _links(record, audit)
        return audit
    audit.signatures = signature_dates(record.body_text, record.issuing_agency, record.district)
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
        audit.note("JS-DATE-003", "待核" if inverted else "不一致", detail,
                   "并入日期倒置项，核对落款。" if inverted else "详情页发文日期与正文落款不一致，已作为日期问题记录。",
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
    _lifecycle(record, audit, as_of)
    return audit
