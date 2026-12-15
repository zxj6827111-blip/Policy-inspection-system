"""Generate explicitly synthetic workbench inputs. Optional R4.2 frozen public transcript replay.

Usage: python -B -m scripts.city_replay --out /a/new/directory [--fixtures /path/replay-fixtures.zip]
Does not contact any host, start any scheduler, open any browser or read the application database.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from datetime import datetime, timedelta
from pathlib import Path
from zipfile import ZipFile

from bs4 import BeautifulSoup
from app.city_recon.engine import reconcile
from app.city_recon.model import TARGETS, Batch, Project, dump, sha
from app.city_recon.runner import from_batch, parse_directory
from app.config import SCAN_TARGETS


def project(city="淮安市"):
    return dict(city=city, version="trial-1", roster_version="trial-1", purpose="演练",
                reference="虚构项目标准，不适用于实际案件", approval="仅本次离线演练",
                policy_from="2024-01-01T00:00:00+08:00", policy_until="2026-12-31T23:59:59+08:00",
                publication_from="2025-01-01T00:00:00+08:00", publication_until="2025-12-31T23:59:59+08:00",
                review_after="2026-01-02T00:00:00+08:00", freshness_seconds=43200, target=TARGETS[city][-1],
                categories=["正式政策","行政规范性文件"], allow_external=True,
                agencies=[dict(key="unit",name="演练区人民政府",tier="区县级",kind="政府及办公室",
                               territory="演练区",in_scope=True,basis="合成样本")],
                sources=[dict(key="demo",name="演练区原发栏目",role="origin",authorities=["unit"],
                              url="https://fixture.example.gov.cn/notices/list.html",
                              prefix="https://fixture.example.gov.cn/notices/",basis="仅作离线测试，网址虚构")])


def article(i=1):
    title = f"关于实施演练事项第{i}项的通知"
    number = f"演政发〔2025〕{i}号"
    text = f"{number}\n各有关部门：\n现将第{i}项工作要求印发给你们，请认真执行。\n演练区人民政府\n2025年12月25日"
    return dict(id=f"doc-{i}",title=title,number=number,text=text,detail_sha=sha(text),role="原发",
                url=f"https://fixture.example.gov.cn/notices/{i}.html",http=200,
                issuer="演练区人民政府",authored="2025-12-25",published="2025-12-29T09:00:00+08:00",
                version="v1",category="正式政策")


def mirrored(row, city="淮安市", *, external=False):
    url = ("https://www.huaian.gov.cn/doc/" if city=="淮安市" else
           "https://www.suqian.gov.cn/zcwjk/zcwj/") + row["id"] + ".html"
    return dict(row,url=url,role="外链" if external else "收录",
                final_url=row["url"] if external else url,published="2026-01-01T12:00:00+08:00")


def capture(project, key, stage, rows, shift=0):
    s = Project.model_validate(project).registry[key]
    stamp = (datetime.fromisoformat("2026-01-02T08:00:00+08:00")
             +timedelta(hours=stage,days=shift,minutes=5 if project["city"]=="宿迁市" else 0)).isoformat()
    channel = SCAN_TARGETS[key].channel_id if key in SCAN_TARGETS else ""
    token = f"{project['target']}-{key}-{stage}-{shift}"
    listing = [dict(id=x["id"], title=x["title"], url=x.get("url")) for x in rows]
    return dict(source=key,receipt=token,observed=stamp,channel=channel or key,mode="full",
                robots="allowed",access="ok",cached=False,query="全部栏目记录（跨年归档）",
                declared=len(rows),page_count=1,pages=[dict(
                    page=1,last=True,request_id=token+"-p1",request_url=s.url,http=200,
                    response_sha=sha([key,listing]),listing=listing,fetched=stamp,truncated=False,parsed=True,
                    rows=rows)])


def batch(p, originals=None, city=None, *, shift=0, pid=1):
    originals = [article()] if originals is None else originals
    city = [] if city is None else city
    def scan(i):
        return [capture(p,key,i,[dict(x) for x in city] if key==p["target"] else [],shift)
                for key in TARGETS[p["city"]]]
    at = datetime.fromisoformat("2026-01-02T18:00:00+08:00") + timedelta(days=shift)
    return dict(project_id=pid,standard_digest=sha(Project.model_validate(p)),cutoff=at.isoformat(),
                baseline=scan(1),originals=[capture(p,p["sources"][0]["key"],2,originals,shift)],recheck=scan(3))


def specimen(city, pid=1):
    p = project(city)
    originals = [article(i) for i in range(1,6)]
    originals[0]["title"] = "演练区安全生产月实施方案"
    originals[1]["title"] = "关于修订企业登记办法的决定"
    originals[2]["title"] = "关于保障农业春耕生产的通知"
    originals[3]["title"] = "政策解读：农业春耕"
    originals[-1].update(http=403, text="", detail_sha=None)
    originals[3].update(category="解读")
    copies = [mirrored(originals[1],city,external=True), mirrored(originals[2],city)]
    # A healthy first source is not blocked by an unrelated authority that forbids access.
    p["sources"].append(dict(p["sources"][0],key="demo2",name="另一演练部门",authorities=["other"],
                             url="https://other.example.gov.cn/list.html",prefix="https://other.example.gov.cn/"))
    p["agencies"].append(dict(p["agencies"][0],key="other",name="演练区教育局",kind="部门"))
    last = originals.pop()
    last["url"]="https://other.example.gov.cn/5.html"
    last["issuer"]="演练区教育局"
    first=batch(p, originals, copies, pid=pid)
    later=batch(p, originals, [*copies,mirrored(originals[0],city)], shift=1,pid=pid)
    for i, test in enumerate([first,later]):
        test["originals"].append(capture(p,"demo2",2,[last],i))
    return p,first,later


def ua_archival(archive):
    manifest = json.loads(archive.read("ha/manifest.json"))
    p = project("淮安市")
    p.update(target="huaian_government", publication_from="2026-07-01T00:00:00+08:00",
             publication_until="2026-07-31T23:59:59+08:00", review_after=None, approval=None)
    p["agencies"][0].update(name="淮安市人民政府办公室",tier="市级",territory="淮安市")
    p["sources"][0].update(key="ha_office", name="政府办公室公开栏目",
                          url="https://www.huaian.gov.cn/col/4122_231438/",
                          prefix="https://www.huaian.gov.cn/col/4122_231438/")
    records = []
    for name, role in (("gov","原发"),("interp","解读")):
        raw = archive.read(f"ha/{name}.html")
        assert hashlib.sha256(raw).hexdigest() == manifest[name]["sha256"]
        html = raw.decode()
        dom = BeautifulSoup(html, "html.parser")
        title = dom.select_one("meta[name=ArticleTitle]")["content"]
        stamp = dom.select_one("meta[name=PubDate]")["content"].replace(" ","T")
        doc = dict(id=name, url=manifest[name]["url"], title=title, raw_html=html, http=200,
                   role="原发", category="正式政策" if name=="gov" else "解读",
                   published=stamp+"+08:00", source_record="历史抽样，仅作原文和解读分辨，不推断市库状态")
        if name=="gov":
            doc.update(issuer="淮安市人民政府办公室", number="淮政办发〔2026〕10号",
                       authored="2026-07-27",version="archived")
        records.append(doc)
    p["sources"].append(dict(p["sources"][0],key="explain",name="关联解读",
                      url="https://www.huaian.gov.cn/col/16801_148235/",
                      prefix="https://www.huaian.gov.cn/col/16801_148235/"))
    trial=batch(p,[records[0]])
    trial.update(cutoff="2026-12-13T00:00:00+08:00", baseline=[], recheck=[])
    trial["originals"].append(capture(p,"explain",2,[records[1]]))
    for cap in trial["originals"]:
        cap.update(observed="2026-12-12T12:00:00+08:00",mode="sample",query="选样")
        cap["pages"][0]["fetched"]=cap["observed"]
    spec = Project.model_validate(p)
    report = reconcile(spec, from_batch(spec,Batch.model_validate(trial)))
    assert report["counts"]["排除"] == 1 and report["counts"]["确认未同步"] == 0
    main = next(r for r in report["rows"] if r["number"]=="淮政办发〔2026〕10号")
    assert main["tier"]=="市级"
    return dict(number=main["number"],tier=main["tier"],status=main["status"],
                excluded=report["counts"]["排除"],formal=0)


def archival(file):
    with ZipFile(file) as archive:
        meta = json.loads(archive.read("sq/evidence/public-captures.json"))
        def read(name):
            about = next(i for i in meta if i["file"]==name)
            raw = archive.read("sq/"+name)
            assert hashlib.sha256(raw).hexdigest() == about["sha256"]
            return raw.decode(), about["url"]
        aggregate = read("zc-list.js")
        original = read("list.html")
        zc, total, _ = parse_directory("suqian_zcwj",aggregate[0],1)
        sz, declared, pages = parse_directory("suqian_szfwj",original[0],1)
        p = project("宿迁市")
        p["agencies"][0].update(name="宿迁市人民政府",tier="市级",territory="宿迁市")
        p["sources"][0].update(key="suqian_szfwj", name="市政府文件",
                              url=original[1],prefix="https://www.suqian.gov.cn/cnsq/szfwj/")
        p.update(publication_until="2026-12-10T23:59:59+08:00",review_after=None,approval=None)
        # Historical pages, not a new visit; the trial clock is explicit and never proves absence.
        def document(name, entries, role):
            html, url = read(name)
            listed = next(r for r in entries if r.url == url)
            stamp = BeautifulSoup(html,"html.parser").select_one("meta[name=PubDate]")["content"]
            return dict(**listed.model_dump(exclude={"raw_fields"}), raw_html=html,role=role,http=200,category="行政规范性文件",
                        version="archived",published=stamp.replace(" ","T")+"+08:00",
                        source_record="归档文号及两站同题同正文比对，时点仅演练，不作新访问证明")
        a = document("zc-example.html",zc,"收录")
        b = document("sz-example.html",sz,"原发")
        pack = batch(p,[b],[a])
        pack["recheck"]=[]
        pack["cutoff"]="2026-12-13T00:00:00+08:00"
        for index, (cap, count) in enumerate(((pack["baseline"][0],total),(pack["originals"][0],declared))):
            when = f"2026-12-12T1{index}:00:00+08:00"
            cap.update(observed=when,mode="sample",query="选样",declared=count,
                       note="历史归档模拟解析；不作本次真实请求")
            cap["pages"][0].update(fetched=when)
        project_data = Project.model_validate(p)
        report = reconcile(project_data, from_batch(project_data,Batch.model_validate(pack)))
        assert len(report["rows"])==1 and len(report["rows"][0]["pages"])==2
        assert not report["rows"][0]["issue"] and not report["rows"][0]["may_close"]
        return dict(huaian=ua_archival(archive),aggregate=total,unresolved=sum("/unresolved/" in (r.url or "") for r in zc),
                    municipal_declared=declared,pages=pages,municipal_selected=len(sz),
                    number=report["rows"][0]["number"],documents=len(report["rows"]),
                    publications=len(report["facts"]),formal=0,status=report["rows"][0]["status"],
                    date_evidence=[f["raw_dates"] for f in report["facts"]],
                    note="历史抽样同版；不证明完整覆盖、最新状态或独立复查")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out",required=True,type=Path)
    parser.add_argument("--fixtures",type=Path)
    args = parser.parse_args()
    args.out.mkdir(parents=True,exist_ok=False)
    for i,city in enumerate(TARGETS,1):
        obj = specimen(city,0)
        for suffix, data in zip(("project","batch","followup"),obj):
            (args.out/f"{i}-{suffix}.json").write_text(dump(data),encoding="utf-8")
        p=Project.model_validate(obj[0])
        for d in obj[1:]:
            report=reconcile(p,from_batch(p,Batch.model_validate(d)))
            print(city,report["counts"])
    if args.fixtures:
        result = archival(args.fixtures)
        print(result)
        (args.out/"archive-observations.json").write_text(dump(result),encoding="utf-8")


if __name__=="__main__":
    main()
