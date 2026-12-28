// Behavioral tests for q64 inline review clip prefetch, 0.75x slow playback, loop, and live subtitle overlay.
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const app = fs.readFileSync(path.join(__dirname, '..', 'web', 'static', 'app.js'), 'utf8');

function makeElement(tag = 'div', attrs = {}) {
  const classes = new Set((attrs.className || '').split(/\s+/).filter(Boolean));
  const listeners = new Map();
  const el = {
    tagName: tag.toUpperCase(),
    dataset: { ...(attrs.dataset || {}) },
    hidden: Boolean(attrs.hidden),
    disabled: false,
    textContent: attrs.textContent || '',
    value: attrs.value || '',
    isConnected: true,
    src: '',
    paused: true,
    loop: false,
    playbackRate: 1,
    currentTime: 0,
    _attrs: {},
    _children: {},
    classList: {
      add: (...cs) => cs.forEach(c => classes.add(c)),
      remove: (...cs) => cs.forEach(c => classes.delete(c)),
      toggle: (c, force) => (force === undefined ? (classes.has(c) ? classes.delete(c) : classes.add(c)) : (force ? classes.add(c) : classes.delete(c))),
      contains: c => classes.has(c),
    },
    setAttribute(k, v) { this._attrs[k] = String(v); },
    removeAttribute(k) { delete this._attrs[k]; if (k === 'src') this.src = ''; },
    addEventListener(evt, fn) { (listeners.get(evt) || listeners.set(evt, []).get(evt)).push(fn); },
    emit(evt) { (listeners.get(evt) || []).forEach(fn => fn()); },
    pause() { this.paused = true; },
    play() { this.paused = false; return Promise.resolve(); },
    load() {},
    querySelector(sel) { return this._children[sel] || null; },
    querySelectorAll(sel) { return this._all?.[sel] || []; },
    closest() { return this._surface || null; },
  };
  return el;
}

function makeCard(key, start, end, text, surface) {
  const card = makeElement('article', { dataset: { key, start, end } });
  const slot = makeElement('div', { hidden: true });
  const btn = makeElement('button', { textContent: '▶ 听原声', dataset: { previewClip: '1' } });
  const textarea = makeElement('textarea', { value: text });
  const video = makeElement('video');
  const subtitle = makeElement('div');
  const speedBtn = makeElement('button');
  const loopBtn = makeElement('button');
  const closeBtn = makeElement('button');
  Object.defineProperty(slot, 'innerHTML', {
    get() { return slot._html || ''; },
    set(val) {
      slot._html = val;
      if (val && val.includes('risk-clip-player')) {
        slot._children = {
          video,
          '.risk-clip-subtitle': subtitle,
          '[data-clip-speed="1"]': speedBtn,
          '[data-clip-loop="1"]': loopBtn,
          '.risk-clip-close': closeBtn,
        };
      } else {
        slot._children = {};
      }
    },
  });
  card._surface = surface;
  card._children = {
    '.risk-clip-slot': slot,
    '[data-preview-clip="1"]': btn,
    textarea,
    '.risk-clip-slot video': video,
    '.risk-clip-subtitle': subtitle,
  };
  card.querySelector = sel => {
    if (sel === '.risk-clip-subtitle') return slot._children['.risk-clip-subtitle'] || null;
    if (sel === '.risk-clip-slot video') return slot._children.video || null;
    return card._children[sel] || null;
  };
  return { card, slot, btn, textarea, video, subtitle, speedBtn, loopBtn, closeBtn };
}

function createHarness() {
  const fetched = [];
  const aborted = [];
  const createdUrls = [];
  const revokedUrls = [];
  const surface = makeElement('div');
  const c1 = makeCard('k1', '00:00:10,000', '00:00:12,000', '第一句译文', surface);
  const c2 = makeCard('k2', '00:00:20,000', '00:00:23,000', '第二句译文', surface);
  surface._all = { '.risk': [c1.card, c2.card], '.risk.is-active': [] };
  surface.matches = () => false;

  const ctx = {
    selectedJob: { id: 'jobA', artifacts: { video: 'src.mp4' } },
    activeRiskKeys: { review: '', detail: '' },
    localSessionExpired: false,
    riskClipResources: new Map(),
    riskClipPrefetchCache: new Map(),
    RISK_CLIP_PREFETCH_MAX: 4,
    riskClipPlaybackRate: 1,
    riskClipLoop: false,
    AbortController: class {
      constructor() { this.signal = { aborted: false }; }
      abort() { this.signal.aborted = true; aborted.push(this.signal); }
    },
    URL: {
      createObjectURL(blob) { const u = `blob:clip-${createdUrls.length + 1}`; createdUrls.push({ u, blob }); return u; },
      revokeObjectURL(u) { revokedUrls.push(u); },
    },
    document: { querySelectorAll() { return []; } },
    showToast(msg) { throw new Error(`unexpected toast: ${msg}`); },
    fetchMediaClip(p, { signal }) {
      fetched.push({ path: p, signal });
      return Promise.resolve({ size: 2048, path: p });
    },
  };
  vm.createContext(ctx);
  for (const name of [
    'parseSrtTimestampMs', 'setActiveRisk', 'riskClipPath', 'clearRiskClipPrefetch',
    'prefetchRiskClipCard', 'prefetchRiskClipAround', 'syncRiskClipSubtitleOverlay',
    'releaseRiskClip', 'releaseAllRiskClips', 'playRiskClip',
  ]) {
    const fn = app.match(new RegExp(`(?:async )?function ${name}\\([^]*?^}`, 'm'));
    assert.ok(fn, `missing function ${name}`);
    vm.runInContext(fn[0], ctx);
  }
  return { ctx, surface, c1, c2, fetched, aborted, createdUrls, revokedUrls };
}

test('q64: activating card prefetches current+next, preserves same-job cache on rerender, and plays 0ms without refetch', async () => {
  const h = createHarness();
  h.ctx.setActiveRisk(h.c1.card);
  await new Promise(r => setImmediate(r));
  assert.equal(h.fetched.length, 2, 'should prefetch active card and next card');
  assert.match(h.fetched[0].path, /start_ms=9500&end_ms=12500/);
  assert.match(h.fetched[1].path, /start_ms=19500&end_ms=23500/);

  // Simulate saving Card 1 -> rerender keeps same-job prefetched cache
  h.ctx.releaseAllRiskClips({ keepPrefetchJobId: 'jobA' });
  assert.equal(h.ctx.riskClipPrefetchCache.size, 2);

  // Playing Card 2 must hit warm prefetch cache with zero extra network call
  await h.ctx.playRiskClip(h.c2.card);
  assert.equal(h.fetched.length, 2, 'Card 2 should play directly from warm prefetch cache');
  assert.equal(h.c2.slot.hidden, false);
  assert.equal(h.c2.subtitle.textContent, '第二句译文');
  assert.equal(h.c2.video.playbackRate, 1);
  assert.equal(h.c2.video.loop, false);

  // Toggle 0.75x slow speed and loop, plus live subtitle update on edit
  h.c2.speedBtn.onclick();
  h.c2.loopBtn.onclick();
  assert.equal(h.c2.video.playbackRate, 0.75);
  assert.equal(h.c2.video.loop, true);
  assert.equal(h.c2.speedBtn._attrs['aria-pressed'], 'true');
  assert.equal(h.c2.loopBtn._attrs['aria-pressed'], 'true');

  h.c2.textarea.value = '第二句实时改译';
  h.ctx.syncRiskClipSubtitleOverlay(h.c2.card);
  assert.equal(h.c2.subtitle.textContent, '第二句实时改译');

  // Switching to another job revokes active URL and clears old job prefetch cache
  h.ctx.releaseAllRiskClips({ keepPrefetchJobId: 'jobB' });
  assert.equal(h.revokedUrls.length, 1);
  assert.equal(h.ctx.riskClipPrefetchCache.size, 0);
});
