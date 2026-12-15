"""Non-network, synthetic regression controls. No production files or legacy sites are touched."""
import copy
from datetime import date
from io import BytesIO
import sqlite3

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from app import main
from app.city_recon.engine import reconcile
from app.city_recon.model import TARGETS, Project, Batch, sha
from app.city_recon.runner import from_batch, ordered
from app.config import SCAN_TARGETS
from app.db import Database, utc_now
from app.domain import PolicyRecord, PolicyListItem
from app.regional_coverage import select, mark_open
from app.repository import Repository
from app.rules import WorkdayCalendar, evaluate_record
from scripts.city_replay import project, article, mirrored, batch, specimen, capture
from tests.auth_helpers import bootstrap_users, authed_client_headers


def compute(p, b):
    obj = Project.model_validate(p)
    return reconcile(obj,from_batch(obj, Batch.model_validate(b)))


def primary(r):
    return next(x for x in r["rows"] if x["origin"] != "原发待核")


def test_frozen_plan_order_and_scope():
    scope = Project.model_validate(project())
    pack = Batch.model_validate(batch(project()))
    order = []
    def read(stage, source):
        order.append((stage,source.key))
        return next((c for c in getattr(pack,stage) if c.source==source.key),None)
    values = ordered(scope,pack,read)
    assert order == [(stage,key) for stage,group in
                     (("baseline",TARGETS["淮安市"]),("originals",["demo"]),("recheck",TARGETS["淮安市"]))
                     for key in group]
    r = reconcile(scope,values)
    assert len(r["rows"]) == r["due"] == r["counts"]["确认未同步"] == 1
    assert r["rows"][0]["issue"]=="区级文件未同步市平台"
    assert r["rows"][0]["queries"][0]=="演政发〔2025〕1号"
    assert not r["gaps"]


@pytest.mark.parametrize("change", [
    "captcha","blocked","robots","cache","unknown","total","tail","duplicate","duplicate-page",
    "failed-parse","wrong-channel","stale","incomplete","truncated","same-task","same-request",
    "missing-phase","catalog","http","source-order","missing-origin-proof","narrow","delta","lookup","future-source",
    "shell","endpoint","unmapped","cut","late-page","same-time","expired","stale-day"])
def test_absence_is_not_empty_search(change):
    p=project()
    b=batch(p)
    a,c=b["baseline"][-1], b["recheck"][-1]
    pg=c["pages"][0]
    if change=="captcha": c["access"]="captcha"
    elif change=="blocked": c["access"]="blocked"
    elif change=="robots": c["robots"]="denied"
    elif change=="unknown": c["robots"]="unknown"
    elif change=="cache": c["cached"]=True
    elif change=="total": c["declared"]=100
    elif change=="tail": pg["last"]=False
    elif change=="duplicate": pg["rows"]=[mirrored(article(2))]*2
    elif change=="duplicate-page": c["pages"].append(copy.deepcopy(pg))
    elif change=="failed-parse": pg["parsed"]=False
    elif change=="wrong-channel": c["channel"]="bm"
    elif change=="stale": a["pages"][0]["fetched"]="2025-11-30T11:00:00+08:00"
    elif change=="incomplete": b["baseline"].pop(0)
    elif change=="truncated": pg["truncated"]=True
    elif change=="same-task": c["receipt"]=a["receipt"]
    elif change=="same-request": pg["request_id"]=a["pages"][0]["request_id"]
    elif change=="missing-phase": b["recheck"]=[]
    elif change=="catalog": pg.pop("listing")
    elif change=="http": pg["http"]=403
    elif change=="source-order": b["originals"][0]["observed"]="2026-01-02T17:00:00+08:00"
    elif change=="missing-origin-proof": b["originals"][0]["pages"][0]["listing"]=[]
    elif change=="narrow": c["query"]="发布期"
    elif change=="delta": b["mode"]="incremental"
    elif change=="lookup": c["mode"]="sample"
    elif change=="future-source": b["originals"][0]["pages"][0]["rows"][0]["published"]="2027-01-01T12:00:00+08:00"
    elif change=="shell": c["pages"]=[]
    elif change=="endpoint": pg["request_url"]="https://www.huaian.gov.cn/wrong/"
    elif change=="unmapped": pg["rows"]=[dict(id="invalid",title="质量强市")]
    elif change=="cut": pg["response_sha"]=None
    elif change=="late-page": pg["fetched"]="2026-01-02T20:00:00+08:00"
    elif change=="same-time": pg["fetched"]=a["pages"][0]["fetched"]
    elif change=="expired": b["cutoff"]="2026-08-01T00:00:00+08:00"
    elif change=="stale-day": p["freshness_seconds"]=60
    result=compute(p,b)
    assert not any(r["issue"] or r["may_close"] for r in result["rows"])
    assert primary(result)["status"] in {"未核验","待核实"}


@pytest.mark.parametrize("case",["unsigned","missing-agency","number-in-body","missing-number","no-version",
                               "attachment","conflict","wrong-basis","joint","repost","provincial",
                               "news","authored","delay","unset","closure","citation","missed-redirect",
                               "similar","version","title-only","report","excluded","approval","prior-release",
                               "gov-copy","new-local-obligation","invalid-agency","unknown","broken-link"])
def test_never_force_false_match_or_miss(case):
    p,a=project(),article()
    city=[]
    if case=="unsigned": a["text"]="请执行。"
    elif case=="missing-agency": a.pop("issuer")
    elif case=="number-in-body": a["number"]="根据演政发〔2025〕1号"
    elif case=="missing-number": a["number"]=None
    elif case=="no-version": a.pop("version")
    elif case=="attachment": a["main_file"]=a["url"]+".docx"
    elif case=="conflict": city=[dict(mirrored(a),text=a["text"].replace("认真","严格"))]
    elif case=="wrong-basis": a["category"]="未知"
    elif case=="joint": a["coissuers"]=["演练区民政局"]
    elif case=="repost": a["role"]="转载"
    elif case=="provincial": p["sources"].append(dict(p["sources"][0],key="province",role="province"));a["role"]="省库"
    elif case=="news": a["category"]="新闻"
    elif case=="authored": a["authored"]="2025-12-20"
    elif case=="delay": p["review_after"]="2026-02-01T00:00:00+08:00"
    elif case=="unset": p["review_after"]=None
    elif case=="closure": a["repealed"]="2025-12-30"
    elif case=="citation": a["text"]="现就有关事项通知如下。\\n引用原文：\n"+a["text"]
    elif case=="missed-redirect": city=[dict(mirrored(a,external=True),final_url=a["url"]+"?other")]
    elif case=="similar": city=[dict(mirrored(article(2)),title=a["title"]+"（试行）")]
    elif case=="version": city=[dict(mirrored(a),version="old")]
    elif case=="title-only": city=[dict(mirrored(a),text=a["title"])]
    elif case=="report": a["title"]="区政府信息公开工作年度报告"
    elif case=="excluded": p["agencies"][0]["in_scope"]=False
    elif case=="approval": p["approval"]=None
    elif case=="prior-release": p["publication_from"]="2025-12-30T00:00:00+08:00"
    elif case=="gov-copy": a["role"]="收录"
    elif case=="new-local-obligation": a.update(category="转发并新增执行条款",parent_number="演政发〔2022〕2号")
    elif case=="invalid-agency": a["issuer"]="演练区政府网站"
    elif case=="unknown": a["category"]="待定"
    elif case=="broken-link": city=[dict(mirrored(a),http=410)]
    res=compute(p,batch(p,[a],city))
    assert not any(r["issue"] or r["may_close"] for r in res["rows"])
    state=res["rows"][0]["status"]
    if case=="delay": assert state=="等待同步"
    if case in ("unset","approval"): assert state=="待确认项目时点"
    if case in ("repost","news","excluded","prior-release"): assert state=="排除"


@pytest.mark.parametrize("city",TARGETS)
def test_ordered_miss_copies_then_fix(city):
    p,first,later=specimen(city)
    r=compute(p,first)
    assert r["counts"]["已收录"]==2
    assert r["counts"]["未核验"]==r["counts"]["确认未同步"]==r["counts"]["排除"]==1
    assert r["uncovered"]==["演练区教育局"]
    assert r["due"]==3 and len(r["rows"])==5
    pending=next(row for row in r["rows"] if row["issue"])
    correction=compute(p,later)
    after=next(row for row in correction["rows"] if row["key"]==pending["key"])
    assert after["status"]=="已收录" and after["may_close"]


def test_no_number_file_exact_form_external_late_classification():
    p,a=project(),article()
    body=a["text"].split("\n",1)[1]
    a.update(number=None,no_number=True,text=body)
    x=mirrored(a,external=True)
    row=primary(compute(p,batch(p,[a],[x])))
    assert row["status"]=="已收录" and row["may_close"]
    p["allow_external"]=False
    assert primary(compute(p,batch(p,[a],[x])))["status"]=="收录形式不符"
    first=batch(p,[a])
    first["recheck"][0]=capture(p,"huaian_government",3,[mirrored(a)])
    assert primary(compute(p,first))["status"]=="栏目错放"
    first["recheck"][-1]=capture(p,p["target"],3,[mirrored(a)])
    row=primary(compute(p,first))
    assert row["status"]=="已收录" and not row["may_close"]


def test_unique_origin_multiple_pages_number_normalization():
    p,a=project(),article()
    second=dict(a,id="rec2",url=a["url"]+"?reprint")
    row,=compute(p,batch(p,[a,second]))["rows"]
    assert row["issue"] and len(row["pages"])==2
    x=mirrored(a)
    x["number"]="演政发[2025]01号"
    row,=compute(p,batch(p,[a,second],[x]))["rows"]
    assert row["status"]=="已收录" and len(row["pages"])==4
    x["number"]="演政办发〔2025〕1号"
    assert primary(compute(p,batch(p,[a],[x])))["status"]=="待核实"


def test_republication_not_local_and_territories_never_merge():
    p,a=project(),article()
    p["agencies"].append(dict(key="city",tier="市级",kind="政府及办公室",name="淮安市人民政府",
                              territory="淮安市",in_scope=False,basis="市级转载"))
    a.update(role="转载",issuer="淮安市人民政府",authored="2022-12-30",published="2024-02-20T14:00:00+08:00",
             text="淮政规〔2022〕12号\n请各地遵照执行。\n淮安市人民政府\n2022年12月30日",number="淮政规〔2022〕12号")
    row,=compute(p,batch(p,[a]))["rows"]
    assert row["status"]=="排除" and row["tier"]=="市级" and row["origin"]=="原发待核"
    b=article()
    x=dict(mirrored(b),issuer=a["issuer"],text=b["text"].replace("演练区","淮安市"))
    rows=compute(p,batch(p,[b],[x]))["rows"]
    assert len(rows)==2 and {r["status"] for r in rows}=={"待核实","反向核查"}


def test_joint_issuer_and_authoritative_old_version():
    p,a=project(),article()
    p["agencies"].append(dict(key="dept",name="演练市民政局",tier="市级",kind="部门",
                              territory="演练市",in_scope=False,basis="联合"))
    a.update(text=a["text"].replace("演练区人民政府","演练市民政局\n演练区人民政府"),
             coissuers=["演练市民政局"],lead_proof="演练区人民政府牵头，以本件联合印发说明为准")
    row=primary(compute(p,batch(p,[a])))
    assert row["tier"]=="区县级" and row["joint"][0]["tier"]=="市级"
    x=mirrored(a)
    a.update(version="v2",supersedes="v1",disposition="演练第2号更正决定",text=a["text"].replace("认真","严格"))
    assert primary(compute(p,batch(p,[a],[x])))["status"]=="版本未同步"


def test_attachment_only_needs_matching_content_and_alias_binding():
    p,a=project(),article()
    p["agencies"][0]["aliases"]=["旧名区人民政府"]
    a.update(issuer="旧名区人民政府", main_file=a["url"]+".pdf",main_sha=sha("file"),
             main_text=a["title"]+"\n"+a["text"].replace("演练区","旧名区"),text="详见附件。",
             links=[dict(kind="附件",url=a["url"]+".pdf",digest=sha("file"),http=200)])
    assert primary(compute(p,batch(p,[a])))["issue"]
    a["links"][0]["digest"]=sha("other")
    assert not primary(compute(p,batch(p,[a])))["issue"]


BASE="/api/city-recon"


@pytest.fixture
def setup(tmp_path, monkeypatch):
    loc=tmp_path/"local.db"
    db=Database(loc);db.initialize();db.initialize()
    monkeypatch.setattr(main.app.state,"db",db,raising=False)
    monkeypatch.setattr(main,"db",db)
    monkeypatch.setenv("POLICY_CITY_RECON","1")
    monkeypatch.delenv("POLICY_CITY_PROJECTS",raising=False)
    specs=bootstrap_users(db)
    def signed(role):
        c=TestClient(main.app)
        c.headers.update(authed_client_headers(c,role,specs[role]["password"]))
        return c
    return db,signed


def submit(client,b):
    r=client.post(BASE+"/batches",json=b)
    assert r.status_code==200, r.text
    return r.json()


def sign(c, r, *, expected=200):
    res=c.post(BASE+f"/batches/{r['id']}/sign",json=dict(digest=r["digest"],decision="accept",note="人工核签演练"))
    assert res.status_code==expected,res.text


def export(c,num,scope):
    response=c.get(BASE+f"/batches/{num}/export?scope={scope}")
    assert response.status_code==200,response.text[:100]
    assert "no-store" in response.headers["cache-control"]
    book=load_workbook(BytesIO(response.content))
    assert all(cell.data_type not in {"f","e"} for sheet in book for row in sheet for cell in row)
    return {ws.title:list(ws.values) for ws in book}


@pytest.mark.real_auth
def test_rbac_two_signoff_http_restart_export_and_cases(setup, monkeypatch):
    db,auth=setup
    admin,operator,viewer,reviewer=map(auth,["admin","operator","viewer","reviewer"])
    p,a=project(),dict(article(),title="=离线演练")
    assert TestClient(main.app).get(BASE).status_code==401
    assert viewer.post(BASE+"/projects",json=p).status_code==403
    assert operator.post(BASE+"/projects",json=p).status_code==403
    assert admin.post(BASE+"/projects",json=dict(p,purpose="项目核查")).status_code==403
    assert admin.post(BASE+"/projects",json=p,headers={"X-CSRF-Token":"bad"}).status_code==403
    assert admin.post(BASE+"/projects",json=p).status_code==200
    assert admin.post(BASE+"/projects",json=p).status_code==409
    assert "city-recon" in {n["key"] for n in viewer.get("/api/nav-items").json()}
    b=batch(p,[a])
    result=submit(admin,b)
    path=BASE+"/batches/1"
    assert admin.get(path+"/export?scope=formal").status_code==409
    assert not viewer.get(path).json()["rows"][0]["issue"]
    sign(admin,result,expected=403)
    sign(viewer,result,expected=403)
    sign(reviewer,result)
    sign(reviewer,result,expected=409)
    signed=viewer.get(path).json()
    assert signed["counts"]["确认未同步"]==1
    assert len(viewer.get(path+"/receipts").json()["capture"]["baseline"])==3
    formal=export(viewer,1,"formal")
    all_sheets=export(viewer,1,"all")
    assert len(formal["客户正式问题"])==2 and len(formal)==2
    assert all(formal[k]==all_sheets[k] for k in formal)
    key=signed["rows"][0]["key"]
    note={"key":key,"kind":"报送凭证","note":"演练留存编号，非客户内容"}
    assert operator.post(path+"/events",json=note).status_code==403
    assert reviewer.post(path+"/events",json=note).status_code==200
    assert reviewer.post(path+"/events",json=dict(note,kind="直接销号")).status_code==422
    again=submit(operator,batch(p,[a],shift=1))
    sign(reviewer,again)
    partial=batch(p,[a],[mirrored(a)],shift=2)
    partial["recheck"][-1]["pages"][0]["http"]=403
    sign(reviewer,submit(operator,partial))
    case,=viewer.get(BASE).json()["cases"]
    assert case["status"]=="open"
    for i in (3,4):
        sign(reviewer,submit(operator,batch(p,[a],[mirrored(a)],shift=i)))
    case,=viewer.get(BASE).json()["cases"]
    assert case["status"]=="closed" and case["first_batch"]==1
    history=viewer.get(BASE+"/cases/"+key).json()
    assert [h["kind"] for h in history].count("同版补收销号")==1
    assert len(history)==6
    # New connection, no service cache; even tamper attempts cannot change frozen history.
    with db.connect() as c,pytest.raises(sqlite3.IntegrityError):
        c.execute("UPDATE city_batches SET body='{}' WHERE id=1")
    new=Database(db.path); new.initialize()
    monkeypatch.setattr(main.app.state,"db",new)
    assert export(viewer,1,"formal")==formal
    assert "演练留存编号" not in str(formal)
    assert viewer.get(path).json()==signed
    monkeypatch.delenv("POLICY_CITY_RECON")
    assert viewer.get(path).status_code==404
    assert "city-recon" not in {n["key"] for n in viewer.get("/api/nav-items").json()}


@pytest.mark.real_auth
def test_legacy_snapshot_is_read_only_not_absence_proof(setup):
    db,auth=setup
    c=auth("admin")
    p=project("宿迁市")
    assert c.post(BASE+"/projects",json=p).status_code==200
    src=SCAN_TARGETS["suqian_zcwj"]
    job=db.create_job([src.label],"full",{})
    repo=Repository(db)
    doc=PolicyRecord(src.district,"归档线索","https://www.suqian.gov.cn/zcwjk/zcwj/r42.html",
                     source_site=src.label,body_text="仅历史原件。",published_date=date(2025,12,30))
    item=PolicyListItem(src.district,1,0,doc.title,doc.url,source_site=src.label,source_key=src.key)
    select(db,job,src,item)
    did=repo.save_record(job,doc,evaluate_record(doc,[],WorkdayCalendar()))
    mark_open(db,job,src,item,did)
    repo.record_scan_item(job,item,detail_status="checked_complete",document_id=did,header_detected=True)
    db.update_job(job,status="completed",coverage_status="complete",completion_kind="full",finished_at=utc_now())
    b=batch(p);b.update(prior_job=job,baseline=[],cutoff=utc_now())
    submit(c,b)
    report=c.get(BASE+"/batches/1").json()
    assert report["legacy"][0]["archived"]==1
    assert not any(row["issue"] for row in report["rows"])
    assert "归档线索" in str(report["facts"])
    with db.connect() as con:
        assert con.execute("SELECT COUNT(*) FROM scan_jobs").fetchone()[0]==1
        con.execute("UPDATE policy_documents SET title='非归档标题'")
    assert c.get(BASE+"/batches/1").json()==report


@pytest.mark.real_auth
def test_two_city_rehearsal_and_closure_in_one_workspace(setup):
    db,auth=setup
    admin,operator,review=map(auth,["admin","operator","reviewer"])
    for pid,city in enumerate(TARGETS,1):
        p,first,second=specimen(city,pid)
        assert admin.post(BASE+"/projects",json=p).status_code==200
        for packet,expected in ((first,1),(second,0)):
            result=submit(operator,packet)
            sign(review,result)
            for scope in ("formal","all"):
                book=export(review,result["id"],scope)
                assert len(book["客户正式问题"])==expected+1
    with db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM city_cases WHERE status='closed'").fetchone()[0]==2
