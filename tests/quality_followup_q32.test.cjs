const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const vm=require('node:vm');
const source=fs.readFileSync(path.join(__dirname,'../web/static/app.js'),'utf8');
const escapeHtml=value=>String(value).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
function harness(names,extras={}) {
  const c={escapeHtml,...extras};vm.createContext(c);
  for(const name of names){const m=source.match(new RegExp(`function ${name}\\([^]*?^}`, 'm'));assert.ok(m,name);vm.runInContext(m[0],c);}
  return c;
}
test('followup is an unexecuted plan with escaped exact-source groups',()=>{
  const c=harness(['renderQualityFollowup']);
  const html=c.renderQualityFollowup({selected_ids:[2],deferred:[{source_id:1}],budget:{allowed_seconds:30},source_groups:[{surface:'<img src=x onerror=alert(1)>',occurrences:[{source_id:3},{source_id:4}]}]});
  assert.match(html,/尚未执行复核/);assert.match(html,/未选字幕没有获得质量确认/);
  assert.match(html,/同字面词不代表身份相同/);assert.match(html,/3、4/);
  assert.ok(!html.includes('<img'));assert.match(html,/&lt;img/);
});
test('missing time is visibly unknown',()=>{
  const c=harness(['renderQualityFollowup']);
  assert.match(c.renderQualityFollowup({}),/预算 未知/);
});
test('followup button GET cannot submit edits or run a provider',async()=>{
  const calls=[];let handler;const summary={};
  const button={addEventListener:(event,callback)=>{handler=callback;}};
  const panel={querySelectorAll:()=>[],querySelector:s=>s==='[data-quality-followup]'?button:s==='[data-quality-followup-summary]'?summary:null};
  const c=harness(['bindDetailRiskTabInteractions'],{
    $:()=>panel,selectedJob:{id:'q32'},setBusy(){},showToast(){},
    api:async(url,options)=>{calls.push([url,options]);return {selected_ids:[]};},
    renderQualityFollowup:()=>'<p>plan</p>'
  });
  c.bindDetailRiskTabInteractions(panel);assert.ok(handler);await handler({currentTarget:button});
  assert.equal(calls.length,1);assert.equal(calls[0][0],'/api/jobs/q32/quality-followup');
  assert.equal(calls[0][1],undefined);assert.equal(summary.innerHTML,'<p>plan</p>');
});
