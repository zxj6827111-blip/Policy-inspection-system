"""A negative is a two-receipt proof for a particular version and duty, never a title miss."""
from __future__ import annotations

from collections import Counter, defaultdict
from difflib import SequenceMatcher

from .capture import inspect
from .model import (SECONDARY, TARGETS, Batch, Project, clock, sha)

STAGES = {"baseline": "市库底表", "originals": "原站", "recheck": "市库复核"}
STATES = ("已收录", "确认未同步", "待核实", "等待同步", "待确认项目时点", "未核验",
          "排除", "反向核查", "版本未同步", "收录形式不符", "栏目错放")
ACTION = "请核实原发方是否报送，市平台是否接收、审核及展示；可登记回执或异议，补录后另取新证复查。"


def _collect(project, batch):
    facts, coverage, book = [], [], {}
    blocked = []
    requests, receipts = set(), set()
    previous = None
    for stage, name in STAGES.items():
        caps = getattr(batch, stage)
        allowed = [s for s in project.registry.values() if (s.role == "aggregate") == (stage != "originals")]
        for s in allowed:
            same = [cap for cap in caps if cap.source == s.key]
            if len(same) > 1:
                raise ValueError(f"{name}：同一栏目只准一份独立底表")
            if not same:
                coverage.append(dict(stage=stage, source=s.key, name=s.name, role=s.role, url=s.url,
                                     complete=False, reasons=["缺本阶段取证"], pages=0, unique=0))
                if s.role == "aggregate":
                    blocked.append(f"{name}缺 {s.name}")
        times = []
        bodies = {}
        for cap in caps:
            if cap.receipt in receipts:
                blocked.append("采集回执复用，复核不独立")
            receipts.add(cap.receipt)
            entries, row = inspect(project, cap, stage, batch.cutoff)
            began = min([clock(page.fetched) for page in cap.pages if page.fetched] + [clock(cap.observed)])
            times.append(clock(cap.observed))
            if previous and began <= previous:
                row["reasons"].append("阶段倒序或采集时段重叠")
                if row["role"] in {"aggregate", "origin"}:
                    blocked.append("市库、原发和补核须独立按序执行")
            for page in cap.pages:
                if row["role"] == "aggregate" and page.response_sha and page.rows:
                    # An identical *whole response* cannot attest two filters. Sharing an
                    # individual policy in separately attested lists is fine.
                    other = bodies.setdefault(page.response_sha, row)
                    if other["source"] != cap.source:
                        problem = "市库不同栏目复用了同一目录响应，须独立核对筛选条件"
                        other["complete"] = False
                        other["reasons"].append(problem)
                        row["reasons"].append(problem)
                        blocked.append(problem)
                if page.request_id in requests:
                    row["reasons"].append("访问编号复用")
                    blocked.append("重复读取同一访问记录")
                requests.add(page.request_id)
            if row["role"] == "aggregate" and project.review_after and began < clock(project.review_after):
                row["reasons"].append("底表/复核早于批准观察时点")
            row["complete"] = not row["reasons"]
            if row["role"] == "aggregate" and not row["complete"]:
                blocked.append(f"{name} {row['name']}：" + "；".join(row["reasons"][:3]))
            row["began"] = began.isoformat()
            book[(stage, cap.source)] = row
            coverage.append(row)
            for entry in entries:
                entry["index"] = len(facts)
                facts.append(entry)
        if times:
            previous = max(times)
    for key in TARGETS[project.city]:
        a, b = book.get(("baseline", key)), book.get(("recheck", key))
        if a and b and a["directory"] != b["directory"]:
            blocked.append(a["name"] + " 底表与复核发生变化，须刷新两次完整证据")
    if batch.mode != "full":
        blocked.append("增量任务未重建完整底表")
    return facts, coverage, book, list(dict.fromkeys(blocked))


def _grams(title):
    # Three-character shingles are a candidate index only, never an identity proof.
    return {title[i:i+3] for i in range(max(1, len(title)-2))}


class Candidates:
    def __init__(self, facts):
        self.facts = facts
        self.issuer_dates, self.locations = defaultdict(set), defaultdict(set)
        self.numbers, self.names, self.bodies, self.grams = (defaultdict(set) for _ in range(4))
        for x in facts:
            if x["source_role"] not in {"aggregate", "origin"}:
                continue
            if x["agency"] and x["entry"]["authored"]:
                self.issuer_dates[x["agency"], x["entry"]["authored"]].add(x["index"])
            for u in {x["entry"]["url"], x["entry"]["final_url"]} - {None}:
                self.locations[u].add(x["index"])
            for index, key in ((self.numbers, "number_key"), (self.names, "title_key"),
                               (self.bodies, "content_sha")):
                if x[key]:
                    index[x[key]].add(x["index"])
            for gram in _grams(x["title_key"]):
                self.grams[gram].add(x["index"])

    def related(self, row, members):
        title = row["title_key"]
        pool = self.names.get(title, set()) | self.numbers.get(row["number_key"], set())
        pool |= self.bodies.get(row["content_sha"], set())
        for u in (row["entry"]["url"], row["entry"]["final_url"]):
            pool.update(self.locations.get(u, ()))
        same_day = self.issuer_dates.get((row["agency"], row["entry"]["authored"]), ())
        pool.update(i for i in same_day if not row["number_key"] or not self.facts[i]["number_key"])
        hits = Counter(j for gram in _grams(title) for j in self.grams.get(gram, ()))
        for j, count in hits.items():
            other = self.facts[j]["title_key"]
            if (count >= max(1, min(len(title), len(other)) // 4)
                    and (title in other or other in title or SequenceMatcher(
                        None, title, other, autojunk=False).ratio() >= .72)):
                pool.add(j)
        return [self.facts[j] for j in sorted(pool - set(members))]


def _decide(project, batch, main, origins, group, candidates, book, blocked):
    row = main["entry"]
    verified = main["version_id"]
    relevant = [f for f in group if f["source_role"] == "aggregate" and f["version_id"]]
    latest = [x for x in relevant if x["stage"] == "recheck"]
    key = project.target
    copies = [x for x in latest if x["source"] == key]
    conflicts = [x for x in candidates if x["source_role"] == "origin"
                 and x["entry"]["role"] == "原发" and x["agency"] == main["agency"]
                 and (x["number_key"] == main["number_key"] and x["number_key"] or
                      x["title_key"] == main["title_key"])
                 and not (x["entry"]["version"] != row["version"] and
                          (x["entry"]["supersedes"] == row["version"] or row["supersedes"] == x["entry"]["version"])
                          and (x["entry"]["disposition"] or row["disposition"]))]
    if row["category"] in SECONDARY and not main["missing"] and not relevant:
        return "排除", "非独立本级正式政策：" + row["category"], False, False
    if not origins and main["source_role"] in {"mirror", "province"} and not relevant:
        return "排除", "省库或转载仅作旁证，不新增同步义务", False, False
    if not origins and row["role"] == "转载" and not relevant:
        return "排除", "原站转载，不以转载日期重算义务", False, False
    if main["missing"]:
        return "未核验", main["missing"], False, False
    if main["conflict"] or not verified:
        return "待核实", main["conflict"] or "版本未确认", False, False
    metadata = [f["publication_problem"] for f in origins + relevant if f["publication_problem"]]
    if metadata:
        return "待核实", "；".join(dict.fromkeys(metadata)), False, False
    if not origins:
        return "反向核查", "市库条目未核到独立同版原发页；须查代发、迁移或版本，不判未公开", False, False
    org = project.orgs[main["agency"]]
    if not org.in_scope or row["category"] not in project.categories:
        return "排除", "不属本次批准的机关或政策类别：" + org.basis, False, False
    if len({(x["entry"]["published"], x["entry"]["category"]) for x in origins}) > 1 or conflicts:
        return "待核实", "原发时间、文种或同号版本冲突，需区分重发、更正与转载", False, False
    published = clock(row["published"])
    if not clock(project.publication_from) <= published <= clock(project.publication_until):
        return "排除", "原发时间不在本批发布期内；不依转载日期重新起算", False, False
    # A positive can be seen even on a partial catalogue. Closing an old case additionally
    # requires clean independent scope, the correct target, and a current approved origin.
    hard = list(blocked)
    if not any(book[("originals", x["source"])]["complete"] for x in origins):
        hard.append("相关原发渠道缺独立完整目录")
    if not project.review_after or not project.approval or not project.freshness_seconds:
        hard.append("未配置经批准的观察时点和确认编号")
    for s in TARGETS[project.city]:
        for phase in ("baseline", "recheck"):
            record = book.get((phase, s))
            if record and clock(record["began"]) < published:
                hard.append("市库目录早于原发公开时间")
    city_candidates = [x for x in candidates if x["source_role"] == "aggregate"]
    conflicting_body = any(x["number_key"] and x["number_key"] == main["number_key"]
                           and x["agency"] == main["agency"] and x["entry"]["version"] == row["version"]
                           for x in city_candidates)
    if conflicting_body:
        return "待核实", "同机关、文号及版次存在不同正文或冲突页面；不按标题择一", True, False
    if any(x["entry"][k] for x in origins + relevant for k in ("repealed", "amended", "expired")) or any(
        marker in (x["entry"][field] or "") for x in origins + relevant
        for field in ("state","listed_state") for marker in ("撤下","失效","废止","过期","已修改")):
        return "待核实", "同版存在修改、废止或失效线索，须核处置依据，不能自动报缺或销号", True, False
    if copies:
        valid = [x for x in copies if x["entry"]["category"] == row["category"]]
        if not valid:
            return "待核实", "市库文种冲突；核对条目及原件", True, False
        external = [x for x in valid if x["entry"]["role"] == "外链"]
        if len(external) == len(valid):
            original_urls = {y["entry"]["final_url"] or y["entry"]["url"] for y in origins}
            if not any((x["entry"]["final_url"] or x["entry"]["url"]) in original_urls for x in external):
                return "待核实", "外链未落到已核原发页，须检查跳转或迁站", True, False
            if not project.allow_external:
                return "收录形式不符", "已收同版外链，但项目要求平台另存全文；不重复判漏收", True, False
            return "已收录", "市库外链指向已核同版原件", True, not hard
        return "已收录", "主办机关、成文日期、文号/无号指纹、版次和正文一致", True, not hard
    if latest:
        return "栏目错放", "其他栏目可见同版；请核栏目归类，不重复判漏收", True, False
    if relevant:
        return "未核验", "底表有同版但复核未见，先核迁移、撤下或复核缺口", True, False
    if city_candidates:
        if (not hard and row["supersedes"] and row["disposition"] and main["number_key"]
                and all(x["version_id"] and x["entry"]["version"] == row["supersedes"]
                        and x["agency"] == main["agency"] and x["number_key"] == main["number_key"]
                        for x in city_candidates)):
            return "版本未同步", "仅有经更正依据确认的旧版，须单独更新版本；非整件缺失", True, False
        return "待核实", "存在同号、近题、异地、错链或版本候选，未能排除；不能按市库漏收处理", True, False
    if not (project.review_after and project.approval and project.freshness_seconds):
        return "待确认项目时点", "尚无批准观察窗、新鲜度或确认编号；不自动设为零天", True, False
    if clock(batch.cutoff) < clock(project.review_after):
        return "等待同步", "尚未到批准核验时点 " + project.review_after, True, False
    if hard:
        return "未核验", "；".join(dict.fromkeys(hard)), True, False
    seen = book["recheck", key]["fetched_until"]
    return "确认未同步", f"截至 {seen}，两次独立完整目录均未见同版；仅按项目标准，不判责任归属。", True, False


def _observation_windows(origins, book):
    # Count page acquisition, not the time the operator issued a receipt. The entire municipal
    # footprint supports an absence; only this version’s independent issuers count as origins.
    sources = {o["source"] for o in origins}
    windows = {}
    for (phase, key), cap in book.items():
        if (phase == "originals" and key not in sources) or not cap["fetched_until"]:
            continue
        if cap["role"] not in {"origin", "aggregate"} or not cap["live_observation"]:
            continue
        times = windows.setdefault(phase, dict(start=cap["began"], end=cap["fetched_until"]))
        times["start"] = min(times["start"], cap["began"], key=clock)
        times["end"] = max(times["end"], cap["fetched_until"], key=clock)
    return windows


def reconcile(project: Project, batch: Batch):
    facts, scope, book, gaps = _collect(project, batch)
    groups = defaultdict(list)
    for f in facts:
        # Separate unresolved observations; never create a version by merging title-only rows.
        groups[f["version_id"] or sha([f["receipt"], f["index"]])].append(f)
    lookup = Candidates(facts)
    rows = []
    for version, group in groups.items():
        origins = [x for x in group if x["source_role"] == "origin" and x["entry"]["role"] == "原发"]
        principal = next(iter(origins), next((x for x in group if x["source_role"] == "aggregate"), group[0]))
        x = principal["entry"]
        members = [f["index"] for f in group]
        candidates = lookup.related(principal, members)
        status, reason, due, may_close = _decide(project, batch, principal, origins, group, candidates, book, gaps)
        key = sha(["city-sync-1", project.purpose, project.city, version, project.target])
        org = project.orgs.get(principal["agency"])
        term = principal["title_key"]
        name_terms = [org.name, *org.aliases] if org else []
        queries = list(dict.fromkeys(q for q in [x["number"], principal["number_key"], x["title"], term,
                                          *name_terms, term[-12:]] if q))
        issue = ""
        if status == "确认未同步":
            issue = {"区县级": "区级文件未同步市平台", "市级": "市级文件未同步市平台"}.get(
                principal["tier"], "本级文件未同步市平台")
        rows.append(dict(key=key, version_id=principal["version_id"], status=status, reason=reason,
                         title=x["title"], number=x["number"] or ("无号" if x["no_number"] else "待核"),
                         tier=principal["tier"], kind=principal["kind"], issuer=principal["name"],
                         territory=principal["territory"], joint=principal["joint"], category=x["category"],
                         version=x["version"], published=x["published"], authored=x["authored"],
                         origin="、".join(dict.fromkeys(p["source_name"] for p in origins)) or "原发待核",
                         url=x["url"], target=project.registry[project.target].name, seen=batch.cutoff,
                         target_observed=book.get(("recheck", project.target), {}).get("fetched_until"),
                         phase_times=_observation_windows(origins, book),
                         primary_date_conflict=bool(principal["publication_problem"]),
                         due=due, issue=issue, advice=ACTION if issue else reason, may_close=may_close,
                         pages=members, principal=principal["index"], candidates=[p["index"] for p in candidates],
                         queries=queries, roles=sorted({p["entry"]["role"] for p in group})))
    rows.sort(key=lambda r: ({"市级": 0, "区县级": 1, "镇街及园区": 2}.get(r["tier"], 3),
                             r["issuer"], r["title"], r["version"] or ""))
    counts = Counter(r["status"] for r in rows)
    covered = {k for s in scope if s["role"] == "origin" and s["complete"]
               for k in project.registry[s["source"]].authorities}
    not_covered = sorted(a.name for a in project.agencies if a.in_scope and a.key not in covered)
    return dict(rows=rows, facts=facts, coverage=scope, gaps=gaps, uncovered=not_covered,
                counts={k: counts[k] for k in STATES}, due=sum(r["due"] for r in rows),
                scope_note="仅限冻结清册及本批证据，非全市覆盖；未核验不等于零问题，首次观察不等于入库时间。")
