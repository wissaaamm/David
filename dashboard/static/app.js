'use strict';
const $ = s => document.querySelector(s);
const page = $('#page');
const escapeHTML = value => String(value ?? '').replace(/[&<>"']/g, c => ({
  '&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'
})[c]);
const e = escapeHTML;
const fmt = value => Number(value).toLocaleString('en-US');
const stamp = value => new Date(value * 1000).toLocaleString();
const label = value => value.replaceAll('_', ' ').toLowerCase().replace(/^./, s => s.toUpperCase());
const paths = {
  overview:'M3 3h7v7H3z M14 3h7v7h-7z M3 14h7v7H3z M14 14h7v7h-7z',
  discovery:'M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0Z M16 8l-2.5 5.5L8 16l2.5-5.5Z',
  runs:'M3 12a9 9 0 1 0 3-6.7L3 8m0-5v5h5m4-1v5l3 2',
  patches:'M6 8a2.5 2.5 0 1 0 0-5 2.5 2.5 0 1 0 0 5v8m0 0a2.5 2.5 0 1 0 0 5 2.5 2.5 0 1 0 0-5M18 16V9q0-4-4-4h-2m3-3-3 3 3 3m3 8a2.5 2.5 0 1 0 0 5 2.5 2.5 0 1 0 0-5',
  settings:'M3 6h4m4 0h10M3 18h10m4 0h4M7 4h4v4H7zM13 16h4v4h-4z',
  models:'M12 2l10 5-10 5L2 7zM2 12l10 5 10-5M2 17l10 5 10-5',
  automation:'M14 2 4 14h7l-1 8 10-12h-7Z',
  budget:'M3 18a10 10 0 1 1 18 0M12 14l5-6M4 11h2m12 0h2M12 4v2',
  play:'M6 3v18l14-9Z', preview:'M2 12Q12-4 22 12 12 28 2 12ZM15 12a3 3 0 1 1-6 0 3 3 0 1 1 6 0',
  check:'M4 12l5 5L20 6', arrow:'M5 12h14m-6-6 6 6-6 6',
  refresh:'M20 10a8 8 0 1 0-1 7M20 4v6h-6', down:'M6 9l6 6 6-6',
};
const icon = name => `<svg aria-hidden="true" viewBox="0 0 24 24"><path d="${paths[name]}"/></svg>`;
const views = ['overview','discovery','runs','patches','settings'];
let state, view, editing, requestId = 0, catalogId = 0;
const limits = {max_attempts:['Engineering attempts',3], max_calls:['Model sessions',12],
  max_tokens:['Reported tokens',200000], max_repos:['Repositories to evaluate',10]};
const rules = {rounds:'Discovery rounds',scan_size:'Repositories per scan',checks:'Contributor checks per round',
  days:'Activity window in days',min_merges:'Minimum merged PRs',min_repos:'Minimum distinct repositories'};
const efforts = ['low','medium','high','xhigh'];
const opt = (value, text, selected) => `<option value="${e(value)}" ${selected === value ? 'selected' : ''}>${e(text)}</option>`;
const select = (key, title, list, value) => `<select name="${key}" aria-label="${title}">${list.map(item =>
  Array.isArray(item) ? opt(...item, value) : opt(item,label(item),value)).join('')}</select>`;
const stats = items => `<div class="stats">${items.map(([title,n])=>`<div><small>${title}</small><strong>${fmt(n)}</strong></div>`).join('')}</div>`;
const row = (title,value) => `<div class="pair"><span>${title}</span><b>${value}</b></div>`;
const panel = (name,title,body) => `<section><h2>${icon(name)}${title}</h2>${body}</section>`;
const table = (headers,rows,empty='No results yet') => rows.length ?
  `<div class="table"><table><thead><tr>${headers.map(h=>`<th>${h}</th>`).join('')}</tr></thead><tbody>${rows.map(cells=>
    `<tr>${cells.map(c=>`<td>${c}</td>`).join('')}</tr>`).join('')}</tbody></table></div>` : `<p class="empty">${empty}</p>`;
const badge = status => `<span class="badge ${e(status)}">${e(label(status || 'unknown'))}</span>`;
function alertUser(text='') {
  const box = ($('dialog').open && $('#dialogError')) || $('#notice');
  box.textContent = text;
  box.hidden = !text;
}
async function api(url, body) {
  const response = await fetch('/api/' + url, body === undefined ? {} : {
    method:'POST', headers:{'Content-Type':'application/json','X-David-Token':state.token}, body:JSON.stringify(body)
  });
  if (!response.ok) {
    const {detail} = await response.json().catch(()=>({}));
    throw Error(Array.isArray(detail) ? detail.map(d=>d.loc.at(-1)+' '+d.msg).join('. ') :
      detail || 'David could not complete this request.');
  }
  return response.json();
}
function modal(title, html) {
  $('#modalTitle').textContent = title;
  $('#modal').innerHTML = '<div id="dialogError" role="alert" hidden></div>'+html;
  $('dialog').showModal();
  $('dialog').scrollTop = 0;
}
function toggle(key,title,value) {
  return `<label class="switch">${title}<input type="checkbox" name="${key}" ${value ? 'checked':''}></label>`;
}
function codex(key,title,model) {
  const ids = [...new Set(['gpt-6.2-sol','gpt-6.3-astra','gpt-6.1-terra',...state.codex.models])];
  const choices = [['',state.codex.default ? state.codex.default+' (default)' : 'Configured default'],
    ...ids.map(id=>[id,id]),['custom','Custom model ID…']];
  const custom = model && !ids.includes(model);
  return `<div class="choice">${select(key,title,choices,custom?'custom':model||'')}
    <input name="${key}_custom" aria-label="Custom ${title}" placeholder="Model ID" maxlength="100"
    value="${custom?e(model):''}" ${custom?'required':'hidden'}></div>`;
}
function numeric(key,title,value) {
  return `<label class="numeric">${title}<input type="number" min="${key==='max_repos'?0:1}" max="2147483647" required name="${key}" value="${value}"></label>`;
}
function queueSummary() {
  const q=state.queue;
  return panel('discovery','Local queue',
    row('Ready issues',q.ready)+row('Awaiting evaluation',q.repos.filter(r=>!r.processed).length)+
    row('Seed contributors',q.contributors.length)+'<a class="link" href="#discovery">View discovery '+icon('arrow')+'</a>');
}
function form(settings=false) {
  const c = state.defaults;
  const title = settings?'Settings':'New run';
  page.innerHTML = `<h1>${title}</h1><form id="setup" class="columns">
    <div class="stack">
      <section class="goal"><div><h2>Patch target</h2><p>Verified fixes approved by the AI reviewer</p></div>
      <div class="stepper"><button type="button" data-step="-1" aria-label="Decrease target">−</button>
      <input name="target_patches" aria-label="Patch target" type="number" min="1" max="10000" value="${c.target_patches}" required>
      <button type="button" data-step="1" aria-label="Increase target">+</button></div></section>
      ${panel('models','Models',`
        <div class="model"><span>Evaluation</span>${codex('evaluation_model','Evaluation model',c.evaluation_model)}<small>Codex</small></div>
        <div class="model"><span>Engineering</span>${select('provider','Engineering provider',[['agy','Antigravity'],['copilot','GitHub Copilot']],c.provider)}
        <button type="button" id="reload">${icon('refresh')} Refresh</button></div>
        <div class="model"><span>Model</span><div id="engine"></div><div id="effort"></div></div>
        <small id="catalogStatus" role="status"></small>
        <div class="model"><span>Review</span>${codex('review_model','Review model',c.review_model)}
        ${select('review_effort','Review reasoning',efforts,c.review_effort)}</div>`)}
      ${panel('automation','Automation',toggle('discover_repos','Discover new repositories',c.discover_repos)+
        toggle('discover_contributors','Expand the contributor list',c.discover_contributors)+
        toggle('repair','Repair failed patches',c.repairs>0))}
      <details id="advanced" ${settings?'open':''}><summary>${icon('settings')}Advanced settings ${icon('down')}</summary>
        <div class="fields">${Object.entries(limits).map(([k,[t]])=>numeric(k,t,c[k])).join('')}
        ${Object.entries(rules).map(([k,t])=>numeric(k,t,c[k])).join('')}
        <label>Repairs per issue${select('repairs','Repairs per issue',[['1','1'],['2','2']],String(c.repairs||2))}</label>
        <label>Runtime${select('runtime','Runtime',['auto','python','php'],c.runtime)}</label>
        <label>Dependencies${select('deps','Dependencies',['auto','none','pip','composer','laravel-database'],c.deps)}</label></div>
        ${toggle('postgres','Use PostgreSQL 17',c.postgres)+toggle('no_cache','Bypass test baselines',c.no_cache)+
          toggle('retry_blocked','Retry blocked jobs, including uncertain calls',false)}
      </details>
    </div>
    <div class="stack side">
      ${panel('budget','Run budget',`<div id="budget"></div><button type="button" class="link" id="editBudget">Edit limits ${icon('arrow')}</button>
      <div class="actions"><button type="button" id="preview">${icon('preview')}${settings?'Check environment':'Preview run'}</button>
      <button class="primary" type="submit">${icon(settings?'check':'play')}${settings?'Save defaults':'Start run'}</button></div>
      <small>Runs use your provider quotas. Approved patches stay local.</small>`)}
      ${queueSummary()}
    </div></form>`;
  const f = $('#setup'), fields = f.elements;
  editing = true;
  f.oninput = ev => {
    if (ev.target.name === 'target_patches') {
      for (const [key,[,scale]] of Object.entries(limits)) fields[key].value = Number(ev.target.value)*scale;
    }
    budget();
  };
  f.onchange = ({target}) => {
    if (target.name==='provider') loadCatalog(target.value, '', null);
    if (['evaluation_model','review_model'].includes(target.name)) {
      const field = fields[target.name+'_custom'];
      field.required = target.value==='custom';
      field.hidden = !field.required;
    }
    if (target.name==='repair') fields.repairs.disabled = !target.checked;
  };
  f.querySelectorAll('[data-step]').forEach(b=>b.onclick=()=>{
    fields.target_patches.stepUp(Number(b.dataset.step));
    fields.target_patches.dispatchEvent(new Event('input',{bubbles:true}));
  });
  fields.repairs.disabled=!c.repairs;
  $('#editBudget').onclick=()=>{ $('#advanced').open=true; fields.max_attempts.focus(); };
  $('#reload').onclick=()=>loadCatalog(fields.provider.value,fields.model?.value,fields.effort?.value);
  $('#preview').onclick=()=>{ if (f.reportValidity()) showPreview(config(),settings); };
  f.addEventListener('invalid',()=>{$('#advanced').open=true;},true);
  f.onsubmit=async ev=>{
    ev.preventDefault();
    const options=config();
    if (!settings) return showPreview(options,false);
    try {
      await api('settings',options);
      state.defaults=options;
      alertUser('Saved local defaults.');
    } catch(err) {alertUser(err.message);}
  };
  budget();
  loadCatalog(c.provider,c.model,c.effort);
}
function budget() {
  const f=$('#setup').elements;
  $('#budget').innerHTML=Object.entries(limits).map(([key,[title]])=>row(title,fmt(f[key].value))).join('');
}
function config() {
  const f=$('#setup').elements, c={};
  for (const k of ['target_patches',...Object.keys(limits),...Object.keys(rules)]) c[k]=Number(f[k].value);
  for (const k of ['provider','model','review_effort','runtime','deps']) c[k]=f[k].value;
  for (const k of ['evaluation_model','review_model']) c[k]=(f[k].value==='custom'?f[k+'_custom'].value.trim():f[k].value)||null;
  for (const k of ['discover_repos','discover_contributors','postgres','no_cache','retry_blocked']) c[k]=f[k].checked;
  c.effort=f.effort?.value||null;
  c.repairs=f.repair.checked?Number(f.repairs.value):0;
  return c;
}
async function loadCatalog(provider,model,effort) {
  const id=++catalogId;
  const engine=$('#engine'), reasoning=$('#effort'), status=$('#catalogStatus');
  engine.innerHTML=`<input aria-label="Engineering model" name="model" value="${e(model)}" placeholder="Model ID" required>`;
  reasoning.innerHTML=provider==='agy'?select('effort','Engineering reasoning',[['','Default'],...efforts],effort||''):'';
  status.textContent='Loading account models…';
  try {
    const list=await api('models/'+provider);
    if (id!==catalogId) return;
    const match=list.find(m=>m.id===model);
    const family=match?.family||model;
    const families=[...new Set(list.map(m=>m.family))];
    const names=families.map(key=>[key,key==='gemini-4-hydrogen'?'Gemini 4 Hydrogen':key]);
    engine.innerHTML=select('model','Engineering model',names,family);
    const picker=engine.firstChild;
    function update(level) {
      const levels=list.filter(m=>m.family===picker.value && m.effort).map(m=>m.effort);
      reasoning.innerHTML=levels.length?select('effort','Engineering reasoning',levels,level):'<small>Provider default</small>';
    }
    picker.onchange=()=>update(null);
    update(match?.effort||effort);
    status.textContent='';
    if (model && (!families.includes(family) || (effort && reasoning.firstChild.value!==effort))) {
      status.textContent='Saved selection unavailable. Choose a model from your catalog.';
      picker.prepend(new Option('Choose a model','',true,true));
      picker.value='';
      picker.required=true;
    }
  } catch (err) {
    if (id===catalogId) status.textContent=err.message;
  }
}
async function showPreview(options,settings) {
  modal(settings?'Environment':'Run preview','<p>Checking provider logins, models and Docker images…</p>');
  const body=$('#modal');
  const id=++requestId;
  try {
    const report=await api('preview',options);
    if (id!==requestId||!$('dialog').open) return;
    const ok=Object.values(report.checks).every(Boolean);
    body.insertAdjacentHTML('beforeend',`
      ${settings?'':row('Approved patch target',options.target_patches)+$('#budget').innerHTML}
      ${row('Ready issues',report.ready)+row('Repositories awaiting evaluation',report.pending)}
      <h3>Environment</h3>
      ${Object.entries(report.checks).map(([name,pass])=>row(e(name),badge(pass?'READY':'CHECK'))).join('')}
      <p>Installed images · ${Object.keys(report.images).filter(k=>report.images[k]).map(e).join(', ')||'None'}</p>
      ${ok?'':'<p>Resolve the highlighted checks and preview again. Check CLI sign-ins and install the required runtime images.</p>'}
      ${settings?'':`<p>This run can use model quota, update the local queue and regenerate the candidate report.</p>
      <button class="primary" id="confirm" ${ok?'':'disabled'}>${icon('play')}Start run</button>`}`);
    body.querySelector('p').remove();
    if ($('#confirm')) $('#confirm').onclick=()=>submitRun('runs',options,$('#confirm'));
  } catch(err){body.querySelector('p').textContent=err.message;}
}

async function submitRun(url,body,button) {
  button.disabled=true;
  try {
    const result=await api(url,body);
    $('dialog').close();
    await refresh();
    if (result.id) go(result.id===state.runs[0]?.id?'overview':'runs/'+result.id);
  } catch(err) {alertUser(err.message);}
  finally {button.disabled=false;}
}
function go(hash) {
  if (location.hash === '#'+hash) render();
  else location.hash=hash;
}
function jobs(list) {
  return table(['Repository','Issue','Status','Attempts','Evidence'],list.map(j=>[
    e(j.repo), '#'+j.issue, badge(j.status)+(j.detail && j.status!=='APPROVED'?`<small>${e(j.detail)}</small>`:''),
    j.attempts, j.directory?`<button data-job="${j.id}" data-run="${j.run||0}">Inspect</button>`:'—'
  ]),'No issues attempted yet.');
}
function duration(seconds) {
  const time=Math.max(0,Math.floor(seconds));
  return [Math.floor(time/3600),Math.floor(time/60)%60,time%60].map(v=>String(v).padStart(2,'0')).join(':');
}
const meter=(a,b)=>`<progress value="${a}" max="${b||1}"></progress>`;
function controls(r) {
  if (r.status==='RUNNING' && r.id===state.active) return `
    <button data-action="pause" ${state.request?'disabled':''}>${state.request==='pause'?'Pausing…':'Pause'}</button>
    <button data-action="stop" ${state.request==='stop'?'disabled':''}>${state.request==='stop'?'Stopping…':'Stop'}</button>`;
  if (['PAUSED','INTERRUPTED'].includes(r.status)&&!state.active)
    return r.pending||r.missing_usage ? '<small>Unconfirmed call · inspect before retrying</small>' : '<button class="primary" data-action="resume">Resume</button>';
  return '';
}
function overview(r) {
  const q=state.queue, c=r.config, list=state.jobs.filter(j=>j.run===r.id);
  const current=list.find(j=>j.status==='RUNNING');
  const latest=r.events[0]||{};
  const elapsed=(r.ended||Date.now()/1000)-r.started;
  const stages=['discovery','screening','engineering','testing','review'];
  const stage=({evaluation:'screening',eligibility:'screening',preflight:'engineering'})[latest.stage]||latest.stage;
  page.innerHTML=`<div class="headline"><h1>Run #${r.id}</h1>${badge(r.status)}<div class="controls">${controls(r)}</div></div>
    <div class="columns">
    <div class="stack">
      <section><div class="pair"><h2>Approved patches</h2><strong>${r.approved} / ${c.target_patches}</strong></div>
        ${meter(r.approved,c.target_patches)}
        ${stats([['Repositories',q.repos.length],['Contributors',q.contributors.length],['Issues tried',list.length],['Approved',r.approved]])}
      </section>
      ${panel('automation',r.status==='RUNNING'?'Current activity':'Outcome',`
        <div class="pair"><b>${current?e(current.repo)+' #'+current.issue+' · ':''}${e(r.reason||label(latest.stage||'starting'))}</b>
        <time data-start="${r.ended?0:r.started}">${duration(elapsed)}</time></div>
        <div class="stages">${stages.map(s=>`<span class="${stage===s?'now':''}">${label(s)}</span>`).join('')}</div>
        <small>${e(latest.message)}</small>`)}
      ${panel('patches','Jobs',jobs(list))}
      <details><summary>Run configuration ${icon('down')}</summary><pre>${e(JSON.stringify(c,null,2))}</pre></details>
    </div>
    <div class="stack">
      ${panel('budget','Resource usage', [['calls','max_calls'],['attempts','max_attempts'],['tokens','max_tokens'],['screened','max_repos']].map(([k,max])=>
        row(limits[max][0],fmt(r[k])+' / '+fmt(c[max]))+meter(r[k],c[max])).join('')+
        '<small>'+(r.missing_usage||r.pending?'Some model usage is pending or unavailable.':'Reported usage for this run. Provider quotas vary.')+'</small>')}
      ${panel('runs','Activity log',`<div class="events">${r.events.map(item=>`<p><time>${new Date(item.created*1000).toLocaleTimeString()}</time>
        <b>${e(label(item.stage))}</b> ${e(item.message)}</p>`).join('')}</div>`)}
    </div></div>`;
  page.querySelectorAll('[data-action]').forEach(b=>b.onclick=()=>submitRun('runs/'+r.id+'/'+b.dataset.action,{},b));
}
function opportunityPanel(scan) {
  if (!scan) return panel('discovery','Opportunity shortlist',
    '<p>Run <code>python -m david opportunities --scan 10</code> to scan queued repositories, then refresh this page.</p>');
  const selected=scan.leads.filter(r=>r.selection);
  const reviewed=selected.filter(r=>r.assessment).length;
  const renderLead=r=>{
    const score=Object.entries(r.reasons).map(([k,n])=>e(label(k))+' '+e(n)).join(' · ');
    const repo='https://github.com/'+r.repo.split('/').map(encodeURIComponent).join('/');
    const path=r.path.split('/').map(encodeURIComponent).join('/');
    const link=(url,text)=>`<a target="_blank" rel="noopener noreferrer" href="${e(url)}">${e(text)}</a>`;
    const where=r.path ? link(repo+'/blob/'+r.commit+'/'+path+'#L'+r.line,
      r.path+':'+r.line+' · '+r.commit.slice(0,9)) : 'Location unknown';
    const reason=r.hold||r.missing.join(', ')||r.selection||r.deferred||'Below shortlist';
    const a=r.assessment;
    const review=a ? `${badge(a.verdict)}${r.cached?' · cached':''}<p>${e(a.rationale)}</p>
      <p><b>Uncertainty</b> ${e(a.uncertainty)}</p><p><b>Next check</b> ${e(a.next_check)}</p>` : '';
    return `<details><summary>${e(r.score)} · ${e(r.repo)}${r.number?' #'+e(r.number):''} · ${e(r.title)} ${icon('down')}</summary>
      <p>${badge(r.status)} ${e(reason)} · ${e(label(r.kind))} · ${e(r.language)}
      · ${r.automatic?'Automatic runtime available':'Manual runtime plan needed'}</p>
      <p>${score} · Estimated difficulty ${e(r.difficulty)}</p>
      ${r.priority_reason&&!r.deferred?'<p><b>Ranking</b> '+e(r.priority_reason)+'</p>':''}
      <p><b>Source</b> ${where}${r.number?' · '+link(repo+'/issues/'+r.number,'Issue #'+r.number):''}</p>
      ${r.match?'<p><b>Source match</b> '+e(r.match.reason)+' · '+e(r.match.confidence)+' confidence</p>':''}
      ${(r.competition||[]).map(p=>'<p><b>Prior work</b> '+(Number.isInteger(p.number)?link(repo+'/pull/'+p.number,'#'+p.number):'')+' · '+e(p.state)+' · '+e(p.decision)+' · '+e(p.reason)+'</p>').join('')}
      ${r.match?.callers?.length?'<p><b>Possible callers</b> '+e(r.match.callers.join(', '))+'</p>':''}
      ${r.match?.callees?.length?'<p><b>Possible callees</b> '+e(r.match.callees.join(', '))+'</p>':''}
      ${r.evidence?'<p><b>Evidence</b> '+e(r.evidence)+'</p>':''}
      ${r.endorsement?'<p><b>Maintainer comment</b> '+e(r.endorsement)+'</p>':''}
      ${r.check?'<p><b>Proposed check</b> '+e(r.check)+'</p>':''}
      ${review||'<p>Unreviewed</p>'}</details>`;
  };
  const others=scan.leads.filter(r=>!r.selection);
  return panel('discovery','Opportunity shortlist · scan #'+e(scan.id),
    stats([['Selected',selected.length],['Assessed',reviewed],['New calls',scan.calls],['Reported tokens',scan.tokens]])+
    '<p>Discovery only. Scores are preliminary and do not authorize engineering.</p>'+
    (scan.tokens_per_investigate!=null?'<p>'+fmt(scan.tokens_per_investigate)+' tokens per new Investigate verdict</p>':'')+
    (scan.batch_states?.length?'<p>Review batches · '+e(scan.batch_states.join(', '))+'</p>':'')+
    (scan.uncertain?'<p>Unconfirmed usage. Further reviews are blocked for this scan.</p>':'')+
    scan.warnings.map(w=>'<p>'+e(w)+'</p>').join('')+
    (selected.map(renderLead).join('')||'<p>No leads qualified for review.</p>')+
    (others.length?`<details><summary>Other leads (${others.length}) ${icon('down')}</summary>${others.map(renderLead).join('')}</details>`:''));
}
function discovery() {
  const q=state.queue;
  page.innerHTML=`<h1>Discovery</h1><div class="stack">
    <section>${stats([['Repositories',q.repos.length],['Contributors',q.contributors.length],['Inspected issues',q.issues.length],['Ready',q.ready]])}</section>
    ${opportunityPanel(q.opportunities)}
    ${panel('patches','Issue evaluations',table(['Repository','Issue','Assessment','Reason'],q.issues.map(i=>[
      e(i.repo),'#'+i.number+' '+e(i.title),badge(i.status),e(i.reason)])))}
    <details><summary>Contributor list · ${q.contributors.length} ${icon('down')}</summary>
    <p>${q.contributors.map(e).join(', ')||'Add a GitHub login per line in data/contributers.md to seed discovery.'}</p></details>
    ${panel('discovery','Repository queue',`<input id="filter" type="search" placeholder="Filter repositories" aria-label="Filter repositories"><div id="repoList"></div>`)}
  </div>`;
  const search=$('#filter');
  search.oninput=()=>$('#repoList').innerHTML=table(['Repository','Contributors','Evaluation','Outcome'],
    q.repos.filter(r=>r.name.toLowerCase().includes(search.value.toLowerCase())).map(r=>[
      e(r.name),r.checked?'Checked':'Pending',r.processed?'Complete':'Queued',e(r.reason)||'—']));
  search.oninput();
}
function runs() {
  page.innerHTML='<h1>Runs</h1><section>'+table(['Run','Started','Duration','Approved','Status','Reported tokens'],state.runs.map(r=>[
    `<a class="link" href="#runs/${r.id}">#${r.id} ${icon('arrow')}</a>`, stamp(r.started),duration((r.ended||Date.now()/1000)-r.started),
    r.approved+' / '+r.config.target_patches,badge(r.status),fmt(r.tokens)
  ]),'Your run history will appear here.')+'</section>';
}
async function inspect(job,run) {
  const entry=state.jobs.find(j=>j.id===job && (j.run||0)===run);
  modal(entry.repo+' #'+entry.issue,'<p>Loading patch…</p>');
  try {
    const artifact=await api('patch/'+job+'?run='+run);
    const counts=d=>Object.entries(d).map(([k,n])=>n+' '+e(k)).join(', ')||'—';
    $('#modal').innerHTML=`<small>${e(entry.sha)} · ${e(artifact.model)}</small>`+
      artifact.attempts.map((a,i)=>`<details ${i===artifact.attempts.length-1?'open':''}>
        <summary>Attempt ${i+1} ${badge(a.verdict)} ${badge(a.decision)} ${icon('down')}</summary>
        <p>${e(a.reason)}</p>
        ${table(['Stage','Original','Patched'],a.stages.map(s=>[e(s.name),counts(s.before),counts(s.after)]),'No test evidence.')}
        <p>${e(a.summary)}</p>
        ${a.findings.map(f=>`<p><b>${e(f.path)} · line ${e(f.line)}</b> ${e(f.problem)} ${e(f.recommendation)}</p>`).join('')}
        <pre class="diff">${a.diff.split('\n').map(l=>`<span class="${l.startsWith('+')?'add':l.startsWith('-')?'del':''}">${e(l)}</span>`).join('\n')}</pre></details>`).join('');
  } catch(err) {$('#modal').textContent=err.message;}
}
function render() {
  if (!state) return;
  const [hash,id]=location.hash.slice(1).split('/');
  view=views.includes(hash)||hash==='new'?hash:'overview';
  editing=false;
  alertUser();
  const run=id?state.runs.find(r=>r.id===Number(id)):state.runs.find(r=>r.id===state.active)||state.runs[0];
  const create=view==='new'||(view==='overview'&&!run);
  $('nav').innerHTML=views.map(v=>`<a href="#${v}" class="${v===(create?'overview':view)?'selected':''}">${icon(v)}${label(v)}</a>`).join('');
  $('#crumb').textContent='Workspace   /   '+label(create?'overview':view);
  $('#new').hidden=create||Boolean(state.active);
  if (create && !state.active) form();
  else if (create && run) overview(run);
  else if (view==='settings') form(true);
  else if (view==='discovery') discovery();
  else if (view==='runs' && !id) runs();
  else if (view==='patches') {
    page.innerHTML='<h1>Patches</h1><section>'+jobs(state.jobs.filter(j=>j.directory && j.status!=='RUNNING'))+'</section>';
  } else if (run) overview(run);
  else runs();
}
let sequence=0;
async function refresh(force=false) {
  const n=++sequence;
  try {
    const next=await api('state');
    if (sequence!==n) return;
    state=next;
    if (force||!editing) {
      const filter=$('#filter')?.value, details=[...page.querySelectorAll('details')].map(d=>d.open);
      render();
      if (filter && $('#filter')) {$('#filter').value=filter; $('#filter').oninput();}
      if (!force) page.querySelectorAll('details').forEach((d,i)=>{ if (details[i]!=null) d.open=details[i]; });
    }
  } catch(err){alertUser(err.message);}
}
$('#new').onclick=()=>go('new');
$('#close').onclick=()=>$('dialog').close();
page.onclick=ev=>{
  const b=ev.target.closest('[data-job]');
  if (b) inspect(Number(b.dataset.job),Number(b.dataset.run));
};
window.onhashchange=()=>{ $('dialog').close(); render(); };
setInterval(()=>{
  const time=$('[data-start]');
  if (Number(time?.dataset.start)>0) time.textContent=duration(Date.now()/1000-Number(time.dataset.start));
},1000);
const stream=new EventSource('/api/events');
stream.onopen=()=>{$('#connection').textContent='Local server online'; $('.dot').classList.remove('offline');};
stream.onmessage=()=>refresh();
stream.onerror=()=>{$('#connection').textContent='Reconnecting…'; $('.dot').classList.add('offline');};
refresh(true);
