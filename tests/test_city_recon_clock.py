"""No network. Exercise original stamps and signed actual acquisition order, not just cutoff order."""
from datetime import datetime, timedelta
import json
import secrets

import pytest

from app.city_recon.intake import RawPage, Transcript, collect_signed
from app.city_recon.model import Project, dump
from app.city_recon.runner import parse_directory
from scripts.city_replay import mirrored, project
from tests.test_city_recon import BASE, compute, export, primary, setup, sign, submit
from tests.test_city_recon_flow import _raw_packet


def standard(city="淮安市"):
    return dict(project(city), purpose="项目核查", approval="模拟审批，非正式项目")


def pickup(p, b, key):
    class TestSource:
        def collect(self,stage,source):
            cap=next(c for c in b[stage] if c["source"]==source.key)
            pg=cap["pages"][0]
            raw=RawPage(pg["request_id"],pg["request_url"],pg["fetched"],pg["http"],
                        pg["raw_directory"],1,True)
            details={r["id"]:{k:v for k,v in r.items() if k not in {"title","id","url"}}
                     for r in pg["rows"]}
            return Transcript(cap["receipt"],cap["observed"],cap["channel"],cap["mode"],cap["query"],
                              cap["robots"],cap["access"],cap["cached"],(raw,),details)
    packet=collect_signed(Project.model_validate(p),1,b["cutoff"],TestSource(),key.encode())
    return packet.model_dump(mode="json")


def moment(original,hours):
    return (datetime.fromisoformat(original)+timedelta(hours=hours)).isoformat()


def evidence(p,n,offset=0,cutoff=18,*,present=False,partial=False,revised=False):
    b=_raw_packet(p,p["city"])
    b["cutoff"]=moment(b["cutoff"],cutoff-18)
    original=b["originals"][0]["pages"][0]["rows"][0]
    if revised:
        stamp=moment(original["published"],2)
        original["raw_html"]=original["raw_html"].replace(original["published"],stamp)
        original["published"]=stamp
    for stage in ("baseline","originals","recheck"):
        for cap in b[stage]:
            pg=cap["pages"][0]
            pg["fetched"]=cap["observed"]=moment(cap["observed"],offset)
            cap["receipt"]=str(n)+"-"+cap["receipt"]
            pg["request_id"]=str(n)+"-"+pg["request_id"]
            if cap["source"]==p["target"] and present:
                doc=mirrored(original)
                doc["raw_html"]=doc["raw_html"].replace(original["published"],doc["published"])
                raw=dump({"value":{"total":1,"list":[dict(title=doc["title"],path=doc["url"],id="002")]}})
                doc["id"]=parse_directory(p["target"],raw,1)[0][0].id
                pg.update(raw_directory=raw,rows=[doc])
                if stage=="recheck" and partial:
                    pg["http"]=403
    return b


@pytest.mark.real_auth
def test_signing_requires_new_acquisitions_not_later_cutoff_or_stamp(setup,monkeypatch):
    db,auth=setup
    key=secrets.token_hex(32)
    monkeypatch.setenv("POLICY_CITY_PROJECTS","1")
    monkeypatch.setenv("POLICY_CITY_COLLECTOR_KEY",key)
    admin,op,review=map(auth,["admin","operator","reviewer"])
    p=standard()
    p["freshness_seconds"]=86400  # all probes fall in scope; do not rely on stale-data rejection
    assert admin.post(BASE+"/projects",json=p).status_code==200

    def check(b,stage,issues=0,expected=200):
        result=submit(op,pickup(p,b,key))
        path=BASE+"/batches/"+str(result["id"])
        if expected == 409:
            refusal=review.post(path+"/sign",json=dict(digest=result["digest"],decision="accept",note="演练核签"))
            assert refusal.status_code==409 and "取证倒序" in refusal.json()["detail"],refusal.text
        else:
            sign(review,result,expected=expected)
        item=primary(review.get(path).json())
        if expected==200:
            assert item["status"]==stage
            for scope in ("formal","all"):
                report=export(review,result["id"],scope)
                assert len(report["客户正式问题"])==issues+1
                if issues:
                    assert report["客户正式问题"][1][-1]==item["target_observed"]
                if scope=="all":
                    assert stage in {line[14] for line in report["文件对账"][1:]}
        else:
            assert review.get(path).json()["decision"] is None
            assert review.get(path+"/export?scope=formal").status_code==409
        return review.get(BASE).json()["cases"][0]

    first=check(evidence(p,1),"确认未同步",1)
    assert first["status"]=="open"
    # 11:00 on the second, cutoff 18:00; arriving evidence at 10:00 with cutoff 19:00 regresses.
    assert check(evidence(p,2,-1,19,present=True),"",expected=409)==first
    assert check(evidence(p,3,-1.9,19.5),"",expected=409)==first
    old=evidence(p,4,.5,19,present=True)
    cap=old["recheck"][-1]
    cap["pages"][0]["fetched"]=moment(cap["observed"],-.5)
    # Reject a newer receipt containing an equal page time, even with different response bytes.
    assert check(old,"",expected=409)==first
    assert check(evidence(p,5,.75,20,present=True,partial=True),"未核验")["status"]=="open"
    assert check(evidence(p,6,1.15,21,present=True,revised=True),"待核实")["status"]=="open"
    later=check(evidence(p,7,1.5,22,present=True),"已收录")
    assert later["status"]=="closed"
    assert check(evidence(p,8,.90,22.5),"",expected=409)==later
    assert check(evidence(p,9,2.65,23),"确认未同步",1)["status"]=="open"
    history=review.get(BASE+"/cases/"+first["duty"]).json()
    assert [e["kind"] for e in history]==["发现","保留原状态","保留原状态","同版补收销号","重新发现"]
    assert len(export(review,1,"formal")["客户正式问题"])==2


@pytest.mark.real_auth
def test_signed_publication_contradiction_is_a_lead_not_a_finding(setup,monkeypatch):
    db,auth=setup
    key=secrets.token_hex(32)
    monkeypatch.setenv("POLICY_CITY_PROJECTS","1")
    monkeypatch.setenv("POLICY_CITY_COLLECTOR_KEY",key)
    admin,op,review=map(auth,["admin","operator","reviewer"])
    p=standard()
    assert admin.post(BASE+"/projects",json=p).status_code==200
    b=evidence(p,1,24,42)
    x=b["originals"][0]["pages"][0]["rows"][0]
    x["raw_html"]=x["raw_html"].replace(x["published"],"2026-01-05 10:00:00")
    submitted=submit(op,pickup(p,b,key))
    sign(review,submitted)
    lead=primary(review.get(BASE+"/batches/1").json())
    assert lead["status"]=="待核实" and not lead["issue"] and not review.get(BASE).json()["cases"]
    for scope in ("formal","all"):
        assert len(export(review,1,scope)["客户正式问题"])==1
    book=export(review,1,"all")
    assert "2026-01-05 10:00:00" in str(book["各处发布"])
    assert any(r[14]=="待核实" and r[12] is None for r in book["文件对账"])


@pytest.mark.parametrize("kind",["pubdate","invalid","unknown","date-only","offset","conflicting-title",
                                 "visible-title","发布日期","发布时间","公开日期","表头公开时间","display",
                                 "future","early-observation","撤下","废止","expired","timestamp-equal"])
def test_raw_publication_headers_are_not_authored_or_first_observation(kind):
    p=standard()
    b=evidence(p,1,present=True)
    row=b["originals"][0]["pages"][0]["rows"][0]
    tag='<meta name="PubDate" content="'+row["published"]+'">'
    if kind in {"发布日期","发布时间","公开日期","表头公开时间"}:
        row["raw_html"]=f'<table><tr><th>{kind.removeprefix("表头")}：</th><td>2026-01-05</td></tr></table>'+row["raw_html"]
    elif kind=="pubdate":
        row["raw_html"]='<meta name="PubDate" content="2026-01-05 10:00:00">'+row["raw_html"]
    elif kind=="display":
        row["raw_html"]='<span class="date">发布日期：2026-01-05 11:01</span>'+row["raw_html"]
    elif kind=="unknown":
        row["raw_html"]=row["raw_html"].replace(tag,"")
    elif kind=="conflicting-title":
        row["raw_html"]='<meta name="ArticleTitle" content="其他标题">'+row["raw_html"]
    elif kind=="visible-title":
        row["raw_html"]='<h1>其他标题</h1>'+row["raw_html"]
    elif kind=="early-observation":
        row["first_seen"]="2024-01-01T08:00:00+08:00"
    elif kind in {"撤下","废止"}:
        row["state"]="已"+kind
    elif kind=="expired":
        row["expired"]="2025-12-31"
    else:
        when={"invalid":"格式未知","offset":"2025-12-29 09:00:00Z","date-only":"2025-12-29",
              "timestamp-equal":"2025-12-29T01:00:00Z","future":"2026-01-05 10:00:00"}[kind]
        row["raw_html"]=row["raw_html"].replace(row["published"],when)
    result=primary(compute(p,pickup(p,b,"Z"*32)))
    assert not result["issue"]
    assert result["may_close"]==(kind=="timestamp-equal")


@pytest.mark.parametrize("fault",["C_WJBH","C_FWRQ","PUBLISHED_TIME","same-url","same-response",
                                  "release_time","error-envelope","ha-bool","ha-float","ha-pages",
                                  "origin-total","origin-pages","origin-page","origin-error","source-stale"])
def test_omitted_raw_directory_contradictions_and_duplicate_proofs(fault):
    city="宿迁市" if fault in {"C_WJBH","C_FWRQ","PUBLISHED_TIME","same-url"} else "淮安市"
    p=standard(city)
    b=_raw_packet(p,city)
    for phase in ("baseline","recheck"):
        cap=b[phase][-1]
        pg=cap["pages"][0]
        if city=="宿迁市":
            records=json.loads(pg["raw_directory"].split("(",1)[1].split(");")[0])
            if fault=="same-url":
                records.append(dict(records[0],MANUSCRIPT_METADATA_ID="002"))
            else:
                records[0][fault]="演政发〔2025〕1号" if fault=="C_WJBH" else 1796231220000
            packed="handleZcsdList("+dump(records)+");"
            pg["raw_directory"]=packed
            if fault=="same-url":
                other=parse_directory(cap["source"],packed,1)[0][1]
                pg["rows"].append(dict(pg["rows"][0],id=other.id))
        elif fault=="same-response":
            src=b[phase][0]["pages"][0]
            raw=src["raw_directory"]
            other=parse_directory(cap["source"],raw,1)[0][0]
            pg.update(raw_directory=raw,rows=[dict(src["rows"][0],id=other.id)])
        else:
            envelope=json.loads(pg["raw_directory"])
            if fault=="error-envelope": envelope.update(success=False,code=403)
            if fault=="release_time": envelope["value"]["list"][0]["release_time"]="2026-01-05 10:00:00"
            if fault in {"ha-bool","ha-float"}: envelope["value"]["total"]=True if fault=="ha-bool" else 1.5
            if fault=="ha-pages": envelope["value"]["pages"]=True
            pg["raw_directory"]=dump(envelope)
    if fault.startswith("origin-"):
        part=fault.split("-")[1]
        origin=b["originals"][0]["pages"][0]
        raw=json.loads(origin["raw_directory"])
        if part=="error": raw.update(success=False,code=403)
        else: raw[part]=True if part=="page" else 1.5
        origin["raw_directory"]=dump(raw)
    if fault=="source-stale":
        b["originals"][0]["pages"][0]["rows"][0]["first_seen"]="2023-01-05T09:00:00+08:00"
    report=compute(p,pickup(p,b,"Z"*32))
    assert not any(row["issue"] or row["may_close"] for row in report["rows"])


def test_same_policy_in_two_proven_columns_not_a_duplicate_directory():
    p=standard()
    b=evidence(p,1,present=True)
    for phase in ("baseline","recheck"):
        cap=b[phase][0]
        target=b[phase][-1]["pages"][0]
        data=json.loads(target["raw_directory"])
        data["value"]["list"][0]["id"]="independent-003"
        raw=dump(data)
        other=parse_directory(cap["source"],raw,1)[0][0]
        cap["pages"][0].update(raw_directory=raw,rows=[dict(target["rows"][0],id=other.id)])
    report=compute(p,pickup(p,b,"Z"*32))
    row=primary(report)
    assert not report["gaps"] and row["status"]=="已收录" and row["may_close"]
    assert len(row["pages"])==5
