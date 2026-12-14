"""Both workbooks use one signed projection. Never emit private objection text to customers."""
from io import BytesIO

from openpyxl import Workbook

from app.exporter import _write_sheet
from .engine import STAGES


def excel(report, formal):
    p = report["project"]
    book = Workbook()
    book.remove(book.active)
    note = "内部演练，非实际结论" if p["purpose"] == "演练" else "仅限已签收项目标准"
    findings = [(report["id"], note, p["city"], r["tier"], r["issuer"], r["number"], r["title"],
                 r["version"], r["published"], r["origin"], r["target"], r["seen"], r["issue"],
                 r["reason"], p["reference"], p["version"], p["approval"], r["advice"], r["key"], r["url"],r.get("target_observed"))
                for r in report["rows"] if r["issue"]]
    _write_sheet(book, "客户正式问题",
                 ["批次", "用途", "城市", "发文层级", "主办机关", "本件文号", "标题", "版本", "首次公开",
                  "原发渠道", "收录目标", "核验截止", "问题", "判据", "项目标准", "标准版本", "确认编号",
                  "核实事项", "事项键", "原件网址", "目标目录复核取证"], findings)
    info = [("项目", note), ("城市", p["city"]), ("范围说明", report["scope_note"]),
            ("批次", report["id"]), ("标准版本", p["version"]), ("范围摘要", report["standard_digest"]),
            ("适用类别", "、".join(p["categories"])), ("发布期自", p["publication_from"]),
            ("发布期至", p["publication_until"]), ("名单版本", p["roster_version"]),
            ("观察时点", p["review_after"] or "未配置"), ("回执时效（秒）", p["freshness_seconds"]), ("核验截止", report["cutoff"]),
            ("批次证据", report["digest"]), ("已核义务分母（身份明确且适用）", report["due"]),
            ("未覆盖机关数（仅本名册）", len(report["uncovered"])),
            ("未覆盖机关", "、".join(report["uncovered"]) or "本名册未见缺口；不代表全市"),
            ("正式问题（本表仅同步义务）", len(findings)), *report["counts"].items(),
            ("提示", "链接、层级、形式、正文、附件、解读与时效分开核查；R4.2 原作业另有正式清单。")]
    info.extend(("范围缺口", g) for g in report["gaps"])
    info.extend((f"{STAGES[s['stage']]} / {s['name']}", f"唯一目录 {s['unique']}，"
                 + ("目录证据完整" if s["complete"] else "；".join(s["reasons"]))) for s in report["coverage"])
    _write_sheet(book, "核查范围", ["指标", "口径及结果", "批次", "城市", "用途"],
                 [(k, v, report["id"], p["city"], note) for k, v in info])
    if not formal:
        _write_sheet(book, "文件对账", ["事项键", "发文层级", "主办机关", "机关类型", "属地", "联合发文",
                    "原发渠道", "文种", "文号", "标题", "版本", "成文日期", "首次公开", "核验截止", "市库状态",
                    "原因", "候选页编号", "检索词（本批全目录）", "原件网址","目标目录复核取证"],
                     [(r["key"], r["tier"], r["issuer"], r["kind"], r["territory"],
                       "、".join(a["name"] for a in r["joint"]), r["origin"], r["category"], r["number"],
                       r["title"],r["version"],r["authored"],None if r.get("primary_date_conflict") else r["published"],r["seen"],r["status"],r["reason"],
                       "、".join(map(str,r["candidates"])), " / ".join(r["queries"]),r["url"],r.get("target_observed"))
                      for r in report["rows"]])
        _write_sheet(book, "目录证据", ["阶段","栏目","入口角色","频道","条件","时间","声明总数","唯一行","分页",
                     "未还原","缺口","回执号","目录摘要","证据摘要","栏目网址"],
                     [(STAGES[r["stage"]],r["name"],r["role"],r.get("channel"),r.get("query"),r.get("observed"),
                       r.get("declared"),r["unique"],r["pages"],r.get("unresolved"),"；".join(r["reasons"]),
                       r.get("receipt"),r.get("directory"),r.get("digest"),r["url"]) for r in report["coverage"]])
        _write_sheet(book, "各处发布", ["页编号","版本指纹","来源","角色","页面标题","成文","登记公开时间（非定论）",
                     "首次观察","本批取证","施行","修改","废止","失效","处置依据","文号","HTTP","正文摘要",
                     "页面摘要","目录页","目录位置","回执","缺口","跳转后网址","入口网址",
                     "原页公开时间字段","原目录字段","回执完成","公开时间及表头疑点"],
                     [(f["index"],f["version_id"],f["source_name"],e["role"],e["title"],e["authored"],
                       e["published"],e["first_seen"],f["seen"],e["effective"],e["amended"],e["repealed"],
                       e["expired"],e["disposition"],e["number"],e["http"],f["content_sha"],e["detail_sha"],
                       f["page"],f["position"]+1,f["receipt"],f["missing"] or f["conflict"],e["final_url"],e["url"],
                       "；".join(f.get("raw_dates",[])),str(f.get("raw_fields",{})),f.get("receipt_time"),
                       f.get("publication_problem"))
                      for f in report["facts"] for e in [f["entry"]]])
        _write_sheet(book, "上批对照", ["对照批次","事项键","标题","状态","网址"],
                     [(report["previous_id"],r["key"],r["title"],r["priority"],r["url"]) for r in report["rows"]]
                     + [(report["previous_id"],r["key"],r["title"],"本批未见；不推定撤下或销号",r["url"])
                        for r in report["absent_since"]])
        checks = [(f["index"],f["source_name"],r["rule_code"],r["label"],r["status"],r["evidence"],r["advice"])
                  for f in report["facts"] for r in f["checks"]]
        for old in report["legacy"]:
            for r in old["checks"]:
                checks.append((f"R4.2 #{old['job']}",r.get("source_site"),r.get("rule_code"),r.get("label"),
                               r.get("status"),r.get("evidence"),r.get("advice")))
        _write_sheet(book,"独立核查",["页编号或原任务","来源","规则","项目","状态","证据","建议"],checks)
        _write_sheet(book,"历史已核问题",["原任务","问题号","标题","规则","原判断","快照","原件网址"],
                     [(s["job"],r["id"],r["title"],r["rule_code"],r["detail"],r["snapshot_sha256"],r["url"])
                      for s in report["legacy"] for r in s["issues"]])
    for sheet in book:
        # Only intentionally labelled source URL fields should be clickable, never review text.
        for row in sheet.iter_rows(min_row=2):
            for cell in row:
                if cell.hyperlink and not sheet.cell(1, cell.column).value.endswith("网址"):
                    cell.hyperlink = None
        sheet.oddHeader.center.text = note
        sheet.oddFooter.right.text = f"#{report['id']} | &P / &N"
    out = BytesIO()
    book.save(out)
    return out.getvalue()
