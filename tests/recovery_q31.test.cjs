const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const vm=require('node:vm');
const source=fs.readFileSync(path.join(__dirname,'../web/static/app.js'),'utf8');
function harness(names, extras={}) {
  const c={escapeHtml:String, ...extras}; vm.createContext(c);
  for(const name of names){const m=source.match(new RegExp(`(?:async )?function ${name}\\([^]*?^}`, 'm'));assert.ok(m,name);vm.runInContext(m[0],c);}return c;
}
test('429 alone is not login evidence; explicit auth still is',()=>{
  const c=harness(['isYoutubeAuthFailure']);
  for(const error of ['HTTP Error 429','Too Many Requests','HTTP Error 403'])
    assert.equal(c.isYoutubeAuthFailure({url:'u',status:'failed',error}),false,error);
  assert.equal(c.isYoutubeAuthFailure({url:'u',status:'failed',error_code:'youtube_auth_required'}),true);
});
test('completed translation exposes independent video auth recovery',()=>{
  const c=harness(['isYoutubeAuthFailure','renderYoutubeRecovery']);
  const job={id:'abc',url:'u',status:'completed',options:{},exports:{source_video:{status:'failed',error_code:'youtube_auth_required'}}};
  assert.equal(c.isYoutubeAuthFailure(job),true);
  assert.match(c.renderYoutubeRecovery(job),/data-recovery-target="source-video"/);
});
test('media recovery posts only to media endpoint and clears pasted cookie',async()=>{
  const calls=[];const cookieInput={value:'synthetic'};const note={};const button={};
  const form={dataset:{job:'abc',recoveryTarget:'source-video'},querySelector:s=>s.includes('note')?note:s.includes('cookies_text')?cookieInput:button};
  class FakeFormData extends Map{constructor(){super([['youtube_auth','file'],['youtube_cookies_text','synthetic']]);}}
  const c=harness(['retryDownloadWithAuth'],{FormData:FakeFormData,setBusy(){},showToast(){},selectJob:async()=>{},loadFormMemory:()=>({}),localStorage:{setItem(){}},api:async(url,options)=>calls.push(url)});
  await c.retryDownloadWithAuth({preventDefault(){},currentTarget:form});
  assert.deepEqual(calls,['/api/jobs/abc/exports/source-video/retry']);
  assert.equal(cookieInput.value,'');
});
test('detail contains one bound recovery form for completed or failed subtitle jobs',()=>{
  const blank=()=>'';
  const c=harness(['isYoutubeAuthFailure','renderYoutubeRecovery','buildDetailContext'],{
    unresolvedReviewRequiredCount:()=>0,isDeliveryArtifact:()=>false,
    renderBurnedVideoExport:blank,renderProgressView:blank,renderLiveStatus:blank,
    taskPresentation:()=>({}),workflowPosition:()=>1,renderWorkflowView:blank,
    renderTranslationSettings:blank,renderOptionalCapcutSource:blank,renderErrorBanner:blank,
    renderMetrics:blank,sourceLanguageLabel:()=>'',userSettings:{},appSettings:{},metricNumber:String
  });
  for(const status of ['completed','failed','ready_for_translation']) {
    const result=c.buildDetailContext({id:'abc',url:'u',status,inputs:{primary_srt:'source.srt'},options:{},exports:{source_video:{status:'failed',error_code:'youtube_auth_required'}}});
    assert.equal((result.jobActions.match(/class="youtube-recovery-form"/g)||[]).length,1,status);
    assert.match(result.jobActions,/data-recovery-target="source-video"/);
    assert.match(result.jobActions,/open-youtube-recovery/);
  }
});
