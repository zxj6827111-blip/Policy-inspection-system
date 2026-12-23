from __future__ import annotations

import hashlib
import json
import re
from datetime import date, timedelta
from typing import Any, Callable

from app.config import SCAN_TARGETS
from app.domain import Finding, PolicyRecord
from app.extractors.document_roles import extract_document_roles
from app.findings_model import (
    MACHINE_CONFIRMED_BY_RULE,
    MACHINE_HINT,
    MACHINE_SUSPECTED,
)
from app import jiangsu_policy as js
from app.knowledge.organizations import (
    OrgRecord,
    match_organization_by_name,
    match_organization_by_symbol,
)
from app.rules_legacy_agency import legacy_agency_findings


DOC_NUMBER_RE = re.compile(
    r"([\u4e00-\u9fff]{1,12}(?:办|发|规|字|令)?)\s*[〔﹝\[【(（]\s*(20\d{2}|19\d{2})\s*[〕﹞\]】)）]\s*(\d{1,4})\s*号"
)
DATE_RE = re.compile(r"((?:19|20)\d{2})\s*[年./-]\s*(\d{1,2})\s*[月./-]\s*(\d{1,2})\s*日?")

# 页面表头/标题中可能直接显示未渲染的服务端模板表达式（如 FreeMarker 的
# ${currentUser.inDepartmentName!}）。只检查结构化的页面字段，不扫描正文，
# 避免把政策文本里引用的模板语法示例误判成页面故障。
_TEMPLATE_FIELD_LABELS = (
    ("title", "标题"),
    ("issuing_agency", "发布机构"),
    ("page_document_number", "文号"),
    ("source_id", "索引号"),
    ("topic_category", "主题分类"),
    ("disclosure_attribute", "公开属性"),
    ("effectiveness", "有效性"),
)
_TEMPLATE_EXPRESSION = re.compile(
    r"""(?:
        \$!?\{(?=[^{}\r\n]*[A-Za-z_\u4e00-\u9fff])[^{}\r\n]{1,160}\}
        | \{\{\s*[A-Za-z_\u4e00-\u9fff][^{}\r\n]{0,120}\}\}
        | <%[=\#]?[^%\r\n]{1,120}%>
        | <\#[A-Za-z][^>\r\n]{0,120}>
        | \{%[^%\r\n]{1,120}%\}
        | \#\{(?=[^{}\r\n]*[A-Za-z_\u4e00-\u9fff])[^{}\r\n]{1,120}\}
    )""",
    re.VERBOSE,
)
_INVISIBLE = re.compile(r"[\u200b\u200c\u200d\u2060\ufeff]+")


def find_template_artifacts(fields: dict[str, object]) -> list[dict[str, str]]:
    """Return page metadata/title fields whose visible value contains raw template code."""
    found: list[dict[str, str]] = []
    for name, label in _TEMPLATE_FIELD_LABELS:
        raw = fields.get(name)
        if not isinstance(raw, str):
            continue
        value = _INVISIBLE.sub("", raw).strip()
        if not value:
            continue
        match = _TEMPLATE_EXPRESSION.search(value)
        if match:
            found.append({"field": name, "label": label, "value": value, "match": match.group(0)})
    return found


def record_template_artifacts(record: PolicyRecord) -> list[dict[str, str]]:
    return find_template_artifacts(
        {name: getattr(record, name, "") for name, _label in _TEMPLATE_FIELD_LABELS}
    )


def template_artifact_payload(url: str, artifacts: list[dict[str, str]]) -> dict:
    """Shared finding wording/evidence for live scans and historical backfill."""
    labels = "、".join(
        f"{item['label']}「{item['value'][:120]}」" for item in artifacts
    )
    page_value = "；".join(
        f"{item['label']}：{item['value']}" for item in artifacts
    )
    evidence_fields = [
        {
            "field_name": item["label"], "raw_value": item["value"], "source_type": "page",
            "source_url": url, "excerpt": f"匹配模板代码：{item['match']}",
        }
        for item in artifacts
    ]
    evidence_fields.append({"field_name": "URL", "raw_value": url, "source_type": "page"})
    return {
        "detail": f"页面字段显示未渲染模板代码（疑似乱码）：{labels}",
        "page_value": page_value,
        "evidence": url,
        "evidence_fields": evidence_fields,
    }

RULE_VERSIONS = {
    "META-001": "1.0.0",
    "META-002": "1.0.0",
    "CONTENT-001": "1.0.0",
    "CONTENT-002": "1.0.0",
    "DOC-001": "1.0.0",
    "DOC-002": "1.0.0",
    "DOC-003": "1.0.0",
    "DATE-001": "1.0.0",
    "DATE-002": "1.0.0",
    "AGENCY-001": "1.0.0",
    "AGENCY-002": "1.0.0",
    "AGENCY-003": "1.0.0",
    "ORG-001": "1.0.0",
    "ORG-002": "1.0.0",
    "ORG-003": "1.0.0",
    "ORG-004": "1.0.0",
    "ORG-005": "1.0.0",
    **dict.fromkeys(js.LABELS, "1.0.0"),
    **dict.fromkeys(("JS-DATE-003", "JS-LIFE-001", "JS-LIFE-002"), "2.0.0"),
}


def _clean_prefix(value: str) -> str:
    return re.sub(r"^(?:另见|参见|以及|及|见|根据|依据|文件)", "", value)


def normalize_document_number(value: str) -> str:
    value = value.strip().replace("﹝", "〔").replace("﹞", "〕").replace("【", "〔").replace("】", "〕")
    value = value.replace("[", "〔").replace("]", "〕").replace("（", "〔").replace("）", "〕")
    value = re.sub(r"\s+", "", value)
    match = DOC_NUMBER_RE.search(value)
    if not match:
        return value
    return f"{_clean_prefix(match.group(1))}〔{match.group(2)}〕{int(match.group(3))}号"


def extract_document_numbers(text: str) -> list[str]:
    found: list[str] = []
    for match in DOC_NUMBER_RE.finditer(text or ""):
        number = f"{_clean_prefix(match.group(1))}〔{match.group(2)}〕{int(match.group(3))}号"
        if number not in found:
            found.append(number)
    return found


# 排除正文引用时须保留未归一化的前后文。“根据苏政发〔…〕”中的“根据”
# 也会被代字正则吃掉；先清洗前缀再识别，将误当独立发文字号。
_REFERENCE_PREFIX = re.compile(
    r"^(?:请|曾|历史|过去|原来|原先|参考|参照|执行|沿用|适用|废止|失效|本件引用|关联文件|抄送|原依据|原文件|依据文件"
    r"|另见|参见|详见|见|根据|按照|依据|依照|遵照|转发|现转发|贯彻|落实|引用|收悉|关于转发|附件|原文|所引)"
)
_REFERENCE_LEAD = re.compile(
    r"(?:根据|依据|按照|遵照|依照|贯彻|落实|转发|引用|参见|详见|附件|收悉|文件精神)[:：（(，,]*$"
    r"|^(?:根据|依据|按照|遵照|依照|参见|详见|引用|转发|现转发)[^。；]*[》）][:：（(，,]*$"
)
_REFERENCE_TAIL = re.compile(r"^(?:的?(?:有关|相关)?(?:要求|规定|精神|通知|批复)|已收悉|收悉|执行|实施|号文)")


def _reference_line(lines: list[str], index: int, candidate: str, labeled: bool) -> bool:
    compact = re.sub(r"\s+", "", candidate)
    if _REFERENCE_PREFIX.match(compact) or compact.startswith(("（", "(")):
        return True
    previous = re.sub(r"\s+", "", lines[index - 1]) if index else ""
    if re.search(r"(?:参照|参考|附件|抄送|原文|来函|引用|根据|依据)[:：。.、]?$", previous):
        return True
    if not labeled and _REFERENCE_LEAD.search(previous):
        return True
    if not labeled and index + 1 < len(lines):
        return bool(_REFERENCE_TAIL.match(lines[index + 1]))
    return False


def extract_declared_document_numbers(
    text: str,
    *,
    max_nonempty_lines: int = 12,
    max_standalone_lines: int = 3,
) -> list[str]:
    """提取正文开头声明的本文文号，排除表格、附件和正文引用文号。"""
    found: list[str] = []
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    for nonempty, line in enumerate(lines, 1):
        if nonempty > max_nonempty_lines:
            break

        label = re.match(r"^(?:发文字号|文号|文件编号)\s*[:：]?\s*", line)
        if not label and nonempty > max_standalone_lines:
            continue
        candidate = line[label.end():] if label else line
        if _reference_line(lines, nonempty - 1, candidate, label is not None):
            continue
        matches = list(DOC_NUMBER_RE.finditer(candidate))
        if len(matches) != 1:
            continue
        residue = DOC_NUMBER_RE.sub("", candidate).strip(" \t:：,，。.;；()（）")
        if residue:
            continue
        number = normalize_document_number(matches[0].group(0))
        if number and number not in found:
            found.append(number)
    return found


def _valid_date(match: re.Match) -> date | None:
    try:
        parsed = date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
        return parsed if date(1990, 1, 1) <= parsed <= date.today() + timedelta(days=366) else None
    except ValueError:
        return None


def extract_authored_date(text: str, issuing_agency: str = "") -> date | None:
    """提取正文落款日期，宁缺毋滥，避免把施行期或有效期当成成文日期。"""
    lines = [line.strip() for line in (text or "").splitlines()]
    agency_keywords = ("人民政府", "委员会", "办公室", "管理局", "监管局", "局", "中心", "部门")
    excluded_keywords = ("有效期", "有效期限", "起施行", "施行日期", "执行日期", "废止")

    for index, line in enumerate(lines):
        date_match = DATE_RE.fullmatch(line)
        if not date_match:
            continue
        context = " ".join(lines[max(0, index - 2) : index + 1])
        if any(keyword in context for keyword in excluded_keywords):
            continue
        parsed = _valid_date(date_match)
        if not parsed:
            continue

        signature_lines: list[str] = []
        for previous in reversed(lines[max(0, index - 6) : index]):
            if not previous:
                if signature_lines:
                    break
                continue
            signature_lines.append(previous)
        signature_block = " ".join(signature_lines)
        if issuing_agency and issuing_agency in signature_block:
            return parsed
        if any(keyword in signature_block for keyword in agency_keywords):
            return parsed
    return None


class WorkdayCalendar:
    def __init__(
        self,
        overrides: dict[date, bool] | None = None,
        provider: Callable[[date], bool] | None = None,
    ):
        self.overrides = overrides or {}
        self.provider = provider

    def is_workday(self, day: date) -> bool:
        if day in self.overrides:
            return self.overrides[day]
        if self.provider:
            return self.provider(day)
        return day.weekday() < 5

    def count_between(self, authored: date, published: date) -> int:
        if published <= authored:
            return 0
        count = 0
        cursor = authored + timedelta(days=1)
        while cursor <= published:
            if self.is_workday(cursor):
                count += 1
            cursor += timedelta(days=1)
        return count


def _finding(
    rule_code: str,
    category: str,
    severity: str,
    machine_status: str,
    detail: str,
    *,
    page_value: str = "",
    body_value: str = "",
    evidence: str = "",
    confidence: float = 0.5,
    allow_customer_output: bool = False,
    evidence_fields: list[dict] | None = None,
) -> Finding:
    return Finding(
        rule_code=rule_code,
        category=category,
        severity=severity,
        status=machine_status if machine_status == "confirmed_by_rule" else (
            "pending" if machine_status in {MACHINE_SUSPECTED, MACHINE_HINT} else machine_status
        ),
        detail=detail,
        page_value=page_value,
        body_value=body_value,
        evidence=evidence,
        machine_status=machine_status,
        human_status="unreviewed",
        rule_version=RULE_VERSIONS.get(rule_code, "1.0.0"),
        confidence=confidence,
        allow_customer_output=allow_customer_output,
        evidence_fields=evidence_fields or [],
    )


def _org_evidence(
    *,
    public_body: str,
    primary_issuer: str,
    joint_issuers: list[str],
    symbol: str,
    match_reason: str,
    body_excerpt: str,
    machine_status: str,
    confidence: float,
    rule_version: str,
) -> list[dict]:
    return [
        {"field_name": "页面公开主体", "raw_value": public_body, "source_type": "page"},
        {"field_name": "实际发文机关", "raw_value": primary_issuer, "source_type": "body"},
        {"field_name": "联合发文机关", "raw_value": "、".join(joint_issuers), "source_type": "body"},
        {"field_name": "文号机关代字", "raw_value": symbol, "source_type": "page"},
        {"field_name": "知识库匹配", "raw_value": match_reason, "source_type": "knowledge"},
        {"field_name": "正文证据", "raw_value": body_excerpt[:300], "source_type": "body"},
        {"field_name": "机器状态", "raw_value": machine_status, "source_type": "system"},
        {"field_name": "置信度", "raw_value": str(confidence), "source_type": "system"},
        {"field_name": "规则版本", "raw_value": rule_version, "source_type": "system"},
        {"field_name": "人工状态", "raw_value": "unreviewed", "source_type": "system"},
    ]


def evaluate_organization_rules(
    record: PolicyRecord,
    knowledge: list[OrgRecord],
) -> list[Finding]:
    findings: list[Finding] = []
    page_number = normalize_document_number(record.page_document_number)
    prefix_match = DOC_NUMBER_RE.search(page_number) if page_number else None
    symbol = prefix_match.group(1) if prefix_match else ""

    roles = extract_document_roles(
        public_body=record.issuing_agency,
        title=record.title,
        body_text=record.body_text,
    )
    primary = roles.primary_issuer or record.issuing_agency
    joint = roles.joint_issuers

    symbol_orgs = match_organization_by_symbol(knowledge, symbol) if symbol else []
    primary_org = match_organization_by_name(knowledge, primary)
    public_org = match_organization_by_name(knowledge, record.issuing_agency)

    # Symbol matches any joint issuer or primary => OK for ORG-001
    symbol_matched_names = [org.standard_name for org in symbol_orgs]
    joint_and_primary = [primary, *joint, record.issuing_agency]
    symbol_ok = False
    match_reason = ""
    if symbol_orgs:
        for org in symbol_orgs:
            names = {org.standard_name, *org.aliases}
            for candidate in joint_and_primary:
                if not candidate:
                    continue
                if any(name and (name in candidate or candidate in name) for name in names):
                    symbol_ok = True
                    match_reason = f"机关代字 {symbol} 匹配 {org.standard_name}（候选机关含 {candidate}）"
                    break
            if symbol_ok:
                break
        if not symbol_ok and roles.relation_type in {"forward", "joint_forward", "joint"}:
            # Forwarding offices: symbol belongs to forwarding body in joint list
            for org in symbol_orgs:
                for name in joint:
                    if org.standard_name in name or any(a in name for a in org.aliases if len(a) >= 2):
                        symbol_ok = True
                        match_reason = f"转发/联合关系下机关代字 {symbol} 匹配联合机关 {name}"
                        break
                if symbol_ok:
                    break

    body_excerpt = roles.opening_excerpt or record.body_text[:300]

    if symbol and record.issuing_agency and not symbol_ok and symbol_orgs:
        # Only emit ORG-001 when we know the symbol but cannot link to issuer roles
        conf = 0.7
        fields = _org_evidence(
            public_body=record.issuing_agency,
            primary_issuer=primary,
            joint_issuers=joint,
            symbol=symbol,
            match_reason="未匹配到主发文/联合/转发机关",
            body_excerpt=body_excerpt,
            machine_status=MACHINE_SUSPECTED,
            confidence=conf,
            rule_version=RULE_VERSIONS["ORG-001"],
        )
        findings.append(
            _finding(
                "ORG-001",
                "机构问题",
                "medium",
                MACHINE_SUSPECTED,
                "实际主发文机关与文号机关代字不匹配，需人工复核",
                page_value=record.issuing_agency,
                body_value=symbol,
                evidence=f"主发文:{primary}；代字:{symbol}；关系:{roles.relation_type}",
                confidence=conf,
                allow_customer_output=False,
                evidence_fields=fields,
            )
        )
    elif symbol_ok:
        match_reason = match_reason or f"机关代字 {symbol} 已匹配知识库: {', '.join(symbol_matched_names)}"

    # ORG-002: public body differs from primary issuer — hint only
    if (
        record.issuing_agency
        and primary
        and record.issuing_agency != primary
        and record.issuing_agency not in primary
        and primary not in record.issuing_agency
    ):
        # If joint forward and public body is government while primary is party office, hint
        conf = 0.6
        fields = _org_evidence(
            public_body=record.issuing_agency,
            primary_issuer=primary,
            joint_issuers=joint,
            symbol=symbol,
            match_reason=match_reason or "公开主体与解析主发文机关不同",
            body_excerpt=body_excerpt,
            machine_status=MACHINE_HINT,
            confidence=conf,
            rule_version=RULE_VERSIONS["ORG-002"],
        )
        findings.append(
            _finding(
                "ORG-002",
                "机构问题",
                "low",
                MACHINE_HINT,
                "页面公开主体与实际发文机关不同（提示，不进入正式问题）",
                page_value=record.issuing_agency,
                body_value=primary,
                evidence=roles.relation_evidence or body_excerpt[:200],
                confidence=conf,
                allow_customer_output=False,
                evidence_fields=fields,
            )
        )

    # ORG-003 joint inconsistency: declared joint but only one org resolvable — weak
    if roles.relation_type in {"joint", "joint_forward"} and len(joint) >= 2:
        resolved = [match_organization_by_name(knowledge, name) for name in joint]
        if any(item is None for item in resolved) and any(item is not None for item in resolved):
            conf = 0.45
            findings.append(
                _finding(
                    "ORG-003",
                    "机构问题",
                    "low",
                    MACHINE_SUSPECTED,
                    "联合发文机关证据不完整或不一致，需人工复核",
                    page_value=record.issuing_agency,
                    body_value="、".join(joint),
                    evidence=roles.relation_evidence,
                    confidence=conf,
                    allow_customer_output=False,
                    evidence_fields=_org_evidence(
                        public_body=record.issuing_agency,
                        primary_issuer=primary,
                        joint_issuers=joint,
                        symbol=symbol,
                        match_reason="联合机关未能全部映射到知识库",
                        body_excerpt=body_excerpt,
                        machine_status=MACHINE_SUSPECTED,
                        confidence=conf,
                        rule_version=RULE_VERSIONS["ORG-003"],
                    ),
                )
            )

    # ORG-004 title subject conflict (similar to AGENCY-002, suspected only)
    if public_org and any("人民政府" in n for n in [public_org.standard_name]):
        other_subject = re.search(r"上海市[^\s，。；]{2,24}(?:委员会|局|办公室|中心)", record.title or "")
        title_hit = public_org.standard_name in (record.title or "") or any(
            a in (record.title or "") for a in public_org.aliases if len(a) >= 4
        )
        if other_subject and not title_hit:
            conf = 0.5
            findings.append(
                _finding(
                    "ORG-004",
                    "机构问题",
                    "medium",
                    MACHINE_SUSPECTED,
                    "标题主体与实际发文机关冲突，需人工复核",
                    page_value=record.issuing_agency,
                    body_value=other_subject.group(0),
                    evidence=record.title,
                    confidence=conf,
                    allow_customer_output=False,
                    evidence_fields=_org_evidence(
                        public_body=record.issuing_agency,
                        primary_issuer=primary,
                        joint_issuers=joint,
                        symbol=symbol,
                        match_reason="标题出现其他主体",
                        body_excerpt=record.title,
                        machine_status=MACHINE_SUSPECTED,
                        confidence=conf,
                        rule_version=RULE_VERSIONS["ORG-004"],
                    ),
                )
            )

    # ORG-005 signature vs primary
    if roles.signature_bodies and primary:
        if not any(primary in sig or sig in primary for sig in roles.signature_bodies):
            # skip if signatures are empty noise
            if len(roles.signature_bodies) >= 1 and roles.relation_type == "direct":
                conf = 0.5
                findings.append(
                    _finding(
                        "ORG-005",
                        "机构问题",
                        "medium",
                        MACHINE_SUSPECTED,
                        "正文落款与实际发文机关冲突，需人工复核",
                        page_value=primary,
                        body_value="、".join(roles.signature_bodies),
                        evidence=roles.closing_excerpt[:300],
                        confidence=conf,
                        allow_customer_output=False,
                        evidence_fields=_org_evidence(
                            public_body=record.issuing_agency,
                            primary_issuer=primary,
                            joint_issuers=joint,
                            symbol=symbol,
                            match_reason="落款未覆盖主发文机关",
                            body_excerpt=roles.closing_excerpt,
                            machine_status=MACHINE_SUSPECTED,
                            confidence=conf,
                            rule_version=RULE_VERSIONS["ORG-005"],
                        ),
                    )
                )

    return findings


class EvaluatedFindings(list[Finding]):
    """List-compatible engine result. Absence alone is never a pass."""

    def __init__(self, record: PolicyRecord) -> None:
        super().__init__()
        payload = json.dumps(record.snapshot_payload(), ensure_ascii=False, sort_keys=True, default=str)
        self.input_hash = hashlib.sha256(payload.encode()).hexdigest()
        local = js.regional(record)
        self.outcomes = dict.fromkeys((code for code in RULE_VERSIONS if local or not code.startswith("JS-")), "not_run")
        self.regional_checks: list[dict] = []


def _metadata_complete(record: PolicyRecord) -> bool:
    # 必须与采集入口的结构化模板、真实取值同时相符，不能只凭没有生成缺失项就销号。
    if not record.header_detected or record.missing_metadata_fields:
        return False
    common = bool(record.issuing_agency.strip() and record.page_document_number.strip() and record.published_date)
    if not common:
        return False
    if record.district == "宿迁市":
        if record.source_site == SCAN_TARGETS["suqian_zcwj"].label:
            return bool(record.authored_date)
        if record.source_site == SCAN_TARGETS["suqian_szfwj"].label:
            return bool(record.source_id.strip())
    if record.district == "淮安市" and record.source_site in {
        target.label for target in SCAN_TARGETS.values() if target.collector_type == "huaian"
    }:
        return bool(record.source_id.strip())
    return bool(record.source_id.strip() and record.authored_date and record.topic_category.strip()
                and record.disclosure_attribute.strip())


_CONTENT_MISSING_DETAILS = {
    "无可核验正文": "详情页正文为空，没有任何正文内容",
    "仅表头或署名": "详情页仅有表头或署名，没有正文内容",
    "仅标题": "详情页仅有标题，没有正文内容",
    "仅附件入口": "详情页仅有附件入口，没有正文文字",
    "图像待识别": "详情页正文仅为图片，未以文字呈现",
}


def _content_display_detail(has_image: bool, has_pdf: bool) -> tuple[str, str]:
    if has_image and has_pdf:
        return "图片/PDF展示", "详情页正文以图片和 PDF 形式直接展示，未提供文字版"
    if has_pdf:
        return "PDF展示", "详情页正文以 PDF 形式直接展示，未提供文字版"
    return "图片展示", "详情页正文以图片形式直接展示，未提供文字版"


def evaluate_record(
    record: PolicyRecord,
    agency_rows: list[dict],
    calendar: WorkdayCalendar,
    knowledge: list[OrgRecord] | None = None,
    *,
    include_legacy_agency: bool = True,
    as_of: date | None = None,
    body_has_image: bool = False,
    body_has_pdf: bool = False,
) -> list[Finding]:
    findings = EvaluatedFindings(record)
    outcomes = findings.outcomes
    local = js.regional(record)
    if local and (not record.header_detected or js.secondary_role(record.title)):
        return findings
    body_state = js.body_kind(record) if local else ""
    body_pending = local and body_state != "正文可读"
    audit = js.run_checks(record, as_of=as_of) if local else js.Audit()
    findings.regional_checks = audit.rows
    outcomes.update(audit.outcomes)
    for code, outcome in audit.outcomes.items():
        if outcome != "hit":
            continue
        # Distinct source controls are retained individually, not as several tasks for one issue.
        rows = [v for v in audit.rows
                if v["rule_code"] == code and v["status"] in {"待核", "不一致"}]
        if code == "JS-DATE-003" and record.source_site == SCAN_TARGETS["suqian_zcwj"].label:
            evidence_text = "；".join(v["evidence"] for v in rows)
            findings.append(_finding(
                code, "日期问题", "medium", MACHINE_CONFIRMED_BY_RULE,
                f"发文日期与正文落款不一致：{evidence_text}",
                page_value=record.page_document_number,
                body_value=evidence_text,
                evidence=record.url,
                confidence=0.9,
                allow_customer_output=True,
                evidence_fields=[
                    {"field_name": "发文日期与正文落款", "raw_value": evidence_text,
                     "source_type": "page", "source_url": record.url},
                    {"field_name": "URL", "raw_value": record.url, "source_type": "page"},
                ],
            ))
            continue
        findings.append(_finding(
            code, "地方核查线索", "medium", MACHINE_SUSPECTED,
            f"{js.LABELS[code]}：{rows[0]['advice']}", page_value=record.page_document_number,
            body_value="；".join(v["evidence"] for v in rows),
            evidence="；".join(v["evidence"] + " " + (v["reference_url"] or record.url) for v in rows),
            evidence_fields=[{"field_name": "本页", "raw_value": record.title, "source_url": record.url}]
                + [{"field_name": v["label"], "raw_value": v["evidence"], "source_type": "mixed",
                    "source_url": v["reference_url"] or record.url} for v in rows],
        ))
    if local and record.district == "宿迁市" and record.header_detected and not js.secondary_role(record.title):
        image_display = body_has_image or body_state == "图像待识别"
        if body_state != "正文可读" and (image_display or body_has_pdf):
            page_value, detail = _content_display_detail(image_display, body_has_pdf)
            findings.append(
                _finding(
                    "CONTENT-002",
                    "显示问题",
                    "medium",
                    MACHINE_CONFIRMED_BY_RULE,
                    detail,
                    page_value=page_value,
                    body_value="正文未以文字呈现",
                    evidence=record.url,
                    confidence=0.95,
                    allow_customer_output=True,
                    evidence_fields=[
                        {"field_name": "正文状态", "raw_value": page_value, "source_type": "page",
                         "source_url": record.url},
                        {"field_name": "URL", "raw_value": record.url, "source_type": "page"},
                    ],
                )
            )
            outcomes["CONTENT-002"] = "hit"
            outcomes["CONTENT-001"] = "not_applicable"
        elif body_state != "正文可读":
            findings.append(
                _finding(
                    "CONTENT-001",
                    "内容问题",
                    "high",
                    MACHINE_CONFIRMED_BY_RULE,
                    _CONTENT_MISSING_DETAILS.get(body_state, _CONTENT_MISSING_DETAILS["无可核验正文"]),
                    page_value="无正文文字",
                    body_value="正文未以文字呈现",
                    evidence=record.url,
                    confidence=0.95,
                    allow_customer_output=True,
                    evidence_fields=[
                        {"field_name": "正文状态", "raw_value": body_state, "source_type": "page",
                         "source_url": record.url},
                        {"field_name": "URL", "raw_value": record.url, "source_type": "page"},
                    ],
                )
            )
            outcomes["CONTENT-001"] = "hit"
            outcomes["CONTENT-002"] = "not_applicable"
        else:
            outcomes["CONTENT-001"] = "pass"
            outcomes["CONTENT-002"] = "pass"
    outcomes["META-001"] = "not_applicable" if not record.header_detected else "insufficient"
    # Only complete, actually populated fields can close a previous missing-header finding.
    crossposted_order = bool(audit.order and record.issuing_agency != record.district + "人民政府")
    if not body_pending and not crossposted_order and _metadata_complete(record):
        outcomes["META-001"] = "pass"
    outcomes["DOC-001"] = outcomes["DOC-002"] = outcomes["DOC-003"] = "insufficient"
    outcomes["DATE-001"] = outcomes["DATE-002"] = "insufficient"
    missing_fields = [f for f in record.missing_metadata_fields if not ((audit.order or body_pending) and f == "文号")]
    if record.header_detected and missing_fields and not crossposted_order:
        missing = "、".join(missing_fields)
        findings.append(
            _finding(
                "META-001",
                "元数据问题",
                "high",
                MACHINE_CONFIRMED_BY_RULE,
                f"详情页表头字段缺失或格式无效：{missing}",
                page_value=missing,
                evidence=record.url,
                confidence=0.95,
                allow_customer_output=True,
                evidence_fields=[
                    {"field_name": "缺失字段", "raw_value": missing, "source_type": "page"},
                    {"field_name": "URL", "raw_value": record.url, "source_type": "page"},
                ],
            )
        )

    template_artifacts = record_template_artifacts(record)
    if template_artifacts:
        payload = template_artifact_payload(record.url, template_artifacts)
        findings.append(
            _finding(
                "META-002",
                "元数据问题",
                "high",
                MACHINE_CONFIRMED_BY_RULE,
                payload["detail"],
                page_value=payload["page_value"],
                evidence=payload["evidence"],
                confidence=0.99,
                allow_customer_output=True,
                evidence_fields=payload["evidence_fields"],
            )
        )
        outcomes["META-002"] = "hit"
    elif record.header_detected:
        outcomes["META-002"] = "pass"
    else:
        outcomes["META-002"] = "not_applicable"

    page_number = js.own_number(record.page_document_number) if local else normalize_document_number(record.page_document_number)
    # 正文中的一般文号多为“依据/收悉”的被引用文件。只有正文开头独立声明的
    # 文号才可与页面文号做严格一致性判断；无正文时保留显式传入值的兼容路径。
    body_numbers = (
        extract_declared_document_numbers(record.body_text)
        if record.body_text
        else record.body_document_numbers
    )

    if local and body_numbers and (not all(js.own_number(n) for n in body_numbers) or
                                   re.search(r"^(?:附件|转发|抄送|依据|根据|参照)[：:]?$", record.body_text.splitlines()[0].strip())):
        body_numbers = []
    if page_number and body_numbers and not body_pending and not crossposted_order:
        normalized_body = [normalize_document_number(number) for number in body_numbers]
        if (
            record.body_text.strip() and len(normalized_body) == 1
            and DOC_NUMBER_RE.fullmatch(page_number) and page_number == normalized_body[0]
            and not any("文号" in field or "字号" in field for field in record.missing_metadata_fields)
        ):
            outcomes["DOC-001"] = outcomes["DOC-003"] = "pass"
        if len(normalized_body) > 1 and page_number not in normalized_body:
            findings.append(
                _finding(
                    "DOC-003",
                    "文号问题",
                    "medium",
                    MACHINE_SUSPECTED,
                    "正文存在多个候选文号，需人工复核",
                    page_value=page_number,
                    body_value="、".join(normalized_body),
                    evidence=record.body_text[:300],
                    confidence=0.6,
                    allow_customer_output=False,
                )
            )
        elif page_number not in normalized_body:
            findings.append(
                _finding(
                    "DOC-001",
                    "文号问题",
                    "high",
                    MACHINE_CONFIRMED_BY_RULE,
                    "页面文号与正文文号不一致",
                    page_value=page_number,
                    body_value="、".join(normalized_body),
                    evidence=record.body_text[:300],
                    confidence=0.9,
                    allow_customer_output=True,
                )
            )

    authored = record.authored_date
    if body_pending and record.source_site != SCAN_TARGETS["suqian_zcwj"].label:
        authored = None  # on these sites the date was inferred from HTML
    if authored and page_number and not audit.date_conflict and not crossposted_order:
        match = DOC_NUMBER_RE.search(page_number)
        if (
            match and match.group(0) == page_number and int(match.group(2)) == authored.year
            and not any("文号" in field or "字号" in field or "成文" in field
                        for field in record.missing_metadata_fields)
        ):
            outcomes["DOC-002"] = "pass"
        if match and int(match.group(2)) != authored.year:
            findings.append(
                _finding(
                    "DOC-002",
                    "文号问题",
                    "high",
                    MACHINE_CONFIRMED_BY_RULE,
                    f"文号年份 {match.group(2)} 与成文年份 {authored.year} 不一致",
                    page_value=page_number,
                    body_value=str(authored),
                    evidence=f"{page_number}；成文日期 {authored}",
                    confidence=0.9,
                    allow_customer_output=True,
                )
            )

    if authored and record.published_date and not crossposted_order:
        if record.published_date < authored:
            findings.append(
                _finding(
                    "DATE-002",
                    "日期问题",
                    "high",
                    MACHINE_CONFIRMED_BY_RULE,
                    "页面公开日期早于所列发文日期，需核对两字段及正文落款" if audit.date_conflict else "发布日期早于成文日期",
                    page_value=str(record.published_date),
                    body_value=str(authored),
                    evidence=(f"成文日期 {authored}；发布日期 {record.published_date}" +
                              ("；" + next(row["evidence"] for row in audit.rows
                                           if row["rule_code"] == "JS-DATE-003") if audit.date_conflict else "")),
                    confidence=0.95,
                    allow_customer_output=True,
                )
            )
        elif not audit.date_conflict:
            dates_valid = not any("日期" in field or "时间" in field for field in record.missing_metadata_fields)
            if dates_valid:
                outcomes["DATE-002"] = "pass"
            try:
                days = calendar.count_between(authored, record.published_date)
            except (NotImplementedError, ValueError, OverflowError):
                if not local:
                    raise
                days = -1  # Calendar years outside the provider's range are not attested.
            if local and not calendar.provider and (record.published_date - authored).days > 20:
                days = -1
            if dates_valid and 0 <= days <= 20 and (
                calendar.provider or (record.published_date - authored).days <= 20
            ):
                outcomes["DATE-001"] = "pass"
            if days > 20:
                findings.append(
                    _finding(
                        "DATE-001",
                        "日期问题",
                        "high",
                        MACHINE_CONFIRMED_BY_RULE,
                        f"成文日期至发布日期相隔 {days} 个工作日，超过 20 个工作日",
                        page_value=str(record.published_date),
                        body_value=str(authored),
                        evidence=f"成文日期 {authored}；发布日期 {record.published_date}",
                        confidence=0.85,
                        allow_customer_output=True,
                    )
                )

    # Do not send title-only pages to organisation/body checks or close earlier findings.
    if body_pending:
        for code, outcome in outcomes.items():
            if outcome == "pass":
                outcomes[code] = "insufficient"
    elif knowledge:
        findings.extend(evaluate_organization_rules(record, knowledge))
    elif include_legacy_agency:
        # Fall back to legacy agency_rows path for unit tests without knowledge
        findings.extend(legacy_agency_findings(record, agency_rows))

    # Always attach legacy AGENCY-* as compatibility suspected signals when agency_rows provided
    # and knowledge path did not already cover — tests expect AGENCY-001 without knowledge.
    # When knowledge is provided, still emit legacy AGENCY-001 only if ORG rules didn't run symbol match?
    # Spec: keep AGENCY-001 compatible but not customer formal. For knowledge path, emit degraded
    # legacy only when no ORG finding and old logic would fire — skip to avoid double noise on sample.
    if include_legacy_agency and not knowledge and agency_rows:
        pass  # already added via legacy_agency_findings
    elif include_legacy_agency and knowledge is None and agency_rows:
        pass

    for finding in findings:
        outcomes[finding.rule_code] = "hit"
    if local:
        labels = {"META-001": "表头", "META-002": "模板代码", "DOC-001": "正文声明与网页文号",
                  "DOC-002": "文号年份与成文年", "DATE-001": "公开间隔", "DATE-002": "公开与成文顺序"}
        status = {"pass": "一致或范围内", "hit": "命中"}
        checks = [f"{label}：{status.get(outcomes[code], '未判定')}" for code, label in labels.items()]
        if body_pending:
            checks.append("正文缺证，未据此销号")
        findings.regional_checks.insert(0, dict(
            rule_code="JS-COVERAGE", label="基础字段核查", status="分项记录",
            evidence="；".join(checks) + f"。文号：{record.page_document_number or '未取得'}；"
                     f"成文：{authored or '未取得'}；公开：{record.published_date or '未取得'}。",
            reference_url="", advice="未判定不作通过；核实原件，规则命中及人工状态以问题明细为准。",
        ))
    return findings
