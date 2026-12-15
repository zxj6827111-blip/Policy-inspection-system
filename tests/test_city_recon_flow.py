"""Controlled normalized collection and isolated local UI. There are no external requests."""
import copy
import secrets
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import sync_playwright

from app import main
from app.city_recon.model import Project, dump
from app.city_recon.intake import RawPage, Transcript, collect_signed
from app.city_recon.runner import parse_directory
from scripts.city_replay import article, batch, mirrored, project, specimen
from tests.test_city_recon import BASE, setup, sign, submit, export, compute, primary


def _raw_packet(p, city):
    entry=article()
    entry["title"]="关于制定春季种植方案的通知"
    other=mirrored(article(10),city)
    other["title"]="电子证照管理办法"
    b=batch(p,[entry],[other])
    for stage in ("baseline","originals","recheck"):
        for cap in b[stage]:
            page=cap["pages"][0]
            if stage=="originals":
                payload={"source":cap["source"],"items":page["listing"],"page":1,"pages":1,"total":1}
                raw=dump(payload)
            elif city=="淮安市":
                if cap["source"]!=p["target"]:
                    doc=mirrored(article(3 if cap["source"]=="huaian_government" else 4),city)
                    doc["title"]="关于办理委托事项的批复"
                    page["rows"]=[doc]
                    cap["declared"]=1
                item=page["rows"][0]
                raw=dump({"value":{"total":1,"list":[dict(title=item["title"],path=item["url"],id="001")]}})
            else:
                raw="handleZcsdList("+dump([dict(TITLE=other["title"],MANUSCRIPT_METADATA_ID="001",
                    CHANNEL_ID="ea5a76d7d10b413e877769583af8ba3f",URL="202512/001.shtml")])+");"
            listing, _, _=parse_directory(cap["source"],raw,1)
            doc=page["rows"][0]
            doc.update(id=listing[0].id, url=listing[0].url, detail_sha=None)
            doc["raw_html"]=(f'<meta name="ArticleTitle" content="{doc["title"]}">'
                             f'<meta name="PubDate" content="{doc["published"]}">'
                             f'<div id="zoom">{doc["text"]}</div>')
            page.update(raw_directory=raw,response_sha=None,listing=None)
    return b


@pytest.mark.real_auth
@pytest.mark.parametrize("city",["淮安市","宿迁市"])
def test_signed_project_collectors_require_scope_and_separate_reviewer(city,setup,monkeypatch):
    db,auth=setup
    admin=auth("admin");operator=auth("operator");review=auth("reviewer")
    p=project(city);p["purpose"]="项目核查"
    monkeypatch.setenv("POLICY_CITY_PROJECTS","1")
    key=secrets.token_hex(32)
    monkeypatch.setenv("POLICY_CITY_COLLECTOR_KEY",key)
    resp=admin.post(BASE+"/projects",json=p)
    assert resp.status_code==200
    data=_raw_packet(p,city)
    assert operator.post(BASE+"/batches",json=data).status_code==403
    order=[]
    class IsolatedSource:
        def collect(self,stage,source):
            order.append((stage,source.key))
            cap=next(c for c in data[stage] if c["source"]==source.key)
            pg=cap["pages"][0]
            page=RawPage(pg["request_id"],pg["request_url"],pg["fetched"],200,pg["raw_directory"],1,True)
            details={r["id"]:{k:v for k,v in r.items() if k not in {"title","id","url"}} for r in pg["rows"]}
            return Transcript(cap["receipt"],cap["observed"],cap["channel"],cap["mode"],cap["query"],
                              cap["robots"],cap["access"],cap["cached"],(page,),details)
    packet=collect_signed(Project.model_validate(p),1,data["cutoff"],IsolatedSource(),key.encode())
    assert order==[(stage,c["source"]) for stage in ("baseline","originals","recheck") for c in data[stage]]
    data=packet.model_dump(mode="json")
    forged=copy.deepcopy(data)
    forged["originals"][0]["pages"][0]["rows"][0]["title"]="新内容"
    assert operator.post(BASE+"/batches",json=forged).status_code==403
    res=submit(operator,data)
    sign(review,res)
    report=review.get(BASE+"/batches/1").json()
    assert report["counts"]["确认未同步"]==1,[(r["status"],r["reason"]) for r in report["rows"]]
    assert report["due"]==1
    assert data["operator_seal"] not in str(review.get(BASE+"/batches/1/receipts").json())
    assert len(export(review,1,"formal")["客户正式问题"])==2
    for bad in ("raw_directory","raw_html"):
        broken=copy.deepcopy(data)
        pg=broken["recheck"][-1]["pages"][0]
        if bad=="raw_directory":
            pg[bad]="[]"
        else:
            pg["rows"][0][bad]="<h1>空壳</h1>"
        assert not primary(compute(p,broken))["issue"]


def test_restricted_annual_drafts_and_missing_approval():
    p=project()
    for invalid in (dict(p,target="suqian_zcwj"),dict(p,target="huaian_government"),
                    dict(p,categories=["解读"]),dict(p,review_after="2025-01-01T00:00:00+08:00"),
                    dict(p,sources=[]),dict(p,publication_from="2025-01-01"),
                    dict(p,agencies=[p["agencies"][0]]*2)):
        with pytest.raises(ValueError):
            Project.model_validate(invalid)


@pytest.mark.real_auth
def test_city_offline_ui(setup,monkeypatch):
    """Serve static app/API requests in process, block all external navigation and service workers."""
    db, auth = setup
    monkeypatch.setattr(main,"manager",main.JobManager(db))
    p,a,_=specimen("淮安市")
    admin,operator,reviewer=map(auth,["admin","operator","reviewer"])
    assert admin.post(BASE+"/projects",json=p).status_code==200
    result=submit(operator,a)
    sign(reviewer,result)
    with sync_playwright() as pw:
        binary = next((b for b in (pw.chromium.executable_path,
              "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome") if Path(b).is_file()),None)
        if not binary:
            pytest.skip("local offline Chromium unavailable")
        browser=pw.chromium.launch(executable_path=binary,headless=True,
                args=["--disable-background-networking","--host-resolver-rules=MAP * ~NOTFOUND"])
        try:
            ctx=browser.new_context(offline=True,service_workers="block",accept_downloads=True)
            errors=[]
            def intercept(route):
                req=route.request
                target=urlsplit(req.url)
                if target.netloc!="localhost":
                    errors.append("blocked external request");route.abort();return
                path=target.path+("?"+target.query if target.query else "")
                response=reviewer.request(req.method,path,content=req.post_data_buffer,
                            headers={"Content-Type":"application/json"})
                route.fulfill(status=response.status_code,body=response.content,
                              headers={k:v for k,v in response.headers.items()
                                       if k in {"content-type","content-disposition","cache-control"}})
            ctx.route("**/*",intercept)
            tab=ctx.new_page()
            tab.on("pageerror",lambda e:errors.append(str(e)))
            tab.set_default_timeout(5000)
            tab.goto("http://localhost/")
            tab.locator('[data-nav="city-recon"]').wait_for(state="attached")
            tab.locator('details[data-group="quality"] summary').click()
            tab.locator('[data-nav="city-recon"]').click()
            tab.locator("#cr-list").wait_for()
            assert tab.locator('#cr-list tbody tr').count()==5
            tab.locator('select[data-field="status"]').select_option("确认未同步")
            assert tab.locator('#cr-list tbody tr').count()==1
            tab.locator('[data-cr-detail]').click()
            tab.locator('#cr-entry').wait_for()
            assert "原发、转载与旁证" in tab.locator("#cr-detail").inner_text()
            tab.fill("#cr-entry","隔离演练回执")
            tab.locator("#cr-add").click()
            tab.get_by_text("隔离演练回执",exact=False).first.wait_for()
            for scope in ("formal","all"):
                with tab.expect_download() as info:
                    tab.locator(f'#cr-view a[href$="scope={scope}"]').click()
                assert info.value.suggested_filename.endswith(scope+".xlsx")
            tab.locator("#generic-refresh").click()
            tab.locator('#cr-list').wait_for()
            tab.locator('[data-nav="reconciliation"]').click()
            tab.get_by_role("heading",name="双渠道对账").wait_for()
            assert not errors,errors
        finally:
            browser.close()
