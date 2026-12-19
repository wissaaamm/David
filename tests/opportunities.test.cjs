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
