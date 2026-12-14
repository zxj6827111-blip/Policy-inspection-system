"""Official article metadata, independent from the issuing date or a collector's asserted stamp."""
from __future__ import annotations

from datetime import date, datetime, timedelta
import re

from app.jiangsu_policy import CHINA, compact, own_number
from app.suqian_collector import parse_suqian_timestamp
from .model import clock


_PUB = ("发布日期", "发布时间", "公开日期", "公开时间", "信息发布时间")
_META = {"pubdate", "publishdate", "publishtime", "article:published_time", "datepublished"}
_STAMP = re.compile(
    r"(\d{4}-\d{2}-\d{2})(?:[ T]\d\d:\d\d(?::\d\d(?:\.\d{1,6})?)?(?:Z|[+-]\d\d:\d\d)?)?"
)


def _parsed(value):
    """The supported domestic profiles express local wall time in China unless offset is explicit."""
    raw = value.strip().replace("年", "-").replace("月", "-").replace("日", "")
    if not _STAMP.fullmatch(raw):
        raise ValueError("无法判定公开时间或时区")
    if len(raw) == 10:
        return date.fromisoformat(raw)
    t = datetime.fromisoformat(raw)
    if t.tzinfo is None:
        return t.replace(tzinfo=CHINA)
    if abs(t.utcoffset()) > timedelta(hours=14) or raw.endswith("-00:00"):
        raise ValueError("公开时区不明确")
    return t.astimezone(CHINA)


def _headers(dom, article):
    """Only profile metadata and labelled publication fields, not arbitrary dates in the policy."""
    for node in dom.select("meta[name], meta[property], meta[itemprop]"):
        tags = {str(node.get(k, "")).strip().lower() for k in ("name", "property", "itemprop")}
        if tags & _META:
            yield node.get("content", "").strip()
    for node in dom.select("tr th, tr td, dt, .nr-time, .date, .pubdate, .publishdate, .pub-time, .article-info, span, time, p, div"):
        if node.name in {"div","p"} and not node.get("class") and node.find(["div","p","table","article"]):
            continue
        if any(tag is article for tag in node.parents) or article is node:
            continue
        text = node.get_text(" ", strip=True)
        if node.name == "time" and node.has_attr("pubdate"):
            yield node.get("datetime", text)
            continue
        if compact(text).rstrip(":") in _PUB:
            value = node.find_next_sibling(["td", "dd", "span", "time"])
            if value:
                yield value.get_text(" ",strip=True)
            continue
        match = re.match(r"^(?:发布日期|发布时间|公开日期|公开时间|信息发布时间)\s*[:：]\s*(.*)$", text)
        if match:
            value = re.split(r"\s*(?:来源|字号|访问量|浏览次数|阅读次数)\s*[:：]",match[1])[0].strip()
            if value:
                yield value


def publication_evidence(dom, article, row):
    values = list(dict.fromkeys(_headers(dom, article)))
    row._raw_dates = [v[:96] for v in values[:12]]
    if not values and row.role != "原发" and not row.published:
        return ""
    if not values:
        return "原页无可核对的公开时间，不能用发文日期或登记时间代替"
    try:
        parsed = [_parsed(v) for v in values]
    except (TypeError, ValueError, OverflowError):
        return "原页公开日期格式或时区不明确，待核"
    instants = {t for t in parsed if isinstance(t, datetime)}
    days = {t.date() if isinstance(t, datetime) else t for t in parsed}
    if len(days) != 1 or len(instants) > 1:
        return "原页多个公开时间冲突，须核页面元数据及可见日期"
    if not instants:
        return "原页仅有日期，缺少可交叉核验的公开时点"
    actual = instants.pop()
    if row.published and actual != clock(row.published):
        return "原页公开时间与登记时间不符，不能用发文日、转载日或首见日替代"
    if not row.published:
        row.published = actual.isoformat()
    return ""


def directory_evidence(row, fields, channel, fetched):
    """Do not trust a detail adapter to forward every contrary field of the original directory."""
    if fields.get("zfwjKey", channel) != channel:
        return "原始目录标注的筛选栏目不符"
    number = fields.get("C_WJBH","").strip()
    if number:
        if row.listed_number and own_number(row.listed_number) != own_number(number):
            return "登记的目录文号与原始目录不一致"
        row.listed_number = number
    authored = fields.get("C_FWRQ","").strip()
    if authored:
        actual = parse_suqian_timestamp(authored)
        if not actual or (row.listed_date and row.listed_date != actual.isoformat()):
            return "原目录发文日期无效或与登记冲突"
        row.listed_date = actual.isoformat()
    state = fields.get("C_SX","").strip()
    if state:
        if row.listed_state and compact(row.listed_state) != compact(state):
            return "原目录时效与登记冲突"
        row.listed_state = state
    for key in ("PUBLISHED_TIME", "release_time"):
        value = fields.get(key, "").strip()
        if not value:
            continue
        try:
            if key == "PUBLISHED_TIME" and not parse_suqian_timestamp(value):
                return "宿迁目录发布时间格式不明"
            if re.fullmatch(r"[0-9]{10}(?:[0-9]{3})?",value) or (
                    key=="PUBLISHED_TIME" and len(value)==12):
                factor = 1000 if len(value)>10 else 1
                sec,remainder = divmod(int(value), factor)
                moment = datetime.fromtimestamp(sec, tz=CHINA) + timedelta(milliseconds=remainder)
            else:
                moment = _parsed(value)
            if not row.published or not fetched:
                return "目录与原页发布时间无法交叉核实"
            published, observation = clock(row.published), clock(fetched)
            if isinstance(moment, datetime):
                matches = (moment <= observation and moment == published)
            else:
                matches = (moment <= observation.date() and moment == published.date())
            if not matches:
                return "目录时间晚于取证或与本页公开时间有差异，需辨别目录与页面语义"
        except (ValueError, TypeError, OverflowError, OSError):
            return "原始目录发布时间格式或时区不明"
    return ""
