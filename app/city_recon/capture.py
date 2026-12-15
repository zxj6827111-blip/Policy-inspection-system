"""Turn immutable directory receipts into page facts. No network or mutable document reads."""
from __future__ import annotations

import re
from collections import Counter
from urllib.parse import urlsplit

from app.config import SCAN_TARGETS
from app.domain import PolicyRecord, RelatedLink
from app.huaian_collector import HUAIAN_API_URL
from app.jiangsu_policy import (_date, body_kind, compact, own_number, regional_signature_date,
                                run_checks, secondary_role)
from app.suqian_collector import SUQIAN_LIST_URL
from .model import CATEGORIES, SECONDARY, TARGETS, Capture, Entry, Project, Source, clock, official, sha


def title_key(value):
    return re.sub(r"[《》〈〉「」“”‘’：:，,。·\s]", "", compact(value))


def _document(project, source, row, text):
    return PolicyRecord(
        project.city, row.title, row.url or "", issuing_agency=row.issuer or "",
        page_document_number=row.number or "", body_text=text, authored_date=row.authored,
        published_date=clock(row.published).date() if row.published else None,
        listed_document_number=row.listed_number or "", listed_issue_date=row.listed_date or "",
        listed_effectiveness=row.listed_state or "", effectiveness=row.state or "",
        source_site=SCAN_TARGETS[source.key].label if source.key in SCAN_TARGETS else source.name,
        related_links=[RelatedLink("政策解读" if l.kind == "解读" else l.kind, l.url,
                                   source_page_url=row.url or "") for l in row.links],
    )


def _document_path(project, source, row):
    url = row.url or ""
    final = row.final_url or url
    if not official(url) or not official(final) or any("/unresolved/" in s.lower() for s in (url, final)):
        return "未映射或非政府详情网址"
    if source.role == "aggregate" and row.role == "外链":
        if not any(final.startswith(s.prefix) for s in project.sources if s.role == "origin"):
            return "外链最终页不在已核原发清册"
        if not (url.startswith(source.prefix) or url == final):
            return "外链跳转起点不在清册"
    elif not all(s.startswith(source.prefix) for s in (url, final)):
        return "详情页不在冻结来源路径内"
    if source.role == "origin" and any(
            "/zcwjk/" in urlsplit(u).path or "/cmsweb/zwgk/zcwj/" in urlsplit(u).path
            for u in (url, final)):
        return "市库链接不能替代独立原发渠道"
    if row.http != 200 or not row.detail_sha:
        return f"原件 HTTP {row.http or '未取'} 或缺响应摘要"
    return ""


def _signed_together(text, authored, authorities):
    # Require a contiguous block; an institution quoted in a heading is not a cosignatory.
    lines = [compact(v) for v in text.splitlines() if compact(v)]
    names = [{compact(n) for n in (a.name, *a.aliases)} for a in authorities]
    for i, line in enumerate(lines):
        if not line[:1].isdigit() or i < len(names):
            continue
        if not any(_date("".join(lines[i:j])) == authored for j in range(i+1, min(len(lines),i+12)+1)):
            continue
        block = lines[i-len(names):i]
        if i > len(names) and re.fullmatch(
                r"[一-龥]{2,35}(?:人民政府(?:办公室)?|委员会|局|中心|办事处)", lines[i-len(names)-1]):
            continue
        if all(any(v in choices for v in block) for choices in names):
            return True
    return False


def _identity(project: Project, source: Source, row: Entry, text, org, others, doc):
    if row.category not in CATEGORIES | SECONDARY:
        return "文种尚未确认"
    if row.category in CATEGORIES and (secondary_role(row.title)
            or re.search(r"征求意见稿|信息公开工作年度报告|新闻发布会|图解|政策问答|意见征集", row.title)):
        return "标题疑似解读、纯转载或非正式政策，须核文种"
    if not org or not row.version or not row.authored:
        return "主办机关、版本或成文日不能确认"
    if row.role == "原发" and org.key not in source.authorities:
        return "原发栏目与主办机关不符"
    if any(a is None or a == org for a in others) or len({a.key for a in others}) != len(others):
        return "联合发文机关有冲突"
    if others and (not row.lead_proof or org.name not in row.lead_proof):
        return "联合发文未核清主办依据"
    if row.category == "转发并新增执行条款" and (
            not row.local_clause or compact(row.local_clause) not in compact(text)
            or not row.parent_number or own_number(row.parent_number) in ("", own_number(row.number or ""))):
        return "未核新增执行条款或上位文件关系"
    num = own_number(row.number or "")
    if not ((num and not row.no_number) or (not row.number and row.no_number)):
        return "无可靠本件文号，或未证实确为无号文件"
    if row.listed_number and (not num or own_number(row.listed_number) != num):
        return "列表与详情文号不一致"
    headers = {own_number(line) for line in text.splitlines()[:5]} - {""}
    if headers and headers != {num}:
        return "正文题头与本件文号不符"
    if row.listed_date and row.listed_date != row.authored.isoformat():
        return "列表与成文日期不一致"
    if body_kind(doc) != "正文可读":
        return "未取得可读主文"
    if not _signed_together(text, row.authored, [org, *others]):
        return "署名与机关未逐一对应"
    if not any(regional_signature_date(text, n, project.city, require_outer=True) == row.authored
               for a in (org, *others) for n in [a.name, *a.aliases]):
        return "本件落款及成文日未核实，不能按发布机构归属"
    if row.main_file:
        mains = [l for l in row.links if l.kind == "附件" and l.url == row.main_file]
        if not (row.main_sha and len(mains) == 1 and mains[0].digest == row.main_sha
                and mains[0].http == 200 and official(row.main_file)
                and urlsplit(row.main_file).hostname == urlsplit(row.final_url or row.url or "").hostname
                and title_key(row.title) in title_key(text[:400])
                and (not num or headers == {num})):
            return "附件主文缺响应、题名、文号或同源核验"
    return ""


def _inspect(project, source, row, observed, aliases, capture):
    org = aliases.get(compact(row.issuer or ""))
    others = [aliases.get(compact(name)) for name in row.coissuers]
    text = row.main_text if row.main_file else row.text
    doc = _document(project, source, row, text)
    unavailable = row._parse_error or _document_path(project, source, row)
    valid_roles = {"origin": {"原发", "转载"}, "mirror": {"转载"}, "province": {"省库"},
                   "aggregate": {"外链", "收录"}}
    if row.role not in valid_roles[source.role]:
        unavailable = unavailable or "页面角色未核或与名册相悖"
    if capture.access != "ok" or capture.robots != "allowed" or capture.cached:
        unavailable = unavailable or "列表访问受限、许可不明或缓存"
    if row.first_seen and clock(row.first_seen) > observed:
        unavailable = unavailable or "首次观察晚于取证"
    if row.first_seen and ((row.published and clock(row.first_seen) < clock(row.published))
                           or (row.authored and clock(row.first_seen).date() < row.authored)):
        unavailable = unavailable or "首次观察早于成文或公开，时点冲突"
    if row.published and (clock(row.published) > observed or
                          (row.authored and row.authored > clock(row.published).date())):
        unavailable = unavailable or "公开日期晚于取证或成文日倒置"
    if row.role == "原发" and not row.published:
        unavailable = unavailable or "无首次公开时间"
    identity = _identity(project, source, row, text, org, others, doc)
    if body_kind(doc) != "正文可读":
        unavailable = unavailable or "原件正文未取到或仅有附件入口"
    normalized = own_number(row.number or "")
    content = sha(compact(text)) if text else ""
    identity_parts = [project.city, (org.key,org.tier,org.kind,org.territory) if org else "",
                      normalized or title_key(row.title),
                      sorted(a.key for a in others if a), str(row.authored), row.version, content]
    # A separately verified no-number policy must agree on its attachment content too.
    if not normalized:
        files = [l for l in row.links if l.kind == "附件"]
        identity_parts.append(sorted(l.digest or "" for l in files))
        if any(l.http != 200 or not l.digest for l in files):
            identity = identity or "无号文件附件无法交叉核实"
    analysis = run_checks(_document(project, source, row, row.text), as_of=observed.date()).rows
    if row.main_file:
        analysis.append(dict(rule_code="CITY-MAIN", label="附件为主文", evidence=row.main_file,
                             status=identity or unavailable or "主文已核，非 HTML 正文", advice="附件另核格式"))
    for l in row.links:
        status = ("链接响应异常" if l.http in (404, 410) else
                  "收到响应，内容另核" if l.http == 200 and l.digest else "未核验")
        analysis.append(dict(rule_code="CITY-LINK", label=l.kind, evidence=l.url,
                             status=status, advice=l.note or "响应不能代替内容、版本及回链检查"))
    return dict(source=source.key, source_name=source.name, source_role=source.role,
                territory=org.territory if org else "", agency=org.key if org else None,
                name=org.name if org else row.issuer or "待确认",
                tier=org.tier if org and not (unavailable or identity) else "待确认",
                kind=org.kind if org else "待确认", joint=[dict(key=a.key, name=a.name, tier=a.tier)
                for a in others if a], number_key=normalized, title_key=title_key(row.title),
                version_id=sha(identity_parts) if not (unavailable or identity) else None,
                publication_problem=row._pub_error, raw_dates=row._raw_dates,
                missing=unavailable, conflict=identity, content_sha=content, checks=analysis)


def inspect(project: Project, cap: Capture, stage: str, at: str):
    registry = project.registry
    source = registry.get(cap.source)
    if source is None or (source.role == "aggregate") != (stage != "originals"):
        raise ValueError("采集来源不在本批清册或阶段角色不符：" + cap.source)
    observed = clock(cap.observed)
    reasons, entries = [], []
    if observed > clock(at):
        raise ValueError("采集晚于本批截止时间")
    if cap.access != "ok" or cap.robots != "allowed" or cap.cached:
        reasons.append(f"访问 {cap.access}、许可 {cap.robots}、缓存 {cap.cached}")
    if cap.mode != "full" or cap.query != "全部栏目记录（跨年归档）":
        reasons.append(f"{cap.mode} / {cap.query} 不是完整归档")
    expected = (SCAN_TARGETS[cap.source].channel_id or cap.source
                if cap.source in SCAN_TARGETS else cap.source)
    if cap.channel != expected:
        reasons.append("栏目参数与目标不符")
    if source.role == "aggregate" and project.purpose == "项目核查" and cap.declared == 0:
        reasons.append("整库返回零行异常，须先核本次目录响应")
    if not cap.pages or cap.page_count != len(cap.pages):
        reasons.append("缺页或未证明末页")
    aliases = {compact(n): a for a in project.agencies for n in (a.name, *a.aliases)}
    addresses = {source.url}
    if cap.source in TARGETS["淮安市"]:
        addresses.add(HUAIAN_API_URL)
    if cap.source == "suqian_zcwj":
        addresses.add(SUQIAN_LIST_URL)
    rows, page_hashes, requests, urls = set(), set(), set(), set()
    for i, page in enumerate(cap.pages, 1):
        page_reason = ""
        if project.purpose == "项目核查" and not page._parsed_list:
            reasons.append(f"第 {i} 页：未从归档响应独立重建目录")
        if project.purpose == "项目核查" and any(not r._parsed_html for r in page.rows):
            reasons.append(f"第 {i} 页：尚无可重读原始详情")
        if page.page != i or page.last != (i == len(cap.pages)):
            page_reason = "分页顺序或末页标记不符"
        if not page.parsed or page.truncated or page.http != 200 or not page.response_sha:
            page_reason = f"HTTP {page.http or '未知'}、截断或解析未证"
        if page.fetched and project.freshness_seconds and (
                clock(at)-clock(page.fetched)).total_seconds() > project.freshness_seconds:
            reasons.append(f"第 {i} 页：超出项目批准的新鲜度窗口")
        if not page.fetched or clock(page.fetched) > observed:
            reasons.append(f"第 {i} 页：无独立访问时间或晚于回执")
        if page.listing is None or [(r.id, r.title, r.url) for r in page.listing] != [
                (r.id, r.title, r.url) for r in page.rows]:
            reasons.append(f"第 {i} 页：独立目录行缺失或详情投影不符")
        page_urls = addresses
        if cap.source == "suqian_szfwj" and i>1:
            page_urls = {source.url.replace("xxgk_list.shtml", f"xxgk_list_{i}.shtml")}
        if page.request_url not in page_urls:
            page_reason = "请求地址不符"
        if page.response_sha in page_hashes or page.request_id in requests:
            page_reason = "分页重复或回执复用"
        if not page.rows and (cap.declared != 0 or len(cap.pages) != 1):
            page_reason = "空壳页"
        if page_reason:
            reasons.append(f"第 {i} 页：" + page_reason)
        page_hashes.add(page.response_sha)
        requests.add(page.request_id)
        for j, row in enumerate(page.rows):
            if row.id in rows:
                reasons.append(f"重复目录身份 {row.id}")
            url = urlsplit(row.url or "")._replace(fragment="").geturl()
            if url and url in urls:
                reasons.append("同一详情地址对应多条目录记录，不能当作独立覆盖")
            urls.add(url)
            rows.add(row.id)
            fetched = min(observed, clock(page.fetched)) if page.fetched else observed
            info = _inspect(project, source, row, fetched, aliases, cap)
            info["raw_fields"] = (page.listing[j].raw_fields if page.listing and j<len(page.listing) else {})
            if page_reason or cap.channel != expected:
                info.update(missing=page_reason or "频道待核", version_id=None, tier="待确认")
            entries.append(dict(**info, entry=row.model_dump(mode="json"), receipt=cap.receipt,
                                stage=stage, seen=page.fetched, receipt_time=cap.observed, page=i, position=j))
    if cap.declared != len(rows) or len(rows) != len(entries):
        reasons.append("声明总数与唯一目录行不一致")
    unresolved = Counter(x["missing"] or x["conflict"] or x["publication_problem"]
                         for x in entries if not x["version_id"] or x["publication_problem"])
    if unresolved:
        reasons.append(f"未还原或身份不明 {sum(unresolved.values())} 件：" + "、".join(sorted(unresolved)[:3]))
    directory = sha(sorted(sha([p["entry"]["id"], p["entry"]["url"], p["entry"]["title"],
                               p["version_id"], p["entry"]["role"], p["entry"]["final_url"]])
                           for p in entries))
    return entries, dict(stage=stage, source=source.key, name=source.name, role=source.role,
                         url=source.url, declared=cap.declared, pages=len(cap.pages),
                         fetched_until=max((clock(p.fetched).isoformat() for p in cap.pages if p.fetched),
                                           key=clock,default=None),
                         live_observation=not cap.cached and cap.mode!="historical" and cap.access=="ok"
                         and cap.robots=="allowed" and all(p.http==200 for p in cap.pages),
                         unique=len(rows), unresolved=sum(unresolved.values()), observed=cap.observed,
                         query=cap.query, channel=cap.channel, receipt=cap.receipt, directory=directory,
                         digest=sha(cap), complete=not reasons, reasons=list(dict.fromkeys(reasons))[:40])
