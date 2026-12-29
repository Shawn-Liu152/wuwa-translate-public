/* Browser-only presentation and interactions. No task or media data is put into preferences. */
(function (root) {
  'use strict';
  const themes = ['day', 'stars', 'phoebe', 'plain', 'custom'];
  const defaults = {theme:'day', mode:'light', alpha:38, blur:24, face:'glasses', notify:false};
  const clamp = (n, max, fallback) => Number.isFinite(n) ? Math.max(0, Math.min(max,n)) : fallback;
  function prefs(value) {
    const p = value || {};
    return {theme:themes.includes(p.theme) ? p.theme : 'day', mode:p.mode==='dark'?'dark':'light',
      alpha:clamp(p.alpha,100,38), blur:clamp(p.blur,48,24),
      face:['glasses','jiubi','custom'].includes(p.face)?p.face:'glasses', notify:p.notify===true};
  }
  function videoLink(value) {
    try {
      const url = new URL(value.trim());
      return /^https?:$/.test(url.protocol) && !url.username && !url.password && !/\s/.test(value.trim()) ? url.href : '';
    } catch {return '';}
  }
  function categorize(files) {
    const clips=[], subtitles=[];
    for(const f of files) {
      if (/\.srt$/i.test(f.name)) subtitles.push(f);
      else if (/^(video|audio)\//.test(f.type) || /\.(mp4|mkv|mov|webm|avi|m4v|wav|flac|aac|m4a|mp3|ogg|opus)$/i.test(f.name)) clips.push(f);
      else return null;
    }
    return (clips.length || subtitles.length) && clips.length<=1 && subtitles.length<=2 ? {clips, subtitles} : null;
  }
  const pending = x => Boolean(x?.review_required && ['pending','review','failed'].includes(x.state));
  function canFinish(job,id,items,waiting) {
    return Boolean(job && job.id===id && job.status==='completed' && !job.options?.dry_run &&
      job.burn_review_ready===true && !waiting && !items.some(pending) && job.review_pending_count===0);
  }
  function statusTransition(old,next) {
    return !!old && next.generation>=old.generation && next.done && (!old.done ||
      next.generation!==old.generation || (!old.review && next.review) || (!old.burned && next.burned));
  }
  function titleFor(name,progress,remaining) {
    if(name) return '[' + clamp(progress,100,0) + '%] ' + name + ' - 字幕工作台';
    return (remaining ? '[待审 ' + remaining + '] ' : '') + '鸣潮字幕工作台';
  }
  function citation(job,lang,n) {
    return [job.custom_name||job.metadata?.title||'本地素材',job.url||job.metadata?.webpage_url||'',
      lang+' → 简体中文 · '+n+' 句'].filter(Boolean).join('\n');
  }
  function delayed(commit,cancel,schedule=setTimeout,clear=clearTimeout) {
    let live=true;
    const id=schedule(()=>{if(live){live=false;commit();}},5000);
    return ()=>{if(!live)return false;live=false;clear(id);cancel();return true;};
  }
  const isEditor = el => !!el?.closest?.('input,textarea,select,[contenteditable]:not([contenteditable="false"]),[role=textbox]');
  const matchTerms=(q, list) => list.filter(t=>[t.english,t.chinese].join(' ').toLowerCase().includes(q.toLowerCase()));
  const cycle=(i,step,size)=>size?(i+step+size)%size:0;
  function termPayload(source,zh,lang,category) {
    if(!source.trim()||!zh.trim()) throw Error('请填写原文词和中文译名');
    return {english:source.trim(),chinese:zh.trim(),game:'wuwa',category,source_language:lang,target_language:'zh-CN'};
  }
  const original = x => x.translated || x.round2_text || '';
  const previewText = value => value.replace(/\r\n?/g,'\n');
  function cleanHint(value, limit, label) {
    const text = String(value ?? '').trim();
    if (!text || text.length > limit || /[\u0000-\u001f【】]/.test(text)) {
      throw Error(label + '须为单行纯文本，不含【】或控制字符，长度不超过 ' + limit);
    }
    return text;
  }
  function parseTermOverrides(raw) {
    const text = String(raw ?? '').trim();
    if (!text) return null;
    let pairs;
    if (text.startsWith('{')) {
      let obj;
      try { obj = JSON.parse(text); } catch { throw Error('临时词对 JSON 格式无效'); }
      if (!obj || typeof obj !== 'object' || Array.isArray(obj)) throw Error('临时词对需要对象格式');
      pairs = Object.entries(obj);
    } else {
      pairs = [];
      for (const chunk of text.split(/[\r\n,;；，]+/)) {
        const line = chunk.trim();
        if (!line) continue;
        const m = line.match(/^(.+?)(?:\s*(?:->|=>|=|：|:)\s*)(.+)$/);
        if (!m) throw Error('临时词对请写成“原文=中文”，例如 Amethyst=哀莫西什');
        pairs.push([m[1], m[2]]);
      }
    }
    if (!pairs.length) return null;
    if (pairs.length > 100) throw Error('临时词对最多支持 100 对');
    const out = {}, seen = new Set();
    for (const [k, v] of pairs) {
      const term = cleanHint(k, 80, '临时词对原文');
      const key = term.toLowerCase();
      if (seen.has(key)) throw Error('临时词对包含重复词：' + term);
      seen.add(key);
      out[term] = cleanHint(v, 100, '临时词对译名');
    }
    return out;
  }
  function coverArtifactKey(job) {
    const artifacts = job?.artifacts;
    if (!artifacts || typeof artifacts !== 'object') return '';
    if (artifacts.youtube_thumbnail) return 'youtube_thumbnail';
    if (artifacts.thumbnail) return 'thumbnail';
    return '';
  }
  function entityGroupChips(item) {
    const raw = item?.unknown_entity_groups;
    if (!Array.isArray(raw)) return [];
    const seen = new Set(), out = [];
    for (const g of raw) {
      const term = String(g?.term || '').trim();
      const count = Number(g?.count || 0);
      if (!term || count < 2) continue;
      const key = term.toLowerCase();
      if (seen.has(key)) continue;
      seen.add(key);
      out.push({term, count, truncated: Boolean(g?.ids_truncated)});
      if (out.length >= 6) break;
    }
    return out;
  }
  if (typeof module==='object' && module.exports) {
    module.exports={prefs,videoLink,categorize,pending,canFinish,statusTransition,titleFor,citation,delayed,isEditor,matchTerms,cycle,termPayload,original,previewText,parseTermOverrides,coverArtifactKey,entityGroupChips};
    return;
  }
  const paths = {
    search:'M16 16l5 5 M18 10.5a7.5 7.5 0 1 1-15 0 7.5 7.5 0 0 1 15 0',
    picture:'M5 4h14q2 0 2 2v12q0 2-2 2H5q-2 0-2-2V6q0-2 2-2M3 17l6-6 4 4 3-3 5 5M17 8a1 1 0 1 1-2 0 1 1 0 0 1 2 0',
    add:'M12 5v14M5 12h14', video:'M5 5h14q2 0 2 2v10q0 2-2 2H5q-2 0-2-2V7q0-2 2-2M10 10l4 2-4 2z',
    download:'M12 3v13m-5-5 5 5 5-5M4 20h16', upload:'M12 16V4m-5 5 5-5 5 5M4 20h16',
    more:'M5 12h.1m7 0h.1m7 0h.1', reload:'M20 6v5h-5M20 11a8 8 0 1 0-1 5',
    sliders:'M4 8h5m4 0h7M4 16h9m4 0h3M9 6v4h4V6zM13 14v4h4v-4z',
    restore:'M4 4v6h6M4 10a8 8 0 1 1 1 7', check:'M4 12l5 5 11-11',
    preview:'M4 5h16v14H4zM7 13h10m-8 3h6',folder:'M3 6V4h7l2 3h9v12H3z',
    launch:'M9 5h10v10M19 5 5 19',copy:'M9 9h11v11H9zM15 6V4H4v11h2',
    bell:'M4 17h16l-2-4V9a6 6 0 1 0-12 0v4zM10 20q2 2 4 0',
    play:'M7 5v14l12-7z', sound:'M3 10v4m4-8v12m5-15v18m5-15v12m4-8v4',
  };
  const svg=name=>'<svg aria-hidden="true" viewBox="0 0 24 24" fill="'+(name==='play'?'currentColor':'none')+'" stroke="currentColor" stroke-width="'+(name==='more'?3.3:1.8)+'" stroke-linejoin="round" stroke-linecap="round"><path d="'+paths[name]+'"/></svg>';
  const one=s=>document.querySelector(s);
  const all=s=>Array.from(document.querySelectorAll(s));
  const on=(id,fn)=>one('#'+id)?.addEventListener('click',fn);
  const html=s=>escapeHtml(String(s??''));
  const storeKey='wuwa.studio.appearance.v1';
  let settings=prefs(), viewName='workbench', details=false, lastId='', lastDone='', lastSearch=0;
  const snapshots=new Map(), objects={}, edits=new Map(), held=new Map();
  let dbPromise;
  function asset(key,file) {
    if(!dbPromise)dbPromise=new Promise((resolve,reject)=>{
      const req=indexedDB.open('wuwa-studio-images',1);
      req.onupgradeneeded=()=>req.result.createObjectStore('images');
      req.onsuccess=()=>resolve(req.result);
      req.onerror=()=>reject(req.error);
    });
    return dbPromise.then(db=>new Promise((resolve,reject)=>{
      const tx=db.transaction('images',file===undefined?'readonly':'readwrite');
      const store=tx.objectStore('images');
      const req=file===undefined?store.get(key):file===null?store.delete(key):store.put(file,key);
      tx.oncomplete=()=>resolve(req.result);
      tx.onabort=()=>reject(tx.error);
    }));
  }
  function savePrefs() {
    try {localStorage.setItem(storeKey,JSON.stringify(settings));}
    catch {showToast('浏览器未允许保存偏好','warning');}
    paint();
  }
  function useImage(key,file) {
    if(objects[key]) URL.revokeObjectURL(objects[key]);
    objects[key]=file?URL.createObjectURL(file):'';
  }
  function paint() {
    const {theme,mode,face,alpha,blur}=settings;
    const body=document.body;
    body.dataset.theme=theme;
    body.dataset.glass=mode;
    body.style.setProperty('--fog',blur+'px');
    const base=(theme==='day'||theme==='plain') ? .996 : .90;
    body.style.setProperty('--density',String(base-alpha*.002));
    body.style.setProperty('--tint',String(.97-alpha*.0027));
    one('#wall').style.backgroundImage=theme==='custom'&&objects.wall?'url("'+objects.wall+'")':'';
    one('#portrait img').src=face==='custom'&&objects.face?objects.face:'/static/assets/'+(face==='jiubi'?'phoebe-jiubi.png':'phoebe-glasses-cover.jpg');
    for(const key of ['theme','mode','face']) for(const btn of all('button[data-'+key+']'))
      btn.setAttribute('aria-pressed',String(btn.dataset[key]===settings[key]));
    one('#wall-status').textContent=theme==='custom'?'自定义已启用':'';
    one('#glass-alpha').value=alpha;
    one('#glass-blur').value=blur;
    const yes=Boolean(settings.notify && root.Notification?.permission==='granted');
    one('#notifications').setAttribute('aria-pressed',yes);
    one('#notifications span').textContent=yes?'开':'关';
  }
  function popup(id) {
    const dialog=one('#'+id);
    if(!dialog.open)dialog.showModal();
  }
  function appearance() {
    try {settings=prefs(JSON.parse(localStorage.getItem(storeKey)));}catch{}
    paint();
    for(const [key,field,pick] of [['wall','theme','appearance'],['face','face','avatar-picker']]) {
      const dialog=one('#'+pick), input=one('#'+key+'-file');
      if(settings[field]==='custom')asset(key).then(file=>{
        if(!file)throw Error();
        if(settings[field]==='custom'){useImage(key,file);paint();}
      }).catch(()=>{settings[field]=defaults[field];paint();});
      on('pick-'+key,()=>input.click());
      input.onchange=async()=>{
        const file=input.files[0];input.value='';
        if(!file)return;
        try {
          if(!['image/jpeg','image/png','image/webp'].includes(file.type))throw Error();
          const bmp=await createImageBitmap(file);bmp.close();
          await asset(key,file);
          useImage(key,file);settings[field]='custom';savePrefs();
          dialog.querySelector('small').textContent='';
          if(key==='face')dialog.close();
        }catch {dialog.querySelector('small').textContent='图片无法保存，请检查格式和浏览器存储空间。';}
      };
    }
    on('portrait',()=>popup('avatar-picker'));
    on('wall-open',()=>popup('appearance'));
    for(const key of ['theme','face','mode'])for(const btn of all('button[data-'+key+']')) btn.onclick=()=>{
      settings[key]=btn.dataset[key];savePrefs();
      if(key==='face')one('#avatar-picker').close();
    };
    on('reset-wall',()=>{
      Object.assign(settings,{theme:'day',mode:'light',alpha:38,blur:24});
      useImage('wall',null);savePrefs();asset('wall',null).catch(()=>{});
    });
    for(const field of ['blur','alpha']) one('#glass-'+field).oninput=e=>{
      settings[field]=Number(e.target.value);savePrefs();
    };
    on('notifications',async()=>{
      try {
        if(settings.notify && root.Notification?.permission==='granted')settings.notify=false;
        else settings.notify=!!root.Notification && await Notification.requestPermission()==='granted';
      }catch {settings.notify=false;}
      savePrefs();
    });
  }
  function ingest() {
    const layer=one('#drop-layer');
    document.addEventListener('paste',event=>{
      if(isEditor(event.target)||one('dialog[open]:not(#new-task-dialog)'))return;
      const link=videoLink(event.clipboardData?.getData('text/plain')||'');
      if(!link)return;
      event.preventDefault();
      openNewTaskDialog('url');
      const input=one('#video-url');
      input.value=link;input.dispatchEvent(new Event('input',{bubbles:true}));input.focus();input.select();
    });
    const files=e=>[...e.dataTransfer.types].includes('Files');
    let depth=0;
    function hide(){depth=0;layer.hidden=true;}
    window.addEventListener('dragenter',e=>{
      if(!files(e))return;
      e.preventDefault();depth++;
      if(!one('dialog[open]:not(#new-task-dialog)'))layer.hidden=false;
    });
    window.addEventListener('dragover',e=>{if(files(e)){e.preventDefault();e.dataTransfer.dropEffect='copy';}});
    window.addEventListener('dragleave',()=>{if(--depth<=0)hide();});
    window.addEventListener('dragend',hide);
    window.addEventListener('blur',hide);
    window.addEventListener('drop',e=>{
      hide();if(!files(e))return;
      e.preventDefault();
      if(one('dialog[open]:not(#new-task-dialog)'))return;
      const result=categorize(e.dataTransfer.files);
      if(!result)return showToast('请选择一个媒体文件和最多两份 SRT','warning');
      openNewTaskDialog('upload');
      const assign=(id,file)=>{
        if(!file)return;
        const dt=new DataTransfer();dt.items.add(file);
        const input=one('#'+id);input.files=dt.files;input.dispatchEvent(new Event('change',{bubbles:true}));
      };
      const second=one('#capcut-upload').files.length&&!one('#whisper-upload').files.length&&result.subtitles.length===1;
      assign(second?'whisper-upload':'capcut-upload',result.subtitles[0]);
      assign('whisper-upload',result.subtitles[1]);assign('video-upload',result.clips[0]);
    });
  }

  function shortcuts() {
    const keys=[['搜索任务和术语','Ctrl / ⌘ + K'],['粘贴视频链接','Ctrl / ⌘ + V'],['下一句 / 上一句','J / K'],['听原声','P'],['编辑中文字幕','E'],['放行当前句','Enter'],['采用原译 / 建议','1 / 2'],['编辑框内换行','Shift + Enter'],['关闭浮层','Esc'],['快捷键','?']];
    one('#key-map').innerHTML=keys.map(([name,key])=>'<div>'+name+'<kbd>'+key+'</kbd></div>').join('');
    for(const id of ['keys-open','settings-keys','review-keys'])on(id,()=>popup('key-sheet'));
    const spot=one('#spot'), input=one('#spot-query'), box=one('#matches');
    let results=[], cursor=0, debounceId;
    function highlight() {
      [...box.children].forEach((el,i)=>el.setAttribute('aria-selected',i===cursor));
      const active=box.children[cursor];
      if(active && results.length){
        input.setAttribute('aria-activedescendant',active.id);
        active.scrollIntoView({block:'nearest'});
      }else input.removeAttribute('aria-activedescendant');
    }
    function draw() {
      box.innerHTML=results.length?results.map((item,i)=>'<button id="match-'+i+'" role="option" tabindex="-1" data-index="'+i+'"><span>'+html(item.label)+'</span><small>'+html(item.kind)+'</small></button>').join(''):'<p>没有匹配项</p>';
      highlight();
    }
    async function search() {
      const id=++lastSearch, q=input.value.trim().toLowerCase();
      cursor=0;
      results=allJobs.filter(j=>jobTitle(j).toLowerCase().includes(q)).slice(0,8)
        .map(j=>({label:jobTitle(j),kind:'任务',job:j.id}));
      draw();
      clearTimeout(debounceId);
      if(!q)return;
      debounceId=setTimeout(async()=>{
        const lookups=await Promise.allSettled(['en','ja','ko'].map(async lang=>{
          const rows=await api('/api/glossary?'+new URLSearchParams({source_language:lang,target_language:'zh-CN',q}));
          return matchTerms(q,rows).slice(0,5).map(t=>({lang,word:t.english,label:t.english+' · '+t.chinese,kind:sourceLanguageLabel(lang)+'术语'}));
        }));
        if(id!==lastSearch||!spot.open)return;
        for(const res of lookups)if(res.status==='fulfilled')results.push(...res.value);
        draw();
      },150);
    }
    async function go(i) {
      const item=results[i];if(!item)return;
      spot.close();
      if(item.job){
        await activateView('workbench');
        if(!one('#workbench.active'))return;
        one('#job-search').value='';one('#job-status-filter').value='';jobSummaryFilter='';
        await selectJob(item.job);
        await loadJobs({silent:true});
        one('.job.selected')?.scrollIntoView({block:'nearest'});
      } else {
        one('#glossary-search').value=item.word;
        one('#glossary-source-language').value=item.lang;
        await activateView('glossary');
      }
    }
    box.onclick=e=>{const el=e.target.closest('button');if(el)go(Number(el.dataset.index));};
    const open=()=>{popup('spot');input.value='';input.focus();search();};
    on('spot-open',open);
    input.oninput=search;
    input.onkeydown=e=>{
      if(e.isComposing)return;
      if(e.key==='Enter'){e.preventDefault();go(cursor);}
      if(['ArrowUp','ArrowDown'].includes(e.key)){
        e.preventDefault();cursor=cycle(cursor,e.key==='ArrowDown'?1:-1,results.length);highlight();
      }
    };
    document.addEventListener('keydown',e=>{
      if(e.isComposing || one('dialog[open]'))return;
      const hot=(e.ctrlKey||e.metaKey)&&e.key.toLowerCase()==='k';
      if(hot || e.key==='?'&&!isEditor(e.target)){
        e.preventDefault();e.stopPropagation();
        if(hot)open();else popup('key-sheet');
        return;
      }
      if(!document.body.classList.contains('focus-mode')||isEditor(e.target)||e.altKey||e.metaKey||e.ctrlKey)return;
      const card=one('#risk-list .risk.is-active:not([hidden])');
      if(!card || document.body.classList.contains('cleared'))return;
      if(e.key==='Enter'&&e.target.closest('button,a,summary'))return;
      if(['j','k','arrowup','arrowdown','enter'].includes(e.key.toLowerCase())){
        e.preventDefault();e.stopPropagation();
        if(e.key==='Enter'){if(!e.repeat)saveRiskCard(card,'resolved');}
        else step(card,['k','arrowup'].includes(e.key.toLowerCase())?-1:1);
      }
    },true);
  }

  function jobs(rows) {
    if(!Array.isArray(rows))return;
    let remaining=0, running;
    for(const j of rows) {
      if(j.archived||j.options?.dry_run)continue;
      const count=unresolvedReviewRequiredCount(j), done=j.status==='completed';
      const burn=j.exports?.burned_video;
      if(done)remaining+=count;
      const now={done,review:count>0,burned:burn?.status==='completed',generation:Number(j.generation||0)};
      if(statusTransition(snapshots.get(j.id),now)&&settings.notify&&root.Notification?.permission==='granted'){
        try{new Notification(now.burned?'压制完成':now.review?'字幕待审':'翻译完成',{body:jobTitle(j),tag:'sub-'+j.id});}catch{}
      }
      snapshots.set(j.id,now);
      if(j.status==='running'||burn?.status==='running'){
        if(!running||j.id===selectedJob?.id)running=[jobTitle(j),burn?.status==='running'?Number(burn.progress):translationProgress(j).progressPercent];
      }
    }
    document.title=titleFor(running?.[0],running?.[1],remaining);
    const badge=one('#risk-nav-count');
    badge.hidden=!remaining;badge.textContent=remaining;
  }
  const language=j=>(j.options?.source_language||'en').toUpperCase()+' → ZH';
  const countLabel=j=>j.metrics?.quality?.union_subtitles?j.metrics.quality.union_subtitles+' 句':'';
  function compact(j){
    const need=unresolvedReviewRequiredCount(j), done=j.status==='completed';
    const burn=j.exports?.burned_video, burning=burn?.status==='running';
    const {total,progressPercent}=translationProgress(j);
    const percent=burning?clamp(Number(burn.progress),100,0):progressPercent;
    const show=burning||j.status==='running'&&total>0;
    const label=burning?'压制 '+percent+'%':done&&need?need+' 必审':j.status==='running'&&total?'翻译 '+percent+'%':STATUS_LABELS[j.status]||j.status;
    return '<span class="compact"><span><b>'+html(jobTitle(j))+'</b><em class="'+(burning?'':done&&need?'gold':done?'green':j.status==='failed'?'red':'')+'">'+html(label)+'</em></span><small>'+html([language(j),countLabel(j)].filter(Boolean).join(' · '))+'</small>'+
      (show?'<progress max="100" value="'+percent+'"></progress>':'')+'</span>';
  }
  function view(name) {
    viewName=name;
    const sub=['settings','prompt','guide','faq'].includes(name);
    one('.subnav').hidden=!sub;
    one('#general-tab').classList.toggle('active',name==='settings');
    one('header [data-view=settings]').classList.toggle('section-active',sub);
    document.body.classList.toggle('subpages',sub);
    details=false;sync();
  }
  function sync(){
    const j=selectedJob, body=document.body;
    if(!one('#focus-title'))return;
    const good=j?.status==='completed'&&!j.options?.dry_run;
    const matched=good && risksLoadedJobId===j.id;
    one('#risk-list').inert=!matched;
    one('#focus-index').hidden=!matched;
    const required=matched?allRiskItems.filter(pending).length:0;
    const ready=canFinish(j,risksLoadedJobId,allRiskItems,held.size);
    const focused=viewName==='workbench'&&!details&&matched&&(required||ready||held.size);
    body.classList.toggle('focus-mode',!!focused);
    body.classList.toggle('is-review',false);
    body.classList.toggle('no-selection',!j);
    const bulkBtn=one('#bulk-recommended');
    if(bulkBtn)bulkBtn.hidden=!matched||required===0;
    one('#return-focus').hidden=!(details&&matched);
    one('#welcome').hidden=!!j;
    one('#focus-title').textContent=good?jobTitle(j):'选择已完成的任务';
    one('#focus-meta').innerHTML=good?'<strong>'+language(j)+'</strong>'+html([countLabel(j),required?'剩 '+required+' 处必审':ready?'必审已清零':'核对审校状态'].filter(Boolean).join(' · ')):'';
    const artifact=matched&&j.artifacts?.[ready?'final.reviewed.zh.srt':'final.zh.srt']||matched&&j.artifacts?.['final.zh.srt'];
    one('#focus-export').disabled=!artifact;
    one('#focus-export').lastChild.textContent=ready?'导出 SRT':'导出草稿';
    one('#focus-export').title=ready?'导出中文字幕':'导出自动翻译草稿';
    const status=j?.exports?.burned_video?.status;
    const reason=!ready?'请先完成必审项':!subtitleBurnCapability.available?'当前环境不能压制':
      !(j.inputs?.video||j.artifacts?.video||j.artifacts?.prepared_video)?'未关联视频':
      ['running','queued','pending'].includes(status)?'已在压制队列中':'';
    for(const btn of [one('#finish-burn'),one('#focus-burn')]){
      btn.disabled=!!reason||deliveryRequests.has(j?.id);
      btn.title=reason||'压制视频';btn.dataset.job=j?.id||'';
    }
    const cleared=ready&&!currentRiskQuery()&&currentRiskFilter()==='unresolved';
    body.classList.toggle('cleared',cleared);
    one('#finish-card').hidden=!cleared;
    const finishCover=one('#finish-cover');
    if(finishCover)finishCover.hidden=!coverArtifactKey(j);
    one('#finish-info').textContent=reason || '中文字幕已就绪';
    if(cleared&&lastDone!==j.id){
      if(lastId===j.id){
        one('#portrait').classList.add('cheer');
        setTimeout(()=>one('#portrait').classList.remove('cheer'),480);
        root.dispatchEvent(new CustomEvent('phoebe-pet',{detail:{state:'jumping',transient:true}}));
      }
      lastDone=j.id;
    } else if(required){lastId=j.id;lastDone='';}
    jobs(allJobs);
    active(one('#risk-list .risk.is-active'));
  }
  function loaded(id){
    if(selectedJob?.id!==id)return;
    if(currentRiskQuery()||currentRiskFilter()!=='unresolved'){
      one('.review-tools').hidden=false;one('#focus-more').setAttribute('aria-expanded','true');
    }
    const at=allJobs.findIndex(j=>j.id===id);
    if(at>=0)allJobs[at]=selectedJob;
    const compactNode=one('.job.selected .compact');
    if(compactNode)compactNode.outerHTML=compact(selectedJob);
    sync();
  }
  function tools() {
    on('filters',e=>{
      const open=one('.jobs').classList.toggle('expanded');
      e.currentTarget.setAttribute('aria-expanded',open);
    });
    on('focus-more',e=>{
      const panel=one('.review-tools');panel.hidden=!panel.hidden;
      e.currentTarget.setAttribute('aria-expanded',!panel.hidden);
    });
    on('show-detail',async()=>{
      if(!await confirmDiscardRiskEdit())return;
      riskDirty=false;
      await activateView('workbench');details=true;sync();
    });
    on('return-focus',async()=>{if(await confirmDiscardRiskEdit()){riskDirty=false;details=false;await loadRisks();sync();}});
    on('general-tab',()=>activateView('settings'));
    on('focus-export',async()=>{
      const j=selectedJob;
      if(!j||risksLoadedJobId!==j.id)return;
      const name=canFinish(j,risksLoadedJobId,allRiskItems,held.size)&&j.artifacts?.['final.reviewed.zh.srt']?'final.reviewed.zh.srt':'final.zh.srt';
      if(!j.artifacts?.[name])return;
      try{await downloadArtifact('/api/jobs/'+encodeURIComponent(j.id)+'/artifacts/'+name);}catch(e){showToast(e.message,'error');}
    });
    const burn=async e=>{
      const j=selectedJob;
      if(!canFinish(j,risksLoadedJobId,allRiskItems,held.size)||e.currentTarget.disabled)return;
      if(j.exports?.burned_video?.status==='completed'&&j.artifacts?.['final.zh.burned.mp4']&&j.burned_video_current!==false){
        one('.review-tools').hidden=false;one('#focus-more').setAttribute('aria-expanded','true');
        one('#review-delivery')?.scrollIntoView({block:'nearest'});return;
      }
      await requestBurnedVideo(e);sync();
    };
    on('focus-burn',burn);on('finish-burn',burn);
    on('finish-cover',async()=>{
      const j=selectedJob, key=coverArtifactKey(j);
      if(!j||!key)return;
      try{await downloadArtifact('/api/jobs/'+encodeURIComponent(j.id)+'/artifacts/'+key);}catch(e){showToast(e.message,'error');}
    });
    on('finish-folder',openDownloadsFolder);on('finish-capcut',openCapcutApp);
    on('copy-source',async()=>{
      try{
        const j=selectedJob;
        await navigator.clipboard.writeText(citation(j,sourceLanguageLabel(j.options?.source_language),j.metrics?.quality?.union_subtitles??'—'));
        showToast('已复制出处信息');
      }catch{showToast('无法写入剪贴板','error');}
    });
  }

  const source=x=>String(x.source_text||x.english||x.primary_evidence||x.capcut_en||x.secondary_evidence||x.whisper_en||'');
  const rawTime=x=>String(x||'').split(/[,.]/)[0].replace(/^00:/,'');
  function hint(x) {
    const r=(x.reasons||[]).find(v=>/entity|term|name|glossary/.test(v));
    const term=String(r||'').split(/[:：]/)[1]?.trim();
    return term && source(x).includes(term)?term:'';
  }
  function label(x){
    const first=x.reasons?.[0];
    if(first==='context_resolution_unverified')return '指代核对';
    return /entity|name/.test(first)?'专名核对':/term|glossary/.test(first)?'术语核对':
      first?riskReasonLabel(first):x.review_required?'必审':'参考';
  }
  function entry(key){return allRiskItems.find(x=>x.key===key);}
  function jump(key,focus=true) {
    const n=riskItems.findIndex(x=>x.key===key);
    if(n<0||held.has(key))return;
    const page=1+Math.floor(n/RISK_PAGE_SIZE);
    activeRiskKeys.review=key;
    if(page!==riskPage){riskPage=page;renderRiskPage();syncUrl({page});}
    const card=one('#risk-list [data-key="'+CSS.escape(key)+'"]');
    if(!card)return;
    one('#risk-list .risk.is-active .risk-clip-slot video')?.pause();
    setActiveRisk(card);
    if(focus){
      card.focus({preventScroll:true});
      card.scrollIntoView({block:'nearest',behavior:'instant'});
    }
  }
  function neighbor(key,delta,required=false){
    const n=riskItems.findIndex(x=>x.key===key);
    for(let i=1;i<riskItems.length;i++){
      const x=riskItems[cycle(n,delta*i,riskItems.length)];
      if(!held.has(x.key)&&(!required||pending(x)))return x;
    }
  }
  function step(card,delta){
    const x=neighbor(card.dataset.key,delta);
    if(x)jump(x.key);
  }
  function active(card){
    if(card&&!card.closest('#risk-list'))return;
    const index=one('#focus-index'), next=one('#next-card');
    next.hidden=true;
    if(!card||!entry(card.dataset.key)||held.has(card.dataset.key)){
      index.textContent=held.size?'正在等待确认…':'';
      return;
    }
    const key=card.dataset.key, item=entry(key);
    const group=pending(item)?riskItems.filter(pending):riskItems;
    index.innerHTML=(pending(item)?'当前必审':'当前字幕')+' <span>'+(group.indexOf(item)+1)+' / '+group.length+'</span>';
    const x=neighbor(key,1);
    if(!x)return;
    next.innerHTML='<span>下一句</span><code>#'+html(x.subtitle_id)+'</code><b>'+html(source(x)||original(x))+'</b><small>'+html(label(x))+'</small>';
    next.hidden=false;next.onclick=()=>jump(x.key);
  }

  function termEditor(item,editor){
    const sel=root.getSelection(), slice=editor.value.slice(editor.selectionStart,editor.selectionEnd);
    const chosen=sel?.anchorNode?.parentElement?.closest('.line-source')===editor.closest('.pair').querySelector('.line-source')?sel.toString().trim():'';
    const sheet=one('#term-sheet');
    sheet.dataset.lang=item.source_language||selectedJob.options?.source_language||'en';
    sheet.querySelector('small').textContent='';
    one('#quick-source').value=chosen||hint(item)||source(item);
    one('#quick-zh').value=slice||editor.value;
    popup('term-sheet');one('#quick-source').select();
  }
  function wireTerm(){
    one('#quick-category').innerHTML=one('#term-cat').innerHTML;
    one('#term-sheet form').onsubmit=async e=>{
      e.preventDefault();
      const form=e.currentTarget, save=form.querySelector('[type=submit]');
      if(save.disabled)return;
      save.disabled=true;
      try{
        const payload=termPayload(one('#quick-source').value,one('#quick-zh').value,form.parentElement.dataset.lang,one('#quick-category').value);
        await api('/api/glossary',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
        form.parentElement.close();showToast('已存入鸣潮术语表');
      }catch(err){form.querySelector('small').textContent=err.message;}
      finally{save.disabled=false;}
    };
  }
  function decorate(target) {
    const records=new Map(allRiskItems.map(x=>[x.key,x]));
    for(const card of target.querySelectorAll('.risk')){
      const find=s=>card.querySelector(s), item=records.get(card.dataset.key);
      if(!item||find('.pair'))continue;
      const editor=find('textarea'), key=item.key;
      card.setAttribute('aria-label','字幕 '+(item.subtitle_id||'')+' '+label(item));
      const fix=find('.fix'), sound=find('[data-preview-clip]');
      const detail=target.matches('[data-detail-risk-list]');
      const draft=edits.get(key);
      if(draft){
        editor.value=draft.text;
        find('[data-memory-approve]').checked=draft.remember;
        find('[data-memory-error-type]').value=draft.type;
      }
      card.hidden=held.has(key);
      const unit=hint(item), text=source(item), reason=label(item);
      const body=unit?html(text).replace(html(unit),()=>'<mark>'+html(unit)+'</mark>'):html(text);
      const n=html(item.subtitle_id||'—');
      const groups=entityGroupChips(item);
      const groupHtml=groups.length?'<div class="entity-groups" aria-label="同片高频未知专名"><small>同片出现</small>'+
        groups.map(g=>'<button type="button" class="entity-group-chip" data-group-term="'+html(g.term)+'" title="点击快速批量改译“'+html(g.term)+'”"><b>'+html(g.term)+'</b><span>'+g.count+(g.truncated?'+':'')+' 处 · 批量改译</span></button>').join('')+'</div>':'';
      card.insertAdjacentHTML('afterbegin',
        '<div class="line-head"><span class="reason" title="'+html(reason)+'">'+html(reason)+'</span><code>#'+n+' · '+html(rawTime(item.start))+' → '+html(rawTime(item.end))+'</code></div>'+
        groupHtml+
        '<div class="pair"><div class="line-source"><small>'+html(sourceLanguageLabel(item.source_language||selectedJob.options?.source_language))+'原文</small><div>'+(body||'暂无原文')+'</div></div></div>'+
        '<div class="mini-stage" hidden><span></span></div>'+
        '<div class="line-bottom"><button class="quick-add" type="button">＋ 存术语</button><button class="inspect" type="button" aria-expanded="false">依据与建议</button>'+
        (detail?'':'<button type="button" class="skip">跳过</button>')+'</div><div class="more-evidence" hidden></div>');
      const labelEl=find('.risk-edit-label');
      labelEl.textContent='中文字幕';
      labelEl.insertAdjacentHTML('afterend','<span class="mini-tools"><button type="button" title="还原 AI 原译" aria-label="还原 AI 原译" class="restore">'+svg('restore')+'</button><button type="button" title="字幕预览" aria-label="字幕预览" aria-expanded="false" class="preview">'+svg('preview')+'</button></span>');
      find('.pair').append(find('.risk-edit'));
      if(sound){sound.innerHTML=svg('play')+'听原声';find('.line-head').append(sound);}
      fix.innerHTML=svg('check')+'确认放行';
      const bottom=find('.line-bottom');
      bottom.append(fix);
      const box=find('.more-evidence');
      box.append(find('.risk-head'),find('.evidence'),find('.memory-controls'),find('.risk-actions'));
      if(item.review_route==='source_evidence_needed'||item.spot_check||item.state==='failed'){
        find('.inspect').classList.add('attention');
        find('.inspect').textContent=item.spot_check?'抽检依据':'复核依据';
      }
      if(find('.skip')){
        find('.skip').disabled=riskItems.length<2;
        find('.skip').onclick=e=>{e.stopPropagation();step(card,1);};
      }
      find('.quick-add').onmousedown=e=>e.preventDefault();
      find('.quick-add').onclick=()=>termEditor(item,editor);
      for(const chip of card.querySelectorAll('.entity-group-chip')){
        chip.onclick=e=>{
          e.stopPropagation();
          const term=chip.dataset.groupTerm||'';
          const panel=one('.review-tools'), findInput=one('#bulk-replace-find'), withInput=one('#bulk-replace-with');
          if(!panel||!findInput||!withInput)return;
          panel.hidden=false;
          one('#focus-more')?.setAttribute('aria-expanded','true');
          const hits=typeof countBulkRiskReplaceMatches==='function'?countBulkRiskReplaceMatches(allRiskItems,term):0;
          if(hits>0){
            findInput.value=term;
            if(typeof updateBulkReplacePreview==='function')updateBulkReplacePreview();
            withInput.focus();withInput.select();
          }else{
            findInput.value='';
            findInput.placeholder='输入“'+term+'”在译文中的旧译…';
            if(typeof updateBulkReplacePreview==='function')updateBulkReplacePreview();
            findInput.focus();
          }
          panel.scrollIntoView({block:'nearest'});
        };
      }
      const preview=find('.mini-stage');
      function draw(){preview.firstElementChild.textContent=previewText(editor.value);}
      draw();
      function track(){
        edits.set(key,{text:editor.value,remember:find('[data-memory-approve]').checked,type:find('[data-memory-error-type]').value});
        draw();
      }
      editor.addEventListener('input',track);
      box.addEventListener('change',track);
      find('.restore').disabled=!original(item);
      find('.restore').onclick=()=>{
        editor.value=original(item);editor.dispatchEvent(new Event('input',{bubbles:true}));editor.focus();
      };
      for(const [button,content] of [[find('.inspect'),box],[find('.preview'),preview]]){
        button.onclick=()=>{content.hidden=!content.hidden;button.setAttribute('aria-expanded',!content.hidden);};
      }
    }
  }

  // Queue writes in order. Cancelling before dispatch never changes files or translation memory.
  let writes=Promise.resolve();
  function stage(card,item,payload){
    const key=item.key,id=risksLoadedJobId,generation=selectedJob.generation;
    if(held.has(key)||!card.isConnected||card.hidden||selectedJob?.status!=='completed'||selectedJob.options?.dry_run)return false;
    if(payload.state==='resolved'&&!payload.round2_text){
      showToast('请先填写中文字幕','error');return false;
    }
    const detail=!!card.closest('[data-detail-risk-list]');
    const note=document.createElement('div');
    note.innerHTML='<span>字幕 #'+html(item.subtitle_id)+' · 5 秒后放行</span><button type="button">撤回</button>';
    one('#undo-stack').append(note);
    held.set(key,note);
    all('.risk[data-key="'+CSS.escape(key)+'"]').forEach(node=>node.hidden=true);
    const valid=()=>selectedJob?.id===id&&selectedJob.generation===generation&&risksLoadedJobId===id;
    function release(){
      held.delete(key);note.remove();riskDirty=edits.size>0;
      sync();
    }
    function restore(undo){
      if(undo)edits.delete(key);
      release();
      if(!valid())return;
      for(const node of all('.risk[data-key="'+CSS.escape(key)+'"]')){
        node.hidden=false;
        if(undo){
          node.querySelector('textarea').value=item.manual_text||original(item);
          node.querySelector('.mini-stage span').textContent=node.querySelector('textarea').value;
          node.querySelector('[data-memory-approve]').checked=false;
          node.querySelector('[data-memory-error-type]').value='其他';
        }
      }
      if(!detail)jump(key);
      else card.focus();
    }
    async function commit(){
      try{
        if(!valid())throw Error('任务已变化，未提交，请重新核对');
        await api('/api/jobs/'+encodeURIComponent(id)+'/risks/'+encodeURIComponent(key),
          {method:'PATCH',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
      }catch(e){restore(false);showToast(e.message,'error');return;}
      edits.delete(key);riskDirty=edits.size>0;
      try{
        if(!valid())return;
        await refreshSelectedJob(id);
        if(!valid())return;
        const field=document.activeElement, typing=field.matches('.risk textarea');
        const pos=typing?[field.selectionStart,field.selectionEnd]:null;
        const focusKey=field.closest('.risk')?.dataset.key;
        await loadRisks({preservePage:true});
        if(!valid())return;
        const scope=detail?'[data-detail-risk-list]':'#risk-list';
        const node=one(scope+' .risk.is-active:not([hidden])')||one(scope+' .risk:not([hidden])');
        if(node&&!one('dialog[open]')){
          setActiveRisk(node);
          if(typing&&focusKey===node.dataset.key){
            const area=node.querySelector('textarea');area.focus({preventScroll:true});area.setSelectionRange(...pos);
          }else if(document.activeElement===document.body)node.focus({preventScroll:true});
        }
      }catch{showToast('已提交，重新读取审校队列失败','error');}
      finally{release();}
    }
    note.querySelector('button').onclick=delayed(()=>{
      note.textContent='正在保存 #'+item.subtitle_id+'…';
      writes=writes.then(commit,commit);
    },()=>restore(true));
    queueMicrotask(()=>{
      if(!held.has(key))return;
      const x=neighbor(key,1,true)||neighbor(key,1);
      card.querySelector('.risk-clip-slot video')?.pause();
      if(!detail&&x)jump(x.key);
      else if(detail){
        const sibling=one('[data-detail-risk-list] .risk:not([hidden])');
        if(sibling){setActiveRisk(sibling);sibling.focus();}
      }
      sync();
    });
    return true;
  }

  function boot(){
    for(const el of all('[data-glyph]'))el.innerHTML=svg(el.dataset.glyph);
    for(const el of all('[data-close-sky]'))el.onclick=()=>el.closest('dialog').close();
    for(const dialog of all('.sky-pop'))dialog.addEventListener('click',e=>{
      if(e.target!==dialog)return;
      const r=dialog.getBoundingClientRect();
      if(e.clientX<r.left||e.clientX>r.right||e.clientY<r.top||e.clientY>r.bottom)dialog.close();
    });
    appearance();ingest();shortcuts();tools();wireTerm();
    root.addEventListener('studio-pet',e=>{
      appSettings.pet_id=e.detail;
      localStorage.setItem(APP_SETTINGS_KEY,JSON.stringify(appSettings));
      const menu=one('input[name=pet_id][value="'+CSS.escape(e.detail)+'"]');if(menu)menu.checked=true;
    });
    sync();
  }
  function initial(rows,name){
    const candidates=rows.filter(j=>!j.archived&&(name!=='review'||j.status==='completed'&&!j.options?.dry_run));
    const last=localStorage.getItem('subtitle_last_job');
    return candidates.find(j=>j.id===last)||candidates[0];
  }
  function progress(job,card){
    const badge=card.querySelector('.compact');
    if(badge)badge.outerHTML=compact(job);
    jobs(allJobs.map(j=>j.id===job.id?job:j));
  }
  root.Studio={progress,boot,jobs,compact,sync,view,initial,loaded,decorate,active,stage,parseTermOverrides,
    focusReview(){details=false;sync();},
    selecting(){details=false;edits.clear();one('.review-tools').hidden=true;one('#focus-more').setAttribute('aria-expanded','false');},
    discarded(){edits.clear();},
    busy:()=>held.size>0};
})(globalThis);
