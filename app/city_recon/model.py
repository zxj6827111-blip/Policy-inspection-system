"""Closed input vocabulary. Neither a domain nor a collection target identifies an issuer."""
from __future__ import annotations

import hashlib
import json
from datetime import date, datetime
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, StrictBool, StringConstraints, field_validator, model_validator

from app.config import SCAN_TARGETS
from app.jiangsu_policy import CHINA, compact

Key = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._:-]{0,119}$")]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
Hash = Annotated[str, StringConstraints(pattern="^[a-f0-9]{64}$")]
Count = Annotated[int, Field(strict=True, ge=0, le=1000000)]
Tier = Literal["市级", "区县级", "镇街及园区", "其他"]
Kind = Literal["政府及办公室", "部门", "其他"]
City = Literal["淮安市", "宿迁市"]
TARGETS = {"淮安市": ("huaian_government", "huaian_bureaus", "huaian_counties"),
           "宿迁市": ("suqian_zcwj",)}
CATEGORIES = {"正式政策", "行政规范性文件", "规章", "转发并新增执行条款"}
SECONDARY = {"年报", "解读", "征求意见稿", "新闻", "纯转载"}
ROLES = {"aggregate": "市库", "origin": "独立原站", "mirror": "转载", "province": "省库线索"}


def dump(obj):
    if isinstance(obj, BaseModel):
        obj = obj.model_dump(mode="json")
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def sha(obj):
    return hashlib.sha256((obj if isinstance(obj, str) else dump(obj)).encode()).hexdigest()


def clock(raw: str) -> datetime:
    if "T" not in raw or (d := datetime.fromisoformat(raw)).tzinfo is None:
        raise ValueError("核验时点须含时区，例如 2026-04-01T09:00:00+08:00")
    return d.astimezone(CHINA)


def official(url: str) -> bool:
    try:
        v = urlsplit(url)
        return bool(v.scheme in {"http", "https"} and v.netloc == v.hostname
                    and v.hostname.endswith(".gov.cn") and "/" in v.path
                    and not any(c.isspace() or ord(c) < 32 or c in "\\<>'\"" for c in url)
                    and not any(x in url.lower() for x in ("/../", "/./", "%2e", "%2f", "%5c")))
    except (ValueError, AttributeError, TypeError):
        return False


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_max_length=4096)


class Agency(Input):
    key: Key
    name: Text
    tier: Tier
    kind: Kind
    territory: Text
    aliases: list[Text] = []
    # True only for authorities approved for this project's release obligation.
    in_scope: StrictBool
    basis: Text


class Source(Input):
    key: Key
    name: Text
    role: Literal["aggregate", "origin", "mirror", "province"]
    url: Text
    # Explicitly approved publication path, never inferred from discovered links.
    prefix: Text
    authorities: list[Key] = []
    basis: Text

    @model_validator(mode="after")
    def registered(self):
        if not official(self.url) or not official(self.prefix) or not self.prefix.endswith("/"):
            raise ValueError("栏目、原站目录须为已核政府网址；详情前缀以 / 结尾")
        if urlsplit(self.prefix).hostname != urlsplit(self.url).hostname:
            raise ValueError("列表与原站详情域名不一致，请为迁移后的栏目另立来源")
        if self.role == "origin" and not self.authorities:
            raise ValueError("原发栏目未绑定独立机关")
        return self


def city_sources(city):
    return [Source(key=key, name=SCAN_TARGETS[key].source_name, role="aggregate",
                   url=SCAN_TARGETS[key].list_url, prefix="https://" + SCAN_TARGETS[key].host
                   + ("/zcwjk/" if city == "宿迁市" else "/"), basis="R4.2 市库栏目；非发文机关证明")
            for key in TARGETS[city]]


def inventory():
    return {city: [s.model_dump() for s in city_sources(city)] + [
        {"key": k, "name": label, "url": entry, "role": "origin", "status": "候选，须逐栏确认权限及发文机关"}
        for k, label, entry in (
            [("suqian_szfwj", "市政府文件", SCAN_TARGETS["suqian_szfwj"].list_url)]
            if city == "宿迁市" else [
                ("hy_gov", "淮阴区政府文件", "https://www.zghy.gov.cn/col/1487_475646/"),
                ("ha_gzw", "淮安市国资委", "https://gzw.huaian.gov.cn/col/14919_488318/"),
                ("ha_rsj", "淮安市人社局", "https://rsj.huaian.gov.cn/col/4093_565365/"),
                ("hz_notice", "洪泽区通知", "https://www.hongze.gov.cn/col/14635_766488/"),
            ])] for city in TARGETS}


class Project(Input):
    city: City
    version: Key
    reference: Text
    roster_version: Key
    policy_from: Text
    policy_until: Text
    publication_from: Text
    publication_until: Text
    # New full captures after this instant; never infer a statutory deadline.
    review_after: Text | None = None
    # Explicit business freshness budget, not a legal deadline. Missing means undecided.
    freshness_seconds: Annotated[int, Field(strict=True, gt=0)] | None = None
    approval: Text | None = None
    target: Key
    categories: list[Text] = Field(min_length=1)
    allow_external: StrictBool
    agencies: list[Agency] = Field(min_length=1)
    sources: list[Source] = Field(min_length=1)
    purpose: Literal["演练", "项目核查"] = "演练"
    exceptions: Text = "不追溯发布期以外的政策"
    calendar: Literal["北京时间固定批次"] = "北京时间固定批次"

    @property
    def registry(self):
        return {s.key: s for s in [*city_sources(self.city), *self.sources]}

    @property
    def orgs(self):
        return {a.key: a for a in self.agencies}

    @model_validator(mode="after")
    def scope(self):
        if self.target not in TARGETS[self.city] or not set(self.categories) <= CATEGORIES:
            raise ValueError("市库目标或适用类别不符合本市目录")
        if not (clock(self.policy_from) <= clock(self.publication_from)
                <= clock(self.publication_until) <= clock(self.policy_until)):
            raise ValueError("发布范围不在项目标准有效期间内")
        if self.review_after and clock(self.review_after) < clock(self.publication_until):
            raise ValueError("复核观察时点不得早于原发批次截止时间")
        if len(self.orgs) != len(self.agencies):
            raise ValueError("机关编号重复")
        for a in self.agencies:
            if a.in_scope and self.city == "淮安市" and a.tier in {"市级","区县级"}:
                expected = ("huaian_counties" if a.tier == "区县级" else
                            "huaian_bureaus" if a.kind == "部门" else "huaian_government")
                if self.target != expected:
                    raise ValueError("该机关层级不适用所选目标，请按目标栏目分批冻结")
        aliases = [compact(n) for a in self.agencies for n in (a.name, *a.aliases)]
        if len(set(aliases)) != len(aliases):
            raise ValueError("机关全名或旧称冲突，不得据此判定发文机关")
        if len(self.registry) != len(self.sources) + len(TARGETS[self.city]):
            raise ValueError("来源编号重复")
        if not any(s.role == "origin" for s in self.sources):
            raise ValueError("原发方须独立列册，不能沿市库链接推导")
        for s in self.sources:
            if s.role == "aggregate" or not set(s.authorities) <= self.orgs.keys():
                raise ValueError("未知机关或擅增市库入口")
            if s.key in SCAN_TARGETS and (s.key != "suqian_szfwj" or self.city != "宿迁市"
                    or s.role != "origin" or s.url != SCAN_TARGETS[s.key].list_url):
                raise ValueError("保留栏目角色不可改写")
            if self.city == "淮安市" and s.url.startswith("https://www.suqian.gov.cn/"):
                raise ValueError("原站与城市不一致")
            if self.city == "宿迁市" and s.url.startswith("https://www.huaian.gov.cn/"):
                raise ValueError("原站与城市不一致")
            if any(s.url == t.url or s.url.startswith("https://www.suqian.gov.cn/zcwjk/")
                   or "/search/zcwj.do" in s.url for t in city_sources(self.city)):
                raise ValueError("市库入口不能当作原站")
        return self


class Link(Input):
    kind: Literal["附件", "解读", "原文", "处置依据"]
    url: Text
    http: Count | None = None
    digest: Hash | None = None
    note: Text | None = None


class Entry(Input):
    raw_html: str | None = Field(default=None, max_length=4000000)
    _parsed_html: bool = PrivateAttr(default=False)
    _pub_error: str = PrivateAttr(default="")
    _raw_dates: list[str] = PrivateAttr(default_factory=list)
    _parse_error: str = PrivateAttr(default="")
    id: Key
    title: Text
    url: Text | None = None
    final_url: Text | None = None
    http: Count | None = None
    role: Literal["原发", "转载", "收录", "外链", "省库", "待定"] = "待定"
    issuer: Text | None = None
    coissuers: list[Text] = []
    lead_proof: Text | None = None
    number: Text | None = None
    no_number: StrictBool = False
    authored: date | None = None
    published: Text | None = None
    version: Key | None = None
    category: Text = "待定"
    # Independent page and content identities. Version labels alone never establish a match.
    detail_sha: Hash | None = None
    text: str = Field(default="", max_length=500000)
    main_file: Text | None = None
    main_sha: Hash | None = None
    main_text: str = Field(default="", max_length=500000)
    links: list[Link] = []
    supersedes: Key | None = None
    disposition: Text | None = None
    parent_number: Text | None = None
    local_clause: Text | None = None
    effective: date | None = None
    amended: date | None = None
    repealed: date | None = None
    expired: date | None = None
    first_seen: Text | None = None
    source_record: Text | None = None
    listed_number: Text | None = None
    listed_date: Text | None = None
    listed_state: Text | None = None
    state: Text | None = None

    @field_validator("published", "first_seen")
    @classmethod
    def stamp(cls, v):
        if v:
            clock(v)
        return v


class Listing(Input):
    raw_fields: dict[str, str] = Field(default_factory=dict, max_length=12)
    id: Key
    title: Text
    url: Text | None = None


class Page(Input):
    raw_directory: str | None = Field(default=None, max_length=21000000)
    _parsed_list: bool = PrivateAttr(default=False)
    page: Count
    last: StrictBool
    request_id: Key
    request_url: Text
    http: Count | None = None
    response_sha: Hash | None = None
    # Extracted independently of detail success; keep the original directory order.
    listing: list[Listing] | None = None
    fetched: Text | None = None
    truncated: StrictBool
    parsed: StrictBool
    rows: list[Entry]


class Capture(Input):
    source: Key
    receipt: Key
    observed: Text
    channel: str
    mode: Literal["full", "delta", "sample", "historical"]
    robots: Literal["allowed", "unknown", "denied"]
    access: Literal["ok", "blocked", "captcha", "failed", "interrupted"]
    cached: StrictBool
    query: Literal["全部栏目记录（跨年归档）", "发布期", "选样", "增量"]
    declared: Count | None = None
    page_count: Count | None = None
    pages: list[Page]
    note: Text | None = None

    @field_validator("observed")
    @classmethod
    def stamp(cls, v):
        clock(v)
        return v


class Batch(Input):
    project_id: Count
    standard_digest: Hash | None = None
    operator_seal: Hash | None = None
    cutoff: Text
    mode: Literal["full", "incremental"] = "full"
    baseline: list[Capture]
    originals: list[Capture]
    recheck: list[Capture]
    # R4.2 jobs are converted to frozen inputs server-side. Never accept raw snapshots as authority.
    prior_job: Count | None = None
    origin_job: Count | None = None
    followup_job: Count | None = None

    @field_validator("cutoff")
    @classmethod
    def stamp(cls, v):
        clock(v)
        return v
