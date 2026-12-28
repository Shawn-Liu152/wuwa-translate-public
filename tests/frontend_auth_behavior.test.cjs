const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const source = fs.readFileSync(path.join(__dirname, '../web/static/app.js'), 'utf8');

function install(context, ...names) {
  vm.createContext(context);
  for (const name of names) {
    const match = source.match(new RegExp(`(?:async )?function ${name}\\([^]*?^}`, 'm'));
    assert.ok(match, `production function ${name} exists`);
    vm.runInContext(match[0], context);
  }
  return context;
}

test('reconnect restores task streams in the current page without replaying mutations', async () => {
  const calls = [];
  const c = install({
    window: {SubtitleWorkbenchCore: {reconnectLocalSession: async () => calls.push('session')},
      location: {reload() {throw Error('reload destroys proof');}}},
    localSessionExpired: true, selectedJob: {id:'synthetic', status:'running'},
    $: () => ({close() {calls.push('close');}}),
    loadJobs: async () => calls.push('jobs'), refreshSelectedJob: async () => calls.push('detail'),
    startGlobalJobStream: () => calls.push('global'), startStream: id => calls.push(`stream:${id}`),
    refreshHealth: async () => calls.push('health'),
  }, 'reconnectPageSession');
  await c.reconnectPageSession();
  assert.equal(c.localSessionExpired, false);
  assert.ok(calls.includes('global'));
  assert.ok(calls.includes('stream:synthetic'));
  assert.ok(calls.includes('jobs'));
  assert.ok(calls.includes('detail'));
  assert.ok(calls.includes('health'));
  assert.equal(calls[0], 'session');
});

test('both global and task SSE use the authenticated fetch transport', () => {
  const streams = [], c = install({
    localSessionExpired:false, globalJobEventSource:null, eventSource:null,
    selectedJob:{id:'synthetic', logs:[{seq:7}], status:'running'},
    createEventStream: url => {const stream={url,close(){},addEventListener(){}};streams.push(stream);return stream;},
    stopStream() {}, noteStreamSuccess() {}, noteStreamFailure() {}, render:{schedule(){}},
  }, 'startGlobalJobStream', 'startStream');
  c.startGlobalJobStream(); c.startStream('synthetic');
  assert.deepEqual(streams.map(s => s.url), ['/api/job-events/stream', '/api/jobs/synthetic/stream?after=7']);
});

test('download click posts one ticket request and never navigates to the artifact GET', async () => {
  let finish, posts=0, prevented=0;
  const link={dataset:{},attrs:{},setAttribute(k,v){this.attrs[k]=v;},removeAttribute(k){delete this.attrs[k];},
    getAttribute(){return '/api/jobs/synthetic/artifacts/video.mp4';}};
  const c=install({downloadArtifact: async path => {
    assert.equal(path,'/api/jobs/synthetic/artifacts/video.mp4'); posts++;
    await new Promise(resolve => {finish=resolve;});
  }, showToast(){}}, 'handleArtifactDownload');
  const event={target:{closest:()=>link},preventDefault(){prevented++;}};
  const pending=c.handleArtifactDownload(event);
  await c.handleArtifactDownload(event);
  assert.equal(posts,1); assert.equal(prevented,2); assert.equal(link.attrs['aria-busy'],'true');
  finish(); await pending;
  assert.equal(link.dataset.downloading,undefined); assert.equal(link.attrs['aria-busy'],undefined);
});

function thumbnailHarness() {
  const calls=[], revocations=[], pending=[];
  const c=install({
    thumbnailRequests:new Map(), AbortController, localSessionExpired:false,
    URL:{createObjectURL(){return `blob:synthetic-${calls.length}`;},revokeObjectURL:url=>revocations.push(url)},
    fetchThumbnail:(path,options)=>{calls.push({path,options});return new Promise(resolve=>pending.push(resolve));},
    showThumbnailPlaceholder(image){image.failed=true;},
  }, 'releaseThumbnail', 'hydrateThumbnails');
  const image=()=>({dataset:{thumbnail:'/api/jobs/synthetic/artifacts/thumbnail'},isConnected:true,handlers:{},
    addEventListener(name,cb){this.handlers[name]=cb;}});
  return {c,calls,revocations,pending,image};
}

test('thumbnail fetch is authenticated once and object URL is revoked after image load', async () => {
  const h=thumbnailHarness(), image=h.image(), root={querySelectorAll:()=>[image]};
  h.c.hydrateThumbnails(root); h.c.hydrateThumbnails(root);
  assert.equal(h.calls.length,1); assert.ok(h.calls[0].options.signal);
  h.pending[0](new Blob(['synthetic'])); await new Promise(r=>setImmediate(r));
  assert.match(image.src,/^blob:/); image.handlers.load();
  assert.deepEqual(h.revocations,[image.src]);
  h.c.hydrateThumbnails(root); assert.equal(h.calls.length,1);
});

test('removing a thumbnail aborts pending work and stale blobs cannot replace a new task', async () => {
  const h=thumbnailHarness(), image=h.image();
  h.c.hydrateThumbnails({querySelectorAll:()=>[image]});
  image.isConnected=false;
  h.c.hydrateThumbnails({querySelectorAll:()=>[]});
  assert.equal(h.calls[0].options.signal.aborted,true);
  h.pending[0](new Blob(['synthetic'])); await new Promise(r=>setImmediate(r));
  assert.equal(image.src,undefined); assert.equal(h.c.thumbnailRequests.size,0);
});

test('Session ID provider errors show fixed guidance and never echo an upstream body', () => {
  const guidance = source.match(/const ERROR_GUIDANCE = \{[^]*?^};/m);
  const c = {};
  vm.createContext(c); vm.runInContext(guidance[0],c);
  install(c,'errorGuidance');
  const result = c.errorGuidance({status:'failed',error_code:'provider_session_required',
    error:'SYNTHETIC UPSTREAM BODY secret=do-not-echo',upstream_status:400});
  assert.match(result.reason,/Session ID/);
  assert.doesNotMatch(result.reason,/UPSTREAM|secret=/);
  assert.match(result.action,/服务地址/);
  assert.match(result.action,/重试或重新输入 Key 无法解决/);
  assert.equal(result.actionView,'settings');
});
