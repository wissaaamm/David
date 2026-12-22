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
  search:'M17 10a7 7 0 1 1-14 0 7 7 0 1 1 14 0zm-2 5 6 6',
  repo:'M4 19V5a2 2 0 0 1 2-2h13v14H6a2 2 0 0 0 0 4h13v-4M9 7h5',
  person:'M16 8a4 4 0 1 1-8 0 4 4 0 1 1 8 0zM4 21a8 7 0 0 1 16 0',
  launch:'M7 17 17 7M7 7h10v10',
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
let retryOnce=false, state, view, requestId = 0, catalogId = 0;
let historyData={pulls:[]}, syncing=false, starting=false;
let tab='jobs', source='repositories', statusFilter='ALL', search='', offset=0;
const pageSize=25;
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
  requestId++;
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
function settings() {
  const c=state.defaults;
  modal('Run settings',`<form id="setup"><div class="stack">
      <section class="goal"><div><h2>Patch target</h2><p>Local patches approved after review</p></div>
      <div class="stepper"><button type="button" data-step="-1" aria-label="Decrease target">−</button>
      <input name="target_patches" aria-label="Patch target" type="number" min="1" max="10000" value="${c.target_patches}" required>
      <button type="button" data-step="1" aria-label="Increase target">+</button></div></section>
      ${panel('models','Models',`
        <div class="model"><span>Evaluation</span>${codex('evaluation_model','Evaluation model',c.evaluation_model)}<small>Codex</small></div>
        ${state.universal?`<label>Offline runner${select('runtime','Offline runner',[['auto','All six languages'],['cpp','C / C++'],['go','Go'],['java','Java'],['node','Node.js / TypeScript'],['python','Python'],['rust','Rust']],c.runtime)}</label>`:`<div class="model"><span>Engineering</span>${select('provider','Engineering provider',[['agy','Antigravity'],['copilot','GitHub Copilot']],c.provider)}
        <button type="button" id="reload">${icon('refresh')} Refresh</button></div>
        <div class="model"><span>Model</span><div id="engine"></div><div id="effort"></div></div>
        <small id="catalogStatus" role="status"></small>`}
        <div class="model"><span>Review</span>${codex('review_model','Review model',c.review_model)}
        ${select('review_effort','Review reasoning',efforts,c.review_effort)}</div>`)}
      ${panel('automation','Automation',toggle('discover_repos','Discover new repositories',c.discover_repos)+
        toggle('discover_contributors','Expand the contributor list',c.discover_contributors)+
        (state.universal?toggle('fresh_repos','Only use unseen repositories',c.fresh_repos):'')+
        (state.universal?'':toggle('repair','Repair failed patches',c.repairs>0)))}
      <details id="advanced" ><summary>${icon('settings')}Advanced settings ${icon('down')}</summary>
        <div class="fields">${Object.entries(limits).map(([k,[t]])=>numeric(k,t,c[k])).join('')}
        ${Object.entries(rules).map(([k,t])=>numeric(k,t,c[k])).join('')}
        ${state.universal?'':`<label>Repairs per issue${select('repairs','Repairs per issue',[['1','1'],['2','2']],String(c.repairs||2))}</label>
        <label>Runtime${select('runtime','Runtime',['auto','python','php'],c.runtime)}</label>
        <label>Dependencies${select('deps','Dependencies',['auto','none','pip','composer','laravel-database'],c.deps)}</label>`}</div>
        ${(state.universal?'':toggle('postgres','Use PostgreSQL 17',c.postgres)+toggle('no_cache','Bypass test baselines',c.no_cache))+
          toggle('retry_blocked','Retry blocked jobs once, including uncertain calls',retryOnce)}
      </details>
    </div>
    <div class="stack">
      ${panel('budget','Run budget',`<div id="budget"></div><button type="button" class="link" id="editBudget">Edit limits ${icon('arrow')}</button>
      <div class="actions"><button type="button" id="preview">${icon('preview')}Check environment</button>
      <button class="primary" type="submit">${icon('check')}Save settings</button></div>
      <div id="checks" role="status"></div>`)}
    </div></form>`);
  const f = $('#setup'), fields = f.elements;

  f.oninput = ev => {
    if (ev.target.name === 'target_patches') {
      for (const [key,[,scale]] of Object.entries(limits)) fields[key].value = Number(ev.target.value)*scale;
    }
    budget();
  };
  f.onchange = ({target}) => {
    if (target.name==='fresh_repos' && target.checked) fields.discover_repos.checked=true;
    if (target.name==='discover_repos' && !target.checked && fields.fresh_repos) fields.fresh_repos.checked=false;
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
  if(fields.repairs) fields.repairs.disabled=!c.repairs;
  $('#editBudget').onclick=()=>{ $('#advanced').open=true; fields.max_attempts.focus(); };
  if(!state.universal) $('#reload').onclick=()=>loadCatalog(fields.provider.value,fields.model?.value,fields.effort?.value);
  $('#preview').onclick=()=>{ if (f.reportValidity()) showPreview(config()); };
  f.addEventListener('invalid',()=>{$('#advanced').open=true;},true);
  f.onsubmit=async ev=>{
    ev.preventDefault();
    const options=config();

    try {
      await api('settings',options);
      retryOnce=options.retry_blocked;
      state.defaults={...options,retry_blocked:false};
      $('dialog').close();
      render();
    } catch(err) {alertUser(err.message);}
  };
  budget();
  if(!state.universal) loadCatalog(c.provider,c.model,c.effort);
}
function budget() {
  const f=$('#setup').elements;
  $('#budget').innerHTML=Object.entries(limits).map(([key,[title]])=>row(title,fmt(f[key].value))).join('');
}
function config() {
  const f=$('#setup').elements, c={...state.defaults};
  for (const k of ['target_patches',...Object.keys(limits),...Object.keys(rules)]) c[k]=Number(f[k].value);
  for (const k of ['provider','model','review_effort','runtime','deps']) if(f[k]) c[k]=f[k].value;
  for (const k of ['evaluation_model','review_model']) c[k]=(f[k].value==='custom'?f[k+'_custom'].value.trim():f[k].value)||null;
  for (const k of ['discover_repos','discover_contributors','fresh_repos','postgres','no_cache','retry_blocked']) if(f[k]) c[k]=f[k].checked;
  if(state.universal) {
    if(c.fresh_repos) c.discover_repos=true;
    return c;
  }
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
async function showPreview(options) {
  const body=$('#checks');
  body.textContent='Checking environment…';
  const id=++requestId;
  try {
    const report=await api('preview',options);
    if (id!==requestId||!$('dialog').open) return;
    const ok=Object.values(report.checks).every(Boolean);
    body.innerHTML='<h3>Environment</h3>'+
      Object.entries(report.checks).map(([name,pass])=>row(e(name),badge(pass?'READY':'CHECK'))).join('')+
      (ok?'':'<p>Resolve the highlighted checks before running.</p>');
  } catch(err){body.textContent=err.message;}
}

function duration(seconds) {
  const time=Math.max(0,Math.floor(seconds));
  return [Math.floor(time/3600),Math.floor(time/60)%60,time%60].map(v=>String(v).padStart(2,'0')).join(':');
}

function controls(r) {
  if (r.status==='RUNNING' && r.id===state.active) return `
    <button data-action="pause" ${state.request?'disabled':''}>${state.request==='pause'?'Pausing…':'Pause'}</button>
    <button data-action="stop" ${state.request==='stop'?'disabled':''}>${state.request==='stop'?'Stopping…':'Stop'}</button>`;
  if (['PAUSED','INTERRUPTED'].includes(r.status)&&!busy())
    return r.pending||r.missing_usage ? '<small>Unconfirmed call · inspect before retrying</small>' : '<button class="primary" data-action="resume">Resume</button>';
  return '';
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
    (scan.warnings.length?'<details><summary>Skipped repositories ('+scan.warnings.length+')</summary>'+scan.warnings.map(w=>'<p>'+e(w)+'</p>').join('')+'</details>':'')+
    (selected.map(renderLead).join('')||'<p>No leads qualified for review.</p>')+
    (others.length?`<details><summary>Other leads (${others.length}) ${icon('down')}</summary>${others.map(renderLead).join('')}</details>`:''));
}
async function inspect(job,run) {
  const entry=state.jobs.find(j=>j.id===job && (j.run||0)===run);
  modal(entry.repo+(entry.source?' · '+entry.source:' #'+entry.issue),'<p>Loading patch…</p>');
  const id=requestId;
  try {
    const artifact=await api('patch/'+job+'?run='+run);
    if(requestId!==id) return;
    const counts=d=>Object.entries(d).map(([k,n])=>n+' '+e(k)).join(', ')||'—';
    $('#modal').innerHTML=`<small>${e(entry.sha)} · ${e(artifact.model)}</small>`+
      artifact.attempts.map((a,i)=>`<details ${i===artifact.attempts.length-1?'open':''}>
        <summary>Attempt ${i+1} ${badge(a.verdict)} ${badge(a.decision)} ${icon('down')}</summary>
        <p>${e(a.reason)}</p>
        ${table(['Stage','Original','Patched'],a.stages.map(s=>[e(s.name),counts(s.before),counts(s.after)]),'No test evidence.')}
        <p>${e(a.summary)}</p>
        ${a.findings.map(f=>`<p><b>${e(f.path)} · line ${e(f.line)}</b> ${e(f.problem)} ${e(f.recommendation)}</p>`).join('')}
        <pre class="diff">${a.diff.split('\n').map(l=>`<span class="${l.startsWith('+')?'add':l.startsWith('-')?'del':''}">${e(l)}</span>`).join('\n')}</pre></details>`).join('');
  } catch(err) {if(requestId===id) $('#modal').textContent=err.message;}
}

const busy=()=>starting || state.active!=null || state.search?.status==='running';
const external=(path,title)=>`<a class="external" href="https://github.com/${e(path)}" target="_blank" rel="noopener noreferrer">${e(title)}</a>`;
const repoLink=repo=>`<span class="identity">${icon('repo')}${external(repo,repo)}</span>`;
const clock=t=>new Date(t*1000).toLocaleTimeString([], {hour:'2-digit',minute:'2-digit',second:'2-digit',hour12:false});
const day=t=>new Date(t).toLocaleDateString('en-US',{month:'short',day:'numeric',year:'numeric'});
const tabs=(items,active)=>`<div class="tabs">${items.map(([id,name,count])=>
  `<button data-tab="${id}" aria-pressed="${active===id}">${name}${count==null?'':`<span>${fmt(count)}</span>`}</button>`).join('')}</div>`;
const blank=text=>`<div class="empty">${text}</div>`;

function selectedBatch() {
  const id=Number(location.hash.split('/')[1]);
  return state.runs.find(r=>r.id===id)||state.runs.find(r=>r.id===state.active)||state.runs[0];
}
function related(job,run,pulls) {
  if(job.source) return [];
  return pulls.filter(p=>p.status!=='DRAFT' && p.repo.toLowerCase()===job.repo.toLowerCase()
    && p.issues.includes(job.issue) && Date.parse(p.created)>=run.started*1000);
}
function jobs(list,r) {
  if (!r && !list.length) return blank('No saved patches yet.');
  return table(['Repository','Opportunity','Outcome','Attempts','Patch'],list.map(j=>{
    const issue=state.queue.issues.find(i=>i.repo===j.repo && i.number===j.issue);
    const links=r?related(j,r,historyData.pulls):[];
    const info=j.detail && j.status!=='APPROVED' && j.detail!==r?.reason?
      `<details class="reason"><summary>Details</summary><p>${e(j.detail)}</p></details>`:'';
    return [repoLink(j.repo),j.source?e(j.source):external(j.repo+'/issues/'+j.issue,'#'+j.issue+(issue?' '+issue.title:'')),
      badge(j.status)+info+links.map(p=>external(p.repo+'/pull/'+p.number,'PR #'+p.number)).join(' '),
      fmt(j.attempts),j.directory && j.has_patch!==false?`<button class="link" data-job="${j.id}" data-run="${j.run||0}">Inspect ${icon('arrow')}</button>`:'—'];
  }),'No opportunities attempted in this batch.');
}
function activity(r) {
  return `<div class="events">${r.events.map(item=>`<div><time>${clock(item.created)}</time>
    <b>${e(label(item.stage))}</b><span>${e(item.message)}</span></div>`).join('')||blank('No activity yet.')}</div>`;
}
function details(r) {
  const c=r.config;
  modal('Batch #'+r.id, row('Started',stamp(r.started))+(r.ended?row('Ended',stamp(r.ended)):'')+
    [['calls','max_calls'],['attempts','max_attempts'],['tokens','max_tokens'],['screened','max_repos']].map(([k,max])=>
      row(limits[max][0],fmt(r[k])+' / '+fmt(c[max]))).join('')+
    (r.missing_usage||r.pending?'<p>Some usage is pending or unavailable.</p>':'')+
    `<details><summary>Configuration ${icon('down')}</summary><pre>${e(JSON.stringify(c,null,2))}</pre></details>`);
}
function deferredOnly(r) {
  return state.universal && r?.status==='EXHAUSTED' && !r.screened && r.deferred_repos?.length &&
    !state.jobs.some(j=>j.run===r.id);
}
function recovery(r) {
  if (!deferredOnly(r) || state.active || r.id!==state.runs[0]?.id) return '';
  const ready=state.queue.ready;
  if (ready) return blank(fmt(ready)+(ready===1?' issue is':' issues are')+' ready for investigation in the next batch.');
  const deferred=new Set(r.deferred_repos.map(name=>name.toLowerCase()));
  const fresh=state.queue.repos.filter(repo=>!repo.processed && !deferred.has(repo.name.toLowerCase())).length;
  if (fresh) return blank(fresh+' new '+(fresh===1?'repository is':'repositories are')+' queued for the next batch.');
  return `<div class="empty"><p>Find projects for the selected offline environments.</p>
    <button id="recover" class="link" ${busy()?'disabled':''}>Find compatible repositories ${icon('arrow')}</button></div>`;
}
function batchSummary(r,list) {
  const stages=['discovery','screening','engineering','testing','review'];
  const translate=s=>({investigation:'engineering',followup:'engineering',evidence:'engineering',probe:'testing',evaluation:'screening',screening_skipped:'screening',eligibility:'screening',preflight:'engineering'})[s]||s;
  const visited=new Set(r.events.map(i=>translate(i.stage)));
  const phase=r.events.map(i=>translate(i.stage)).find(stage=>stages.includes(stage));
  const current=list.find(j=>j.status==='RUNNING');
  const rejected=list.filter(j=>j.status==='REJECTED').length+screened(r).filter(i=>i.status==='REJECTED').length;
  const blocked=list.filter(j=>j.status==='BLOCKED').length;
  const submitted=new Set(list.flatMap(j=>related(j,r,historyData.pulls)).map(p=>p.repo+'#'+p.number)).size;
  const metrics=[['Approved',fmt(r.approved)+' <em>/ '+fmt(r.config.target_patches)+'</em>'],
    ['Rejected',rejected],['Blocked',blocked],['<a href="#history" title="Non-draft PRs opened since this batch started that link to its issues">Submitted ↗</a>',historyData.updated?submitted:'—'],['Tokens',r.pending||r.missing_usage?(r.tokens?fmt(r.tokens)+'+':'—'):fmt(r.tokens)]];
  const note=deferredOnly(r)?`All ${fmt(r.deferred_repos.length)} pending repositories were deferred during screening.${r.config.discover_repos?'':' Automatic repository discovery was off.'}`:r.reason || (current ? current.repo+(current.source?' · '+current.source:' #'+current.issue) : r.events[0]?.message);
  return `<section class="batch">
    <div class="line">
      <div class="cluster"><select id="batch" aria-label="View batch">${state.runs.map(b=>opt(b.id,'Batch #'+b.id,r.id)).join('')}</select>
        ${badge(r.status)}<small>${day(r.started*1000)}</small></div>
      <div class="cluster"><time data-start="${r.ended?0:r.started}">${icon('runs')}<span>${duration((r.ended||Date.now()/1000)-r.started)}</span></time>
      <button class="link" id="details">Details ${icon('arrow')}</button></div>
    </div>
    <div class="stages">${stages.map(s=>`<span class="${s===phase?'now '+r.status:visited.has(s)?'visited':''}">${label(s)}</span>`).join('')}</div>
    <div class="metrics">${metrics.map(([title,value])=>`<div><small>${title}</small><strong>${value}</strong></div>`).join('')}</div>
    ${note?`<div class="outcome"><span class="signal ${r.status}"></span><span>${e(note)}</span></div>`:''}
  </section>`;
}
function screened(r) {
  return state.queue.issues.filter(i=>r?.screened_repos?.includes(i.repo.toLowerCase()));
}
function screeningResults(r) {
  if(r?.findings?.length) return table(['Repository','Opportunity','Decision','Reason'],r.findings.map(i=>[
    repoLink(i.repo),i.number?external(i.repo+'/issues/'+i.number,'#'+i.number+' '+i.title):e(i.title),
    badge(i.status),e(i.reason)]));
  const deferred=r?.deferred_repos||[];
  const issues=screened(r);
  const evaluations=issues.length||!deferred.length?issueTable(issues):'';
  return evaluations+(deferred.length?table(['Repository','Screening'],deferred.map(name=>
    [repoLink(name),'Deferred during screening · see Activity'])):'');
}
function dashboard() {
  const r=selectedBatch(), q=state.queue;
  const list=state.jobs.filter(j=>r && j.run===r.id);
  const patches=state.jobs.filter(j=>j.directory && j.has_patch!==false && j.status!=='RUNNING');
  const actions=state.active!=null ? (r?.id===state.active?controls(r):'<a class="link" href="#dashboard">View active batch</a>') :
    `${r?controls(r):''}<button class="target" id="target" title="Run settings">${fmt(state.defaults.target_patches)} patch${state.defaults.target_patches===1?'':'es'} ${icon('down')}</button>
    <button class="primary" id="run" ${busy()?'disabled':''}>${icon('play')}${starting?'Starting…':'Run'}</button>`;
  page.innerHTML=`<div class="headline"><h1>Dashboard</h1><div class="controls">${actions}</div></div>
    ${state.search?.status==='running'?'<a class="notice" href="#repositories">Discovery in progress · View search</a>':''}
    ${retryOnce?'<p>Retry blocked jobs enabled for the next batch.</p>':''}
    ${r?batchSummary(r,list):`<section class="batch empty"><h2>Ready to run</h2>
      <p>${fmt(q.ready)} ready issues · ${fmt(q.repos.filter(x=>!x.processed).length)} repositories in the queue</p>
      <a class="link" href="#repositories">Explore repositories ${icon('arrow')}</a></section>`}
    <div class="toolbar">${tabs([['jobs','Batch results',list.length],['screened','Screening'],['activity','Activity'],['patches','All patches',patches.length]],tab)}
      ${r?`<small>${fmt(r.screened)} repositories screened${r.deferred_repos?.length?` · ${fmt(r.deferred_repos.length)} deferred`:''}</small>`:''}</div>
    <div class="results">${tab==='patches'?jobs(patches):tab==='screened'?screeningResults(r):tab==='activity'&&r?activity(r):r?recovery(r)||jobs(list,r):blank('No batches yet.')}</div>`;
  if ($('#batch')) {
    $('#batch').onchange=ev=>{tab='jobs';location.hash='dashboard/'+ev.target.value;};
    $('#details').onclick=()=>details(r);
  }
  if ($('#recover')) $('#recover').onclick=()=>find('compatible');
  if ($('#target')) $('#target').onclick=settings;
  if ($('#run')) $('#run').onclick=()=>submitRun('runs',{...state.defaults,retry_blocked:retryOnce});
  page.querySelectorAll('[data-action]').forEach(b=>b.onclick=()=>submitRun('runs/'+r.id+'/'+b.dataset.action,{}));
}
async function submitRun(url,body) {
  if(starting) return;
  starting=true;
  page.querySelectorAll('.controls button').forEach(b=>b.disabled=true);
  if(url==='runs') $('#run').textContent='Starting…';
  try {
    const result=await api(url,body);
    if(url==='runs') retryOnce=false;
    starting=false;
    if(result.id) {tab='jobs'; location.hash='dashboard/'+result.id;}
    await refresh();
  } catch(err) {
    starting=false;
    render();
    alertUser(err.message);
  }
}

function filterBox(placeholder) {
  return `<label class="filter">${icon('search')}<input id="filter" type="search" aria-label="${placeholder}" placeholder="${placeholder}" value="${e(search)}"></label>`;
}
function listPage(items,headers,renderRow,empty) {
  const body=$('#results');
  if(offset>=items.length) offset=0;
  const end=Math.min(items.length,offset+pageSize);
  body.innerHTML=table(headers,items.slice(offset,end).map(renderRow),search?'No matching results.':empty)+
    (items.length>pageSize?`<div class="pager"><small>${offset+1}–${end} of ${fmt(items.length)}</small>
      <button data-move="-1" ${offset?'':'disabled'}>Previous</button>
      <button data-move="1" ${end<items.length?'':'disabled'}>Next</button></div>`:'');
}
function matches(text) {
  return text.toLowerCase().includes(search.trim().toLowerCase());
}
function showLists() {
  const q=state.queue;
  if(view==='history') {
    const rows=historyData.pulls.filter(p=>(statusFilter==='ALL'||p.status===statusFilter)&&matches(p.repo+' #'+p.number+' '+p.title));
    listPage(rows,['Pull request','Repository','Status','Opened'],p=>[
      external(p.repo+'/pull/'+p.number,p.title)+` <small>#${e(p.number)}</small>`,
      repoLink(p.repo),badge(p.status),day(p.created)],syncing?'Loading pull requests…':
        historyData.updated?'No pull requests in this view.':'Refresh to load your public pull requests.');
  } else if(source==='contributors') {
    listPage(q.contributors.filter(matches),['Contributor',''],name=>[
      `<span class="identity">${icon('person')}${external(name,'@'+name)}</span>`,
      `<button class="link" data-login="${e(name)}" ${busy()?'disabled':''}>Find repositories ${icon('arrow')}</button>`],
      'No contributors yet. Search repositories to find outside contributors.');
  } else {
    listPage(q.repos.filter(r=>matches(r.name)),['Repository','Contributors','Evaluation',''],r=>{
      const issues=q.issues.filter(i=>i.repo.toLowerCase()===r.name.toLowerCase());
      return [repoLink(r.name),r.checked?'Checked':'Pending',
        badge(issues.some(i=>i.ready)?'READY':r.processed?'SCREENED':'QUEUED'),
        issues.length||r.reason?`<button class="link" data-repo="${e(r.name)}">Details ${icon('arrow')}</button>`:''];
    },'No repositories yet. Search by GitHub contributor to get started.');
  }
}
function repository(name) {
  const issues=state.queue.issues.filter(i=>i.repo.toLowerCase()===name.toLowerCase());
  const repo=state.queue.repos.find(r=>r.name===name);
  modal(name,`<p>${e(repo?.reason)}</p>`+issueTable(issues));
}
function issueTable(items) {
  return table(['Issue','Assessment','Reason'],items.map(i=>[
    external(i.repo+'/issues/'+i.number,'#'+i.number+' '+i.title),badge(i.status),e(i.reason)]),'No issue evaluations.');
}
function repositories() {
  const q=state.queue, task=state.search;
  page.innerHTML=`<div class="headline"><h1>Repositories</h1><div class="controls">
    <button id="people" ${busy()?'disabled':''}>${icon('person')}Find contributors</button>
    <button class="primary" id="find" ${busy()?'disabled':''}>${icon('search')}Find repositories</button>
    </div></div>
    ${task?`<p role="status" class="notice ${task.status}">${e(task.message)}</p>`:''}
    ${state.active?'<a class="notice" href="#dashboard">Discovery is in use by the running batch.</a>':''}
    <div class="toolbar">${tabs([['repositories','Repositories',q.repos.length],['contributors','Contributors',q.contributors.length]],source)}
    ${filterBox('Search '+source)}</div>
    <div id="results" class="results ${source}"></div>
    <div class="foot">${state.universal?'<button class="link" id="compatible">Find compatible repositories</button>':''}<button id="leads" class="link">Opportunity shortlist ${icon('arrow')}</button>
    <button id="issues" class="link">Issue evaluations (${q.issues.length}) ${icon('arrow')}</button></div>`;
  if($('#compatible')) $('#compatible').onclick=()=>find('compatible');
  $('#find').onclick=()=>find('repositories');
  $('#people').onclick=()=>find('contributors');
  $('#leads').onclick=()=>modal('Discovery',opportunityPanel(q.opportunities));
  $('#issues').onclick=()=>modal('Issue evaluations',issueTable(q.issues));
  showLists();
}
function find(kind,login='') {
  const repos=kind==='repositories', c=state.defaults;
  const title=kind==='compatible'?'compatible repositories':kind;
  modal('Find '+title,`<form id="searchForm">${kind==='compatible'?
    '<p>Check open issues, recent merges and contribution rules, then add up to 10 compatible projects to the queue. This search uses GitHub only.</p>':repos?`<label>GitHub contributor<input id="login" maxlength="39" pattern="[A-Za-z0-9\\-]+" placeholder="All saved contributors" value="${e(login)}" ${state.queue.contributors.length?'':'required'}></label>
    <p>Look for active repositories with recent merged PRs from at least five authors.</p>`:
    `<p>Check up to ${fmt(c.scan_size)} repositories and ${fmt(c.checks)} contributors. Add contributors with at least ${c.min_merges} merged PRs across ${c.min_repos} repositories in the last ${c.days} days.</p>`}
    <button class="primary">Find ${title}</button></form>`);
  $('#searchForm').onsubmit=async ev=>{
    ev.preventDefault();
    const b=ev.target.querySelector('button');
    b.disabled=true;
    try {
      const login=$('#login')?.value.trim()||'';
      await api('discovery/'+kind+'?login='+encodeURIComponent(login),{});
      $('dialog').close();
      source=kind==='compatible'?'repositories':kind; search=''; offset=0;
      if(kind==='compatible') location.hash='repositories';
      await refresh();
    } catch(err){b.disabled=false;alertUser(err.message);}
  };
}
function historyPage() {
  const h=historyData;
  const groups=[['ALL','All'],['OPEN','Open'],['MERGED','Merged'],['CLOSED','Closed'],['DRAFT','Drafts']];
  const counts=groups.map(([id,name])=>[id,name,h.pulls.filter(p=>id==='ALL'||p.status===id).length]);
  page.innerHTML=`<div class="headline"><h1>Pull requests</h1>
    <button id="sync" ${syncing?'disabled':''}>${icon('refresh')}${syncing?'Refreshing…':'Refresh'}</button></div>
    ${h.updated?`<p class="meta">Public contributions by ${external(h.login,'@'+h.login)} · Updated ${e(new Date(h.updated).toLocaleString())}</p>`:''}
    <div class="toolbar">${tabs(counts,statusFilter)}${filterBox('Search pull requests')}</div>
    <div id="results" class="results"></div>`;
  $('#sync').onclick=syncHistory;
  showLists();
}
async function syncHistory() {
  if(syncing) return;
  syncing=true;
  render();
  let error;
  try {historyData=await api('history',{});}
  catch(err){error=err;}
  finally {
    syncing=false;
    render();
    if(error) alertUser(error.message);
  }
}
function render() {
  if(!state) return;
  const hash=location.hash.slice(1).split('/')[0];
  view=hash==='discovery'?'repositories':['repositories','history'].includes(hash)?hash:'dashboard';
  alertUser();
  for(const link of document.querySelectorAll('nav a')) {
    if(link.hash==='#'+view) link.setAttribute('aria-current','page');
    else link.removeAttribute('aria-current');
  }
  $('#settings').disabled=false;
  if(view==='dashboard') dashboard();
  else if(view==='repositories') repositories();
  else historyPage();
  if($('#filter')) $('#filter').oninput=ev=>{search=ev.target.value;offset=0;showLists();};
}
let sequence=0;
async function refresh() {
  const n=++sequence;
  try {
    const next=await api('state');
    if(n!==sequence) return;
    const focused=document.activeElement?.id==='filter';
    const position=focused?$('#filter').selectionStart:null;
    state=next;
    render();
    if(!('search' in next)) alertUser('Restart David to load the new discovery and pull request controls.');
    if(focused && $('#filter')) {
      $('#filter').focus({preventScroll:true});
      $('#filter').setSelectionRange(position,position);
    }
  } catch(err){alertUser(err.message);}
}
$('#settings').innerHTML=icon('settings');
$('#settings').onclick=settings;
$('#close').onclick=()=>$('dialog').close();
page.onclick=ev=>{
  const b=ev.target.closest('button');
  if(!b) return;
  const d=b.dataset;
  if(d.job) inspect(Number(d.job),Number(d.run));
  if(d.login) find('repositories',d.login);
  if(d.repo) repository(d.repo);
  if(d.move){offset+=Number(d.move)*pageSize;showLists();$('#filter').scrollIntoView({block:'nearest'});}
  if(d.tab) {
    if(view==='dashboard') tab=d.tab;
    if(view==='repositories') {source=d.tab;search='';}
    if(view==='history') statusFilter=d.tab;
    offset=0;
    render();
  }
};
window.onhashchange=()=>{
  $('dialog').close();
  search='';offset=0;tab='jobs';
  render();
};
setInterval(()=>{
  const time=$('[data-start]');
  if(Number(time?.dataset.start)>0) time.querySelector('span').textContent=duration(Date.now()/1000-Number(time.dataset.start));
},1000);
const stream=new EventSource('/api/events');
stream.onopen=()=>{$('#connection').textContent='Online'; $('.dot').classList.remove('offline');};
stream.onmessage=()=>refresh();
stream.onerror=()=>{$('#connection').textContent='Reconnecting'; $('.dot').classList.add('offline');};
api('history').then(h=>{historyData=h;render();}).catch(()=>{});
refresh();
