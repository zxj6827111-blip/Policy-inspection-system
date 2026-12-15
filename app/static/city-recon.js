// Distinct from the legacy Shanghai dual-channel match view. Never offer a direct "close" toggle.
async function renderCityReconciliation(selected = null) {
  const root = '/api/city-recon';
  const task = beginGenericRequest(), req = {signal: task.controller.signal};
  const active = () => task.serial === genericRequestSerial && currentNav === 'city-recon' && authState === 'authenticated';
  const host = $('#generic-body'), e = escapeHtml;
  const allowed = cap => (currentUser?.capabilities || []).includes(cap);
  const options = items => items.map(([id,name]) => `<option value="${e(id)}">${e(name)}</option>`).join('');
  const post = (url,body) => api(root+url,{...req,method:'POST',body:JSON.stringify(body)});
  const hint = message => { if(active()) toast(message); };
  const link = (url,title) => safeUrl(url) === '#' ? e(title) :
    `<a target="_blank" rel="noopener noreferrer" href="${safeUrl(url)}">${e(title)}</a>`;
  prepareGenericPage('市库同步核查','按发文机关归组，不按网站归组。目录核查与原作业的内容检查分列。','city-recon');
  try {
    const data = await api(root, req);
    if (!active()) return;
    const projects = data.projects.map(p => [p.id,`#${p.id} ${p.city} · ${p.version} · ${p.purpose}`]);
    const stages = {baseline:'① 市库底表',originals:'② 原站独立取证',recheck:'③ 市库补核'};
    const decision = {accept:'已签收',reject:'已退回'};
    const runs = data.batches.map(b=>[b.id,`#${b.id} ${b.city} ${b.purpose} · ${b.version} · ${decision[b.decision] || '待核签'} · ${fmtTime(b.cutoff)}`]);
    const runId = Number(selected || runs[0]?.[0]);
    const open = data.cases.filter(c=>c.status==='open');
    host.innerHTML = `<div class="cr">
      <div class="card panel-pad">
        <div class="cr-actions"><label>历史批次 <select id="cr-batch">${options(runs)}</select></label>
        <span>独立台账 · 未销号 ${open.length} / 全部 ${data.cases.length}（含演练）</span></div>
        <details><summary>跨批问题与办理进度</summary>${data.cases.map(c=>`
           <p><button class="btn btn-sm" data-cr-run="${Number(c.latest_batch)}">${c.status==='open'?'待处理':'已销号'} · #${Number(c.latest_batch)}</button>
           ${e(c.purpose)} · ${e(c.city)} · ${e(c.issuer)} · ${e(c.caption)} · 首次发现 ${e(fmtTime(c.opened))}</p>`).join('')||'暂无已签问题'}</details>
        <details><summary>来源清册 · 候选未必覆盖</summary>${Object.entries(data.registry).map(([city,entries])=>
           '<h4>'+e(city)+'</h4>'+entries.map(s=>`<p>${link(s.url,s.name)} · ${e(s.status||s.basis)}</p>`).join('')).join('')}</details>
        ${allowed('users:admin') || allowed('jobs:write')?`<details ${!runs.length?'open':''}><summary>新建核查或补收复验</summary>
        <p>先冻结标准，再载入隔离采集器形成的三段证据包，最后由另一账号核签。不会启动网络访问。</p>
        ${allowed('users:admin')?`<div class="cr-actions"><label>① 项目标准 JSON <input type="file" id="cr-project" accept=".json"></label>
          <button id="cr-freeze" class="btn btn-sm">冻结新版本</button></div>`:''}
        ${allowed('jobs:write')&&projects.length?`<div class="cr-actions"><label>② 已冻结范围 <select id="cr-config">${options(projects)}</select></label>
          <button class="btn btn-sm" id="cr-show">查看范围</button></div><pre id="cr-spec" hidden></pre>
          <div class="cr-actions"><label>三阶段证据包 JSON <input id="cr-file" type="file" accept=".json"></label>
          <button id="cr-create" class="btn btn-primary btn-sm">核对并封存新批次</button></div>
          <details><summary>或从 R4.2 已归档任务取线索</summary>
          <p>仅引用历史选样，不证明全量或缺件。淮安独立原站须另用证据包。</p>
          <div class="cr-actions">${Object.entries(stages).map(([k,l])=>`<label>${e(l)} <input type="number" min="1" id="cr-${k}" placeholder="作业编号"></label>`).join('')}
          <button id="cr-history" class="btn btn-sm">只读引用</button></div></details>`:''}
        </details>`:''}</div><div id="cr-view" aria-live="polite">${runId?'正在读取本批证据…':'尚无冻结批次。'}</div></div>`;
    const batchSelect=$('#cr-batch');
    batchSelect.value=String(runId);
    batchSelect.onchange=()=>renderCityReconciliation(batchSelect.value);
    host.querySelectorAll('[data-cr-run]').forEach(btn=>{btn.onclick=()=>renderCityReconciliation(btn.dataset.crRun);});
    const bind=(selector,fn)=>{
      const btn=$(selector);
      if(btn) btn.onclick=async()=>{ btn.disabled=true; try{await fn();}catch(ex){hint(ex.message);}finally{btn.disabled=false;} };
    };
    const file=async selector=>{
      const f=$(selector).files[0];
      if(!f) throw Error('请先选择 JSON 文件');
      const obj=JSON.parse(await f.text());
      if(!active()) throw Error('页面已切换');
      return obj;
    };
    bind('#cr-freeze',async()=>{
      const res=await post('/projects',await file('#cr-project'));
      hint('已冻结项目 #'+res.project_id); if(active()) await renderCityReconciliation();
    });
    bind('#cr-show',async()=>{
      const spec=await api(root+'/projects/'+Number($('#cr-config').value),req);
      if(active()){ $('#cr-spec').hidden=false; $('#cr-spec').textContent=JSON.stringify(spec.project,null,2); }
    });
    const submit=async pack=>{
      const pid=Number($('#cr-config').value);
      if(pack.project_id && pid!==pack.project_id) throw Error('证据包与所选项目编号不符');
      const frozen=data.projects.find(p=>p.id===pid);
      const result=await post('/batches',{...pack,project_id:pid,standard_digest:pack.standard_digest||frozen.digest});
      if(active()) await renderCityReconciliation(result.id);
    };
    bind('#cr-create',async()=>submit(await file('#cr-file')));
    bind('#cr-history',()=>submit({baseline:[],originals:[],recheck:[],cutoff:new Date().toISOString(),
      prior_job:Number($('#cr-baseline').value)||null,origin_job:Number($('#cr-originals').value)||null,
      followup_job:Number($('#cr-recheck').value)||null}));
    if(!runId) return;
    const base='/batches/'+runId;
    const report=await api(root+base,req);
    if(!active()) return;
    const p=report.project, signed=report.decision?.decision==='accept';
    const status=report.decision ? decision[report.decision.decision] : '待独立核签';
    const filters={tier:'发文层级',kind:'机关类型',territory:'属地',issuer:'主办机关',joint:'联合发文',category:'文种',roles:'页面角色',status:'市库状态'};
    const values=(r,k)=>k==='joint'?[r.joint.length?'联合':'单独或未核']:k==='roles'?r.roles:[r[k]||'待确认'];
    $('#cr-view').innerHTML=`<div class="card panel-pad">
      <div class="cr-actions"><h3>${e(p.city)} · ${e(p.purpose==='演练'?'仅供演练，非真实结论':p.purpose)} · ${e(status)}</h3>
      ${signed?['formal','all'].map(scope=>`<a class="btn btn-sm job-export" href="${root+base}/export?scope=${scope}">${scope==='formal'?'下载正式问题':'下载完整底稿'} Excel</a>`).join(''):''}</div>
      <p>${e(p.reference)} · ${e(p.version)} / ${e(p.roster_version)} · 观察时点 ${e(p.review_after||'未定')} · 核验截止 ${e(fmtTime(report.cutoff))}</p>
      <p>${e(report.scope_note)} 未覆盖机关 ${report.uncovered.length} 个：${e(report.uncovered.join('、')||'本名册未见缺口')}。</p>
      <div class="cr-stats"><span>应核 <b>${report.due}</b></span>${Object.entries(report.counts).map(([s,n])=>`<span>${e(s)} <b>${n}</b></span>`).join('')}</div>
      <details><summary>上批对照 · 本批未见 ${report.absent_since.length} 件（不推定撤下或销号）</summary>
        ${report.absent_since.map(r=>'<p>'+link(r.url,r.title)+'</p>').join('') || '无待追溯记录'}</details>
      <details><summary>三阶段取证 · 不完整目录 ${report.coverage.filter(s=>!s.complete).length} 处 · 批次限制 ${report.gaps.length} 条</summary>
        ${report.coverage.map(s=>`<p><b>${e(stages[s.stage])}</b> · ${link(s.url,s.name)} 归档 ${s.unique}/${e(s.declared??'未知')} 行，${s.pages} 页 · ${e(s.observed)}<br>
        ${e(s.reasons.join('；')||'目录证据完整')}<br><small>${e(s.query)} · ${e(s.receipt)} · ${e(s.digest)}</small></p>`).join('')}
        <p>${e(report.gaps.join('；'))}</p><p>批次摘要 ${e(report.digest)} · 提交人 ${e(report.submitted)}</p>
        <button class="btn btn-sm" id="cr-read">核验各页回执与发文范围</button><pre id="cr-receipts" hidden></pre>
      </details>
      ${report.legacy.map(item=>`<p>R4.2 #${item.job} 原任务 · 绑定 ${item.archived} 件，历史已核问题 ${item.issues.length} 条，不计作同步问题。</p>`).join('')}
      ${!report.decision&&allowed('review:write')&&report.submitted!==currentUser.username?`<details><summary>独立核签</summary>
        <p>须核过项目范围、目录原始回执及独立性。签收不等于宣布全市覆盖。退回后请新建批次。</p>
        <div class="cr-actions"><select id="cr-decision"><option value="reject">退回补证</option><option value="accept">核签本批</option></select>
        <input id="cr-note" placeholder="核签依据（必填）" maxlength="500"><button class="btn btn-primary btn-sm" id="cr-sign">提交核签</button></div></details>`:''}
      </div><div class="card panel-pad"><div class="cr-actions" id="cr-filter">${Object.entries(filters).map(([k,l])=>
        `<label>${e(l)} <select data-field="${k}"><option value="">全部</option>${options([...new Set(report.rows.flatMap(r=>values(r,k)))].map(v=>[v,v]))}</select></label>`).join('')}</div>
      <div id="cr-list"></div><div id="cr-detail"></div></div>`;
    bind('#cr-read',async()=>{
      const receipts=await api(root+base+'/receipts',req);
      if(active()){ $('#cr-receipts').hidden=false; $('#cr-receipts').textContent=JSON.stringify({project:p,...receipts},null,2); }
    });
    bind('#cr-sign',async()=>{
      if(!$('#cr-note').value.trim()) throw Error('请填写核签依据');
      await post(base+'/sign',{decision:$('#cr-decision').value,digest:report.digest,note:$('#cr-note').value});
      if(active()) await renderCityReconciliation(runId);
    });
    let detailId = 0;
    const evidence=f=>{
      const a=f.entry;
      return `<article><b>${e(a.role)} · ${e(f.source_name)}</b>
        <p>${link(a.url,a.title)} ${a.final_url?link(a.final_url,'跳转后页面'):''}</p>
        <p>${e(f.name)} ${e(a.number)} · 成文 ${e(a.authored)} · 登记公开 ${e(a.published)} · 取证 ${e(f.seen)} · 回执 ${e(f.receipt_time)}</p>
        <p>原页日期 ${e((f.raw_dates||[]).join(" / "))} ${e(f.publication_problem||"")}</p>
        <p>${e(f.missing || f.conflict || '身份资料一致')} · ${e(f.receipt)} · 第 ${f.page} 页第 ${f.position+1} 行</p>
        <details><summary>原件、附件、解读与时效证据</summary><pre>${e(a.main_file?a.main_text:a.text)}</pre>
        ${f.checks.map(c=>`<p>${e(c.label)} · ${e(c.status)} · ${e(c.evidence)}<br>${e(c.advice)}</p>`).join('')}
        <small>原件摘要 ${e(a.detail_sha)}</small></details></article>`;
    };
    async function show(r) {
      const seq=++detailId;
      const box=$('#cr-detail'), facts=r.pages.map(j=>report.facts[j]);
      box.innerHTML=`<h3>${e(r.issue||r.status)} · ${e(r.title)}</h3><p>${e(r.reason)}</p>
        <p>${r.issue?e(r.advice):''} 联合机关：${e(r.joint.map(a=>a.name+'（'+a.tier+'）').join('、')||'无已核联合方')}</p>
        <div class="cr-columns">${[false,true].map(city=>`<div><h4>${city?'市库条目':'原发、转载与旁证'}</h4>
        ${facts.filter(f=>(f.source_role==='aggregate')===city).map(evidence).join('')||'本批未取得同版页面'}</div>`).join('')}</div>
        <details><summary>交叉检索与候选差异（${r.candidates.length}）</summary><p>${e(r.queries.join('、'))}</p>
        ${r.candidates.map(n=>evidence(report.facts[n])).join('')}</details><div id="cr-events"></div>`;
      box.scrollIntoView({block:'start'});
      if(!data.cases.some(c=>c.duty===r.key)) return;
      const events=await api(root+'/cases/'+r.key,req);
      if(!active()||seq!==detailId) return;
      $('#cr-events').innerHTML=`<h4>事项进度（跨批，不改写本批）</h4>${events.map(x=>`<p>#${x.batch_id} · ${e(x.kind)} · ${e(x.note)} · ${e(x.actor)} · ${e(fmtTime(x.created))}</p>`).join('')}
        ${signed&&allowed('review:write')?`<div class="cr-actions"><select id="cr-kind"><option>报送凭证</option><option>异议</option><option>复验线索</option></select>
        <input id="cr-entry" maxlength="500" placeholder="回执编号、异议或市库网址"><button class="btn btn-sm" id="cr-add">登记</button></div>
        <p>登记不销号。复验请在顶部新建批次，核准同一版本已补收后方能销号。</p>`:''}`;
      bind('#cr-add',async()=>{
        if(!$('#cr-entry').value.trim()) throw Error('请填写内容');
        await post(base+'/events',{key:r.key,kind:$('#cr-kind').value,note:$('#cr-entry').value});
        if(active()&&seq===detailId) await show(r);
      });
    }
    function list(page=0) {
      detailId++;
      $('#cr-detail').innerHTML='';
      const tests=[...host.querySelectorAll('#cr-filter select')].filter(s=>s.value);
      const rows=report.rows.filter(r=>tests.every(s=>values(r,s.dataset.field).includes(s.value)));
      const part=rows.slice(page*25,(page+1)*25);
      $('#cr-list').innerHTML=`<div class="table-wrap"><table class="mini"><thead><tr>
        <th>发文层级</th><th>主办机关</th><th>本件标题及文号</th><th>原发渠道</th><th>市库状态</th><th>批次截止 / 目录复核</th><th>证据</th></tr></thead>
        <tbody>${part.map((r,i)=>`<tr><td>${e(r.tier)}</td><td>${e(r.issuer)}</td><td>${e(r.title)}<br><small>${e(r.number)} · ${e(r.version)} · ${e(r.priority)}</small></td>
        <td>${e(r.origin)}</td><td><strong>${e(r.issue||r.status)}</strong></td><td>${e(fmtTime(r.seen))}<br>${e(r.target_observed||"未核")}</td>
        <td><button class="btn btn-sm" data-cr-detail="${i}">对照</button></td></tr>`).join('')}</tbody></table></div>
        <div class="cr-actions"><span>筛选 ${rows.length} 条 · 第 ${page+1} 页</span><button id="cr-prev" class="btn btn-sm" ${!page?'disabled':''}>上一页</button>
        <button id="cr-next" class="btn btn-sm" ${(page+1)*25>=rows.length?'disabled':''}>下一页</button></div>`;
      $('#cr-prev').onclick=()=>list(page-1); $('#cr-next').onclick=()=>list(page+1);
      host.querySelectorAll('[data-cr-detail]').forEach(btn=>{btn.onclick=()=>show(part[btn.dataset.crDetail]).catch(ex=>hint(ex.message));});
    }
    $('#cr-filter').onchange=()=>list(); list();
  } catch (error) {
    if(active()) host.textContent='市库对账未加载：'+error.message;
  }
}
