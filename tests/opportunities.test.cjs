// Exercise the dashboard's real rendering code without a browser or a live server.
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const js = fs.readFileSync('dashboard/static/app.js', 'utf8');
const context = vm.createContext({
  document: {querySelector: () => ({})}, window: {}, setInterval() {},
  EventSource: class {}, fetch: () => new Promise(() => {}),
});
vm.runInContext(js, context);
const panel = context.opportunityPanel;

test('empty state gives the discovery command', () => {
  assert.match(panel(null), /opportunities --scan/);
});
test('renders the shortlist separately from partial evidence and escapes all text', () => {
  const unsafe = '<img src=x onerror=alert(1)>';
  const lead = {
    repo:'org/app', kind:'feature', path:'sample.php', commit:'a'.repeat(40),
    line:9, language:'PHP', automatic:true, difficulty:'Low', number:20,
    reasons:{evidence:25}, score:80, title:unsafe, status:'ELIGIBLE',
    selection:'Overall', missing:[], evidence:unsafe, check:unsafe, priority_reason:'Reported failure '+unsafe,
    match:{reason:'Stack frame',confidence:'high',callers:[unsafe],callees:['helper']},
    competition:[{number:42,state:'CLOSED',decision:'historical',reason:unsafe}],
    assessment:{verdict:'INVESTIGATE', uncertainty:unsafe, rationale:unsafe, next_check:unsafe},
  };
  const html = panel({id:1, leads:[lead,{...lead, selection:null, missing:['verification plan'],
    status:'INCOMPLETE', assessment:null}, {...lead, selection:null, assessment:null,
    deferred:'Needs a measurement '+unsafe}], calls:1, tokens:77, warnings:[unsafe], uncertain:true});
  assert.doesNotMatch(html, /<img/);
  assert.ok(html.includes('https://github.com/org/app/issues/20'));
  assert.ok(html.includes('https://github.com/org/app/pull/42'));
  assert.ok(html.includes('historical'));
  assert.ok(html.includes('/blob/'+'a'.repeat(40)+'/sample.php#L9'));
  for(const value of ['&lt;img','Overall','Unconfirmed usage','Investigate','Unreviewed',
      'verification plan','Estimated difficulty Low','sample.php:9','Other leads (2)',
      'Reported failure &lt;img','Needs a measurement &lt;img','Stack frame','Possible callers','Possible callees']) {
    assert.ok(html.includes(value), value);
  }
});

function ui(expression, data) {
  context.fixture = data;
  return vm.runInContext('state=fixture;'+expression,context);
}

test('batch distinguishes local approvals, linked submissions and missing usage', () => {
  const job={repo:'org/tool',issue:7,status:'APPROVED'};
  const pull={repo:'org/tool',number:3,status:'MERGED',issues:[7],created:'2026-12-18T00:00:00Z'};
  const batch={id:5,approved:1,config:{target_patches:2},pending:1,tokens:0,started:1700000000,
    status:'BLOCKED',events:[{stage:'blocked'},{stage:'engineering'}],reason:'<img>'};
  const html=ui('historyData=fixture.history; batchSummary(state.runs[0],state.jobs)',{
    jobs:[job,job],runs:[batch],queue:{issues:[]},history:{updated:'today',pulls:[
      pull,{...pull,number:4,status:'DRAFT'},{...pull,number:5,issues:[23]},
      {...pull,number:6,created:'2020-01-01T00:00:00Z'}]}
  });
  assert.match(html,/Submitted .*?<\/a><\/small><strong>1</);
  assert.match(html,/Tokens<\/small><strong>—</);
  assert.match(html,/now BLOCKED">Engineering/);
  assert.doesNotMatch(html,/<img/);
});

test('a run directory without a diff is not inspectable', () => {
  const html=ui('jobs(state.jobs,state.runs[0])',{queue:{issues:[]},runs:[{}],
    jobs:[{repo:'org/tool',issue:2,status:'BLOCKED',directory:'run-1',has_patch:false,attempts:1}]});
  assert.doesNotMatch(html,/Inspect/);
});

test('search and status filtering escape pull request titles', () => {
  const results={};
  context.document.querySelector=()=>results;
  const pull={repo:'org/tool',number:44,title:'<img onerror=bad()>',status:'OPEN',created:'2026-12-18'};
  ui("view='history';search='#44';statusFilter='OPEN';historyData=state.history;showLists()",{
    history:{pulls:[pull,{...pull,number:45},{...pull,repo:'org/other',status:'CLOSED'}]}
  });
  assert.match(results.innerHTML,/org\/tool\/pull\/44/);
  assert.doesNotMatch(results.innerHTML,/<img|org\/other|pull\/45/);
});

test('offline dashboard settings present only supported engineering controls', () => {
  const modal={}, elements={repairs:{},provider:{}};
  const fields={elements,querySelectorAll:()=>[],addEventListener(){}};
  context.document.querySelector=s=>({
    '#modal':modal,'dialog':{showModal(){}},'#setup':fields,
  }[s]||{});
  for (const name of ['max_attempts','max_calls','max_tokens','max_repos']) elements[name]={value:1};
  ui('settings()', {universal:true,defaults:{target_patches:1},codex:{models:[]}});
  assert.match(modal.innerHTML,/All six languages/);
  for (const key of ['cpp','go','java','node','python','rust']) {
    assert.ok(modal.innerHTML.includes('value="'+key+'"'),key);
  }
  assert.doesNotMatch(modal.innerHTML,/Antigravity|PostgreSQL|Repair failed/);
  assert.match(modal.innerHTML,/Save settings/);
});

test('manual plan deferrals stay visible after the activity window rolls over', () => {
  const html=ui('screeningResults(state.runs[0])',{
    runs:[{screened_repos:[],deferred_repos:['org/project']}],queue:{issues:[]}
  });
  assert.match(html,/org\/project/);
  assert.match(html,/Deferred during screening/);
  assert.doesNotMatch(html,/Outside the selected runtimes/);
  assert.doesNotMatch(html,/No issue evaluations/);
});

test('an exhausted manual-only queue offers recovery and recognizes a newly added project', () => {
  const batch={id:9, status:'EXHAUSTED', screened:0, deferred_repos:['org/go']};
  const data={universal:true, runs:[batch], jobs:[], queue:{ready:0,repos:[{name:'org/Go'}]}};
  assert.match(ui('recovery(state.runs[0])',data), /Find compatible repositories/);
  data.queue.repos.push({name:'org/python'});
  assert.match(ui('recovery(state.runs[0])',data), /1 new repository/);
  data.queue.ready=1;
  assert.match(ui('recovery(state.runs[0])',data),/1 issue is ready for investigation/);
});

test('independent findings have escaped source labels and no invented issue links', () => {
  const job={repo:'org/tool',issue:null,source:'src/file.go:<img>',status:'REJECTED',attempts:0};
  const run={findings:[{repo:job.repo,number:0,title:'<svg>',status:'HELD',reason:'<img>'}]};
  const html=ui('jobs(state.jobs,state.run)+screeningResults(state.run)',{
    jobs:[job],run,queue:{issues:[]}
  });
  assert.doesNotMatch(html,/<img|<svg>|issues\//);
  assert.match(html,/file.go:&lt;img/);
  assert.match(html,/&lt;svg/);
});
