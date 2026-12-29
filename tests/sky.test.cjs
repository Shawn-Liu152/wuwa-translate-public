const test = require('node:test');
const assert = require('node:assert/strict');
const studio = require('../web/static/sky.js');

test('appearance is bounded, default light and contains no images', () => {
  assert.deepEqual(studio.prefs(), {theme:'day', mode:'light', alpha:38, blur:24, face:'glasses', notify:false});
  assert.deepEqual(studio.prefs({theme:'x', mode:'black', face:'url'}),studio.prefs());
  const saved=studio.prefs({theme:'custom',mode:'dark',blur:90,alpha:-1,face:'custom',image:'not persisted'});
  assert.deepEqual(saved,{theme:'custom',mode:'dark',blur:48,alpha:0,face:'custom',notify:false});
});
test('paste accepts standalone web URLs without credentials',()=>{
  for (const u of ['https://www.bilibili.com/video/abc','https://youtu.be/abc']) assert.equal(studio.videoLink(' '+u+' '),u);
  for (const u of ['file:///a.mp4','javascript:alert(0)','http://u:p@localhost','https://example.org/ a','word']) assert.equal(studio.videoLink(u),'');
});
test('file drop preserves SRT order and fails closed on ambiguity',()=>{
  const media={name:'1.MP4'},a={name:'a.SRT'},b={name:'b.srt'};
  assert.deepEqual(studio.categorize([a,media,b]),{clips:[media],subtitles:[a,b]});
  assert.equal(studio.categorize([{name:'audio.flac'}]).clips.length,1);
  for(const set of [[],[media,media],[a,b,b],[{name:'bad.exe'}]])assert.equal(studio.categorize(set),null);
});
test('page title switches between progress, work remaining and idle',()=>{
  assert.match(studio.titleFor('视频',78,4),/^\[78%\] 视频/);
  assert.match(studio.titleFor(null,null,2),/^\[待审 2\]/);
  assert.doesNotMatch(studio.titleFor(null,null,0),/待审/);
});
test('notifications require a transition and ignore replay or stale events',()=>{
  const a={generation:3,done:false},b={...a,done:true,review:true};
  assert(!studio.statusTransition(undefined,b));
  assert(studio.statusTransition(a,b));
  assert(!studio.statusTransition(b,b));
  assert(!studio.statusTransition(a,{...b,generation:2}));
  assert(studio.statusTransition(b,{...b,burned:true}));
});
test('undo cancels the delayed write and is idempotent even at the deadline',()=>{
  let calls=0,restored=0,cb;
  const undo=studio.delayed(()=>calls++,()=>restored++,(fn,t)=>{cb=fn;assert.equal(t,5000);return 7;},id=>assert.equal(id,7));
  assert(undo());cb();assert(!undo());assert.equal(calls,0);assert.equal(restored,1);
});
test('elapsed review commits exactly once and cannot promise late undo',()=>{
  let cb,calls=0;
  const undo=studio.delayed(()=>calls++,assert.fail,fn=>{cb=fn;});
  cb();cb();assert(!undo());assert.equal(calls,1);
});
test('restore uses first translation in preference to the edited draft',()=>{
  assert.equal(studio.original({translated:'原译',manual_text:'修改',round2_text:'建议'}),'原译');
});
test('preview preserves line breaks and literal markup',()=>{
  assert.equal(studio.previewText('甲\r\n<乙>\n丙'),'甲\n<乙>\n丙');
});
test('term entry enforces both sides and the active language',()=>{
  assert.throws(()=>studio.termPayload(' ','菲比','ja','人物'));
  assert.deepEqual(studio.termPayload(' フィービー ','菲比','ja','人物'),{english:'フィービー',chinese:'菲比',category:'人物',game:'wuwa',source_language:'ja',target_language:'zh-CN'});
});
test('search matches both languages and keyboard wraps in either direction',()=>{
  const rows=[{english:'Phoebe',chinese:'菲比'}];
  for(const q of ['pho','菲比'])assert.deepEqual(studio.matchTerms(q,rows),rows);
  assert.equal(studio.cycle(0,-1,3),2);assert.equal(studio.cycle(2,1,3),0);assert.equal(studio.cycle(0,1,0),0);
  assert(studio.isEditor({closest:sel=>sel.includes('textarea')}));
  assert(!studio.isEditor({}));
});
test('only an authoritative completed non-dry job can show delivery',()=>{
  const job={status:'completed',id:'a',review_pending_count:0,burn_review_ready:true};
  assert(studio.canFinish(job,'a',[],0));
  assert(!studio.canFinish(job,'b',[],0));
  assert(!studio.canFinish(job,'a',[],1));
  for(const state of ['pending','failed','review'])assert(!studio.canFinish(job,'a',[{state,review_required:true}],0));
  for(const patch of [{burn_review_ready:undefined},{burn_review_ready:false},{status:'running'},{options:{dry_run:true}},{review_pending_count:1},{review_pending_count:undefined}]){
    assert(!studio.canFinish({...job,...patch},'a',[],0));
  }
});
test('copy attribution deliberately excludes media file paths',()=>{
  assert.equal(studio.citation({metadata:{title:'素材'},url:'https://example.org/',inputs:{video:'private'}},'韩语',77),'素材\nhttps://example.org/\n韩语 → 简体中文 · 77 句');
});
test('per-task term overrides parse shorthand and JSON while rejecting invalid input',()=>{
  assert.equal(studio.parseTermOverrides('  \n '),null);
  assert.deepEqual(studio.parseTermOverrides('Amethyst=哀莫西什\nReze：蕾塞，New Fed -> 新联邦'),{Amethyst:'哀莫西什',Reze:'蕾塞','New Fed':'新联邦'});
  assert.deepEqual(studio.parseTermOverrides('{"Amethyst":"哀莫西什"}'),{Amethyst:'哀莫西什'});
  assert.throws(()=>studio.parseTermOverrides('Amethyst=哀莫西什\namethyst=重复'));
  assert.throws(()=>studio.parseTermOverrides('坏格式没有分隔符'));
  assert.throws(()=>studio.parseTermOverrides('Amethyst=【注入】'));
});
test('cover artifact selection prefers youtube_thumbnail then thumbnail',()=>{
  assert.equal(studio.coverArtifactKey({artifacts:{youtube_thumbnail:'a.jpg',thumbnail:'b.jpg'}}),'youtube_thumbnail');
  assert.equal(studio.coverArtifactKey({artifacts:{thumbnail:'b.jpg'}}),'thumbnail');
  assert.equal(studio.coverArtifactKey({artifacts:{}}),'');
});
test('entity group chips dedupe, enforce count>=2 and cap display count',()=>{
  const chips=studio.entityGroupChips({unknown_entity_groups:[
    {term:'Reze',count:8},{term:'reze',count:8},{term:'Solo',count:1},
    {term:'Amethyst',count:3,ids_truncated:true}
  ]});
  assert.deepEqual(chips,[{term:'Reze',count:8,truncated:false},{term:'Amethyst',count:3,truncated:true}]);
});
