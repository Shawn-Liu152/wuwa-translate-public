// Behavioral regression tests for competing completion signals in web/static/app.js (q53).
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const app = fs.readFileSync(path.join(__dirname, '..', 'web', 'static', 'app.js'), 'utf8');

function deferred() {
  let resolve;
  const promise = new Promise(done => { resolve = done; });
  return {promise, resolve};
}

function harness({view = 'detail', dry = false} = {}) {
  const opts = {dry_run: dry};
  const running = {id:'focus', status:'running', generation:1, options:opts};
  const completed = {...running, status:'completed', review_pending_count:1,
    burn_review_ready:false, exports:{source_video:{status:'running'}}};
  const calls=[], pending=[], elements=new Map(), events=new Map(), rendered=[];
  let celebrations=0;
  const editor={text:'正在输入的修改'};
  const $ = key => {
    if (!elements.has(key)) elements.set(key, {
      classList:{contains: token => key==='#review' && token==='active' && view==='review', toggle() {}},
      setAttribute(){}, removeAttribute(){}, innerHTML:'', value:'',
    });
    return elements.get(key);
  };
  const c = {
    selectedJob:{...running}, allJobs:[{...running}], allRiskItems:[], riskItems:[],
    risksLoadedJobId:'focus', risksRequestVersion:0, jobsRequestVersion:0, riskPage:2,
    activeRiskKeys:{review:'', detail:''}, activeDetailTab:view==='detail'?'risk':'overview',
    $, CSS:{escape:String}, metricNumber:String, escapeHtml:String, updateVisibleJobCount(){},
    renderDetail(){}, renderJobSummary(){}, renderReviewTaskContext(){}, renderCurrentJobsListHtml(){return '';},
    updateBatchBar(){}, applyJobsListHtml(){}, syncUrl(){}, updateProgressView(){},
    jobMatchesCurrentFilters(){return false;}, renderDetailRiskTab(){},
    renderRiskPage(){editor.text=''; rendered.push(Array.from(c.riskItems, item => item.key));},
    applyRiskFilter:v=>v, celebrateCompletion:() => {celebrations++;},
    document:{querySelector(){return null;}, body:{classList:{toggle(){}}}},
    transport:{async get(endpoint){return endpoint==='/api/jobs' ? [structuredClone(completed)] : structuredClone(completed);}},
    stopStream(){}, render:{schedule(){}},
    createEventStream(){return {addEventListener:(kind,fn)=>events.set(kind,fn), close(){}};},
    api(endpoint){calls.push(endpoint); const d=deferred(); pending.push(d); return d.promise;},
    localSessionExpired:false, showToast(message){assert.fail(message);},
  };
  vm.createContext(c);
  for (const name of ['applySelectedJobRefresh','replaceJobCard','refreshSelectedJob','loadJobs','startStream','loadRisks']) {
    const fn = app.match(new RegExp(`(?:async )?function ${name}\\([^]*?^}`, 'm'));
    assert.ok(fn, name);
    vm.runInContext(fn[0],c);
  }
  return {c, calls, pending, completed, rendered, events, editor, $,
          celebrations:()=>celebrations};
}

const risk={key:'term', state:'review', review_required:true};
const tick=()=>new Promise(resolve => setImmediate(resolve));

test('global completion first opens the new required queue during video download only once', async () => {
  const h=harness();
  const stale=h.c.loadRisks();
  h.c.replaceJobCard(structuredClone(h.completed));
  await h.c.refreshSelectedJob('focus');
  assert.deepEqual(h.calls, ['/api/jobs/focus/risks','/api/jobs/focus/risks']);
  h.pending[1].resolve([risk]);
  await tick();
  h.pending[0].resolve([]);
  await stale;
  assert.deepEqual(h.rendered, [['term']]);
  assert.equal(h.c.selectedJob.exports.source_video.status,'running');
  assert.equal(h.c.selectedJob.burn_review_ready,false);
  assert.equal(h.c.riskPage,2);
  assert.equal(h.celebrations(),1);
});

test('selected status first and later card updates only read the queue once', async () => {
  const h=harness();
  h.c.startStream('focus');
  await h.events.get('status')();
  h.c.replaceJobCard(structuredClone(h.completed));
  h.pending[0].resolve([risk]);
  await tick();
  h.c.riskDirty=true;
  h.c.activeRiskKeys.detail='term';
  h.c.replaceJobCard({...structuredClone(h.completed), exports:{source_video:{status:'completed'}}});
  assert.deepEqual(h.calls, ['/api/jobs/focus/risks']);
  assert.deepEqual(h.rendered, [['term']]);
  assert.equal(h.c.activeRiskKeys.detail,'term');
  assert.equal(h.c.riskDirty,true);
  assert.equal(h.celebrations(),1);
});

test('polling first refreshes the already open independent Review view', async () => {
  const h=harness({view:'review'});
  await h.c.loadJobs({silent:true});
  assert.deepEqual(h.calls, ['/api/jobs/focus/risks']);
  h.pending[0].resolve([risk]);
  await tick();
  assert.deepEqual(h.rendered,[['term']]);
  assert.equal(h.c.selectedJob.exports.source_video.status,'running');
  assert.equal(h.celebrations(),1);
});

test('nonselected completion, closed review and dry-run completion do not fetch the queue', async () => {
  const h=harness({view:'overview'});
  h.c.replaceJobCard({...h.completed,id:'other'});
  assert.equal(h.c.selectedJob.status,'running');
  h.c.replaceJobCard(h.completed);
  assert.equal(h.c.risksLoadedJobId,'');
  const d=harness({dry:true});
  d.c.replaceJobCard(d.completed);
  assert.deepEqual(h.calls,[]);
  assert.deepEqual(d.calls,[]);
});

test('a delayed older job response cannot reset an open editor or trigger a second queue GET', async () => {
  const h=harness({view:'review'});
  const previous=structuredClone(h.c.selectedJob);
  const late=deferred();
  h.c.transport.get=()=>late.promise;
  const inFlight=h.c.refreshSelectedJob('focus');
  h.c.replaceJobCard(structuredClone(h.completed));
  assert.equal(h.pending.length,1);
  h.pending[0].resolve([risk]);
  await tick();
  h.editor.text='还未保存的修正';
  h.c.riskDirty=true;
  late.resolve(previous);
  await inFlight;
  assert.equal(h.c.selectedJob.status,'completed');
  h.c.replaceJobCard({...h.completed,generation:0});
  assert.equal(h.c.selectedJob.generation,1);
  h.c.replaceJobCard(structuredClone(h.completed));
  assert.deepEqual(h.calls,['/api/jobs/focus/risks']);
  assert.equal(h.editor.text,'还未保存的修正');
  assert.equal(h.c.riskDirty,true);
});

test('a newly completed retry refreshes risks even if its running notification was missed', async () => {
  const h=harness();
  h.c.selectedJob=structuredClone(h.completed);
  h.c.replaceJobCard({...structuredClone(h.completed),generation:2});
  assert.equal(h.c.selectedJob.generation,2);
  assert.equal(h.pending.length,1);
  h.pending[0].resolve([risk]);
  await tick();
  assert.deepEqual(h.rendered,[['term']]);
});
