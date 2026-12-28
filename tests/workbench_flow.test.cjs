const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const vm=require('node:vm');
const source=fs.readFileSync(path.join(__dirname,'../web/static/app.js'),'utf8');
function harness(names,extras={}){
  const c={escapeHtml:String,formatDuration:String,formatBytes:String,$:()=>({value:'unresolved'}),...extras};
  vm.createContext(c);
  for(const name of names){const match=source.match(new RegExp(`(?:async )?function ${name}\\([^]*?^}`, 'm'));assert.ok(match,`${name} exists`);vm.runInContext(match[0],c);}
  return c;
}
test('failed batch processing never presents complete success',()=>{
  const c=harness(['translationProgress','renderProgressView']);
  const view=c.renderProgressView({status:'failed',progress:{completed:124,total:124,processed:124,successful:123,failed:1,pending:0}});
  assert.match(view,/成功 123/);assert.match(view,/失败 1/);assert.doesNotMatch(view,/100%/);
});
test('legacy failed progress is capped and invalid numbers cannot create full bars',()=>{
  const c=harness(['translationProgress']);
  assert.equal(c.translationProgress({status:'failed',progress:{completed:124,total:124}}).progressPercent,99);
  assert.equal(c.translationProgress({status:'running',progress:{completed:Infinity,total:100}}).progressPercent,0);
  assert.equal(c.translationProgress({status:'running',progress:{completed:-10,total:100}}).value,0);
});
test('failure card shows safe stage, human batch number and missing subtitle IDs',()=>{
  const guidance=source.match(/const ERROR_GUIDANCE = \{[^]*?^};/m);
  const c=harness(['errorGuidance','renderErrorBanner']);
  vm.runInContext(guidance[0],c);
  const view=c.renderErrorBanner({status:'failed',error_code:'translation_incomplete',error:'字幕不完整',diagnostic:{stage:'round1',batch_id:'5',missing_ids:[159,'<secret>']}});
  assert.match(view,/Round 1 第 6 批/);
  assert.match(view,/缺失字幕编号 159/);
  assert.match(view,/核对/);
  assert.doesNotMatch(view,/<secret>/);
});
test('unresolved risks put failed and required items before reminders without mutation',()=>{
  const c=harness(['currentRiskFilter','applyRiskFilter']);
  const items=[{key:'reminder',state:'pending',review_required:false,score:99},{key:'required',state:'review',review_required:true,score:2},{key:'failed',state:'failed',review_required:true,score:0}];
  const view=c.applyRiskFilter(items);
  assert.deepEqual(Array.from(view,x=>x.key),['failed','required','reminder']);
  assert.deepEqual(items.map(x=>x.key),['reminder','required','failed']);
});
test('cleanup previews exact bound task and sends reviewed fingerprint',async()=>{
  const calls=[];let message='';
  const c=harness(['cleanupSelectedJob'],{selectedJob:{id:'A'},showToast(){},renderDetail(){},loadJobs:async()=>{},
    api:async(url,options)=>{calls.push({url,options});return options?.method==='POST'?{job:{id:'A'},removed:['video'],removed_bytes:9}:{fingerprint:'reviewed',remove:[{path:'video.mp4'}],keep:[{path:'final.zh.srt'}],remove_bytes:9};},
    confirmAction:async options=>{message=options.message;return true;}});
  await c.cleanupSelectedJob('video');
  assert.equal(calls[0].url,'/api/jobs/A/cleanup/video/preview');
  assert.equal(calls[1].url,'/api/jobs/A/cleanup/video');
  assert.equal(JSON.parse(calls[1].options.body).preview_fingerprint,'reviewed');
  assert.match(message,/video.mp4/);assert.match(message,/final.zh.srt/);
});
test('late cleanup response does not switch another selected task',async()=>{
  const c=harness(['cleanupSelectedJob'],{selectedJob:{id:'A'},showToast(){},renderDetail(){throw Error('wrong detail');},loadJobs:async()=>{},
    api:async(_url,options)=>{if(options?.method==='POST'){c.selectedJob={id:'B'};return {job:{id:'A'},removed:[],removed_bytes:0};}return {fingerprint:'f',remove:[{path:'video.mp4'}],keep:[],remove_bytes:1};},confirmAction:async()=>true});
  await c.cleanupSelectedJob('video');assert.equal(c.selectedJob.id,'B');
});
