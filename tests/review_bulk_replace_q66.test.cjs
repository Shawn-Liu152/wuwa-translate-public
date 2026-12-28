// Behavioral tests for q66 review queue bulk term find-and-replace.
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const app = fs.readFileSync(path.join(__dirname, '..', 'web', 'static', 'app.js'), 'utf8');
const html = fs.readFileSync(path.join(__dirname, '..', 'web', 'index.html'), 'utf8');

function createHarness(items, options = {}) {
  const apiCalls = [];
  const toasts = [];
  const confirmCalls = [];
  const busyCalls = [];
  let refreshedJobId = '';
  let loadRisksCount = 0;

  const badgeClasses = new Set();
  const elements = {
    '#bulk-replace-find': { value: options.findValue ?? '', disabled: false, focusCalled: false, focus() { this.focusCalled = true; } },
    '#bulk-replace-with': { value: options.replaceValue ?? '', disabled: false },
    '#bulk-replace-count': {
      textContent: '',
      hidden: true,
      classList: {
        add: (...cs) => cs.forEach(c => badgeClasses.add(c)),
        remove: (...cs) => cs.forEach(c => badgeClasses.delete(c)),
        toggle: (c, force) => (force ? badgeClasses.add(c) : badgeClasses.delete(c)),
        contains: c => badgeClasses.has(c),
      },
    },
    '#bulk-replace-apply': { disabled: false },
  };

  const ctx = {
    selectedJob: options.selectedJob === undefined ? { id: 'job-q66' } : options.selectedJob,
    allRiskItems: items,
    riskDirty: true,
    $(sel) { return elements[sel] || null; },
    showToast(msg, level = 'info') { toasts.push({ msg, level }); },
    async confirmAction(cfg) {
      confirmCalls.push(cfg);
      return options.confirmResult !== undefined ? options.confirmResult : true;
    },
    setBusy(btn, busy, label = '') { busyCalls.push({ btn, busy, label }); },
    async api(url, init) {
      apiCalls.push({ url, init, body: JSON.parse(init.body) });
      return { ok: true };
    },
    async refreshSelectedJob(id) { refreshedJobId = id; },
    async loadRisks() { loadRisksCount += 1; },
  };
  vm.createContext(ctx);
  for (const name of [
    'riskCurrentDisplayText',
    'countBulkRiskReplaceMatches',
    'resetBulkReplaceControls',
    'updateBulkReplacePreview',
    'planBulkRiskReplace',
    'bulkReplaceRiskText',
  ]) {
    const fn = app.match(new RegExp(`(?:async )?function ${name}\\([^]*?^}`, 'm'));
    assert.ok(fn, `missing function ${name}`);
    vm.runInContext(fn[0], ctx);
  }
  return {
    ctx,
    elements,
    apiCalls,
    toasts,
    confirmCalls,
    busyCalls,
    getRefreshedJobId: () => refreshedJobId,
    getLoadRisksCount: () => loadRisksCount,
  };
}

test('q66: index.html exposes bulk replace controls inside review toolbar', () => {
  assert.match(html, /id="bulk-replace-find"/);
  assert.match(html, /id="bulk-replace-with"/);
  assert.match(html, /id="bulk-replace-count"/);
  assert.match(html, /id="bulk-replace-apply"/);
});

test('q67: updateBulkReplacePreview shows live hit/miss badge, disables on 0 hits, and resets cleanly', () => {
  const items = [
    { key: 'k35', subtitle_id: 35, state: 'review', translated: '伦' },
    { key: 'k36', subtitle_id: 36, state: 'pending', translated: '就是伦' },
    { key: 'k40', subtitle_id: 40, state: 'resolved', translated: '已修正的伦' },
  ];
  const h = createHarness(items, { findValue: '伦' });
  const hits = h.ctx.updateBulkReplacePreview();
  assert.equal(hits, 2);
  assert.equal(h.elements['#bulk-replace-count'].hidden, false);
  assert.equal(h.elements['#bulk-replace-count'].textContent, '命中 2 条');
  assert.equal(h.elements['#bulk-replace-count'].classList.contains('is-hit'), true);
  assert.equal(h.elements['#bulk-replace-apply'].disabled, false);

  h.elements['#bulk-replace-find'].value = '不存在的词';
  const miss = h.ctx.updateBulkReplacePreview();
  assert.equal(miss, 0);
  assert.equal(h.elements['#bulk-replace-count'].hidden, false);
  assert.equal(h.elements['#bulk-replace-count'].textContent, '未命中');
  assert.equal(h.elements['#bulk-replace-count'].classList.contains('is-miss'), true);
  assert.equal(h.elements['#bulk-replace-apply'].disabled, true);

  h.ctx.resetBulkReplaceControls();
  assert.equal(h.elements['#bulk-replace-find'].value, '');
  assert.equal(h.elements['#bulk-replace-with'].value, '');
  assert.equal(h.elements['#bulk-replace-count'].hidden, true);
  assert.equal(h.elements['#bulk-replace-count'].textContent, '');
});

test('q66: planBulkRiskReplace targets only unresolved items with literal replacement and text priority', () => {
  const items = [
    { key: 'k1', subtitle_id: 1, state: 'pending', translated: '我觉得珂莱塔超可爱' },
    { key: 'k2', subtitle_id: 35, state: 'review', translated: '原始伦译文', manual_text: '我手动改过的伦（待审）' },
    { key: 'k3', subtitle_id: 36, state: 'failed', translated: '', round2_text: '伦看起来像(test.1)一样' },
    { key: 'k4', subtitle_id: 40, state: 'resolved', translated: '已修正里的伦不该动' },
    { key: 'k5', subtitle_id: 41, state: 'verified', translated: '已确认里的伦不该动' },
    { key: 'k6', subtitle_id: 42, state: 'auto_resolved', translated: '自动放行里的伦不该动' },
    { key: 'k7', subtitle_id: 43, state: 'advisory', translated: '参考提示里的伦不该动' },
  ];
  const h = createHarness(items);
  const plan = h.ctx.planBulkRiskReplace(items, '伦', '琳奈');
  assert.equal(plan.matches.length, 2);
  assert.equal(plan.emptyAfter.length, 0);
  assert.deepEqual(Array.from(plan.matches, m => m.key), ['k2', 'k3']);
  assert.equal(plan.matches[0].after, '我手动改过的琳奈（待审）');
  assert.equal(plan.matches[1].after, '琳奈看起来像(test.1)一样');

  // Regex metacharacters must be replaced literally, not as regex wildcards.
  const literalPlan = h.ctx.planBulkRiskReplace(items, '(test.1)', '星声');
  assert.equal(literalPlan.matches.length, 1);
  assert.equal(literalPlan.matches[0].after, '伦看起来像星声一样');
});

test('q66: bulkReplaceRiskText confirms exact IDs, posts /risks/bulk, clears inputs, and reloads', async () => {
  const items = [
    { key: 'k35', subtitle_id: 35, state: 'review', translated: '我觉得伦超酷，伦的摩托很帅' },
    { key: 'k76', subtitle_id: 76, state: 'pending', translated: '这就是伦吧' },
    { key: 'k80', subtitle_id: 80, state: 'resolved', translated: '已完成的伦不动' },
  ];
  const h = createHarness(items, { findValue: ' 伦 ', replaceValue: ' 琳奈 ' });
  await h.ctx.bulkReplaceRiskText();

  assert.equal(h.confirmCalls.length, 1);
  assert.match(h.confirmCalls[0].title, /2 条待审字幕/);
  assert.match(h.confirmCalls[0].message, /#35、#76/);
  assert.match(h.confirmCalls[0].message, /不会写入全局术语表或翻译记忆/);

  assert.equal(h.apiCalls.length, 1);
  assert.equal(h.apiCalls[0].url, '/api/jobs/job-q66/risks/bulk');
  assert.equal(h.apiCalls[0].init.method, 'POST');
  assert.deepEqual(h.apiCalls[0].body, {
    items: [
      { key: 'k35', state: 'resolved', text: '我觉得琳奈超酷，琳奈的摩托很帅' },
      { key: 'k76', state: 'resolved', text: '这就是琳奈吧' },
    ],
  });
  assert.equal(h.ctx.riskDirty, false);
  assert.equal(h.elements['#bulk-replace-find'].value, '');
  assert.equal(h.elements['#bulk-replace-with'].value, '');
  assert.equal(h.getRefreshedJobId(), 'job-q66');
  assert.equal(h.getLoadRisksCount(), 1);
  assert.equal(h.toasts.at(-1).msg, '已批量改译 2 条待审字幕');
});

test('q66: bulkReplaceRiskText aborts cleanly on cancel, empty input, identical input, no match, or empty result', async () => {
  const items = [
    { key: 'k1', subtitle_id: 1, state: 'review', translated: '珂莱塔' },
  ];

  // Cancelled confirmation
  const hCancel = createHarness(items, { findValue: '珂莱塔', replaceValue: '琳奈', confirmResult: false });
  await hCancel.ctx.bulkReplaceRiskText();
  assert.equal(hCancel.apiCalls.length, 0);
  assert.equal(hCancel.elements['#bulk-replace-find'].value, '珂莱塔');

  // Empty find input
  const hEmpty = createHarness(items, { findValue: '   ', replaceValue: '琳奈' });
  await hEmpty.ctx.bulkReplaceRiskText();
  assert.equal(hEmpty.apiCalls.length, 0);
  assert.equal(hEmpty.elements['#bulk-replace-find'].focusCalled, true);
  assert.equal(hEmpty.toasts[0].level, 'error');

  // Identical find & replace
  const hSame = createHarness(items, { findValue: '琳奈', replaceValue: '琳奈' });
  await hSame.ctx.bulkReplaceRiskText();
  assert.equal(hSame.apiCalls.length, 0);
  assert.equal(hSame.toasts[0].level, 'error');

  // No matching unresolved items
  const hMiss = createHarness(items, { findValue: '不存在的词', replaceValue: '琳奈' });
  await hMiss.ctx.bulkReplaceRiskText();
  assert.equal(hMiss.apiCalls.length, 0);
  assert.match(hMiss.toasts[0].msg, /没有包含/);

  // Replacement would produce an empty subtitle line
  const hBlank = createHarness(items, { findValue: '珂莱塔', replaceValue: '' });
  await hBlank.ctx.bulkReplaceRiskText();
  assert.equal(hBlank.apiCalls.length, 0);
  assert.match(hBlank.toasts[0].msg, /#1 为空/);
});

test('q68: #risk-search filters review queue by source, translation, reason, and #subtitle_id', () => {
  assert.match(html, /id="risk-search"/);
  const elements = {
    '#risk-filter': { value: 'unresolved' },
    '#risk-search': { value: '' },
  };
  const ctx = {
    $(sel) { return elements[sel] || null; },
    riskReasonLabel(r) {
      if (r.startsWith('hallucinated_entity:')) return `疑似臆造实体（${r.slice(20)}）`;
      return r;
    },
  };
  vm.createContext(ctx);
  for (const name of ['currentRiskFilter', 'currentRiskQuery', 'matchesRiskQuery', 'applyRiskFilter']) {
    const fn = app.match(new RegExp(`(?:async )?function ${name}\\([^]*?^}`, 'm'));
    assert.ok(fn, `missing function ${name}`);
    vm.runInContext(fn[0], ctx);
  }
  const items = [
    { key: 'k1', subtitle_id: 1, state: 'pending', score: 10, review_required: true, source_text: 'We have a lenai showcase', translated: '我们要看珂莱塔', reasons: ['ungrounded_character_added'] },
    { key: 'k35', subtitle_id: 35, state: 'review', score: 8, review_required: true, source_text: 'Len is cool', translated: '伦很酷', reasons: ['unknown_entity:Len'] },
    { key: 'k76', subtitle_id: 76, state: 'review', score: 15, review_required: true, source_text: 'Cartia is short', translated: '卡提亚很矮', reasons: ['hallucinated_entity:卡提亚'] },
    { key: 'k80', subtitle_id: 80, state: 'resolved', score: 9, review_required: false, source_text: 'Lunate', translated: '琳奈', reasons: ['term_mismatch'] },
  ];

  assert.equal(ctx.applyRiskFilter(items).length, 3);

  elements['#risk-search'].value = 'cartia';
  assert.deepEqual(Array.from(ctx.applyRiskFilter(items), i => i.key), ['k76']);

  elements['#risk-search'].value = '臆造实体';
  assert.deepEqual(Array.from(ctx.applyRiskFilter(items), i => i.key), ['k76']);

  elements['#risk-search'].value = '#35';
  assert.deepEqual(Array.from(ctx.applyRiskFilter(items), i => i.key), ['k35']);

  elements['#risk-search'].value = '珂莱塔';
  assert.deepEqual(Array.from(ctx.applyRiskFilter(items), i => i.key), ['k1']);

  elements['#risk-search'].value = '不存在的词';
  assert.equal(ctx.applyRiskFilter(items).length, 0);
});
