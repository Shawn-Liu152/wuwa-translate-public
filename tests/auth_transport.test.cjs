const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const source = fs.readFileSync(path.join(__dirname, '../web/static/workbench-core.js'), 'utf8');

function harness({hash='#bootstrap=synthetic', respond=()=>Response.json({ok:true}), frameLoads=true}={}) {
  const calls=[],events=[],timers=new Map(),nodes=[],submissions=[];
  let nextTimer=0;
  const window={location:{hash,pathname:'/app',search:'?job=synthetic',origin:'http://127.0.0.1:8888'},
    history:{replaceState(){window.location.hash='';}},
    setTimeout(fn,ms){const id=++nextTimer;timers.set(id,{fn,ms});return id;},clearTimeout:id=>timers.delete(id),
    dispatchEvent:event=>events.push(event.type)};
  const makeDocument=()=>{
    const doc={createElement(tag){const el={tag,ownerDocument:doc,children:[],listeners:{},append(child){this.children.push(child);},
      addEventListener(name,handler){this.listeners[name]=handler;},
      remove(){this.removed=true;},submit(){submissions.push({method:this.method,action:this.action,target:this.target,
        ownerDocument:this.ownerDocument,input:this.children[0],liveFrames:nodes.filter(n=>n.tag==='iframe'&&!n.removed)});}};
      if(tag==='iframe')el.contentDocument=makeDocument();return el;},
      querySelector(){return {content:'same-origin'};},
      body:{append(...added){nodes.push(...added);for(const node of added)if(node.tag==='iframe'&&frameLoads)queueMicrotask(()=>node.listeners.load?.());}}};
    return doc;
  };
  const document=makeDocument();
  vm.runInNewContext(source,{window,document,URL,URLSearchParams,Headers,AbortController,TextDecoder,Blob,
    CustomEvent:class{constructor(type){this.type=type;}},console,
    fetch:async(url,options)=>{calls.push({url,options});if(url==='/api/session/bootstrap')return Response.json({csrf_token:'csrf',proof_token:'proof'});return respond(url,options);}});
  return {core:window.SubtitleWorkbenchCore,window,calls,events,timers,nodes,submissions,
    runTimer(ms){const entry=[...timers].find(([_id,t])=>t.ms===ms);assert.ok(entry,`timer ${ms} exists`);timers.delete(entry[0]);entry[1].fn();}};
}
const turn=()=>new Promise(resolve=>setImmediate(resolve));
async function until(predicate){for(let i=0;i<20;i++){if(predicate())return;await turn();}assert.ok(predicate(),'async operation settled');}

test('API GET and mutations carry memory-only proof; mutations additionally carry CSRF',async()=>{
  const h=harness();await h.core.apiRequest('/api/jobs');await h.core.apiRequest('/api/jobs',{method:'POST'});
  assert.equal(h.calls[1].options.headers.get('X-Subtitle-Proof'),'proof');
  assert.equal(h.calls[1].options.headers.get('X-Subtitle-CSRF'),null);
  assert.equal(h.calls[2].options.headers.get('X-Subtitle-Proof'),'proof');
  assert.equal(h.calls[2].options.headers.get('X-Subtitle-CSRF'),'csrf');
  assert.equal(h.window.proofToken,undefined);assert.equal(h.window.csrfToken,undefined);
});

test('fresh page without bootstrap cannot derive proof from a replayed cookie',async()=>{
  const h=harness({hash:''});await assert.rejects(h.core.apiRequest('/api/jobs'),{status:401});
  assert.equal(h.calls.length,0);
});

test('SSE handles split CRLF and multiline fields, then reconnects with the latest cursor',async()=>{
  const controllers=[];
  const h=harness({respond:()=>new Response(new ReadableStream({start(c){controllers.push(c);}}),{headers:{'content-type':'text/event-stream'}})});
  const stream=h.core.createEventStream('/api/jobs/synthetic/stream?after=1');const received=[];
  stream.onmessage=e=>received.push(e);await until(()=>controllers.length===1);
  controllers[0].enqueue(new TextEncoder().encode(': heartbeat\r\nid: 2\r\ndata: {"seq":2,\r'));
  controllers[0].enqueue(new TextEncoder().encode('\ndata: "text":"synthetic"}\r\n\r\n'));
  await until(()=>received.length===1);assert.equal(JSON.parse(received[0].data).seq,2);
  controllers[0].close();await until(()=>[...h.timers.values()].some(t=>t.ms===1500));h.runTimer(1500);
  await until(()=>controllers.length===2);
  assert.equal(h.calls.at(-1).url,'/api/jobs/synthetic/stream?after=2');
  assert.equal(h.calls.at(-1).options.headers.get('X-Subtitle-Proof'),'proof');
  assert.equal(h.calls.at(-1).options.headers.get('Last-Event-ID'),'2');stream.close();
});

test('SSE 401 expires the session and never schedules another connection',async()=>{
  const h=harness({respond:()=>Response.json({detail:'denied'},{status:401})});
  const stream=h.core.createEventStream('/api/job-events/stream');let failed=false;stream.onerror=()=>{failed=true;};
  await until(()=>failed);assert.deepEqual(h.events,['subtitle-session-expired']);
  assert.equal(h.timers.size,0);assert.equal(h.calls.length,2);stream.close();
});

test('closing SSE aborts the fetch and cancels the pending reader without retry',async()=>{
  let cancelled=false;
  const h=harness({respond:()=>new Response(new ReadableStream({cancel(){cancelled=true;}}),{headers:{'content-type':'text/event-stream'}})});
  const stream=h.core.createEventStream('/api/job-events/stream');await until(()=>h.calls.length===2);await turn();
  stream.close();await until(()=>cancelled);
  assert.equal(h.calls.at(-1).options.signal.aborted,true);assert.equal(h.timers.size,0);
});

test('SSE rejects oversized events before dispatching them',async()=>{
  const h=harness({respond:()=>new Response(`data: ${'x'.repeat(262145)}\n\n`,{headers:{'content-type':'text/event-stream'}})});
  const stream=h.core.createEventStream('/api/job-events/stream');let count=0,failed=false;
  stream.onmessage=()=>count++;stream.onerror=()=>{failed=true;};await until(()=>failed);
  stream.close();assert.equal(count,0);
});

test('thumbnail response is bounded even when Content-Length is absent',async()=>{
  let cancelled=false;
  const h=harness({respond:()=>new Response(new ReadableStream({start(c){c.enqueue(new Uint8Array(33));},cancel(){cancelled=true;}}),{headers:{'content-type':'image/png'}})});
  await assert.rejects(h.core.fetchThumbnail('/api/jobs/synthetic/artifacts/thumbnail',{maxBytes:32}),/过大/);
  assert.equal(h.calls.at(-1).options.headers['X-Subtitle-Proof'],'proof');assert.equal(cancelled,true);
});

test('native artifact download uses an iframe-targeted POST with a single-use ticket',async()=>{
  const h=harness({respond:()=>Response.json({ticket:'single-use-synthetic'})});
  await h.core.downloadArtifact('/api/jobs/synthetic/artifacts/video.mp4');
  assert.equal(h.calls.at(-1).url,'/api/jobs/synthetic/artifacts/video.mp4/download-ticket');
  assert.equal(h.calls.at(-1).options.method,'POST');
  assert.equal(h.submissions.length,1);const sent=h.submissions[0];
  assert.equal(sent.method,'POST');assert.equal(sent.action,'/api/artifact-download');
  assert.equal(sent.liveFrames.length,1);assert.equal(sent.target,sent.liveFrames[0].name);
  assert.equal(sent.ownerDocument,sent.liveFrames[0].contentDocument);
  assert.match(sent.liveFrames[0].srcdoc,/<meta name="referrer" content="same-origin">/);
  assert.ok(!sent.liveFrames[0].srcdoc.includes('single-use-synthetic'));
  assert.equal(sent.input.name,'ticket');assert.equal(sent.input.value,'single-use-synthetic');
  assert.ok(h.nodes.find(n=>n.tag==='form'));
});

test('credentials are never sent to another origin by any frontend transport',async()=>{
  const h=harness();
  await assert.rejects(h.core.apiRequest('http://127.0.0.1:9999/api/jobs'));
  await assert.rejects(h.core.fetchThumbnail('http://127.0.0.1:9999/api/jobs/synthetic/artifacts/thumbnail'));
  await assert.rejects(h.core.downloadArtifact('http://127.0.0.1:9999/api/jobs/synthetic/artifacts/video.mp4'));
  assert.equal(h.calls.length,0);
});

test('download frame initialization timeout removes the frame without submitting a ticket',async()=>{
  const h=harness({frameLoads:false,respond:()=>Response.json({ticket:'single-use-synthetic'})});
  const pending=h.core.downloadArtifact('/api/jobs/synthetic/artifacts/video.mp4');
  const failure=assert.rejects(pending,/初始化超时/);
  await until(()=>[...h.timers.values()].some(timer=>timer.ms===5000));h.runTimer(5000);
  await failure;
  assert.equal(h.submissions.length,0);assert.equal(h.nodes.find(n=>n.tag==='iframe').removed,true);
  assert.equal(h.timers.size,0);
});
