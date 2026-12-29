/* ============================================================
   字幕控制台 — 前端交互
   SSE 实时日志 / 安全配置 / cancel / delete / form memory
   ============================================================ */

let selectedJob = null;
const selectedJobIds = new Set();
const NAVIGATION_VIEWS = new Set([
  'workbench', 'review', 'glossary', 'prompt', 'settings', 'guide', 'faq',
]);
let logAutoFollow = true;
const DETAIL_TAB_NAMES = ['overview', 'pipeline', 'log', 'files', 'risk'];
let activeDetailTab = 'overview';
let risksLoadedJobId = '';
let eventSource = null;
let globalJobEventSource = null;
let selectionVersion = 0;
let jobsRequestVersion = 0;
let risksRequestVersion = 0;
let glossaryRequestVersion = 0;
let toastTimer = null;
let riskItems = [];
let allRiskItems = [];
let riskPage = 1;
let RISK_PAGE_SIZE = 30;
const activeRiskKeys = { review: '', detail: '' };
let riskDirty = false;
let riskSaving = false;
const deliveryRequests = new Set();
let allJobs = [];
let jobSummaryFilter = '';
let completionTimer = null;
const celebratedJobs = new Set();

/* 交互保持窗口：交互期间只记录刷新意图，空闲时基于最新状态做 keyed reconcile。 */
let pendingJobsListRender = false;
let pendingJobsListScrollTop = 0;
let jobsListApplyTimer = 0;
let pointerIsDown = false;
const JOBS_LIST_APPLY_PROBE_MS = 300;
/* SSE 断线兜底轮询：连续失败达到阈值才降级，间隔按任务状态自适应 */
let jobsPollTimer = 0;
let jobsPollFailures = 0;
const JOBS_POLL_ACTIVE_MS = 2000;
const JOBS_POLL_IDLE_MS = 8000;
const JOBS_POLL_EMPTY_MS = 15000;
const JOBS_POLL_FAILURE_THRESHOLD = 3;
const ACTIVE_JOB_STATUSES = [
  'queued', 'running', 'paused', 'waiting_capcut', 'ready_for_translation',
];

const $ = (selector) => document.querySelector(selector);
const { escapeHtml, formatDate, getVideoId, formatDuration, formatBytes } = window.PhoebeFormatters;
const newTaskDialog = $('#new-task-dialog');
let newTaskOpener = null;
const {
  apiRequest: api,
  confirmAction,
  debounce,
  createScheduler,
  createTransport,
  createEventStream,
  fetchThumbnail,
  fetchMediaClip,
  downloadArtifact,
} = window.SubtitleWorkbenchCore;
const thumbnailRequests = new Map();
const riskClipResources = new Map();
const riskClipPrefetchCache = new Map();
const RISK_CLIP_PREFETCH_MAX = 4;
let riskClipPlaybackRate = 1;
let riskClipLoop = false;

/* 渲染调度器：同帧内的多次状态更新合并为一次渲染。
   SSE progress/status 高频事件不再排队重复 DOM 工作。 */
const render = createScheduler();
/* 传输层：按资源键去重在飞 GET；切换任务时可取消过期请求。 */
const transport = createTransport({ request: api });
let localSessionExpired = false;

function showSessionRecovery() {
  localSessionExpired = true;
  stopJobsPolling();
  globalJobEventSource?.close();
  eventSource?.close();
  thumbnailRequests.forEach((_state, image) => releaseThumbnail(image));
  releaseAllRiskClips();
  $('#health').textContent = '会话已失效';
  const dialog = $('#session-recovery');
  if (!dialog.open) dialog.showModal();
}

window.addEventListener('subtitle-session-expired', showSessionRecovery);
$('#session-recovery').addEventListener('cancel', event => event.preventDefault());

async function reconnectPageSession() {
  await window.SubtitleWorkbenchCore.reconnectLocalSession();
  localSessionExpired = false;
  $('#session-recovery').close();
  await Promise.all([loadJobs({ silent: true }), refreshSelectedJob(), refreshHealth()]);
  if (localSessionExpired) return;
  startGlobalJobStream();
  if (selectedJob && ['queued', 'running'].includes(selectedJob.status)) startStream(selectedJob.id);
}

$('#session-reconnect').addEventListener('click', async event => {
  const button = event.currentTarget;
  if (button.disabled) return;
  button.disabled = true;
  try {
    await reconnectPageSession();
  } catch (error) {
    $('#session-recovery-note').textContent = error.status === 401
      ? '页面安全凭据已失效。请等待任务结束，或在仍有效的页面暂停任务后退出工作台，再正常启动。'
      : '暂时无法连接。请确认本地工作台仍在运行，再尝试重新连接。';
  } finally {
    button.disabled = false;
  }
});

function setNewTaskMode(mode = 'url') {
  const nextMode = mode === 'upload' ? 'upload' : 'url';
  document.querySelectorAll('input[name="new_task_mode"]').forEach(input => {
    input.checked = input.value === nextMode;
  });
  document.querySelectorAll('[data-new-task-panel]').forEach(panel => {
    panel.hidden = panel.dataset.newTaskPanel !== nextMode;
  });
}

function openNewTaskDialog(mode = 'url', opener = document.activeElement) {
  setNewTaskMode(mode);
  if (!newTaskDialog.open) {
    newTaskOpener = opener instanceof HTMLElement ? opener : null;
    newTaskDialog.showModal();
  }
  const selectedMode = newTaskDialog.querySelector(`input[name="new_task_mode"][value="${mode}"]`);
  selectedMode?.focus();
}

function closeNewTaskDialog() {
  if (newTaskDialog.open) newTaskDialog.close();
}

document.querySelectorAll('input[name="new_task_mode"]').forEach(input => {
  input.addEventListener('change', event => setNewTaskMode(event.currentTarget.value));
});
document.addEventListener('click', event => {
  const opener = event.target.closest('[data-open-new-task]');
  if (opener) openNewTaskDialog('url', opener);
});
newTaskDialog.querySelector('[data-close-new-task]').addEventListener('click', closeNewTaskDialog);
newTaskDialog.addEventListener('click', event => {
  if (event.target === newTaskDialog) closeNewTaskDialog();
});
newTaskDialog.addEventListener('close', () => {
  if (newTaskOpener?.isConnected) newTaskOpener.focus();
  newTaskOpener = null;
});

const STAGE_LABELS = {
  'Queued': '任务已排队',
  'Sources ready': '源语言证据已就绪',
  'Source requires review': '原文待确认',
  'Clip source confirmed': '裁切片段原文已确认',
  'Downloading YouTube assets': '正在获取 YouTube 素材',
  'Waiting for CapCut English SRT': '等待上传剪映主字幕',
  'Translation queued': '翻译任务已排队',
  'Preparing English sources': '正在整理源语言证据',
  'Completed': '翻译与风险分析已完成',
  'Failed': '处理失败',
  'Download failed': '素材获取失败',
  'API authentication failed': 'API Key 验证失败',
  'API request failed': '模型请求失败',
  'Cancelled by user': '任务已取消',
  'Force reset (was stuck)': '任务已强制停止',
  'Download retry queued': '素材重试已排队',
  'Ready for translation (retry)': '可继续翻译',
  'Ready for formal translation': '等待正式翻译',
  'Source strategy upgraded': '已启用补充源语言证据',
  'Paused by user': '任务已暂停',
  'Paused — API key required to resume': '已暂停，等待重新输入 API Key',
  'Interrupted by service restart': '服务重启已中断任务',
};

const ARTIFACT_LABELS = {
  source_boundary_audit: '裁切边界核对报告',
  whisper_en: '自适应 Whisper 字幕',
  'final.zh.risk.generated.json': '算法风险快照（只读）',
  'final.zh.round2.results.json': 'Round 2 自动结果',
  'final.zh.review-state.json': '人工审校状态',
  'final.zh.pipeline.metrics.json': '任务质量与成本指标',
  'final.round1.zh.srt': 'Round 1 中文译文（保留）',
  'final.round2.zh.srt': 'Round 2 精校译文（保留）',
  'final.round1.zh.srt.manifest.json': 'Round 1 断点记录',
  'final.round2.zh.srt.manifest.json': 'Round 2 断点记录',
  video: '原视频',
  thumbnail: '视频封面',
  metadata_json: 'YouTube 视频信息',
  youtube_en: 'YouTube 源语言字幕',
  capcut_en: '剪映主字幕',
  'capcut.en.srt': '剪映主字幕',
  'whisper.en.srt': 'Whisper 辅助字幕',
  'source.media': '源媒体',
  'final.zh.en.union.final.srt': '双源英文合并字幕',
  'final.zh.risk-queue.json': '风险审校队列',
  'final.zh.srt': '中文翻译字幕',
  'final.reviewed.zh.srt': '已审校中文字幕（原视频时间轴）',
  'final.clip.zh.srt': '片段中文字幕（从零开始）',
  'final.reviewed.clip.zh.srt': '已审校片段字幕（从零开始）',
  'final.zh.burned.mp4': '带字幕视频（黑框白字2）',
  'final.zh.srt.manifest.json': '断点恢复记录',
};

function isDeliveryArtifact(name) {
  const extension = name.slice(name.lastIndexOf('.')).toLowerCase();
  return [
    'video',
    'thumbnail',
    'final.zh.srt',
    'final.reviewed.zh.srt',
    'final.clip.zh.srt',
    'final.reviewed.clip.zh.srt',
  ].includes(name)
    || ['.mp4', '.mkv', '.webm', '.mov', '.avi', '.m4v'].includes(extension)
    || ['.jpg', '.jpeg', '.png', '.webp'].includes(extension);
}

const FLOW_STEPS = ['获取素材', '补充源语言证据', 'AI 翻译', '审校导出'];

const STATUS_MARKS = {
  queued: '…',
  running: '↻',
  paused: 'Ⅱ',
  waiting_capcut: '!',
  ready_for_translation: '!',
  completed: '✓',
  failed: '×',
  cancelled: '×',
};

/* ---- 表单记忆 ---- */

const MEMORY_KEYS = ["game", "reference_strategy", "video_quality", "youtube_auth"];

const DEFAULTS = {
  game: "wuwa",
  reference_strategy: "adaptive",
  video_quality: "1080",
  youtube_auth: "none",
};

const USER_SETTINGS_DEFAULTS = {
  translation_parallelism: 3, fragment_concurrency: 3, segment_pipeline: false,
  segment_seconds: 900, max_part_gb: 16, burn_profile: 'balanced', hardware_decode: false,
  task_root: '', task_disk_limit_gb: 20,
  proxy: "http://127.0.0.1:7890",
  base_url: "",
  model: "",
  round2_model: "",
  batch_size: 28,
  local_whisper: false,
  api_key_configured: false,
  api_key_persistence: "none",
  credential_warning: "",
};
let userSettings = { ...USER_SETTINGS_DEFAULTS };
let subtitleBurnCapability = {
  available: false,
  error_code: 'checking',
  message: '正在检查带字幕视频能力',
  style: 'black-outline-white-2-v1',
};

function applyCapabilityLimits(health) {
  const capabilities = health?.capabilities || {};
  const hasWhisper = Boolean(capabilities.local_whisper);
  const hasFfmpeg = Boolean(capabilities.ffmpeg);
  subtitleBurnCapability = health?.subtitle_burn || {
    available: false,
    error_code: 'burn_unavailable',
    message: '当前环境不能生成带字幕视频',
    style: 'black-outline-white-2-v1',
  };

  if (!hasWhisper) {
    DEFAULTS.reference_strategy = 'youtube';
    const memory = loadFormMemory();
    if (memory.reference_strategy !== 'youtube') {
      memory.reference_strategy = 'youtube';
      localStorage.setItem('subtitle_console', JSON.stringify(memory));
    }
    document.querySelectorAll('select[name="reference_strategy"]').forEach(select => {
      [...select.options].forEach(option => {
        option.disabled = option.value !== 'youtube';
      });
      select.value = 'youtube';
      select.title = '当前运行环境未安装本地 Whisper，只能使用 YouTube 字幕';
    });
  }

  const videoToggle = document.querySelector('#url-form input[name="download_video"]');
  if (videoToggle && !hasFfmpeg) {
    videoToggle.checked = false;
    videoToggle.disabled = true;
    videoToggle.closest('label').title = '安装 FFmpeg 并重启工作台后可下载视频';
  }
  const burnToggle = document.querySelector('#url-form input[name="burn_after_translation"]');
  if (burnToggle && !subtitleBurnCapability.available) {
    burnToggle.checked = false;
    burnToggle.disabled = true;
    burnToggle.closest('label').title = subtitleBurnCapability.message || '当前环境不能生成带字幕视频';
  }

  if (selectedJob) renderDetail();
}

const APP_SETTINGS_KEY = 'subtitle_app_settings';
const APP_SETTING_DEFAULTS = {
  risk_page_size: '30',
  risk_default_filter: 'unresolved',
  log_visibility: 'auto',
  pet_id: 'feibi',
  pet_enabled: true,
  pet_roam: false,
  motion_reduced: false,
};
let appSettings = { ...APP_SETTING_DEFAULTS };

const RISK_REASON_LABELS = {
  term_mismatch: '人名或术语未使用官方译名',
  suspected_name: '疑似人名未被正确识别',
  name_mismatch: '人名未使用官方译名',
  person_name_present: '包含人物名，请确认识别与译名',
  term_variant_unverified: '专名组合未确认，请核对原文与译名',
  kinship_gender_unverified: '亲属称谓性别未确认，请核对上下文',
  kinship_specificity_unverified: '亲属的性别、长幼或堂表关系需要核对原文依据',
  subject_object_unverified: '见闻的主语可能被换成说话人，请核对原文片段',
  action_direction_unverified: '让人进入或放入的动作方向可能改变，请核对原文',
  spatial_relation_unverified: '下方等空间关系可能漏译，请核对当前原文片段',
  unsupported_detail_unverified: '译文可能补入原文未说明的姿态，请核对对应依据',
  unfinished_clause_unverified: '未完句的焦点可能被猜成原因或目的，请核对原文',
  gacha_attempt_ambiguous: '抽卡尝试与获得结果可能混淆，请核对原文',
  context_resolution_unverified: '指代或称谓被细化，但原文依据不足，请人工核对',
  imperative_mood_changed: '指令或请求可能被改成事实，请核对语气',
  possessive_relation_unverified: '人物关系的所有格未确认，请核对对应人物',
  exclusive_scope_added: '译文可能擅自增加了“只为/唯一”等排他限定，请核对原文',
  ungrounded_title_added: '译文出现原文未锚定的书名号作品名，请核对来源',
  question_mood_dropped: '原文包含问句但译文缺少疑问语气，请核对',
  epistemic_hedge_dropped: '原文明示说话人不确定/说不准但译文可能漏译，请核对',
  ungrounded_character_added: '译文补出了当前原文未出现的角色名，请核对是否误猜',
  missing_translation: '疑似漏译',
  empty_translation: '译文为空',
  numeric_mismatch: '数字与原文不一致',
  number_mismatch: '数字与原文不一致',
  negation_mismatch: '否定含义可能错误',
  negation_missing: '否定含义可能遗漏',
  condition_marker_missing: '条件含义可能遗漏',
  semantic_marker_missing: '关键语义可能遗漏',
  text_conflict: '两路源语言字幕内容不一致',
  credit_line: '疑似字幕署名或来源标记',
  noise_command: '疑似非语音噪声指令',
  repeated_clause: '疑似 ASR 整句复读',
  low_info_density: '长时段语音信息密度过低',
  reading_speed: '字幕阅读速度过快',
  source_conflict: '英文来源存在冲突',
  unusually_short: '译文可能过短',
  unusually_long: '译文可能过长',
  local_audio_conflict: '局部音频复核不一致',
  english_residue: '译文中残留较多英文',
};

const STATUS_LABELS = {
  queued: '排队中', running: '处理中', paused: '已暂停', waiting_capcut: '待补充剪映字幕',
  ready_for_translation: '待开始翻译', completed: '已完成', failed: '处理失败',
  cancelled: '已取消',
};

function showToast(message, kind = 'success') {
  const toast = $('#toast');
  if (!toast) return;
  const normalizedKind = ['error', 'warning'].includes(kind) ? kind : 'success';
  const presentation = {
    success: { mark: '✓', title: '操作已完成' },
    warning: { mark: '!', title: '还需要确认' },
    error: { mark: '×', title: '操作未完成' },
  }[normalizedKind];
  clearTimeout(toastTimer);
  const mark = document.createElement('span');
  mark.className = 'toast-mark';
  mark.setAttribute('aria-hidden', 'true');
  mark.textContent = presentation.mark;
  const copy = document.createElement('span');
  copy.className = 'toast-copy';
  const title = document.createElement('b');
  title.textContent = presentation.title;
  const detail = document.createElement('span');
  detail.textContent = String(message || '');
  copy.append(title, detail);
  toast.replaceChildren(mark, copy);
  toast.className = `toast toast-${normalizedKind}`;
  toast.hidden = false;
  toastTimer = setTimeout(() => { toast.hidden = true; }, 3200);
}

function setBusy(button, busy, label = '处理中…') {
  if (!button) return;
  if (busy) {
    button.dataset.originalLabel = button.querySelector('.button-label')?.textContent || button.textContent;
    const labelNode = button.querySelector('.button-label');
    if (labelNode) labelNode.textContent = label;
    button.disabled = true;
    button.setAttribute('aria-busy', 'true');
  } else {
    const labelNode = button.querySelector('.button-label');
    if (labelNode && button.dataset.originalLabel) labelNode.textContent = button.dataset.originalLabel;
    button.disabled = false;
    button.removeAttribute('aria-busy');
  }
}

function jobTitle(job) {
  if (job.custom_name) return job.custom_name;
  if (job.metadata?.title) return job.metadata.title;
  const videoId = getVideoId(job.url);
  if (videoId) return `YouTube · ${videoId}`;
  if (job.inputs?.video || job.artifacts?.video) return `本地媒体 · ${job.id.slice(0, 6)}`;
  return `SRT 翻译 · ${job.id.slice(0, 6)}`;
}

function stageLabel(job) {
  const stage = String(job.stage || '');
  if (STAGE_LABELS[stage]) return STAGE_LABELS[stage];
  const translating = stage.match(/^Translating batch (\d+)\/(\d+)$/);
  if (translating) return `正在翻译第 ${translating[1]} / ${translating[2]} 批`;
  const capcut = stage.match(/^CapCut uploaded \((\d+) subtitles\)$/);
  if (capcut) return `剪映字幕已上传（${capcut[1]} 条）`;
  return STATUS_LABELS[job.status] || '等待状态更新';
}

function workflowPosition(job) {
  if (job.status === 'paused') {
    return workflowPosition({ ...job, status: job.paused_from || 'ready_for_translation' });
  }
  if (job.status === 'completed') return 4;
  if (job.status === 'ready_for_translation') return 3;
  if (job.status === 'waiting_capcut') return 2;
  if (['running', 'queued'].includes(job.status)) {
    return job.inputs?.capcut_en ? 3 : 1;
  }
  if (job.status === 'failed') {
    return job.inputs?.capcut_en ? 3 : 1;
  }
  return job.inputs?.capcut_en ? 3 : 1;
}

/* ---- E-1：错误码 → 建议动作 / FAQ 锚点 ----
   原因文案取后端 job.error（pipeline/safe_errors.py 已脱敏并本地化），
   这里只补后端不提供的"下一步该做什么"，避免同一句话两处维护。
   键集合必须与 safe_errors._PUBLIC_MESSAGES 保持一致。 */
const ERROR_GUIDANCE = {
  authentication_error: {
    action: '去设置检查 API Key',
    actionView: 'settings',
    faqCode: 'authentication_error',
  },
  quota_error: {
    action: '账户/订阅额度已用尽，请到服务商后台充值或确认重置时间，再点“继续失败批次”',
    faqCode: 'quota_error',
  },
  configuration_error: {
    action: '去设置检查接口地址和模型名称',
    actionView: 'settings',
    faqCode: 'configuration_error',
  },
  provider_session_required: {
    reason: '当前网关要求 Session ID，此接口不能直接用于字幕翻译。',
    action: '去设置切换或配置兼容的服务地址；重试或重新输入 Key 无法解决此问题',
    actionView: 'settings',
    faqCode: 'provider_session_required',
  },
  disk_budget_exceeded: {
    action: '整理或清理旧任务释放空间，再从原任务继续失败批次；已有恢复文件已保留',
    faqCode: 'disk_budget_exceeded',
  },
  disk_budget_insufficient: {
    action: '预计峰值超过任务目录总配额；清理旧任务、降低清晰度或调整启动配额后继续',
    faqCode: 'disk_budget_exceeded',
  },
  disk_space_insufficient: {
    action: '清理任务所在磁盘；也可在下次启动时指定空间充足的任务目录，再重试',
    faqCode: 'disk_budget_exceeded',
  },
  disk_space_unknown: {
    action: '检查任务磁盘连接和目录权限，确认可读取可用空间后重试',
    faqCode: 'disk_budget_exceeded',
  },
  provider_unavailable: {
    action: '稍后重试，或换一个模型接口',
    faqCode: 'provider_unavailable',
  },
  api_error: {
    action: '稍后重试本批；反复失败就换一个模型接口',
    faqCode: 'provider_unavailable',
  },
  invalid_provider_response: {
    action: '重试本批；连续出现就换模型或调小批次',
    faqCode: 'provider_unavailable',
  },
  internal_error: {
    action: '重试一次；仍然失败就看 FAQ 的处理办法',
    faqCode: 'provider_unavailable',
  },
  translation_batch_error: {
    action: '点“继续失败批次”，不用从头重跑',
    faqCode: 'translation_batch',
  },
  translation_incomplete: {
    action: '先核对下方字幕编号对应的原始两路文本，修正来源后从原任务继续失败批次',
    faqCode: 'translation_batch',
  },
  round2_invalid_response: {
    action: '点“继续失败批次”，Round 2 会重做这批',
    faqCode: 'translation_batch',
  },
  batch_processing_error: {
    action: '点“继续失败批次”，不用从头重跑',
    faqCode: 'translation_batch',
  },
  pipeline_error: {
    action: '点“继续失败批次”，不用从头重跑',
    faqCode: 'translation_batch',
  },
  download_error: {
    action: '点“重试下载”，并确认链接是否需要登录',
    faqCode: 'download_error',
  },
  youtube_auth_required: {
    action: '点“更换 Cookie 并重试”',
    faqCode: 'youtube_auth_required',
  },
  source_unreliable: {
    action: '更换素材来源，或重新上传一份字幕',
    faqCode: 'source_unreliable',
  },
  operation_blocked: {
    action: '刷新任务列表后再操作',
    faqCode: 'job_state',
  },
  metadata_update_error: {
    action: '刷新页面后重试',
    faqCode: 'job_state',
  },
  cancelled: {
    action: '任务已停止，产物都已保留',
    faqCode: 'job_state',
  },
  interrupted: {
    action: '服务重启过；确认配置后继续任务',
    faqCode: 'job_state',
  },
};

function errorGuidance(job) {
  if (!job || job.status !== 'failed') return null;
  const code = String(job.error_code || 'internal_error');
  const guidance = ERROR_GUIDANCE[code] || ERROR_GUIDANCE.internal_error;
  const upstreamStatus = Number(job.upstream_status);
  return {
    code: ERROR_GUIDANCE[code] ? code : 'internal_error',
    reason: guidance.reason || String(job.error || '').split('\n')[0].trim(),
    action: guidance.action,
    actionView: guidance.actionView || '',
    faqCode: guidance.faqCode,
    upstreamStatus: Number.isInteger(upstreamStatus) && upstreamStatus
      ? upstreamStatus
      : null,
  };
}

function renderErrorBanner(job) {
  const guidance = errorGuidance(job);
  if (!guidance) return '';
  const status = guidance.upstreamStatus
    ? `<span class="job-error-status">上游 HTTP ${guidance.upstreamStatus}</span>`
    : '';
  const action = guidance.actionView
    ? `<button type="button" class="job-error-action" data-error-view="${escapeHtml(guidance.actionView)}">${escapeHtml(guidance.action)}</button>`
    : `<span class="job-error-action-text">建议：${escapeHtml(guidance.action)}</span>`;
  const diagnostic = job.diagnostic;
  const batchId = Number(diagnostic?.batch_id);
  const missing = Array.isArray(diagnostic?.missing_ids)
    ? diagnostic.missing_ids.filter(id => Number.isInteger(id) && id > 0).slice(0, 128)
    : [];
  const location = ['round1', 'round2'].includes(diagnostic?.stage)
      && Number.isInteger(batchId) && batchId >= 0
    ? `<span class="job-error-reason">${diagnostic.stage === 'round2' ? 'Round 2' : 'Round 1'} 第 ${batchId + 1} 批${missing.length ? ` · 缺失字幕编号 ${missing.join('、')}` : ''}</span>`
    : '';
  return `<div class="job-error-banner">
    <code class="job-error-code">${escapeHtml(guidance.code)}</code>${status}
    <span class="job-error-reason">${escapeHtml(guidance.reason)}</span>
    ${location}
    ${action}
    <button type="button" class="job-error-faq" data-faq-code="${escapeHtml(guidance.faqCode)}">查看处理办法</button>
  </div>`;
}

function taskPresentation(job) {
  const stage = String(job.stage || '');
  const recentLogs = (job.logs || []).slice(-6)
    .map(log => String(log.message || '')).join('\n');
  if (job.status === 'completed') {
    const count = Number(job.metrics?.quality?.union_subtitles || 0);
    const risks = unresolvedReviewRequiredCount(job);
    const untranslated = Number(
      job.metrics?.quality?.untranslated_source_cues || 0,
    );
    const untranslatedNote = untranslated
      ? `；成片含 ${metricNumber(untranslated)} 条未翻译英文句，建议进审校确认`
      : '';
    return {
      icon: risks ? '!' : '✓',
      title: risks ? '自动字幕已生成，等待审校' : '字幕可以交付了',
      message: `${count ? `${metricNumber(count)} 条字幕` : '全部字幕'}处理完成${risks ? `，还有 ${metricNumber(risks)} 条必须确认` : '，没有必须处理的风险'}${untranslatedNote}`,
      bubble: risks ? '还有几处需要你确认' : '翻完啦，可以交付！',
    };
  }
  if (job.status === 'failed') {
    return {
      icon: '!',
      title: '这里需要你看一下',
      message: String(job.error || '任务发生异常，请查看下方处理建议').split('\n')[0],
      bubble: '这里卡住了，我标出来啦',
    };
  }
  if (job.status === 'paused') {
    return { icon: 'Ⅱ', title: '任务已经暂停', message: '所有阶段产物都已保留，可以随时继续', bubble: '先休息一下也没关系' };
  }
  if (job.status === 'waiting_capcut') {
    if (job.source_preflight?.status === 'review_required') {
      return { icon: '＋', title: '原文待确认', message: '请核对并上传源语言 SRT', bubble: '确认原文后可以开始翻译' };
    }
    return { icon: '＋', title: '旧任务等待选择', message: '可直接使用自动字幕继续，也可补充剪映字幕', bubble: '素材已经准备好啦' };
  }
  if (job.status === 'ready_for_translation') {
    return { icon: '→', title: '素材已经就绪', message: '确认当前模型即可开始翻译', bubble: '准备好了，随时开工！' };
  }
  if (job.status === 'queued') {
    return { icon: '…', title: '任务正在排队', message: '菲比会在轮到它时自动继续，不需要一直盯着页面', bubble: '排到后我会自己开工' };
  }
  const activity = `${stage}\n${recentLogs}`;
  if (/Downloading YouTube|下载视频|下载.*字幕/i.test(activity)) {
    return { icon: '↓', title: '正在获取视频素材', message: '视频、封面和 YouTube 源语言字幕会分别保存', bubble: '素材正在捞取中…' };
  }
  if (/Round 2|风险精校|风险复核/i.test(activity)) {
    return { icon: '◇', title: '正在复核高风险字幕', message: '只检查可能漏译、错词或术语异常的条目', bubble: '再仔细检查一遍' };
  }
  if (/Translating batch|AI 翻译|Round 1/i.test(activity)) {
    return { icon: '译', title: stageLabel(job), message: 'Round 1 正在按术语表逐批翻译', bubble: '正在逐句翻译！' };
  }
  if (/Whisper/i.test(activity)) {
    return { icon: '⌁', title: '正在听取视频语音', message: 'Whisper 正在生成或补充源语言证据', bubble: '嘘，我在认真听！' };
  }
  if (job.status === 'running') {
    return { icon: '↻', title: stageLabel(job), message: '任务正在自动运行，阶段产物会持续保存', bubble: '我盯着进度呢！' };
  }
  return { icon: '○', title: stageLabel(job), message: '等待下一步操作', bubble: '今天要翻什么？' };
}

function unresolvedReviewRequiredCount(job) {
  const current = Number(job?.review_pending_count ?? job?._unresolvedReviewRequired);
  if (Number.isInteger(current) && current >= 0) return current;
  return Math.max(0, Number(job?.metrics?.quality?.review_required_count || 0));
}

function completedToday(job) {
  const value = job.completed_at || job.updated_at;
  if (!value || job.status !== 'completed') return false;
  const completed = new Date(value);
  const now = new Date();
  return !Number.isNaN(completed.getTime())
    && completed.getFullYear() === now.getFullYear()
    && completed.getMonth() === now.getMonth()
    && completed.getDate() === now.getDate();
}

function jobSummaryCounts(jobs) {
  const visible = jobs.filter(job => !job.archived);
  return {
    active: visible.filter(job => ACTIVE_JOB_STATUSES.includes(job.status)).length,
    review: visible.filter(job => job.status === 'completed' && unresolvedReviewRequiredCount(job) > 0).length,
    failed: visible.filter(job => job.status === 'failed').length,
    today: visible.filter(completedToday).length,
  };
}

function renderJobSummary(jobs) {
  const root = $('#job-status-summary');
  if (!root) return;
  const counts = jobSummaryCounts(jobs);
  root.querySelectorAll('[data-job-summary-filter]').forEach(button => {
    const filter = button.dataset.jobSummaryFilter;
    const count = button.querySelector('[data-job-summary-count]');
    if (count) count.textContent = String(counts[filter] || 0);
    const active = jobSummaryFilter === filter;
    button.classList.toggle('active', active);
    button.setAttribute('aria-pressed', String(active));
  });
}

function jobMatchesSummaryFilter(job, summaryFilter) {
  if (!summaryFilter) return true;
  if (job.archived) return false;
  if (summaryFilter === 'active') return ACTIVE_JOB_STATUSES.includes(job.status);
  if (summaryFilter === 'review') {
    return job.status === 'completed' && unresolvedReviewRequiredCount(job) > 0;
  }
  if (summaryFilter === 'failed') return job.status === 'failed';
  if (summaryFilter === 'today') return completedToday(job);
  return true;
}

function sourceSummary(job) {
  const labels = { capcut: '剪映', youtube: 'YouTube', whisper: 'Whisper' };
  const sources = job.source_qualities || job.metrics?.sources || {};
  const names = Object.entries(sources)
    .filter(([, source]) => source?.usable !== false)
    .map(([name]) => labels[name] || name);
  if (names.length) return names.join(' + ');
  const selected = labels[job.reference_source] || '';
  return selected || (job.url ? '自动英文源' : '上传 SRT');
}

function updatePhoebeAssistant(job) {
  const petState = {
    queued: 'waiting',
    running: 'running',
    paused: 'waiting',
    waiting_capcut: 'waiting',
    ready_for_translation: 'review',
    failed: 'failed',
    completed: 'waving',
    cancelled: 'idle',
  }[job?.status] || 'idle';
  window.dispatchEvent(new CustomEvent('phoebe-pet', {
    detail: { state: petState, transient: job?.status === 'completed' },
  }));

  const bubble = document.querySelector('.phoebe-bubble');
  if (!bubble) return;
  const presentation = job ? taskPresentation(job) : { bubble: '今天要翻什么？' };
  bubble.textContent = presentation.bubble;
  document.body.dataset.phoebeMood = job?.status || 'idle';
}

function translationProgress(job) {
  const progress = job.progress || { completed: 0, total: 0 };
  const number = value => Number.isFinite(Number(value)) ? Math.max(0, Math.floor(Number(value))) : 0;
  const total = number(progress.total);
  const successful = Number.isInteger(progress.successful) && progress.successful >= 0
    ? Math.min(total, progress.successful) : null;
  const processed = Math.min(total, number(progress.processed ?? progress.completed));
  const value = Math.min(total, successful ?? number(progress.completed));
  const progressPercent = total ? Math.min(job.status === 'failed' ? 99 : 100, Math.round(value / total * 100)) : 0;
  const counts = successful === null
    ? `已处理 ${processed} / ${total}${job.status === 'failed' ? ' · 尚未完成' : ''}`
    : `成功 ${successful} / ${total} · 失败 ${number(progress.failed)} · 待处理 ${number(progress.pending)}`;
  const etaSeconds = job.status === 'running' && value > 0 && total > value
    ? Math.round(number(job.elapsed_seconds) / value * (total - value))
    : 0;
  return {total, value, progressPercent, counts, etaSeconds};
}

function renderProgressView(job) {
  const {total, value, progressPercent, counts, etaSeconds} = translationProgress(job);
  if (!total) return '';
  return `<div class="job-progress" aria-label="翻译进度 ${escapeHtml(counts)}">
    <div><span>翻译批次</span><b>${escapeHtml(counts)} · ${progressPercent}%${etaSeconds ? ` · 预计剩余 ${formatDuration(etaSeconds)}` : ''}</b></div>
    <progress max="${total}" value="${Math.min(value, total * progressPercent / 100)}">${progressPercent}%</progress>
  </div>`;
}

function renderWorkflowView(job) {
  const activeStep = workflowPosition(job);
  const completedDryRun = job.status === 'completed' && Boolean(job.options?.dry_run);
  return `<div class="workflow" aria-label="任务流程进度">${FLOW_STEPS.map((label, index) => {
    const step = index + 1;
    const state = step < activeStep || (job.status === 'completed' && !completedDryRun) ? 'done' : (step === activeStep ? 'current' : '');
    return `<div class="workflow-step ${state}"><span>0${step}</span><b>${label}</b></div>`;
  }).join('')}</div>`;
}

function renderLiveStatus(job, progressView) {
  const presentation = taskPresentation(job);
  const source = sourceSummary(job);
  return `<section class="live-status live-status-${escapeHtml(job.status)}" aria-labelledby="live-status-title">
    <span class="live-status-icon" id="live-status-icon" aria-hidden="true">${escapeHtml(presentation.icon)}</span>
    <div class="live-status-copy">
      <p class="eyebrow">PHOEBE LIVE</p>
      <h3 id="live-status-title">${escapeHtml(presentation.title)}</h3>
      <p id="live-status-message">${escapeHtml(presentation.message)}</p>
    </div>
    <dl class="live-status-facts">
      <div><dt>源语言证据</dt><dd>${escapeHtml(source)}</dd></div>
      <div><dt>当前阶段</dt><dd id="live-status-stage">${escapeHtml(stageLabel(job))}</dd></div>
    </dl>
    <div class="live-status-progress-slot" aria-live="polite">${progressView}</div>
  </section>`;
}

function updateProgressView(payload) {
  if (!selectedJob) return;
  selectedJob.progress = payload.progress || { completed: 0, total: 0 };
  selectedJob.stage = payload.stage || selectedJob.stage;
  if (Number.isFinite(Number(payload.elapsed_seconds))) {
    selectedJob.elapsed_seconds = Number(payload.elapsed_seconds);
  }

  const presentation = taskPresentation(selectedJob);
  const stage = stageLabel(selectedJob);
  const activeStep = workflowPosition(selectedJob);
  const activeFlowLabel = FLOW_STEPS[Math.max(0, Math.min(FLOW_STEPS.length - 1, activeStep - 1))];
  const setText = (selector, value) => {
    const element = document.querySelector(selector);
    if (element) element.textContent = value;
  };
  setText('#detail [data-overview-stage]', stage);
  setText('#detail [data-overview-phoebe-icon]', presentation.icon);
  setText('#detail [data-overview-phoebe-title]', presentation.title);
  setText('#detail [data-overview-phoebe-message]', presentation.message);
  setText('#detail [data-pipeline-stage]', selectedJob.stage || stage);
  setText('#detail [data-pipeline-stage-label]', stage);
  setText('#detail [data-pipeline-flow-label]', activeFlowLabel);
  setText('#detail [data-pipeline-flow-position]', `${activeStep} / ${FLOW_STEPS.length}`);
  setText('#live-status-icon', presentation.icon);
  setText('#live-status-title', presentation.title);
  setText('#live-status-message', presentation.message);
  setText('#live-status-stage', stage);
  const progressSlot = document.querySelector('#detail .live-status-progress-slot');
  if (progressSlot) progressSlot.innerHTML = renderProgressView(selectedJob);
  const workflow = document.querySelector('#detail-panel-overview .workflow');
  if (workflow) workflow.outerHTML = renderWorkflowView(selectedJob);
  updateSelectedJobCardProgress(selectedJob);
  updatePhoebeAssistant(selectedJob);
}

function updateSelectedJobCardProgress(job) {
  const card = document.querySelector(`#jobs-list .job[data-id="${CSS.escape(job?.id || '')}"]`);
  if (!card) return;
  globalThis.Studio?.progress(job,card);
  const stageNode = card.querySelector('.job-stage-line > span');
  if (stageNode) stageNode.textContent = stageLabel(job);
  const {total, progressPercent} = translationProgress(job);
  const progressText = card.querySelector('.job-stage-line > b');
  if (progressText) progressText.textContent = total ? `${progressPercent}%` : '';
  const bar = card.querySelector('.job-mini-progress > span');
  if (bar) bar.style.width = `${progressPercent}%`;
}

function celebrateCompletion(job) {
  if (!job?.id || celebratedJobs.has(job.id)) return;
  celebratedJobs.add(job.id);
  clearTimeout(completionTimer);
  document.body.classList.add('phoebe-celebrate');
  updatePhoebeAssistant(job);
  const count = Number(job.metrics?.quality?.union_subtitles || 0);
  showToast(count ? `菲比完成了 ${metricNumber(count)} 条字幕` : '菲比完成了这次翻译');
  completionTimer = setTimeout(() => document.body.classList.remove('phoebe-celebrate'), 1500);
}

function syncUrl({
  view,
  jobId,
  jobQuery,
  jobStatus,
  riskFilter,
  page,
  faqQuery,
  glossaryQuery,
} = {}) {
  const url = new URL(window.location.href);
  const setParam = (name, value, defaultValue = '') => {
    if (value === undefined) return;
    const normalized = String(value ?? '').trim();
    if (!normalized || normalized === defaultValue) url.searchParams.delete(name);
    else url.searchParams.set(name, normalized);
  };
  setParam('view', view, 'workbench');
  setParam('job', jobId);
  setParam('jobs_q', jobQuery);
  setParam('jobs_status', jobStatus);
  setParam('risk', riskFilter, 'unresolved');
  setParam('page', page, '1');
  setParam('faq_q', faqQuery);
  setParam('glossary_q', glossaryQuery);
  /* APP-AUTH-001：保留 location.hash。启动阶段 initialize() 会先走到
     filterFaqItems→syncUrl，若在此处丢弃 hash，workbench-core 的
     一次性 bootstrap 令牌（#bootstrap=…）会在会话交换前被销毁，
     首次启动必然 401。令牌由 takeBootstrapFromFragment 读取后自行移除。 */
  history.replaceState(null, '', `${url.pathname}${url.search}${window.location.hash}`);
}

function saveFormMemory(form) {
  const data = { ...loadFormMemory() };
  MEMORY_KEYS.forEach(key => {
    const el = form.querySelector(`[name="${key}"]:checked`) || form.querySelector(`[name="${key}"]`);
    if (el) data[key] = el.value;
  });
  localStorage.setItem("subtitle_console", JSON.stringify(data));
}

function loadFormMemory() {
  try {
    const parsed = JSON.parse(localStorage.getItem("subtitle_console") || "{}");
    return Object.fromEntries(
      MEMORY_KEYS.filter(key => Object.prototype.hasOwnProperty.call(parsed, key))
        .map(key => [key, parsed[key]]),
    );
  } catch (_) { return {}; }
}

function applyMemory() {
  const mem = loadFormMemory();
  document.querySelectorAll("form").forEach(form => {
    MEMORY_KEYS.forEach(key => {
      const elements = [...form.querySelectorAll(`[name="${key}"]`)];
      const el = elements[0];
      if (!el) return;
      const value = mem[key] !== undefined ? mem[key] : (DEFAULTS[key] || "");
      if (el.type === "radio") elements.forEach(item => { item.checked = item.value === value; });
      else if (value) el.value = value;
    });
  });
}

function loadAppSettings() {
  try {
    return {
      ...APP_SETTING_DEFAULTS,
      ...JSON.parse(localStorage.getItem(APP_SETTINGS_KEY) || '{}'),
    };
  } catch (_) {
    return { ...APP_SETTING_DEFAULTS };
  }
}

function readPetSettings() {
  try {
    return JSON.parse(localStorage.getItem('phoebe-web-pet-v2') || '{}');
  } catch (_) {
    return {};
  }
}

function setFormValue(form, name, value) {
  const elements = [...form.querySelectorAll(`[name="${name}"]`)];
  if (!elements.length) return;
  if (elements[0].type === 'radio') {
    elements.forEach(element => { element.checked = element.value === String(value); });
  } else if (elements[0].type === 'checkbox') {
    elements[0].checked = Boolean(value);
  } else {
    elements[0].value = value ?? '';
  }
}

function setCredentialStatus() {
  const configured = Boolean(userSettings.api_key_configured);
  const persistence = userSettings.api_key_persistence;
  const text = configured
    ? (persistence === "session" ? "API Key 仅本次会话有效" : "API Key 已安全保存")
    : "尚未保存 API Key";
  ["#url-api-key-status", "#settings-api-key-status"].forEach(selector => {
    const status = $(selector);
    if (status) status.textContent = userSettings.credential_warning || text;
  });
}

function applyUserSettingsToForms() {
  [$("#url-form"), $("#app-settings-form")].filter(Boolean).forEach(form => {
    ["proxy", "base_url", "model", "round2_model", "batch_size", "local_whisper",
      'translation_parallelism', 'fragment_concurrency', 'segment_pipeline', 'segment_seconds',
      'max_part_gb', 'burn_profile', 'hardware_decode', 'task_root', 'task_disk_limit_gb']
      .forEach(key => setFormValue(form, key, userSettings[key]));
    const keyInput = form.querySelector('[name="api_key"]');
    if (keyInput) keyInput.value = "";
  });
  setCredentialStatus();
  const activeRoot = $('#active-task-root');
  if (activeRoot) activeRoot.textContent = `当前存储：${userSettings.active_task_root || '启动时确定'}${userSettings.task_root_environment_override ? '（启动环境优先）' : ''}`;
}

async function loadUserSettings() {
  const loaded = await api("/api/user-settings");
  userSettings = { ...USER_SETTINGS_DEFAULTS, ...loaded };
  applyUserSettingsToForms();
  return userSettings;
}

function collectUserSettings(form) {
  const payload = {};
  ["proxy", "base_url", "model", "round2_model"].forEach(key => {
    const input = form.querySelector(`[name="${key}"]`);
    if (input) payload[key] = input.value.trim();
  });
  const batch = form.querySelector('[name="batch_size"]');
  if (batch) payload.batch_size = Number(batch.value || 28);
  const localWhisper = form.querySelector('[name="local_whisper"]');
  if (localWhisper) payload.local_whisper = Boolean(localWhisper.checked);
  ['translation_parallelism', 'fragment_concurrency', 'segment_seconds', 'max_part_gb', 'task_disk_limit_gb'].forEach(key => {
    const input = form.querySelector(`[name="${key}"]`);
    if (input) payload[key] = Number(input.value);
  });
  ['segment_pipeline', 'hardware_decode'].forEach(key => {
    const input = form.querySelector(`[name="${key}"]`);
    if (input) payload[key] = Boolean(input.checked);
  });
  ['burn_profile', 'task_root'].forEach(key => {
    const input = form.querySelector(`[name="${key}"]`);
    if (input) payload[key] = input.value.trim();
  });
  const keyInput = form.querySelector('[name="api_key"]');
  if (keyInput?.value.trim()) payload.api_key = keyInput.value.trim();
  return payload;
}

async function persistUserSettingsForm(form) {
  const saved = await api("/api/user-settings", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(collectUserSettings(form)),
  });
  userSettings = { ...USER_SETTINGS_DEFAULTS, ...saved };
  applyUserSettingsToForms();
  return userSettings;
}

async function forgetSavedApiKey() {
  try {
    const saved = await api("/api/user-settings/api-key", { method: "DELETE" });
    userSettings = { ...USER_SETTINGS_DEFAULTS, ...saved };
    applyUserSettingsToForms();
    showToast("已忘记保存的 API Key");
  } catch (error) {
    showToast(error.message, "error");
  }
}

function applyAppSettings(settings, { syncPet = false } = {}) {
  appSettings = { ...APP_SETTING_DEFAULTS, ...settings };
  const pageSize = Number(appSettings.risk_page_size);
  RISK_PAGE_SIZE = [10, 20, 30, 50].includes(pageSize) ? pageSize : 30;
  document.body.classList.toggle('motion-lite', Boolean(appSettings.motion_reduced));

  const riskFilter = $('#risk-filter');
  if (riskFilter && [...riskFilter.options].some(option => option.value === appSettings.risk_default_filter)) {
    riskFilter.value = appSettings.risk_default_filter;
  }

  if (syncPet) {
    window.dispatchEvent(new CustomEvent('phoebe-pet-settings', {
      detail: {
        enabled: Boolean(appSettings.pet_enabled),
        petId: appSettings.pet_id,
        roam: Boolean(appSettings.pet_roam),
        motionReduced: Boolean(appSettings.motion_reduced),
      },
    }));
  }
}

function populateSettingsForm() {
  const form = $("#app-settings-form");
  if (!form) return;
  applyUserSettingsToForms();

  const saved = loadAppSettings();
  const petSettings = readPetSettings();
  setFormValue(form, "risk_page_size", saved.risk_page_size);
  setFormValue(form, "risk_default_filter", saved.risk_default_filter);
  setFormValue(form, "log_visibility", saved.log_visibility);
  setFormValue(form, "pet_id", petSettings.petId || saved.pet_id);
  setFormValue(form, "pet_enabled", petSettings.hidden === undefined ? saved.pet_enabled : !petSettings.hidden);
  setFormValue(form, "pet_roam", petSettings.roam === undefined ? saved.pet_roam : petSettings.roam);
  setFormValue(form, "motion_reduced", saved.motion_reduced);
}

async function saveAppSettings(event) {
  event?.preventDefault();
  const form = $("#app-settings-form");
  if (!form || !form.reportValidity()) return;
  try {
    await persistUserSettingsForm(form);
  } catch (error) {
    $("#settings-note").textContent = error.message;
    showToast(error.message, "error");
    return;
  }
  const next = {
    risk_page_size: form.elements.risk_page_size.value,
    risk_default_filter: form.elements.risk_default_filter.value,
    log_visibility: form.elements.log_visibility.value,
    pet_id: form.elements.pet_id.value,
    pet_enabled: form.elements.pet_enabled.checked,
    pet_roam: form.elements.pet_roam.checked,
    motion_reduced: form.elements.motion_reduced.checked,
  };
  localStorage.setItem(APP_SETTINGS_KEY, JSON.stringify(next));
  applyAppSettings(next, { syncPet: true });
  riskPage = 1;
  if ($("#review")?.classList.contains("active")) loadRisks();
  if (selectedJob) renderDetail();
  $("#settings-note").textContent = userSettings.credential_warning || "设置已保存。存储目录与空间预算下次启动生效。";
  showToast("工作台设置已保存");
}

async function resetAppSettings() {
  try {
    const saved = await api("/api/user-settings", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(USER_SETTINGS_DEFAULTS),
    });
    userSettings = { ...USER_SETTINGS_DEFAULTS, ...saved };
  } catch (error) {
    showToast(error.message, "error");
    return;
  }
  localStorage.setItem("subtitle_console", "{}");
  applyMemory();
  localStorage.setItem(APP_SETTINGS_KEY, JSON.stringify(APP_SETTING_DEFAULTS));
  applyAppSettings(APP_SETTING_DEFAULTS, { syncPet: true });
  populateSettingsForm();
  $("#settings-note").textContent = "已恢复首次使用设置；已保存的 API Key 保持不变。";
  showToast("已恢复默认设置");
}

function translationNeedsRepair(job) {
  const options = job.options || {};
  return job.error_code === "authentication_error"
    || !(options.model || userSettings.model)
    || !(options.base_url || userSettings.base_url)
    || !(options.api_key_configured || userSettings.api_key_configured);
}

function renderTranslationSettings(job) {
  const options = job.options || {};
  const model = options.model || userSettings.model || "未配置";
  const round2Model = options.round2_model || userSettings.round2_model || "";
  const batchSize = options.batch_size || userSettings.batch_size || 28;
  const hasVideo = Boolean(job.inputs?.video || job.artifacts?.video);
  const burnRequested = Boolean(options.burn_after_translation);
  const hasBurnSource = hasVideo || Boolean(job.artifacts?.prepared_video)
    || Boolean(job.url && options.download_video && burnRequested);
  const burnAvailable = Boolean(subtitleBurnCapability.available);
  const burnDisabled = !hasBurnSource || !burnAvailable;
  const burnTitle = !hasBurnSource
    ? '当前任务没有视频，无法生成带字幕视频'
    : burnAvailable
      ? '翻译和必审风险处理完成后自动生成'
      : (subtitleBurnCapability.message || '当前环境不能生成带字幕视频');
  const repair = translationNeedsRepair(job) ? renderTranslationConfigRepair(job) : "";
  return `<section class="translation-settings">
    <div class="translation-settings-head">
      <div><p class="eyebrow">READY TO TRANSLATE</p><h3>开始翻译</h3></div>
      <button type="button" class="edit-translation-config">修改 API 配置</button>
    </div>
    <p class="translation-model-summary"><span>当前模型</span><b>${escapeHtml(model)}</b></p>
    <label class="setting-toggle burn-after-translation" title="${escapeHtml(burnTitle)}">
      <span><b>完成后生成带字幕视频</b><small>黑框白字2 · 白字黑框</small></span>
      <input type="checkbox" name="burn_after_translation" form="translation-advanced-form" ${burnRequested ? "checked" : ""} ${burnDisabled ? "disabled" : ""}>
    </label>
    ${burnDisabled ? `<p class="form-note burn-capability-note">${escapeHtml(burnTitle)}</p>` : ''}
    <details class="translation-advanced">
      <summary>高级设置</summary>
      <form id="translation-advanced-form">
        ${renderTaskPerformanceControls(options)}
        <label>Round 2 模型（可选）<input name="round2_model" value="${escapeHtml(round2Model)}" autocomplete="off" spellcheck="false"><small>留空沿用主模型</small></label>
        <label>批次大小<input required name="batch_size" type="number" inputmode="numeric" value="${escapeHtml(batchSize)}" min="1" max="100"></label>
        <label title="${hasVideo ? "使用视频复核高风险片段" : "任务没有视频，无法启用"}"><input type="checkbox" name="local_whisper" ${options.local_whisper && hasVideo ? "checked" : ""} ${hasVideo ? "" : "disabled"}> 风险段局部 Whisper</label>
      </form>
    </details>
    <div class="translation-config-slot">${repair}</div>
  </section>`;
}

function renderTranslationConfigRepair(job) {
  const options = job.options || {};
  const model = options.model || userSettings.model || "";
  const baseUrl = options.base_url || userSettings.base_url || "";
  const keyStatus = userSettings.api_key_configured
    ? "API Key 已安全保存；留空继续使用"
    : "请输入并安全保存 API Key";
  return `<form class="translation-config-repair" id="translation-config-repair-form">
    <h4>${job.error_code === "authentication_error" ? "更新失效的 API 配置" : "补齐 API 配置"}</h4>
    <label>模型名称<input required name="model" value="${escapeHtml(model)}" autocomplete="off" spellcheck="false"></label>
    <label>API Base URL<input required name="base_url" type="url" value="${escapeHtml(baseUrl)}" autocomplete="off" spellcheck="false"></label>
    <label>API Key<input name="api_key" type="password" autocomplete="off" spellcheck="false"><small>${escapeHtml(keyStatus)}</small></label>
  </form>`;
}

function renderOptionalCapcutSource(job) {
  if (!job.url) return "";
  const required = job.status === 'waiting_capcut' && job.source_preflight?.status === 'review_required';
  const label = sourceLanguageLabel(job.options?.source_language || "en");
  return `<div class="optional-capcut-source">
    ${required ? '' : '<label class="optional-capcut-label"><input type="checkbox" class="optional-capcut-toggle"> 补充剪映源语言字幕（可选）</label>'}
    <div class="optional-capcut-controls" ${required ? '' : 'hidden'}>
      <div class="capcut-launch">
        <span>${required ? `请上传已核对的${label}主字幕。` : `可打开剪映生成${label}字幕，再作为补充来源上传。`}</span>
        <button type="button" class="open-capcut-app">打开剪映</button>
      </div>
      <p class="form-note capcut-launch-note" aria-live="polite"></p>
      <form class="capcut-form" data-job="${job.id}">
        <label>${required ? '' : '剪映'}${label}字幕<input required type="file" name="capcut_en" accept=".srt"></label>
        <button type="submit" class="run-button"><span class="button-label">上传字幕</span><span aria-hidden="true">→</span></button>
        <p class="form-note" aria-live="polite"></p>
      </form>
    </div>
  </div>`;
}

function collectTranslationSettings({ requireFreshKey = false } = {}) {
  const payload = new FormData();
  for (const selector of ["#translation-advanced-form", "#translation-config-repair-form"]) {
    const form = $(selector);
    if (!form) continue;
    if (!form.reportValidity()) return null;
    for (const [key, value] of new FormData(form).entries()) payload.set(key, value);
  }
  if (!payload.has("local_whisper")) payload.set("local_whisper", "false");
  if (!payload.has("burn_after_translation")) payload.set("burn_after_translation", "false");
  ['segment_pipeline', 'hardware_decode'].forEach(key => {
    if (!payload.has(key)) payload.set(key, 'false');
  });
  payload.set("dry_run", "false");
  if (requireFreshKey && !String(payload.get("api_key") || "").trim()) {
    $("#translation-config-repair-form [name=api_key]")?.focus();
    return null;
  }
  return { payload };
}

function displayStatus(status) {
  const mark = STATUS_MARKS[status] || '•';
  return `<span class="status ${escapeHtml(status)}"><span class="status-mark" aria-hidden="true">${mark}</span>${escapeHtml(STATUS_LABELS[status] || status)}</span>`;
}

/* ---- 任务列表 ---- */

function deliveryTimingLabel(job) {
  const timing = job.delivery_metrics || {};
  if (timing.video_ready && Number.isFinite(timing.end_to_end_seconds)) {
    return `成片总耗时 ${formatDuration(timing.end_to_end_seconds)}`;
  }
  if (Number.isFinite(timing.elapsed_to_now_seconds)) {
    return `成片尚未就绪 · 已用 ${formatDuration(timing.elapsed_to_now_seconds)}`;
  }
  return timing.video_ready ? '成片总耗时未记录' : '';
}

function renderJobCard(job) {
      const {total, progressPercent, etaSeconds} = translationProgress(job);
      const thumbnail = job.artifacts?.thumbnail
        ? `/api/jobs/${job.id}/artifacts/thumbnail`
        : '';
      const jobLanguagePair = `${sourceLanguageLabel(job.options?.source_language || 'en')} → 简体中文`;
      const batchChecked = selectedJobIds.has(job.id);
      return `
      <div class="job-wrap" data-wrap-id="${escapeHtml(job.id)}">
      <label class="job-check" title="选择任务">
        <input type="checkbox" class="job-check-input" data-check-id="${escapeHtml(job.id)}" aria-label="选择任务：${escapeHtml(jobTitle(job))}" ${batchChecked ? 'checked' : ''}>
        <span class="job-check-box" aria-hidden="true"></span>
      </label>
      <button type="button" class="job job-${escapeHtml(job.status)} ${selectedJob?.id === job.id ? 'selected' : ''}" data-id="${escapeHtml(job.id)}" data-status="${escapeHtml(job.status)}" aria-pressed="${selectedJob?.id === job.id}">
        ${thumbnail
          ? `<img class="job-thumbnail" data-thumbnail="${thumbnail}" alt="" width="112" height="63" loading="lazy">`
          : '<span class="job-thumbnail job-thumbnail-placeholder" aria-hidden="true">菲</span>'}
        <span class="job-card-copy">${globalThis.Studio?.compact(job) || ''}<span class="job-top"><span class="job-title">${escapeHtml(jobTitle(job))}</span>${displayStatus(job.status)}</span>
        <span class="job-meta"><span>${escapeHtml(jobLanguagePair)} · ${escapeHtml(job.metadata?.channel || stageLabel(job))}</span><time datetime="${escapeHtml(job.created_at)}">${escapeHtml(formatDate(job.created_at))}</time></span>
        <span class="job-facts">${job.metadata?.duration ? `${formatDuration(job.metadata.duration)} · ` : ''}${job.disk_bytes == null ? '大小见详情' : formatBytes(job.disk_bytes)}${job.metrics?.quality?.union_subtitles ? ` · ${metricNumber(job.metrics.quality.union_subtitles)} 条字幕` : ''}${job.status === 'completed' ? ` · 字幕耗时 ${formatDuration(job.elapsed_seconds)} · 字幕完成于 ${formatDate(job.completed_at || job.updated_at)}` : ''}</span>
        <span class="job-stage-line"><span>${escapeHtml(stageLabel(job))}</span>${total ? `<b>${progressPercent}%${etaSeconds ? ` · 约 ${formatDuration(etaSeconds)}` : ''}</b>` : ''}</span>
        ${total ? `<span class="job-mini-progress" aria-hidden="true"><span style="width:${progressPercent}%"></span></span>` : ''}
        </span>
      </button>
      ${renderErrorBanner(job)}
      </div>`;
}

function jobMatchesCurrentFilters(job) {
  const query = String($('#job-search')?.value || '').trim().toLowerCase();
  const statusFilter = $('#job-status-filter')?.value || '';
  const haystack = [jobTitle(job), job.metadata?.channel, job.id].join(' ').toLowerCase();
  if (query && !haystack.includes(query)) return false;
  if (!jobMatchesSummaryFilter(job, jobSummaryFilter)) return false;
  if (statusFilter === 'archived') return Boolean(job.archived);
  if (job.archived) return false;
  if (statusFilter === 'active') return ACTIVE_JOB_STATUSES.includes(job.status);
  return !statusFilter || job.status === statusFilter;
}

function renderCurrentJobsListHtml() {
  const visibleJobs = allJobs.filter(jobMatchesCurrentFilters);
  return visibleJobs.length ? visibleJobs.map(renderJobCard).join('') : `<div class="empty">
    <span class="empty-mark" aria-hidden="true">＋</span>
    <b>菲比还没有收到任务</b><small>粘贴链接或上传两份 SRT，马上开始</small>
    <button type="button" data-open-new-task>新建翻译任务</button>
  </div>`;
}

function updateVisibleJobCount() {
  const visible = allJobs.filter(jobMatchesCurrentFilters).length;
  const count = $('#job-count');
  if (count) count.textContent = `${visible} / ${allJobs.length} 个任务`;
}

function copyElementAttributes(target, source) {
  [...target.attributes].forEach(attribute => {
    if (!source.hasAttribute(attribute.name)) target.removeAttribute(attribute.name);
  });
  [...source.attributes].forEach(attribute => target.setAttribute(attribute.name, attribute.value));
}

function patchJobWrap(existing, replacement) {
  copyElementAttributes(existing, replacement);
  existing.classList.toggle('batch-selected', selectedJobIds.has(existing.dataset.wrapId));

  const currentCheck = existing.querySelector(':scope > .job-check');
  const nextCheck = replacement.querySelector(':scope > .job-check');
  if (currentCheck && nextCheck) {
    copyElementAttributes(currentCheck, nextCheck);
    const currentInput = currentCheck.querySelector('.job-check-input');
    const nextInput = nextCheck.querySelector('.job-check-input');
    if (currentInput && nextInput) {
      copyElementAttributes(currentInput, nextInput);
      currentInput.checked = nextInput.checked;
    }
  }

  const currentCard = existing.querySelector(':scope > .job');
  const nextCard = replacement.querySelector(':scope > .job');
  if (!currentCard || !nextCard) {
    existing.replaceChildren(...replacement.childNodes);
    return existing;
  }
  copyElementAttributes(currentCard, nextCard);

  const currentThumbnail = currentCard.querySelector(':scope > .job-thumbnail');
  const nextThumbnail = nextCard.querySelector(':scope > .job-thumbnail');
  const sameThumbnail = currentThumbnail?.tagName === 'IMG' && nextThumbnail?.tagName === 'IMG'
    && currentThumbnail.dataset.thumbnail === nextThumbnail.dataset.thumbnail;
  if (currentThumbnail && nextThumbnail && !sameThumbnail && currentThumbnail.outerHTML !== nextThumbnail.outerHTML) {
    releaseThumbnail(currentThumbnail);
    currentThumbnail.replaceWith(nextThumbnail);
  } else if (!currentThumbnail && nextThumbnail) {
    currentCard.prepend(nextThumbnail);
  } else if (currentThumbnail && !nextThumbnail) {
    releaseThumbnail(currentThumbnail);
    currentThumbnail.remove();
  }

  const currentCopy = currentCard.querySelector(':scope > .job-card-copy');
  const nextCopy = nextCard.querySelector(':scope > .job-card-copy');
  if (currentCopy && nextCopy) {
    if (currentCopy.innerHTML !== nextCopy.innerHTML) currentCopy.innerHTML = nextCopy.innerHTML;
  } else {
    currentCard.innerHTML = nextCard.innerHTML;
  }

  const currentError = existing.querySelector(':scope > .job-error-banner');
  const nextError = replacement.querySelector(':scope > .job-error-banner');
  if (currentError && nextError && currentError.outerHTML !== nextError.outerHTML) {
    currentError.replaceWith(nextError);
  } else if (!currentError && nextError) {
    existing.append(nextError);
  } else if (currentError && !nextError) {
    currentError.remove();
  }
  return existing;
}

function applySelectedJobRefresh(job) {
  const previousStatus = selectedJob.status;
  const previousGeneration = Number(selectedJob.generation || 0);
  const nextGeneration = Number(job.generation || 0);
  // An in-flight list or detail GET can still carry a pre-completion snapshot.
  // Retrying a completed task creates a newer generation.
  if (nextGeneration < previousGeneration || (nextGeneration === previousGeneration
      && previousStatus === 'completed' && job.status !== 'completed')) return;
  selectedJob = job;
  if (job.status === 'completed' && (previousStatus !== 'completed' || nextGeneration > previousGeneration)) {
    // The card stream, selected stream and polling can each observe completion first.
    risksRequestVersion++;
    allRiskItems = [];
    riskItems = [];
    risksLoadedJobId = '';
    activeRiskKeys.review = '';
    activeRiskKeys.detail = '';
    $('#risk-list')?.removeAttribute('aria-busy');
    celebrateCompletion(job);
    if (!job.options?.dry_run && (activeDetailTab === 'risk' || $('#review')?.classList.contains('active') || (globalThis.Studio && $('#workbench')?.classList.contains('active')))) {
      loadRisks({ preservePage: true });
    }
  }
  return previousStatus;
}

function replaceJobCard(job) {
  if (selectedJob?.id === job.id) {
    if (applySelectedJobRefresh(job) === undefined) return;
    renderDetail();
  }
  const index = allJobs.findIndex(candidate => candidate.id === job.id);
  if (index < 0) {
    render.schedule('jobs-list', () => loadJobs({ silent: true }));
    return;
  }
  allJobs[index] = job;
  globalThis.Studio?.jobs(allJobs);
  renderJobSummary(allJobs);
  const existing = document.querySelector(`[data-wrap-id="${CSS.escape(job.id)}"]`);
  if (!jobMatchesCurrentFilters(job)) {
    existing?.remove();
    updateVisibleJobCount();
    return;
  }
  if (!existing) {
    render.schedule('jobs-list', () => loadJobs({ silent: true }));
    return;
  }
  const template = document.createElement('template');
  template.innerHTML = renderJobCard(job).trim();
  const fragment = template.content.firstElementChild;
  if (!fragment) return;
  if (isUserInteractingWithPage()) {
    pendingJobsListRender = true;
    pendingJobsListScrollTop = document.querySelector('#jobs-list')?.scrollTop || 0;
    scheduleJobsListApply();
    updateVisibleJobCount();
    updateBatchBar();
    return;
  }
  patchJobWrap(existing, fragment);
  hydrateThumbnails(existing);
  updateVisibleJobCount();
  updateBatchBar();
}

async function refreshJobCard(jobId, generation) {
  const known = allJobs.find(job => job.id === jobId);
  if (known && Number(known.generation || 0) > Number(generation || 0)) return;
  try {
    const suffix = selectedJob?.id === jobId ? '' : '?summary=true';
    let job = await transport.get(`/api/jobs/${jobId}${suffix}`);
    if (job.summary_only && selectedJob?.id === jobId) {
      job = await transport.get(`/api/jobs/${jobId}`);
    }
    if (Number(job.generation || 0) < Number(generation || 0)) return;
    replaceJobCard(job);
  } catch (error) {
    render.schedule('jobs-list', () => loadJobs({ silent: true }));
  }
}

function startGlobalJobStream() {
  if (localSessionExpired) return;
  if (globalJobEventSource) globalJobEventSource.close();
  const es = createEventStream('/api/job-events/stream');
  globalJobEventSource = es;
  es.addEventListener('job', event => {
    let payload;
    try { payload = JSON.parse(event.data); } catch (error) { return; }
    if (!payload?.job_id) return;
    if (payload.type === 'job_added' || payload.type === 'job_deleted') {
      render.schedule('jobs-list', () => loadJobs({ silent: true }));
      return;
    }
    refreshJobCard(payload.job_id, payload.generation);
  });
  es.onopen = () => {
    noteStreamSuccess();
    render.schedule('jobs-list', () => loadJobs({ silent: true }));
  };
  es.onerror = () => noteStreamFailure();
}

async function loadJobs(options = {}) {
  /* 兜底轮询走 silent：服务端不可用时不该每两秒弹一次 toast */
  const silent = Boolean(options && options.silent);
  const requestVersion = ++jobsRequestVersion;
  const list = $('#jobs-list');
  list?.setAttribute('aria-busy', 'true');
  if (list && !allJobs.length) {
    list.innerHTML = `<div class="loading-state" role="status">
      <span class="loading-orbit" aria-hidden="true"></span>
      <b>正在读取任务…</b><small>首次打开时会扫描 Download 目录</small>
    </div>`;
  }
  try {
    /* 传输层去重：SSE status/done 与手动刷新同时触发时只发一次 GET */
    const jobs = await transport.get('/api/jobs');
    if (requestVersion !== jobsRequestVersion) return;
    allJobs = jobs;
    globalThis.Studio?.jobs(jobs);
    let current = jobs.find(job => job.id === selectedJob?.id);
    if (current?.summary_only) {
      const currentId = current.id;
      const details = await transport.get(`/api/jobs/${currentId}`);
      if (requestVersion !== jobsRequestVersion) return;
      current = selectedJob?.id === currentId ? details : null;
    }
    if (current && JSON.stringify(current) !== JSON.stringify(selectedJob)) {
      if (applySelectedJobRefresh(current) === undefined) {
        allJobs[jobs.findIndex(job => job.id === current.id)] = selectedJob;
      } else {
        renderDetail();
      }
    }
    document.body.classList.toggle('has-jobs', jobs.length > 0);
    document.body.classList.toggle('empty-state', jobs.length === 0);
    if ($('#review')?.classList.contains('active')) renderReviewTaskContext();
    renderJobSummary(jobs);
    const visibleJobs = jobs.filter(jobMatchesCurrentFilters);
    $('#job-count').textContent = `${visibleJobs.length} / ${jobs.length} 个任务`;
    syncUrl({
      jobQuery: $('#job-search')?.value || '',
      jobStatus: $('#job-status-filter')?.value || '',
    });
    // UX-F: preserve jobs-list scroll position across refresh/redraw.
    const jobsListEl = $('#jobs-list');
    const previousScrollTop = jobsListEl?.scrollTop || 0;
    const listHtml = renderCurrentJobsListHtml();
    updateBatchBar();
    // UX-F: 滚动位置恢复与交互保持都交给 applyJobsListHtml。
    applyJobsListHtml(listHtml, previousScrollTop);
    return jobs;
  } catch (error) {
    pendingJobsListRender = false;
    $('#jobs-list').innerHTML = `<div class="empty error-state">
      <span class="empty-mark" aria-hidden="true">!</span>
      <b>任务列表读取失败</b><small>${escapeHtml(error.message)}</small>
      <button type="button" data-retry="jobs">重新读取任务</button>
    </div>`;
    $('#health').textContent = localSessionExpired ? '会话已失效' : '服务不可用';
    if (!silent) showToast('无法读取任务列表，请确认本地服务仍在运行', 'error');
    return [];
  } finally {
    if (requestVersion === jobsRequestVersion) {
      list?.removeAttribute('aria-busy');
    }
  }
}

/* ---- 交互保持窗口 ----
   用户正 hover、按住鼠标或输入时只记录刷新意图，不保存可能过期的 HTML。
   空闲后基于最新 allJobs / selectedJob 重建，并按任务 ID 复用现有卡片节点；
   这样实时拉取不会打断 hover、焦点或选中边框。 */

function isUserInteractingWithPage() {
  if (pointerIsDown) return true;
  const active = document.activeElement;
  if (active && ['INPUT', 'TEXTAREA', 'SELECT'].includes(active.tagName)) return true;
  /* 只看守正在被重绘的列表：鼠标停在页面别处不该让列表永远不刷新 */
  return Boolean(document.querySelector('#jobs-list :hover'));
}

function reconcileJobsListHtml(list, listHtml) {
  const template = document.createElement('template');
  template.innerHTML = listHtml.trim();
  const nextNodes = [...template.content.children];
  const currentNodes = [...list.children];
  const nextIsCards = nextNodes.length > 0
    && nextNodes.every(node => node.matches('.job-wrap[data-wrap-id]'));
  const currentIsCards = currentNodes.length > 0
    && currentNodes.every(node => node.matches('.job-wrap[data-wrap-id]'));
  if (!nextIsCards || !currentIsCards) {
    list.replaceChildren(...nextNodes);
    return;
  }

  const currentById = new Map(currentNodes.map(node => [node.dataset.wrapId, node]));
  const nextIds = new Set(nextNodes.map(node => node.dataset.wrapId));
  currentNodes.forEach(node => {
    if (!nextIds.has(node.dataset.wrapId)) node.remove();
  });
  nextNodes.forEach((nextNode, index) => {
    const currentNode = currentById.get(nextNode.dataset.wrapId);
    const node = currentNode || nextNode;
    if (currentNode) patchJobWrap(currentNode, nextNode);
    const atIndex = list.children[index];
    if (atIndex !== node) list.insertBefore(node, atIndex || null);
  });
}

function writeJobsListHtml(listHtml, scrollTop) {
  const list = $('#jobs-list');
  if (!list) return;
  pendingJobsListRender = false;
  reconcileJobsListHtml(list, listHtml);
  hydrateThumbnails(list);
  list.scrollTop = scrollTop || 0;
}

function scheduleJobsListApply() {
  if (jobsListApplyTimer) return;
  jobsListApplyTimer = setTimeout(() => {
    jobsListApplyTimer = 0;
    if (!pendingJobsListRender) return;
    if (isUserInteractingWithPage()) {
      scheduleJobsListApply();
      return;
    }
    writeJobsListHtml(renderCurrentJobsListHtml(), pendingJobsListScrollTop);
  }, JOBS_LIST_APPLY_PROBE_MS);
}

function applyJobsListHtml(listHtml, scrollTop) {
  const list = $('#jobs-list');
  if (!list) return;
  if (isUserInteractingWithPage()) {
    pendingJobsListRender = true;
    pendingJobsListScrollTop = scrollTop || 0;
    scheduleJobsListApply();
    return;
  }
  writeJobsListHtml(listHtml, scrollTop);
}

function releaseThumbnail(image) {
  const state = thumbnailRequests.get(image);
  if (!state) return;
  state.controller.abort();
  if (state.url) URL.revokeObjectURL(state.url);
  thumbnailRequests.delete(image);
}

function showThumbnailPlaceholder(image) {
  releaseThumbnail(image);
  if (!image.isConnected) return;
  if (image.classList.contains('job-thumbnail')) {
    const placeholder = document.createElement('span');
    placeholder.className = 'job-thumbnail job-thumbnail-placeholder';
    placeholder.setAttribute('aria-hidden', 'true');
    placeholder.textContent = '菲';
    image.replaceWith(placeholder);
  } else {
    image.parentElement?.classList.remove('has-cover');
    image.replaceWith(document.createTextNode('审'));
  }
}

function hydrateThumbnails(root) {
  thumbnailRequests.forEach((_state, image) => {
    if (!image.isConnected) releaseThumbnail(image);
  });
  if (localSessionExpired) return;
  root?.querySelectorAll('img[data-thumbnail]').forEach(image => {
    const path = image.dataset.thumbnail;
    if (thumbnailRequests.get(image)?.path === path) return;
    releaseThumbnail(image);
    const state = { path, controller: new AbortController(), url: '' };
    thumbnailRequests.set(image, state);
    fetchThumbnail(path, { signal: state.controller.signal }).then(blob => {
      if (thumbnailRequests.get(image) !== state || !image.isConnected) return;
      state.url = URL.createObjectURL(blob);
      const revoke = () => {
        if (state.url) URL.revokeObjectURL(state.url);
        state.url = '';
      };
      image.addEventListener('load', revoke, { once: true });
      image.addEventListener('error', () => {
        revoke();
        showThumbnailPlaceholder(image);
      }, { once: true });
      image.src = state.url;
    }).catch(() => {
      if (thumbnailRequests.get(image) === state) showThumbnailPlaceholder(image);
    });
  });
}

async function handleArtifactDownload(event) {
  const link = event.target.closest('a[download][href^="/api/jobs/"]');
  if (!link) return;
  event.preventDefault();
  if (link.dataset.downloading) return;
  link.dataset.downloading = 'true';
  link.setAttribute('aria-busy', 'true');
  try {
    await downloadArtifact(link.getAttribute('href'));
  } catch (error) {
    showToast(error.message || '下载失败，请重试', 'error');
  } finally {
    delete link.dataset.downloading;
    link.removeAttribute('aria-busy');
  }
}

document.addEventListener('click', handleArtifactDownload);
document.addEventListener('pointerdown', () => { pointerIsDown = true; }, true);
document.addEventListener('pointerup', () => { pointerIsDown = false; }, true);
document.addEventListener('pointercancel', () => { pointerIsDown = false; }, true);

/* 封面 URL 失效（图片过期 / 离线）时退回文字占位，而不是显示碎图标。
   error 事件不冒泡，所以用捕获阶段的委托监听。 */
$('#jobs-list')?.addEventListener('error', event => {
  const image = event.target;
  if (!(image instanceof HTMLImageElement)) return;
  if (!image.classList.contains('job-thumbnail')) return;
  showThumbnailPlaceholder(image);
}, true);

$('#jobs-list')?.addEventListener('click', event => {
  const retry = event.target.closest('[data-retry="jobs"]');
  if (retry) {
    loadJobs();
    return;
  }
  const check = event.target.closest('.job-check-input');
  if (check) {
    const id = check.dataset.checkId;
    if (selectedJobIds.has(id)) {
      selectedJobIds.delete(id);
      check.checked = false;
    } else {
      selectedJobIds.add(id);
      check.checked = true;
    }
    syncBatchCardState(check, selectedJobIds.has(id));
    updateBatchBar();
    event.stopPropagation();
    return;
  }
  const card = event.target.closest('.job[data-id]');
  if (card) selectJob(card.dataset.id);
});

/* ---- Batch selection ---- */

function visibleJobIds() {
  return Array.from(document.querySelectorAll('#jobs-list .job[data-id]'))
    .map(node => node.dataset.id);
}

function updateBatchBar() {
  const bar = $('#batch-bar');
  const count = $('#batch-count');
  const retryBtn = $('#batch-retry');
  const archiveBtn = $('#batch-archive');
  const deleteBtn = $('#batch-delete');
  const clearBtn = $('#batch-clear');
  const selectAll = $('#job-select-all');
  if (!bar) return;
  const selected = selectedJobIds.size;
  count.textContent = `已选择 ${selected} 项`;
  if (retryBtn) retryBtn.disabled = !batchRetryEligibility(Array.from(selectedJobIds)).eligible;
  if (archiveBtn) archiveBtn.disabled = selected === 0;
  if (deleteBtn) deleteBtn.disabled = selected === 0;
  if (clearBtn) clearBtn.disabled = selected === 0;
  if (selectAll) {
    const visible = visibleJobIds();
    const visibleSelected = visible.filter(id => selectedJobIds.has(id)).length;
    selectAll.checked = visible.length > 0 && visibleSelected === visible.length;
    selectAll.indeterminate = visibleSelected > 0 && visibleSelected < visible.length;
  }
}

function syncBatchCheckboxes() {
  document.querySelectorAll('#jobs-list .job-check-input').forEach(input => {
    const selected = selectedJobIds.has(input.dataset.checkId);
    input.checked = selected;
    syncBatchCardState(input, selected);
  });
}

function syncBatchCardState(checkInput, selected) {
  const wrap = checkInput.closest('.job-wrap');
  if (wrap) wrap.classList.toggle('batch-selected', selected);
}

function clearBatchSelection() {
  selectedJobIds.clear();
  syncBatchCheckboxes();
  updateBatchBar();
}

function selectAllVisibleJobs() {
  const visible = visibleJobIds();
  const allChecked = visible.length > 0 && visible.every(id => selectedJobIds.has(id));
  if (allChecked) {
    visible.forEach(id => selectedJobIds.delete(id));
  } else {
    visible.forEach(id => selectedJobIds.add(id));
  }
  syncBatchCheckboxes();
  updateBatchBar();
}

$('#job-select-all')?.addEventListener('change', selectAllVisibleJobs);
$('#batch-clear')?.addEventListener('click', clearBatchSelection);
$('#batch-retry')?.addEventListener('click', () => {
  if (!selectedJobIds.size) return;
  window.batchJobAction?.('retry', Array.from(selectedJobIds));
});
$('#batch-archive')?.addEventListener('click', () => {
  if (!selectedJobIds.size) return;
  window.batchJobAction?.('archive', Array.from(selectedJobIds));
});
$('#batch-delete')?.addEventListener('click', () => {
  if (!selectedJobIds.size) return;
  window.batchJobAction?.('delete', Array.from(selectedJobIds));
});
document.addEventListener('keydown', event => {
  if (event.key !== 'Escape') return;
  const typing = ['INPUT', 'TEXTAREA', 'SELECT'].includes(document.activeElement?.tagName);
  if (typing && document.activeElement?.id !== 'job-search') return;
  if (selectedJobIds.size) {
    clearBatchSelection();
    event.preventDefault();
  }
});

/* ---- Batch actions (UX-E) ---- */

function batchSelectionStats(ids) {
  const jobs = ids
    .map(id => allJobs.find(job => job.id === id))
    .filter(Boolean);
  const count = (status) => jobs.filter(job => job.status === status).length;
  return {
    total: jobs.length,
    completed: count('completed'),
    failed: count('failed'),
    paused: count('paused'),
    running: count('running') + count('queued') + count('waiting_capcut') + count('ready_for_translation'),
    hasArtifacts: jobs.some(job => Object.keys(job.artifacts || {}).length > 0),
  };
}

function batchRetryEligibility(ids) {
  const jobs = ids.map(id => allJobs.find(job => job.id === id)).filter(Boolean);
  if (!jobs.length || jobs.some(job => job.status !== 'failed')) {
    return { eligible: false, reason: '只能批量重试失败任务', needsKey: false };
  }
  const profiles = jobs.map(job => {
    const options = job.options || {};
    const inputs = job.inputs || {};
    const download = Boolean(job.url) && !(inputs.primary_srt || inputs.capcut_en);
    return JSON.stringify([
      download ? 'download' : 'translation', job.error_code || '',
      options.model || '', options.round2_model || '', options.base_url || '',
      options.proxy || '', options.source_language || 'en',
      options.target_language || 'zh-CN', Boolean(options.dry_run),
    ]);
  });
  if (new Set(profiles).size !== 1) {
    return { eligible: false, reason: '错误类型或配置不同，请分组重试', needsKey: false };
  }
  const profile = JSON.parse(profiles[0]);
  const download = profile[0] === 'download';
  if (download && jobs.some(job => job.error_code === 'youtube_auth_required'
      || job.options?.youtube_auth === 'file')) {
    return { eligible: false, reason: '需要 Cookie 的任务请逐个更新认证', needsKey: false };
  }
  return {
    eligible: true, reason: '',
    needsKey: !download && !Boolean(profile[profile.length - 1]),
  };
}

window.batchJobAction = async function batchJobAction(action, ids) {
  if (action === 'retry') {
    const eligibility = batchRetryEligibility(ids);
    if (!eligibility.eligible) {
      showToast(eligibility.reason, 'info');
      return;
    }
    const confirmed = await confirmAction({
      title: '重试所选失败任务',
      message: `将按原配置继续 ${ids.length} 个同类失败任务，并复用安全保存的 API Key。`,
      confirmLabel: '开始重试',
    });
    if (!confirmed) return;
    try {
      const result = await api('/api/jobs/batch-retry', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ids, restart: false }),
      });
      showToast(`已重新排队 ${result.queued.length} 个任务`, result.queued.length ? 'success' : 'info');
      clearBatchSelection();
      loadJobs();
    } catch (error) {
      showToast(error.message, 'error');
    }
    return;
  }
  if (action === 'archive') {
    try {
      const result = await api('/api/jobs/batch-archive', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ids, archived: true }),
      });
      showToast(result.updated.length ? `已归档 ${result.updated.length} 个任务` : '没有任务被归档', result.updated.length ? 'success' : 'info');
      clearBatchSelection();
      loadJobs();
    } catch (error) {
      showToast(error.message, 'error');
    }
    return;
  }
  if (action === 'delete') {
    const stats = batchSelectionStats(ids);
    const runningIncluded = stats.running > 0;
    const artifactNote = stats.hasArtifacts ? '（将同时删除任务产物文件）' : '';
    const confirmed = await confirmAction({
      title: '批量删除任务',
      message: `删除 ${stats.total} 个任务？\n已完成 ${stats.completed} · 失败 ${stats.failed} · 暂停 ${stats.paused} · 进行中 ${stats.running}${artifactNote}\n${runningIncluded ? '⚠ 进行中的任务会被跳过（需先停止）。' : '进行中的任务不会被删除。'}\n全局翻译记忆、其他任务快照及自行保存的备份不会清除。`,
      confirmLabel: '删除',
      cancelLabel: '取消',
      danger: true,
    });
    if (!confirmed) return;
    try {
      const result = await api('/api/jobs/batch-delete', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ids }),
      });
      if (result.deleted.length) showToast(`已删除 ${result.deleted.length} 个任务`, 'success');
      if (result.blocked.length) showToast(`${result.blocked.length} 个进行中任务已跳过（需先停止）`, 'info');
      clearBatchSelection();
      loadJobs();
    } catch (error) {
      showToast(error.message, 'error');
    }
    return;
  }
  showToast(`未知批量操作：${action}`, 'error');
};

/* ---- SSE 实时日志流 ---- */

function startStream(jobId) {
  stopStream();
  const cursor = Math.max(0, ...(selectedJob?.logs || []).map((log, index) => Number(log.seq || index + 1)));
  const es = createEventStream(`/api/jobs/${jobId}/stream?after=${cursor}`);
  eventSource = es;
  /* 连上就说明 SSE 还活着：清掉失败计数并停掉兜底轮询 */
  es.onopen = () => noteStreamSuccess();

  es.onmessage = (event) => {
    try {
      const log = JSON.parse(event.data);
      appendLog(log);
    } catch (_) { /* 忽略解析错误 */ }
  };

  es.addEventListener('status', async () => {
    try {
      /* 与 refreshSelectedJob 共用同一资源键：并发触发时只发一次 GET */
      const refreshed = await transport.get(`/api/jobs/${jobId}`, { key: `job:${jobId}` });
      if (selectedJob?.id !== jobId) return;
      const previousStatus = applySelectedJobRefresh(refreshed);
      if (previousStatus === undefined) return;
      const index = allJobs.findIndex(job => job.id === refreshed.id);
      if (index >= 0) allJobs[index] = refreshed;
      if (previousStatus === refreshed.status) {
        render.schedule('progress', () => updateProgressView(refreshed));
      } else {
        render.schedule('detail', () => renderDetail());
      }
      if (previousStatus !== refreshed.status) {
        render.schedule('jobs-list', () => loadJobs());
      }
    } catch (_) { /* 任务可能已删除 */ }
  });

  es.addEventListener('progress', (event) => {
    try {
      const payload = JSON.parse(event.data);
      if (!selectedJob || selectedJob.id !== jobId) return;
      /* 同帧合并：连续 progress 事件只产生一次 DOM 写入，取最新值 */
      render.schedule('progress', () => updateProgressView(payload));
    } catch (_) { /* 忽略解析错误 */ }
  });

  es.addEventListener('done', () => {
    es.close();
    if (eventSource === es) eventSource = null;
    /* done 紧跟 status 时不再叠加重复请求：调度器同帧合并、传输层去重 GET */
    render.schedule('job-detail', () => { refreshSelectedJob(jobId); });
    render.schedule('jobs-list', () => { loadJobs(); });
  });

  es.onerror = () => {
    // The authenticated fetch stream reconnects after transient network errors.
    if (selectedJob?.id !== jobId || ['completed', 'failed', 'cancelled'].includes(selectedJob.status)) {
      es.close();
      if (eventSource === es) eventSource = null;
      return;
    }
    /* 连续多次重连失败才降级：一次网络抖动不值得换机制 */
    noteStreamFailure();
  };
}

function stopStream() {
  if (eventSource) eventSource.close();
  eventSource = null;
  stopJobsPolling();
}

/* ---- SSE 断线兜底轮询 ----
   实时流会携带当前凭据重连，但服务端重启或代理长时间断开后可能一直连不上，
   任务列表就会停在旧状态。连续失败达到阈值后改用自适应轮询兜底。 */

function jobsPollIntervalMs() {
  if (!allJobs.length) return JOBS_POLL_EMPTY_MS;
  const busy = allJobs.some(job => !job.archived && (
    ACTIVE_JOB_STATUSES.includes(job.status)
    || ['queued', 'running'].includes(job.exports?.burned_video?.status)
  ));
  return busy ? JOBS_POLL_ACTIVE_MS : JOBS_POLL_IDLE_MS;
}

function startJobsPolling() {
  if (localSessionExpired) return;
  if (jobsPollTimer || document.hidden) return;
  /* 用 setTimeout 链而不是 setInterval：间隔要随任务状态自适应变化 */
  jobsPollTimer = setTimeout(async () => {
    jobsPollTimer = 0;
    if (document.hidden) return;
    await loadJobs({ silent: true });
    startJobsPolling();
  }, jobsPollIntervalMs());
}

function stopJobsPolling() {
  if (jobsPollTimer) clearTimeout(jobsPollTimer);
  jobsPollTimer = 0;
}

function noteStreamFailure() {
  jobsPollFailures += 1;
  if (jobsPollFailures >= JOBS_POLL_FAILURE_THRESHOLD) startJobsPolling();
}

function noteStreamSuccess() {
  jobsPollFailures = 0;
  stopJobsPolling();
}

document.addEventListener('visibilitychange', () => {
  /* 标签页不可见时停止轮询，回来后立即补一次刷新再继续 */
  if (document.hidden) {
    stopJobsPolling();
    return;
  }
  if (jobsPollFailures >= JOBS_POLL_FAILURE_THRESHOLD) {
    loadJobs({ silent: true });
    startJobsPolling();
  }
});

async function refreshSelectedJob(expectedId = selectedJob?.id) {
  if (!expectedId || selectedJob?.id !== expectedId) return;
  try {
    const refreshed = await transport.get(`/api/jobs/${expectedId}`, { key: `job:${expectedId}` });
    if (selectedJob?.id !== expectedId) return;
    if (applySelectedJobRefresh(refreshed) === undefined) return;
    renderDetail();
  } catch (_) { /* 任务可能已删除 */ }
}

function displayLogMessage(message) {
  const text = String(message || '');
  if (text.includes('\uFFFD')) {
    const progress = text.match(/(\d+(?:\.\d+)?%\s*\|.*\|\s*ETA\s+.*)$/);
    if (progress) return `下载进度 ${progress[1]}`;
  }
  return text;
}

function appendLog(log) {
  if (selectedJob) {
    selectedJob.logs = [...(selectedJob.logs || []), log].slice(-300);
  }
  const logsEl = document.querySelector('#detail .logs');
  if (!logsEl) return;
  const div = document.createElement('div');
  if (log.kind === 'error') div.className = 'error';
  div.textContent = `[${(log.at || '').slice(11, 19)}] ${displayLogMessage(log.message)}`;
  logsEl.appendChild(div);
  // UX-F: only follow bottom when the user hasn't scrolled up to read history.
  if (logAutoFollow) logsEl.scrollTop = logsEl.scrollHeight;
}

function trackLogScroll(scrollEl) {
  if (!scrollEl || scrollEl.dataset.logScrollTracked) return;
  scrollEl.dataset.logScrollTracked = '1';
  scrollEl.addEventListener('scroll', () => {
    const nearBottom = scrollEl.scrollTop + scrollEl.clientHeight >= scrollEl.scrollHeight - 40;
    logAutoFollow = nearBottom;
    if (nearBottom) scrollEl.scrollTop = scrollEl.scrollHeight;
  }, { passive: true });
}

/* ---- 选中任务 ---- */

function syncSelectedJobCard() {
  document.querySelectorAll('#jobs-list .job[data-id]').forEach(card => {
    const selected = card.dataset.id === selectedJob?.id;
    card.classList.toggle('selected', selected);
    card.setAttribute('aria-pressed', String(selected));
  });
}

function scrollDetailLogToBottom() {
  const logs = document.querySelector('#detail-panel-log .log-scroll');
  if (logs) logs.scrollTop = logs.scrollHeight;
}

function restoreDetailTabState({ focus = false } = {}) {
  const tabName = DETAIL_TAB_NAMES.includes(activeDetailTab) ? activeDetailTab : 'overview';
  document.querySelectorAll('#detail [role="tab"][data-detail-tab]').forEach(tab => {
    const selected = tab.dataset.detailTab === tabName;
    tab.setAttribute('aria-selected', String(selected));
    tab.tabIndex = selected ? 0 : -1;
    const panel = document.getElementById(tab.getAttribute('aria-controls'));
    if (panel) panel.hidden = !selected;
    if (selected && focus) tab.focus();
  });
  if (tabName === 'log') requestAnimationFrame(scrollDetailLogToBottom);
}

async function changeActiveDetailTab(tabName, { focus = false } = {}) {
  if (!DETAIL_TAB_NAMES.includes(tabName)) return false;
  if (tabName !== activeDetailTab && activeDetailTab === 'risk' && !await confirmDiscardRiskEdit()) {
    restoreDetailTabState({ focus: true });
    return false;
  }
  if (tabName !== activeDetailTab && activeDetailTab === 'risk') riskDirty = false;
  const changed = tabName !== activeDetailTab;
  activeDetailTab = tabName;
  restoreDetailTabState({ focus });
  if (changed && tabName === 'risk' && selectedJob) loadRisks({ preservePage: true });
  return true;
}

function bindDetailTabNavigation() {
  const tabs = [...document.querySelectorAll('#detail [role="tab"][data-detail-tab]')];
  tabs.forEach((tab, index) => {
    tab.addEventListener('click', () => changeActiveDetailTab(tab.dataset.detailTab));
    tab.addEventListener('keydown', async event => {
      let nextIndex = null;
      if (event.key === 'ArrowRight') nextIndex = (index + 1) % tabs.length;
      if (event.key === 'ArrowLeft') nextIndex = (index - 1 + tabs.length) % tabs.length;
      if (event.key === 'Home') nextIndex = 0;
      if (event.key === 'End') nextIndex = tabs.length - 1;
      if (nextIndex === null) return;
      event.preventDefault();
      await changeActiveDetailTab(tabs[nextIndex].dataset.detailTab, { focus: true });
    });
  });
}

bindDetailTabNavigation();

async function selectJob(id, { preserveRiskPage = false } = {}) {
  if (!await confirmDiscardRiskEdit()) return;
  riskDirty = false;
  const previousJobId = selectedJob?.id || '';
  globalThis.Studio?.selecting(id);
  const version = ++selectionVersion;
  stopStream();
  $('#detail')?.setAttribute('aria-busy', 'true');
  try {
    const job = await transport.get(`/api/jobs/${id}`, { key: `job:${id}` });
    if (version !== selectionVersion) return;
    selectedJob = job;
    if (previousJobId !== job.id) {
      activeDetailTab = 'overview';
      if (previousJobId && $('#risk-search')) $('#risk-search').value = '';
      /* 唯一筛选状态源：切换任务时重置共享 select 与分页 */
      const sharedFilter = $('#risk-filter');
      if (sharedFilter && !(preserveRiskPage && !previousJobId && new URLSearchParams(location.search).has('risk'))) {
        sharedFilter.value = appSettings.risk_default_filter || 'unresolved';
      }
      riskPage = 1;
      activeRiskKeys.review = '';
      activeRiskKeys.detail = '';
      allRiskItems = [];
      riskItems = [];
      risksLoadedJobId = '';
    }
    const existingIndex = allJobs.findIndex(item => item.id === job.id);
    if (existingIndex >= 0) allJobs[existingIndex] = job;
    if ($('#review')?.classList.contains('active')) renderReviewTaskContext();
    updatePhoebeAssistant(job);
    localStorage.setItem('subtitle_last_job', job.id);
    renderDetail();
    const detailScroll = $('.task-detail-scroll');
    if (detailScroll) detailScroll.scrollTop = 0;
    syncSelectedJobCard();
    await loadRisks({ preservePage: preserveRiskPage });
    syncUrl({ jobId: id });
    if (['queued', 'running'].includes(job.status)) startStream(id);
  } catch (error) {
    if (version !== selectionVersion) return;
    selectedJob = null;
    renderDetailEmpty(error.message);
  } finally {
    if (version === selectionVersion) $('#detail')?.removeAttribute('aria-busy');
  }
}

/* ---- 详情面板渲染 ---- */

function isYoutubeAuthFailure(job) {
  if (!job?.url) return false;
  const media = job.exports?.source_video;
  const mediaFailed = ['failed', 'cancelled'].includes(media?.status);
  if (mediaFailed && job.options?.youtube_auth === 'file') return true;
  const evidence = `${job.status === 'failed' ? `${job.error_code || ''} ${job.error || ''}` : ''} ${mediaFailed ? `${media.error_code || ''} ${media.message || ''}` : ''}`.toLocaleLowerCase('en-US');
  return evidence.includes('youtube_auth_required')
    || evidence.includes('sign in to confirm')
    || evidence.includes('not a bot');
}

function renderYoutubeRecovery(job) {
  if (!isYoutubeAuthFailure(job)) return '';
  const previous = String(job.options?.youtube_auth || '').toLowerCase();
  const sourceOnly = ['failed', 'cancelled'].includes(job.exports?.source_video?.status)
    && (job.status !== 'failed' || Boolean(job.inputs?.primary_srt || job.inputs?.capcut_en));
  const selected = ['chrome', 'file'].includes(previous)
    ? previous
    : 'chrome';
  const option = (value, label) => (
    `<option value="${value}" ${selected === value ? 'selected' : ''}>${label}</option>`
  );
  return `<section class="youtube-recovery" hidden aria-labelledby="youtube-recovery-title">
    <div class="youtube-recovery-heading">
      <span class="youtube-recovery-mark" aria-hidden="true">!</span>
      <div>
        <p class="eyebrow">YOUTUBE LOGIN CHECK</p>
        <h3 id="youtube-recovery-title">换一份登录 Cookie，原任务接着下</h3>
        <p>不会新建任务，也不会丢失现有设置。Cookie 只在本次下载期间使用，结束后自动删除。</p>
      </div>
    </div>
    <form class="youtube-recovery-form" data-job="${escapeHtml(job.id)}" data-recovery-target="${sourceOnly ? 'source-video' : 'download'}">
      <label for="retry-youtube-auth">从哪里读取 Cookie</label>
      <select id="retry-youtube-auth" name="youtube_auth">
        ${option('chrome', 'Google Chrome（自动读取登录状态）')}
        ${option('file', '粘贴 cookies.txt 内容（最稳定）')}
      </select>
      <div class="retry-cookie-paste-row" ${selected === 'file' ? '' : 'hidden'}>
        <div class="retry-cookie-paste-heading">
          <label for="retry-youtube-cookies-text">粘贴 Cookie 文本</label>
          <button type="button" class="paste-youtube-cookies">读取剪贴板</button>
        </div>
        <textarea id="retry-youtube-cookies-text" name="youtube_cookies_text" rows="6"
          autocomplete="off" autocapitalize="off" spellcheck="false"
          placeholder="# Netscape HTTP Cookie File&#10;复制全部内容后在这里按 Ctrl + V"></textarea>
      </div>
      <p class="youtube-recovery-tip">Chrome Cookie 读取失败时，请完全退出 Chrome 后再试；不想关闭浏览器就把 cookies.txt 的全部内容粘贴进来。</p>
      <button type="submit" class="retry-auth-submit"><span class="button-label">保存 Cookie 并重试下载</span><span aria-hidden="true">→</span></button>
      <p class="form-note youtube-recovery-note" aria-live="polite"></p>
    </form>
  </section>`;
}

function renderTaskPerformanceControls(options) {
  const values = { ...USER_SETTINGS_DEFAULTS, ...userSettings, ...options };
  return `<fieldset class="performance-options"><legend>速度与分段设置</legend>
    <label>翻译并发<input name="translation_parallelism" type="number" min="1" max="8" value="${escapeHtml(values.translation_parallelism)}"></label>
    <label>下载片段并发<input name="fragment_concurrency" type="number" min="1" max="8" value="${escapeHtml(values.fragment_concurrency)}"></label>
    <label class="setting-toggle"><span>按段处理并导出分P</span><input name="segment_pipeline" type="checkbox" role="switch" ${values.segment_pipeline ? 'checked' : ''}></label>
    <label>每段目标时长（秒）<input name="segment_seconds" type="number" min="300" max="1800" value="${escapeHtml(values.segment_seconds)}"></label>
    <label>单P体积上限（GB，十进制）<input name="max_part_gb" type="number" min="1" max="16" step="0.1" value="${escapeHtml(values.max_part_gb)}"></label>
    <label>成片编码<select name="burn_profile"><option value="balanced" ${values.burn_profile === 'balanced' ? 'selected' : ''}>均衡</option><option value="fast" ${values.burn_profile === 'fast' ? 'selected' : ''}>更快（文件可能更大）</option></select></label>
    <label class="setting-toggle"><span>尝试硬件解码</span><input name="hardware_decode" type="checkbox" role="switch" ${values.hardware_decode ? 'checked' : ''}></label>
    <small>并发受供应商和机器限制；分段必审项通过后才生成，体积上限只在分段开启时生效。</small></fieldset>`;
}

function renderSegmentProgress(job) {
  const items = job.exports?.processing_segments?.items || [];
  if (!items.length) return '';
  return `<div class="segment-progress">${items.map(part => {
    const progress = Math.max(0, Math.min(100, Number(part.progress) || 0));
    const label = part.review_required ? '等待审校' : ({completed: '已完成', running: '处理中', queued: '等待处理', failed: '处理失败', cancelled: '已取消'}[part.status] || '等待处理');
    return `<p>第 ${escapeHtml(Number(part.index))} 段 · ${escapeHtml(label)} <progress max="100" value="${progress}"></progress></p>`;
  }).join('')}</div>`;
}

function renderVideoParts(job) {
  const exported = job.exports?.video_parts || {};
  if (exported.current === false) return '';
  const parts = (exported.parts || []).filter(part => part.current !== false
    && (!part.status || part.status === 'completed') && part.artifact && job.artifacts?.[part.artifact]);
  return parts.map((part, index) => `<a class="artifact video-part-download" href="/api/jobs/${encodeURIComponent(job.id)}/artifacts/${encodeURIComponent(part.artifact)}" download>分P ${index + 1} · ${escapeHtml(part.filename || part.artifact)}${part.size_bytes ? ` · ${(Number(part.size_bytes) / 1000000000).toFixed(2)} GB` : ''}</a>`).join('');
}

function renderPerformanceBreakdown(job) {
  const summary = job.performance_breakdown;
  if (!summary || !summary.stages) return '';
  const rows = Object.values(summary.stages).map(row => {
    const seconds = Number.isFinite(row.active_seconds) && row.active_seconds >= 0
      ? `${row.active_seconds.toFixed(2)} 秒` : '未记录';
    const incomplete = Math.max(0, Number(row.unfinished_count) || 0);
    const failed = Math.max(0, Number(row.failed_count) || 0);
    return `<tr><td>${escapeHtml(row.label || '')}</td><td>${seconds}</td><td>失败/取消 ${failed} · 未结束 ${incomplete}</td></tr>`;
  }).join('');
  return `<details class="performance-breakdown"><summary>查看分阶段耗时</summary>
    <p class="form-note">当前轮次累计活动时间，各行有重叠，不可相加为交付总耗时。未记录不代表零耗时；最长步骤不等于关键路径。</p>
    <p class="form-note">首份字幕到本次成片请求间隔：${Number.isFinite(summary.first_subtitle_to_current_burn_request_seconds) ? `${summary.first_subtitle_to_current_burn_request_seconds.toFixed(2)} 秒` : '未记录'}。含审校、素材和人工操作，不是纯审校耗时。</p>
    ${summary.truncated ? '<p class="form-note">已达容量上限，记录不完整。</p>' : ''}
    <table><thead><tr><th>步骤</th><th>活动时间</th><th>记录状态</th></tr></thead><tbody>${rows}</tbody></table></details>`;
}

function renderBurnedVideoExport(job, deliveryBlocked) {
  if (job.options?.dry_run) return '';
  if (job.status !== 'completed') {
    const segments = renderSegmentProgress(job);
    const parts = renderVideoParts(job);
    return segments || parts ? `<div class="burned-video-export"><b>分段进度</b>${segments}${parts}</div>` : '';
  }
  const exportState = job.exports?.burned_video || {};
  const status = exportState.status || '';
  const hasVideo = Boolean(job.inputs?.video || job.artifacts?.video || job.artifacts?.prepared_video);
  const hasArtifact = Boolean(job.artifacts?.['final.zh.burned.mp4']);
  deliveryBlocked = deliveryBlocked || job.burn_review_ready === false;
  const canGenerate = hasVideo && !deliveryBlocked && subtitleBurnCapability.available;
  const message = exportState.message || '';
  let body = '';

  if (deliveryBlocked) {
    body = '<p class="form-note">请先完成必审项</p>';
  } else if (status === 'completed' && hasArtifact && job.burned_video_current !== false) {
    body = `<a class="final-download burned-video-download" href="/api/jobs/${job.id}/artifacts/final.zh.burned.mp4" download>下载带字幕视频（黑框白字2 MP4） <span aria-hidden="true">↓</span></a>`;
  } else if (['queued', 'running'].includes(status)) {
    const progress = Math.max(0, Math.min(100, Number(exportState.progress) || 0));
    body = `<div class="burned-video-progress"><progress max="100" value="${progress}"></progress><span>${status === 'queued' ? '等待生成' : `正在生成 ${progress}%`}</span></div>
      <button type="button" class="cancel-burned-video" data-job="${escapeHtml(job.id)}">取消生成</button>`;
  } else if (status === 'pending') {
    body = `<p class="form-note">${escapeHtml(message || '处理完必审风险后会自动生成带字幕视频')}</p>`;
  } else {
    const unavailable = !hasVideo
      ? '当前任务没有视频，无法生成带字幕视频'
      : !subtitleBurnCapability.available
        ? (subtitleBurnCapability.message || '当前环境不能生成带字幕视频')
        : '';
    body = `${message ? `<p class="form-note error-hint">${escapeHtml(message)}</p>` : ''}
      ${unavailable ? `<p class="form-note">${escapeHtml(unavailable)}</p>` : ''}
      <button type="button" class="generate-burned-video" data-job="${escapeHtml(job.id)}" ${canGenerate && !deliveryRequests.has(job.id) ? '' : 'disabled'}>${status === 'failed' || status === 'cancelled' ? '重新生成交付文件' : '生成交付文件'}</button>`;
  }
  return `<div class="burned-video-export">
    <div><b>黑框白字2 MP4</b><small>字幕可单独下载</small>${deliveryTimingLabel(job) ? `<small class="delivery-timing">${escapeHtml(deliveryTimingLabel(job))}</small>` : ''}</div>
    ${renderSegmentProgress(job)}${body}${renderVideoParts(job, deliveryBlocked)}${renderPerformanceBreakdown(job)}
  </div>`;
}

function renderDeliveryFiles(job) {
  const name = job.artifacts?.['final.reviewed.zh.srt'] ? 'final.reviewed.zh.srt'
    : job.artifacts?.['final.zh.srt'] ? 'final.zh.srt' : '';
  return `${name ? `<a class="artifact" href="/api/jobs/${job.id}/artifacts/${name}" download>${name === 'final.reviewed.zh.srt' ? '已审校 SRT' : '中文字幕 SRT'}</a>` : ''}
    <button type="button" class="open-job-folder" data-job="${escapeHtml(job.id)}">打开任务目录</button>`;
}

function bindDeliveryInteractions(root) {
  root.querySelector('.generate-burned-video')?.addEventListener('click', requestBurnedVideo);
  root.querySelector('.cancel-burned-video')?.addEventListener('click', cancelBurnedVideo);
  root.querySelector('.open-job-folder')?.addEventListener('click', openJobFolder);
}

function renderReviewDelivery() {
  const root = $('#review-delivery');
  if (!root) return;
  const job = selectedJob;
  const ready = job?.status === 'completed' && !job.options?.dry_run
    && risksLoadedJobId === job.id && unresolvedReviewRequiredCount(job) === 0
    && job.burn_review_ready !== false;
  root.hidden = !ready;
  if (!ready) { root.innerHTML = ''; return; }
  const markup = `<h3>审校已完成</h3>${renderBurnedVideoExport(job, false)}
    <div class="delivery-files">${renderDeliveryFiles(job)}</div>`;
  if (root.innerHTML === markup) return;
  root.innerHTML = markup;
  bindDeliveryInteractions(root);
}

function buildDetailContext(job) {
  const completedDryRun = job.status === 'completed' && Boolean(job.options?.dry_run);
  const logs = (job.logs || []).map(log => `<div class="${log.kind === 'error' ? 'error' : ''}">[${escapeHtml((log.at || '').slice(11, 19))}] ${escapeHtml(displayLogMessage(log.message))}</div>`).join('');
  const artifactNames = Object.keys(job.artifacts || {}).filter(name => name !== 'prepared_video'
    && job.artifacts[name] !== job.artifacts.prepared_video
    && !/[.]prepared-[0-9a-f]{32}.*[.]mp4$/i.test(String(job.artifacts[name])));
  const reviewedArtifact = !completedDryRun && artifactNames.includes('final.reviewed.zh.srt')
    ? 'final.reviewed.zh.srt'
    : '';
  const automaticArtifact = !completedDryRun && artifactNames.includes('final.zh.srt')
    ? 'final.zh.srt'
    : '';
  const preferredArtifact = reviewedArtifact || automaticArtifact;
  const unresolvedReviewCount = unresolvedReviewRequiredCount(job);
  const deliveryBlocked = job.status === 'completed' && !completedDryRun && unresolvedReviewCount > 0;
  const overviewLinkedArtifact = deliveryBlocked ? automaticArtifact : preferredArtifact;
  const technicalArtifactNames = artifactNames.filter(name => !isDeliveryArtifact(name) && name !== 'prepared_video');
  const technicalArtifacts = technicalArtifactNames.map(name => {
    const label = ARTIFACT_LABELS[name] || name;
    return `<a class="artifact" href="/api/jobs/${job.id}/artifacts/${encodeURIComponent(name)}" download title="${escapeHtml(name)}">${escapeHtml(label)}</a>`;
  }).join('');
  const deliveryArtifactNames = artifactNames.filter(name => isDeliveryArtifact(name)
    && name !== overviewLinkedArtifact
    && name !== 'final.zh.burned.mp4'
    && (!completedDryRun || !['final.zh.srt', 'final.reviewed.zh.srt'].includes(name)));
  const deliveryArtifacts = deliveryArtifactNames.map(name => {
    const label = ARTIFACT_LABELS[name] || name;
    return `<a class="artifact" href="/api/jobs/${job.id}/artifacts/${encodeURIComponent(name)}" download title="${escapeHtml(name)}">${escapeHtml(label)}</a>`;
  }).join('');
  const primaryDownload = deliveryBlocked
    ? `<button type="button" class="final-download review-gate open-review">处理 ${metricNumber(unresolvedReviewCount)} 条必审风险 <span aria-hidden="true">→</span></button>
      ${automaticArtifact ? `<a class="artifact automatic-download" href="/api/jobs/${job.id}/artifacts/${encodeURIComponent(automaticArtifact)}" download>下载自动版字幕（尚未完成审校）</a>` : ''}`
    : preferredArtifact
    ? `<a class="final-download" href="/api/jobs/${job.id}/artifacts/${encodeURIComponent(preferredArtifact)}" download>${reviewedArtifact ? '下载已审校中文字幕' : '下载可交付中文字幕'} <span aria-hidden="true">↓</span></a>`
    : '<span class="artifact-empty">最终字幕完成后会出现在这里</span>';
  const burnedVideoExport = renderBurnedVideoExport(job, deliveryBlocked);
  const progressView = renderProgressView(job);
  const liveStatus = renderLiveStatus(job, progressView);
  const presentation = taskPresentation(job);
  const activeStep = workflowPosition(job);
  const workflow = renderWorkflowView(job);
  const needsSourceReview = job.source_preflight?.status === 'review_required';

  let action = "";
  if (job.status === "waiting_capcut") {
    action = needsSourceReview
      ? renderOptionalCapcutSource(job)
      : `${renderTranslationSettings(job)}
      ${renderOptionalCapcutSource(job)}
      <button type="button" class="run-button continue-automatic-source" data-job="${job.id}"><span class="button-label">直接使用自动字幕继续</span><span aria-hidden="true">→</span></button>
      <p class="form-note" id="translate-note" aria-live="polite"></p>`;
  } else if (job.status === "ready_for_translation") {
    action = `${renderTranslationSettings(job)}
      ${renderOptionalCapcutSource(job)}
      <button type="button" class="run-button start-translation" data-job="${job.id}"><span class="button-label">开始翻译</span><span aria-hidden="true">→</span></button>
      <p class="form-note" id="translate-note" aria-live="polite"></p>`;
  }

  let jobActions = '';
  if (['running', 'queued'].includes(job.status)) {
    jobActions = `<div class="job-actions"><button type="button" class="pause-job" data-job="${job.id}">暂停任务</button><button type="button" class="cancel-job" data-job="${job.id}">停止并保留文件</button><button type="button" class="danger delete-job" data-job="${job.id}">停止并删除任务</button><button type="button" class="danger force-reset-job" data-job="${job.id}">任务卡住时强制停止</button></div>`;
  } else if (['waiting_capcut', 'ready_for_translation'].includes(job.status)) {
    jobActions = `<div class="job-actions"><button type="button" class="pause-job" data-job="${job.id}">暂停任务</button><button type="button" class="danger delete-job" data-job="${job.id}">删除任务</button></div>`;
  } else if (job.status === 'paused') {
    jobActions = `<div class="job-actions"><button type="button" class="resume-job" data-job="${job.id}">继续任务</button><button type="button" class="danger delete-job" data-job="${job.id}">删除任务</button></div>`;
  } else if (job.status === 'failed') {
    const downloadRetry = job.url && !(job.inputs?.primary_srt || job.inputs?.capcut_en);
    const needsYoutubeAuth = downloadRetry && isYoutubeAuthFailure(job);
    const retryButtons = needsYoutubeAuth
      ? `<button type="button" class="open-youtube-recovery" aria-expanded="false">更换 Cookie 并重试</button>
         <button type="button" class="retry-job" data-job="${job.id}" data-restart="false">直接重试</button>`
      : downloadRetry
      ? `<button type="button" class="retry-job" data-job="${job.id}" data-restart="false">重试下载</button>`
      : `<button type="button" class="retry-job" data-job="${job.id}" data-restart="false">继续失败批次</button>
         <button type="button" class="restart-job" data-job="${job.id}" data-restart="true">从头重跑</button>`;
    const retryConfig = downloadRetry ? '' : renderTranslationSettings(job);
    jobActions = `${renderErrorBanner(job)}${retryConfig}${downloadRetry ? renderYoutubeRecovery(job) : ''}${renderOptionalCapcutSource(job)}<div class="job-actions">${retryButtons} <button type="button" class="danger delete-job" data-job="${job.id}">删除任务</button></div>`;
  } else if (completedDryRun) {
    jobActions = `${renderTranslationSettings(job)}
      <div class="job-actions">
        <button type="button" class="primary-action restart-job" data-job="${job.id}" data-restart="true">开始正式翻译</button>
        <button type="button" class="danger delete-job" data-job="${job.id}">删除任务</button>
      </div>
      <p class="form-note" id="translate-note" aria-live="polite">补齐配置后会复用现有视频和源语言字幕，不需要重新下载。</p>`;
  } else if (job.status === 'completed') {
    jobActions = `${renderOptionalCapcutSource(job)}<div class="job-actions"><button type="button" class="${deliveryBlocked ? 'primary-action ' : ''}open-review">${deliveryBlocked ? `处理 ${metricNumber(unresolvedReviewCount)} 条必审风险` : '查看风险审校'}</button><button type="button" class="archive-job">${job.archived ? '取消归档' : '归档任务'}</button><button type="button" class="danger delete-job" data-job="${job.id}">删除任务</button></div>`;
  } else if (job.status === 'cancelled') {
    jobActions = `<div class="job-actions"><button type="button" class="danger delete-job" data-job="${job.id}">删除任务</button></div>`;
  }

  if ((job.status !== 'failed' || job.inputs?.primary_srt || job.inputs?.capcut_en)
      && !['paused', 'cancelled'].includes(job.status) && isYoutubeAuthFailure(job)) {
    jobActions += `${renderYoutubeRecovery(job)}<div class="job-actions"><button type="button" class="open-youtube-recovery" aria-expanded="false">更新认证并仅重试视频</button></div>`;
  }
  const rangeLabel = job.options?.clip_enabled
    ? `${formatRangeTime(job.options.clip_start_ms)} → ${job.options.clip_end_ms == null ? '结尾' : formatRangeTime(job.options.clip_end_ms)}` : '完整视频';
  const configLine = `<dl class="job-config">
    ${job.url ? `<div><dt>翻译范围</dt><dd>${escapeHtml(rangeLabel)}</dd></div>` : ''}
    <div><dt>当前模型</dt><dd>${escapeHtml(job.options?.model || userSettings.model || '尚未配置')}</dd></div>
    ${job.exports?.source_video ? `<div><dt>视频下载</dt><dd>${escapeHtml(job.exports.source_video.message || job.exports.source_video.status)} ${['failed','cancelled'].includes(job.exports.source_video.status) ? `<button type="button" class="source-media-action" data-media-action="retry" data-job="${escapeHtml(job.id)}">重试视频</button>` : ['queued','running'].includes(job.exports.source_video.status) ? `<button type="button" class="source-media-action" data-media-action="cancel" data-job="${escapeHtml(job.id)}">停止视频下载</button>` : ''}</dd></div>` : ''}
    <div><dt>${job.url ? '视频清晰度' : '任务代次'}</dt><dd>${job.url ? escapeHtml(job.options?.video_quality === 'best' ? '最高可用' : `${job.options?.video_quality || '1080'}p`) : escapeHtml(job.generation ?? 0)}</dd></div>
  </dl>`;
  const metricsView = renderMetrics(job);
  const deliveryView = job.status === 'completed' && !completedDryRun ? `<section class="delivery-check" aria-labelledby="delivery-check-title">
    <div><p class="eyebrow">DELIVERY CHECK</p><h3 id="delivery-check-title">交付检查</h3></div>
    <ul>
      <li class="${automaticArtifact ? 'pass' : 'wait'}"><span aria-hidden="true">${automaticArtifact ? '✓' : '○'}</span>${automaticArtifact ? '自动字幕已生成' : '等待自动字幕'}</li>
      <li class="pass"><span aria-hidden="true">✓</span>Round 1 / Round 2 阶段产物已保留</li>
      <li id="delivery-risk-status" class="${deliveryBlocked ? 'wait' : 'pass'}"><span aria-hidden="true">${deliveryBlocked ? '!' : '✓'}</span>${deliveryBlocked ? `还有 ${metricNumber(unresolvedReviewCount)} 条必须确认，暂不能作为交付成品` : '必须处理的风险已经清零，可以交付'}</li>
    </ul>
  </section>` : '';
  const jobSourceLanguage = job.options?.source_language || 'en';
  const jobSourceLabel = sourceLanguageLabel(jobSourceLanguage);
  let statusHint = `<p class="hint">中文只由当前配置的模型生成；剪映与 Whisper 只提供${jobSourceLabel}证据。</p>`;
  if (isYoutubeAuthFailure(job)) {
    statusHint = `<p class="hint error-hint"><b>下载认证需要更新：</b>下载明确要求登录验证，或临时 Cookie 已销毁。展开认证入口，提交后在原任务继续；仅重试视频会保留字幕。</p>`;
  } else if (job.error) {
    statusHint = `<p class="hint error-hint"><b>处理失败：</b>${escapeHtml(job.error)}<br>检查上方配置后选择继续失败批次；若修改批次大小等关键参数，请从头重跑。</p>`;
  } else if (completedDryRun) {
    statusHint = `<p class="hint warning-hint"><b>这不是翻译结果：</b>上次任务开启了试运行，没有调用翻译模型，所以字幕里只有“[待翻译]”占位文字。请在下方输入 API Key，然后点击“开始正式翻译”。</p>`;
  } else if (deliveryBlocked) {
    statusHint = `<p class="hint warning-hint"><b>还不能作为交付成品：</b>自动字幕已经生成，但还有 ${metricNumber(unresolvedReviewCount)} 条必须确认。先点击“处理必审风险”，确认后再下载可交付字幕；如需先查看自动结果，可下载“自动版字幕”。</p>`;
  } else if (job.status === 'completed') {
    statusHint = `<p class="hint success-hint"><b>菲比检查完毕！</b>必须处理的风险已经清零，现在可以下载可交付字幕。</p>`;
  } else if (job.status === 'waiting_capcut') {
    const boundary = job.source_preflight?.boundary;
    if (boundary) {
      const audit = job.artifacts?.source_boundary_audit && boundary.binding_verified
        ? ` <a class="artifact" href="/api/jobs/${escapeHtml(job.id)}/artifacts/source_boundary_audit" download>下载裁切边界核对报告</a>` : '';
      statusHint = `<p class="hint warning-hint">请对照视频核对裁切点的对白，上传保留原视频时间轴的源语言 SRT。${audit}</p>`;
    } else if (needsSourceReview) {
      statusHint = `<p class="hint warning-hint">原始字幕有冲突，请上传已核对的源语言 SRT。</p>`;
    } else {
      statusHint = `<p class="hint">这是旧版等待任务；可直接使用已下载的自动字幕继续，也可补充剪映字幕。</p>`;
    }
  } else if (job.status === 'ready_for_translation') {
    statusHint = `<p class="hint">素材已就绪，确认当前模型后即可开始翻译。</p>`;
  }
  const logOpen = appSettings.log_visibility === 'open'
    || (appSettings.log_visibility === 'auto' && ['running', 'queued', 'failed'].includes(job.status))
    ? 'open'
    : '';
  return {
    job,
    completedDryRun,
    logs,
    artifactNames,
    overviewLinkedArtifact,
    deliveryArtifacts,
    technicalArtifactNames,
    technicalArtifacts,
    primaryDownload,
    burnedVideoExport,
    liveStatus,
    presentation,
    activeStep,
    workflow,
    action,
    jobActions,
    configLine,
    metricsView,
    deliveryView,
    statusHint,
    logOpen,
  };
}

function bindOverviewTabInteractions(root) {
  root.querySelector('.task-evidence-form')?.addEventListener('submit', uploadTaskEvidence);
  root.querySelector(".capcut-form")?.addEventListener("submit", uploadCapcut);
  root.querySelector(".open-capcut-app")?.addEventListener("click", openCapcutApp);
  root.querySelector(".optional-capcut-toggle")?.addEventListener("change", event => {
    const controls = event.currentTarget.closest(".optional-capcut-source")
      ?.querySelector(".optional-capcut-controls");
    if (controls) controls.hidden = !event.currentTarget.checked;
  });
  root.querySelector(".edit-translation-config")?.addEventListener("click", event => {
    const slot = event.currentTarget.closest(".translation-settings")
      ?.querySelector(".translation-config-slot");
    if (slot && !slot.firstElementChild) slot.innerHTML = renderTranslationConfigRepair(selectedJob);
    slot?.querySelector('[name="model"]')?.focus();
  });
  root.querySelector(".continue-automatic-source")?.addEventListener("click", continueWithAutomaticSource);
  root.querySelector(".start-translation")?.addEventListener("click", startTranslation);
  bindDeliveryInteractions(root);
  root.querySelector('.cancel-job')?.addEventListener('click', cancelJob);
  root.querySelector('.pause-job')?.addEventListener('click', pauseJob);
  root.querySelector('.resume-job')?.addEventListener('click', resumeJob);
  root.querySelector('.delete-job')?.addEventListener('click', deleteJob);
  root.querySelector('.retry-job')?.addEventListener('click', retryJob);
  root.querySelector('.restart-job')?.addEventListener('click', retryJob);
  root.querySelector('.open-youtube-recovery')?.addEventListener('click', openYoutubeRecovery);
  root.querySelector('.youtube-recovery-form')?.addEventListener('submit', retryDownloadWithAuth);
  root.querySelector('#retry-youtube-auth')?.addEventListener('change', syncRetryYoutubeAuth);
  root.querySelector('.paste-youtube-cookies')?.addEventListener('click', pasteYoutubeCookies);
  root.querySelector('.force-reset-job')?.addEventListener('click', forceResetJob);
  root.querySelectorAll('.open-review').forEach(button => {
    button.addEventListener('click', () => activateView('review'));
  });
  root.querySelector('.rename-job')?.addEventListener('click', renameSelectedJob);
  root.querySelector('.archive-job')?.addEventListener('click', archiveSelectedJob);
}

function bindPipelineTabInteractions() {}

function bindLogTabInteractions(root) {
  const panel = root.querySelector('.log-panel');
  panel?.addEventListener('toggle', () => {
    if (panel.open) requestAnimationFrame(scrollDetailLogToBottom);
  });
  requestAnimationFrame(scrollDetailLogToBottom);
}

function bindFilesTabInteractions(root) {
  root.querySelector('.open-downloads')?.addEventListener('click', openDownloadsFolder);
  root.querySelector('.organize-technical')?.addEventListener('click', organizeSelectedJob);
}

function renderOverviewTab(context) {
  const { job, presentation } = context;
  const panel = $('#detail-panel-overview');
  panel.innerHTML = `<div class="detail-heading">
    <div>
      <p class="eyebrow task-kicker">TASK / ${escapeHtml(jobTitle(job))} / ${escapeHtml(job.id)}</p>
      <h2 class="stage" data-overview-stage>${escapeHtml(stageLabel(job))}</h2>
      <div class="task-rename"><input id="task-custom-name" name="task_custom_name" aria-label="自定义任务名称" autocomplete="off" value="${escapeHtml(job.custom_name || '')}" placeholder="给任务起个容易识别的名字…"><button type="button" class="rename-job">保存名称</button></div>
    </div>
    ${displayStatus(job.status)}
  </div>
  ${context.workflow}
  <section class="overview-phoebe-status" aria-label="菲比任务状态">
    <span data-overview-phoebe-icon aria-hidden="true">${escapeHtml(presentation.icon)}</span>
    <div><p class="eyebrow">PHOEBE STATUS</p><b data-overview-phoebe-title>${escapeHtml(presentation.title)}</b><small data-overview-phoebe-message>${escapeHtml(presentation.message)}</small></div>
  </section>
  ${context.statusHint}
  ${context.action}
  ${context.jobActions}
  ${renderTaskEvidence(job)}
  <p class="form-note" id="job-action-note" aria-live="polite"></p>
  <section class="overview-download" aria-labelledby="overview-download-title">
    <div class="section-title"><h3 id="overview-download-title">最终交付</h3><small>主字幕下载</small></div>
    ${context.primaryDownload}
    ${context.burnedVideoExport}
    ${job.status === 'completed' ? `<button type="button" class="open-job-folder" data-job="${escapeHtml(job.id)}">打开任务目录</button>` : ''}
  </section>`;
  bindOverviewTabInteractions(panel);
}

function renderTaskEvidence(job) {
  const summary = job.task_evidence_summary;
  const editable = ['ready_for_translation', 'failed', 'paused'].includes(job.status)
    && (job.inputs?.primary_srt || job.inputs?.capcut_en);
  if (!summary && !editable) return '';
  return `<details class="task-evidence-editor"><summary>本任务术语与原文证据</summary>
    <p class="form-note">翻译前核对专名和听写疑点。每项须对应当前原句及资料出处；未确认项继续保留，原始字幕不覆盖。</p>
    ${summary ? `<p>已确认术语 ${metricNumber(summary.confirmed_terms)} 项，待确认 ${metricNumber(summary.pending_terms)} 项，源文修正 ${metricNumber(summary.source_patches)} 项。</p>` : ''}
    ${editable ? `<form class="task-evidence-form" data-job="${escapeHtml(job.id)}">
      <label>导入已整理的任务证据包<input type="file" name="evidence_pack" accept=".json,application/json" required></label>
      <button type="submit">核对并绑定本任务</button><small class="form-note">仅影响本任务，不写入全局词库或翻译记忆。证据变化后，受影响的翻译检查点会重新验证。</small>
      <p class="form-note task-evidence-note" aria-live="polite"></p></form>` : ''}
  </details>`;
}

async function uploadTaskEvidence(event) {
  event.preventDefault();
  const form = event.currentTarget;
  const note = form.querySelector('.task-evidence-note');
  const button = form.querySelector('button[type="submit"]');
  const file = form.elements.evidence_pack.files[0];
  if (!file) return;
  button.disabled = true;
  try {
    if (file.size > 131072) throw new Error('任务证据包最多128KB');
    let payload;
    try { payload = JSON.parse(await file.text()); }
    catch { throw new Error('证据包格式无效，请检查文件'); }
    note.textContent = '正在核对原句与范围…';
    const updated = await api(`/api/jobs/${encodeURIComponent(form.dataset.job)}/task-evidence`, {
      method: 'PUT', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload),
    });
    if (selectedJob?.id === form.dataset.job) { selectedJob = updated; renderDetail(); }
    await loadJobs();
  } catch (error) { note.textContent = error.message; }
  finally { button.disabled = false; }
}

function renderPipelineTab(context) {
  const { job, activeStep } = context;
  const activeFlowLabel = FLOW_STEPS[Math.max(0, Math.min(FLOW_STEPS.length - 1, activeStep - 1))];
  const panel = $('#detail-panel-pipeline');
  panel.innerHTML = `<div class="pipeline-stage-summary" aria-label="当前 Pipeline 阶段">
    <div><span>CURRENT STAGE</span><b data-pipeline-stage>${escapeHtml(job.stage || stageLabel(job))}</b><small data-pipeline-stage-label>${escapeHtml(stageLabel(job))}</small></div>
    <div><span>WORKFLOW POSITION</span><b data-pipeline-flow-label>${escapeHtml(activeFlowLabel)}</b><small data-pipeline-flow-position>${activeStep} / ${FLOW_STEPS.length}</small></div>
  </div>
  ${context.liveStatus}
  ${context.configLine}
  ${context.metricsView}
  ${renderWorkerRuntime(job)}
  ${context.deliveryView}`;
  bindPipelineTabInteractions(panel);
}

function renderLogTab(context) {
  const panel = $('#detail-panel-log');
  panel.innerHTML = `<div class="detail-log-heading"><div><p class="eyebrow">TECHNICAL LOG</p><h2>任务实时日志</h2></div><small>${(context.job.logs || []).length} 条事件</small></div>
    <details class="log-panel" ${context.logOpen}>
      <summary>技术日志 <span>${(context.job.logs || []).length} 条事件</span></summary>
      <div class="logs log-scroll" aria-live="polite" aria-label="任务实时日志">${context.logs || '<div>等待任务事件…</div>'}</div>
    </details>`;
  bindLogTabInteractions(panel);
  trackLogScroll(panel.querySelector('.log-scroll'));
  if (logAutoFollow) scrollDetailLogToBottom();
}

function renderFilesTab(context) {
  const { job } = context;
  const preferredReference = context.overviewLinkedArtifact
    ? `<div class="file-primary-reference"><b>${escapeHtml(ARTIFACT_LABELS[context.overviewLinkedArtifact] || context.overviewLinkedArtifact)}</b><span>主下载位于 Overview，避免重复链接</span></div>`
    : '';
  const panel = $('#detail-panel-files');
  const forecast = job.storage_preflight;
  const storageNote = job.storage ? `<p class="form-note">任务目录：${escapeHtml(job.storage.location_label)} · 所在磁盘可用 ${job.storage.free_bytes == null ? '无法读取' : formatBytes(job.storage.free_bytes)} · 任务目录总配额 ${formatBytes(job.storage.limit_bytes)}</p>` : '';
  const forecastNote = forecast ? `<p class="form-note">${forecast.stage === 'burn' ? '视频导出' : '素材下载'}空间预检：${forecast.status === 'blocked' ? '未通过' : forecast.estimate_type === 'unknown' ? '体积未知，运行时继续监测' : '已检查'}${forecast.additional_bytes == null ? '' : ` · 预计额外峰值 ${formatBytes(forecast.additional_bytes)}`}。预估会受码率和编码结果影响。</p>` : '';
  panel.innerHTML = `<section class="artifact-section" aria-labelledby="artifact-title">
    <div class="section-title"><h3 id="artifact-title">下载与存储</h3><small>${formatBytes(job.disk_bytes)} · ${context.artifactNames.length} 个文件</small></div>
    ${storageNote}${forecastNote}
    ${preferredReference}
    <div class="artifact-list">${context.deliveryArtifacts || '<span class="artifact-empty">没有其他交付文件</span>'}</div>
    <div class="download-actions">
      <button type="button" class="open-downloads">打开 Download 文件夹</button>
      ${job.status === 'completed' && !context.completedDryRun ? '<button type="button" class="organize-technical">整理过程文件</button>' : ''}
    </div>
    <p class="form-note">只保留最终字幕、已审校字幕、视频和封面在当前目录；英文来源、Whisper、Round 1/2、断点、风险记录、配置和证据目录会收进“过程文件”，不会删除。</p>
    <details class="technical-artifacts"><summary>过程文件 <span>${context.technicalArtifactNames.length} 个${job.technical_files_folder ? ' · 已整理' : ''}</span></summary>
      <div class="artifact-list">${context.technicalArtifacts || '<span class="artifact-empty">没有技术产物</span>'}</div>
    </details>
  </section>`;
  bindFilesTabInteractions(panel);
}

/* FE-P0-02：筛选与分页只有一套状态（#risk-filter + riskPage），
   详情 Risk 标签与独立 Review 视图共用；切换表面不再丢上下文。 */
function currentRiskFilter() {
  return $('#risk-filter')?.value || 'unresolved';
}

function currentRiskQuery() {
  return String(typeof $ === 'function' ? ($('#risk-search')?.value || '') : '').trim().toLowerCase();
}

function matchesRiskQuery(item, query) {
  if (!query) return true;
  const normalized = query.startsWith('#') ? query.slice(1).trim() : query;
  if (normalized && /^\d+$/.test(normalized) && String(item?.subtitle_id ?? '') === normalized) {
    return true;
  }
  const reasons = Array.isArray(item?.reasons) ? item.reasons : [];
  const labelFn = typeof riskReasonLabel === 'function' ? riskReasonLabel : (value => String(value || ''));
  const haystack = [
    item?.subtitle_id != null ? `#${item.subtitle_id}` : '',
    item?.source_text,
    item?.english,
    item?.primary_evidence,
    item?.secondary_evidence,
    item?.translated,
    item?.manual_text,
    item?.round2_text,
    ...reasons,
    ...reasons.map(labelFn),
  ].map(part => String(part || '').toLowerCase()).join('\n');
  return haystack.includes(query);
}

function applyRiskFilter(items) {
  const filter = currentRiskFilter();
  const query = typeof currentRiskQuery === 'function' ? currentRiskQuery() : '';
  const rank = item => item.state === 'failed' ? 0 : item.review_required ? 1 : 2;
  const ordered = items.slice().sort((left, right) => rank(left) - rank(right)
    || (Number(right.score) || 0) - (Number(left.score) || 0));
  let filtered = ordered;
  if (filter === 'unresolved') {
    filtered = ordered.filter(item => ['pending', 'review', 'failed'].includes(item.state));
  } else if (filter) {
    filtered = ordered.filter(item => item.state === filter);
  }
  if (!query || typeof matchesRiskQuery !== 'function') return filtered;
  return filtered.filter(item => matchesRiskQuery(item, query));
}

function detailRiskItems() {
  return applyRiskFilter(allRiskItems);
}

function bindDetailRiskTabInteractions(root) {
  root.querySelector('[data-quality-followup]')?.addEventListener('click', async event => {
    const jobId = selectedJob?.id;
    if (!jobId) return;
    const button = event.currentTarget;
    setBusy(button, true, '正在整理…');
    try {
      const plan = await api(`/api/jobs/${encodeURIComponent(jobId)}/quality-followup`);
      if (selectedJob?.id !== jobId) return;
      const summary = root.querySelector('[data-quality-followup-summary]');
      if (summary) summary.innerHTML = renderQualityFollowup(plan);
    } catch (error) { showToast(error.message, 'error'); }
    finally { setBusy(button, false); }
  });
  const filter = root.querySelector('[data-detail-risk-filter]');
  filter?.addEventListener('change', async () => {
    if (!await confirmDiscardRiskEdit()) {
      filter.value = currentRiskFilter();
      return;
    }
    riskDirty = false;
    /* 写回唯一状态源（review 侧的 select），两个表面同步重渲染 */
    const shared = $('#risk-filter');
    if (shared) shared.value = filter.value;
    riskPage = 1;
    riskItems = applyRiskFilter(allRiskItems);
    renderRiskPage();
    renderDetailRiskTab();
    globalThis.Studio?.sync();
    syncUrl({ riskFilter: currentRiskFilter(), page: riskPage });
  });
  root.querySelectorAll('[data-detail-risk-refresh], [data-detail-risk-retry]').forEach(button => {
    button.addEventListener('click', async () => {
      if (!await confirmDiscardRiskEdit()) return;
      riskDirty = false;
      loadRisks({ preservePage: true });
    });
  });
  root.querySelector('[data-open-review-view]')?.addEventListener('click', () => activateView('review'));
  root.querySelector('[data-detail-risk-prev]')?.addEventListener('click', async () => {
    if (!await confirmDiscardRiskEdit()) return;
    riskDirty = false;
    riskPage = Math.max(1, riskPage - 1);
    renderRiskPage();
    renderDetailRiskTab();
  });
  root.querySelector('[data-detail-risk-next]')?.addEventListener('click', async () => {
    if (!await confirmDiscardRiskEdit()) return;
    riskDirty = false;
    riskPage += 1;
    renderRiskPage();
    renderDetailRiskTab();
  });
  const list = root.querySelector('[data-detail-risk-list]');
  if (list) {
    bindRiskCards(list);
    list.addEventListener('keydown', event => {
      const card = list.querySelector('.risk.is-active') || list.querySelector('.risk');
      if (!card) return;
      const typing = ['INPUT', 'TEXTAREA', 'SELECT'].includes(document.activeElement?.tagName);
      if (event.key === 'Enter' && document.activeElement?.tagName === 'TEXTAREA' && !event.shiftKey) {
        event.preventDefault();
        saveRiskCard(card, 'resolved');
      } else if (!typing && event.key === '1') {
        event.preventDefault();
        saveRiskCard(card, 'verified');
      } else if (!typing && event.key === '2' && card.querySelector('[data-use-round2="1"]')) {
        event.preventDefault();
        saveRiskCard(card, 'resolved', true);
      } else if (!typing && (event.key === 'p' || event.key === 'P')) {
        event.preventDefault();
        playRiskClip(card);
      }
    });
  }
}

function renderDetailRiskTab({ error = '' } = {}) {
  const panel = $('#detail-panel-risk');
  if (!panel || !selectedJob) return;
  if (riskDirty && panel.querySelector('.risk')) return;
  releaseAllRiskClips({ keepPrefetchJobId: selectedJob.id });
  if (error) {
    panel.innerHTML = `<div class="detail-risk-heading"><div><p class="eyebrow">RISK QUEUE</p><h2>风险审校</h2></div></div>
      <div class="empty error-state"><span class="empty-mark" aria-hidden="true">!</span><b>审校队列读取失败</b><small>${escapeHtml(error)}</small><button type="button" data-detail-risk-retry>重新读取审校队列</button></div>`;
    bindDetailRiskTabInteractions(panel);
    return;
  }
  if (risksLoadedJobId !== selectedJob.id) {
    panel.innerHTML = `<div class="detail-risk-heading"><div><p class="eyebrow">RISK QUEUE</p><h2>风险审校</h2></div></div>
      <div class="loading-state" role="status"><span class="loading-orbit" aria-hidden="true"></span><b>正在读取审校队列…</b><small>与独立 Risk Review 使用同一任务数据</small></div>`;
    bindDetailRiskTabInteractions(panel);
    return;
  }

  const items = detailRiskItems();
  const pageCount = Math.max(1, Math.ceil(items.length / RISK_PAGE_SIZE));
  riskPage = Math.min(Math.max(1, riskPage), pageCount);
  const startIndex = (riskPage - 1) * RISK_PAGE_SIZE;
  const visible = items.slice(startIndex, startIndex + RISK_PAGE_SIZE);
  const unresolved = allRiskItems.filter(item => item.review_required && ['pending', 'review', 'failed'].includes(item.state)).length;
  const automatic = allRiskItems.filter(item => item.state === 'auto_resolved').length;
  const advisory = allRiskItems.filter(item => item.state === 'advisory').length;
  const humanDone = allRiskItems.filter(item => ['resolved', 'verified'].includes(item.state)).length;
  const option = (value, label) => `<option value="${value}" ${currentRiskFilter() === value ? 'selected' : ''}>${label}</option>`;
  const cards = visible.length
    ? visible.map(item => renderRiskCardMarkup(item, 'detail-risk')).join('')
    : `<div class="empty"><span class="empty-mark" aria-hidden="true">✓</span><b>${currentRiskFilter() === 'unresolved' ? '没有待处理风险' : '没有符合筛选条件的风险项'}</b><small>${currentRiskFilter() === 'unresolved' ? '可以继续检查交付文件' : '尝试切换其他状态'}</small></div>`;

  panel.innerHTML = `<div class="detail-risk-heading"><div><p class="eyebrow">RISK QUEUE</p><h2>风险审校</h2></div><small>与独立 Review 视图同步</small></div>
    <div class="detail-risk-toolbar">
      <label>风险状态<select data-detail-risk-filter autocomplete="off">
        ${option('unresolved', '待我处理')}${option('review', '待人工复核')}${option('pending', '待处理')}${option('resolved', '已修正')}${option('verified', '已确认')}${option('auto_resolved', '自动处理完成')}${option('advisory', '仅供参考')}${option('', '全部风险')}
      </select></label>
      <div><button type="button" class="icon-button" data-detail-risk-refresh aria-label="刷新风险">↻</button> <button type="button" data-open-review-view>打开独立审校视图</button></div>
    </div>
    <div class="detail-risk-toolbar"><button type="button" data-quality-followup ${selectedJob.status !== 'completed' ? 'disabled' : ''}>整理AI批量复核与待来源项</button><small>按首译墙钟15%准备有限复核包，包含少量未报警抽检；此按钮只整理，不调用模型或修改字幕。</small></div>
    <div data-quality-followup-summary aria-live="polite"></div>
    <div class="detail-risk-summary" aria-label="风险摘要">
      <div><span>需核对信号</span><b>${metricNumber(unresolved)}</b></div><div><span>已自动处理</span><b>${metricNumber(automatic)}</b></div>
      <div><span>仅供参考</span><b>${metricNumber(advisory)}</b></div><div><span>已确认或保存</span><b>${metricNumber(humanDone)}</b></div>
    </div>
    <div class="risk-list detail-risk-list" data-detail-risk-list aria-live="polite">${cards}</div>
    <nav class="detail-risk-pagination" aria-label="详情风险分页" ${pageCount <= 1 ? 'hidden' : ''}>
      <button type="button" data-detail-risk-prev ${riskPage <= 1 ? 'disabled' : ''}>上一页</button>
      <span>${riskPage} / ${pageCount} 页 · 共 ${items.length} 条</span>
      <button type="button" data-detail-risk-next ${riskPage >= pageCount ? 'disabled' : ''}>下一页</button>
    </nav>`;
  bindDetailRiskTabInteractions(panel);
}

function renderDetailEmpty(message = '') {
  globalThis.Studio?.sync();
  if (message && globalThis.Studio) showToast(message, 'error');
  const copy = message ? escapeHtml(message) : '点一条任务，菲比继续';
  const descriptions = {
    overview: '这里会显示进度、待办操作、产物与技术日志',
    pipeline: '选择任务后查看 Pipeline',
    log: '选择任务后查看 Log',
    files: '选择任务后查看 Files',
    risk: '选择任务后查看 Risk',
  };
  DETAIL_TAB_NAMES.forEach(tabName => {
    const panel = document.getElementById(`detail-panel-${tabName}`);
    if (!panel) return;
    panel.innerHTML = `<div class="empty detail-empty">${tabName === 'overview' ? '<span class="empty-mark" aria-hidden="true">⌁</span>' : ''}<b>${copy}</b><small>${descriptions[tabName]}</small></div>`;
  });
  restoreDetailTabState();
}

function renderDetail() {
  renderReviewDelivery();
  globalThis.Studio?.sync();
  if (!selectedJob) {
    renderDetailEmpty();
    return;
  }
  updatePhoebeAssistant(selectedJob);
  const context = buildDetailContext(selectedJob);
  renderOverviewTab(context);
  renderPipelineTab(context);
  renderLogTab(context);
  renderFilesTab(context);
  if (!riskDirty || !$('#detail-panel-risk')?.querySelector('.risk')) renderDetailRiskTab();
  restoreDetailTabState();
}

function metricNumber(value) {
  const number = Number(value || 0);
  return Number.isFinite(number) ? new Intl.NumberFormat('zh-CN').format(number) : '—';
}

function renderQualityFollowup(plan) {
  const groups = plan.source_groups || [];
  const selected = plan.selected_ids || [];
  const deferred = plan.deferred || [];
  const budget = plan.budget || {};
  const groupsView = groups.map(group => `<li>${escapeHtml(group.surface || '原文待核')}：${escapeHtml((group.occurrences || []).map(row => row.source_id).join('、'))}</li>`).join('');
  return `<div class="form-note"><p>计划复核 ${selected.length} 条；本轮未复核 ${deferred.length} 条。预算 ${budget.allowed_seconds == null ? '未知' : escapeHtml(String(budget.allowed_seconds)) + ' 秒'}，仅为预计准入预算。尚未执行复核，未选字幕没有获得质量确认。</p>${groupsView ? `<details><summary>${groups.length} 组待来源词，可集中补依据</summary><ul>${groupsView}</ul><p>同字面词不代表身份相同；依据仍逐句绑定，不自动确认译名或解除风险。</p></details>` : ''}<p>可让已授权AI读取本任务 quality-followup 接口中的复核包，沿用最小修正、独立复核及批量保存流程。</p></div>`;
}

function metricPercent(value) {
  const number = Number(value);
  return Number.isFinite(number) ? `${(number * 100).toFixed(1)}%` : '—';
}

function metricSeconds(value) {
  const number = Number(value);
  if (!Number.isFinite(number) || number <= 0) return '—';
  return number >= 60 ? `${(number / 60).toFixed(1)} 分` : `${number.toFixed(1)} 秒`;
}

function observedNumber(value) {
  return value == null ? '未报告' : metricNumber(value);
}

function observedSeconds(value) {
  return value == null ? '未报告' : Number(value) === 0 ? '0 秒' : metricSeconds(value);
}

function renderWorkerRuntime(job) {
  const entries = Object.entries(job.worker_runtime || {});
  if (!entries.length) return '';
  const labels = {download: '素材准备', pipeline: '字幕翻译', burn: '字幕视频', source_video: '视频下载'};
  const states = {running: '运行中', finished: '已结束', cancelled: '已停止', error: '执行失败', interrupted: '重启中断'};
  return `<details class="worker-runtime-view"><summary>后台执行情况</summary>
    <p class="form-note">心跳表示本机监控仍在运行；翻译是否推进请看当前阶段进度。视频下载可单独重试。</p>
    <dl>${entries.map(([kind, row]) => `<div><dt>${escapeHtml(labels[kind] || kind)}</dt><dd>${escapeHtml(states[row.state] || row.state)} · ${observedSeconds(row.wall_seconds)} · 最近心跳 ${escapeHtml(row.heartbeat_at || '未报告')}</dd></div>`).join('')}</dl></details>`;
}

function renderMetrics(job) {
  const metrics = job.metrics || {};
  const round1 = metrics.round1 || {};
  const round2 = metrics.round2 || {};
  const quality = metrics.quality || {};
  const sources = metrics.sources || job.source_qualities || {};
  const hasMetrics = Object.keys(round1).length || Object.keys(round2).length
    || Object.keys(quality).length || Object.keys(sources).length;
  if (!hasMetrics) return '';

  const pricingView = data => {
    const pricing = data.pricing || {};
    if (!pricing.estimable) {
      return '<span class="metric-cost-unavailable" title="价格或完整用量未知；目前只按 DeepSeek 官方模型价格估算，未知不等于0元">费用未知（暂不估算）</span>';
    }
    const amount = Number(pricing.amount || 0);
    const detail = `模型：${pricing.model || data.model || '未识别模型'}；参考价格日期：${pricing.updated_at || '未记录'}；输入 ¥${pricing.input_rate}/百万 Token，输出 ¥${pricing.output_rate}/百万 Token；按缓存未命中价估算，中转站实际账单可能不同，不是实际账单`;
    return `<span class="metric-cost" title="${escapeHtml(detail)}">¥${amount.toFixed(amount < 0.01 ? 6 : 4)}</span>`;
  };

  const requestDetails = data => {
    const stats = data.request_stats;
    if (!stats) return '';
    return `<details class="request-observations"><summary>请求等待与实际用量</summary><dl>
      <div><dt>实际发送 / 收到响应</dt><dd>${observedNumber(stats.transport_attempts)} / ${observedNumber(stats.response_count)}</dd></div>
      <div><dt>首个 token 平均等待</dt><dd>${observedSeconds(stats.mean_first_token_seconds)}</dd></div>
      <div><dt>最长响应间隔</dt><dd>${observedSeconds(stats.max_idle_seconds)}</dd></div>
      <div><dt>排队等待</dt><dd>${observedSeconds(stats.coordinator_wait_seconds)}</dd></div>
      <div><dt>重试等待</dt><dd>${observedSeconds(stats.retry_wait_seconds)}</dd></div>
      <div><dt>推理 / 缓存 token</dt><dd>${observedNumber(stats.reasoning_tokens)} / ${observedNumber(stats.cached_tokens)}</dd></div>
    </dl>${stats.usage_incomplete ? '<p class="form-note">部分请求或历史批次未报告用量，完整用量未知；等待时间已经包含在请求耗时中。</p>' : ''}</details>`;
  };
  const stageCard = (label, data, accent) => `<article class="metric-stage ${accent}">
    <div class="metric-stage-head"><span>${label}</span><b>${metricNumber(data.successful_batches)} / ${metricNumber(data.batch_count)} 批</b></div>
    <div class="metric-token"><strong>${data.request_stats ? observedNumber(data.request_stats.tokens_in) : metricNumber(data.tokens_in)}</strong><span>IN</span><i>→</i><strong>${data.request_stats ? observedNumber(data.request_stats.tokens_out) : metricNumber(data.tokens_out)}</strong><span>OUT</span></div>
    <dl>
      <div><dt>墙钟耗时</dt><dd>${metricSeconds(data.wall_seconds || data.elapsed_seconds)}</dd></div>
      <div><dt>API 尝试</dt><dd>${metricNumber(data.response_attempts || data.attempts)}</dd></div>
      <div><dt>平均术语</dt><dd>${Number(data.average_glossary_terms || 0).toFixed(1)}</dd></div>
      <div><dt>官方价估算</dt><dd>${pricingView(data)}</dd></div>
    </dl>
    ${requestDetails(data)}
  </article>`;

  const sourceRows = Object.entries(sources).map(([name, source]) => {
    const label = { capcut: 'CapCut', youtube: 'YouTube', whisper: 'Whisper' }[name] || name;
    const score = Number(source?.score || 0);
    return `<div class="source-score">
      <span>${escapeHtml(label)}</span>
      <div class="source-score-track"><i style="width:${Math.max(0, Math.min(100, score))}%"></i></div>
      <b>${metricNumber(score)}</b>
    </div>`;
  }).join('');
  const stageCards = [
    Object.keys(round1).length ? stageCard('ROUND 1 / 全量翻译', round1, 'metric-round1') : '',
    Object.keys(round2).length ? stageCard('ROUND 2 / 风险精校', round2, 'metric-round2') : '',
  ].filter(Boolean).join('');
  const qualityView = Object.keys(quality).length ? `<div class="quality-strip">
    <div><span>双源匹配率</span><b>${metricPercent(quality.dual_source_match_rate)}</b></div>
    <div><span>需处理风险率</span><b>${metricPercent(quality.review_required_rate)}</b></div>
    <div><span>算法提示率</span><b>${metricPercent(quality.risk_rate)}</b></div>
    <div><span>音频复核率</span><b>${metricPercent(quality.audio_evidence_rate)}</b></div>
    <div><span>Union 字幕</span><b>${metricNumber(quality.union_subtitles)}</b></div>
  </div>` : '';

  return `<section class="metrics-board" aria-labelledby="metrics-title">
    <div class="section-title metric-title"><h3 id="metrics-title">成本与质量仪表</h3><small>每次完成后固化</small></div>
    ${stageCards ? `<div class="metric-stage-grid">${stageCards}</div>` : ''}
    ${qualityView}
    ${sourceRows ? `<div class="source-scores"><span class="source-scores-label">源字幕质量</span>${sourceRows}</div>` : ''}
  </section>`;
}

/* ---- 风险审校 ---- */

const RISK_STATE_LABELS = {
  pending: '待处理', review: '待人工复核', resolved: '已修正', verified: '已确认', failed: '处理失败',
  on_demand: '按需生成', auto_resolved: '自动处理完成', advisory: '仅供参考',
};

const TRIAGE_REASON_LABELS = {
  whitelisted_entity: '已知外部名，沿用译文',
  source_conflict_en: '转写冲突，已按剪映源接受',
  advisory_only: '仅提示级信号',
};

function riskReasonLabel(reason) {
  return RISK_REASON_LABELS[reason] || String(reason || '').replaceAll('_', ' ');
}

function diffTokens(left = '', right = '') {
  const a = Array.from(String(left));
  const b = Array.from(String(right));
  const table = Array.from({ length: a.length + 1 }, () => new Uint16Array(b.length + 1));
  for (let i = a.length - 1; i >= 0; i -= 1) {
    for (let j = b.length - 1; j >= 0; j -= 1) {
      table[i][j] = a[i] === b[j] ? table[i + 1][j + 1] + 1 : Math.max(table[i + 1][j], table[i][j + 1]);
    }
  }
  const leftParts = [];
  const rightParts = [];
  let i = 0;
  let j = 0;
  const push = (parts, value, changed) => {
    if (!value) return;
    const last = parts.at(-1);
    if (last && last.changed === changed) last.value += value;
    else parts.push({ value, changed });
  };
  while (i < a.length || j < b.length) {
    if (i < a.length && j < b.length && a[i] === b[j]) {
      push(leftParts, a[i], false); push(rightParts, b[j], false); i += 1; j += 1;
    } else if (j < b.length && (i === a.length || table[i][j + 1] >= table[i + 1][j])) {
      push(rightParts, b[j], true); j += 1;
    } else {
      push(leftParts, a[i], true); i += 1;
    }
  }
  const render = parts => parts.map(part => part.changed
    ? `<mark>${escapeHtml(part.value)}</mark>`
    : escapeHtml(part.value)).join('');
  return { left: render(leftParts), right: render(rightParts) };
}

async function confirmDiscardRiskEdit() {
  if (globalThis.Studio?.busy()) {
    showToast('正在确认放行，可先撤回或等待保存', 'warning');
    return false;
  }
  if (!riskDirty || riskSaving) return true;
  const discard = await confirmAction({
    title: '放弃未保存的字幕修改？',
    message: '当前文本框的人工编辑尚未保存。离开后这些修改无法恢复。',
    confirmLabel: '放弃修改',
    danger: true,
  });
  if (discard) globalThis.Studio?.discarded();
  return discard;
}

function setActiveRisk(card) {
  if (!card || card.hidden) return;
  const surface = card.closest('.risk-list') || document;
  const surfaceKey = surface.matches?.('[data-detail-risk-list]') ? 'detail' : 'review';
  surface.querySelectorAll('.risk.is-active').forEach(item => {
    item.classList.remove('is-active');
    item.removeAttribute('aria-current');
  });
  card.classList.add('is-active');
  card.setAttribute('aria-current', 'true');
  activeRiskKeys[surfaceKey] = card.dataset.key || '';
  prefetchRiskClipAround(card);
  globalThis.Studio?.active(card);
}

async function saveRiskCard(card, action, useRound2 = false) {
  if (!card || riskSaving) return false;
  const item = allRiskItems.find(entry => entry.key === card.dataset.key)
    || riskItems.find(entry => entry.key === card.dataset.key);
  if (!item) return false;
  const jobId = risksLoadedJobId;
  if (!jobId || selectedJob?.id !== jobId) return false;
  const fromDetailTab = Boolean(card.closest('[data-detail-risk-list]'));
  const feedback = card.querySelector('.risk-note');
  const buttons = card.querySelectorAll('button');
  let submitText = card.querySelector('textarea').value.trim();
  const rememberForFuture = Boolean(
    card.querySelector('[data-memory-approve]')?.checked
  );
  const memoryErrorType = String(
    card.querySelector('[data-memory-error-type]')?.value || '其他'
  );
  if (action === 'verified') submitText = String(item.translated || '').trim();
  if (useRound2) submitText = String(item.round2_text || '').trim();
  if (useRound2 && !submitText) {
    feedback.textContent = 'Round 2 没有修正结果';
    return false;
  }
  if (globalThis.Studio) {
    return globalThis.Studio.stage(card, item, {
      state: action, round2_text: submitText,
      remember_for_future: action === 'resolved' && rememberForFuture,
      memory_error_type: memoryErrorType,
    });
  }
  riskSaving = true;
  buttons.forEach(button => { button.disabled = true; });
  feedback.textContent = '正在保存…';
  try {
    await api(`/api/jobs/${jobId}/risks/${encodeURIComponent(item.key)}`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        state: action,
        round2_text: submitText,
        remember_for_future: action === 'resolved' && rememberForFuture,
        memory_error_type: memoryErrorType,
      }),
    });
    if (selectedJob?.id !== jobId) return true;
    riskDirty = false;
    await refreshSelectedJob(jobId);
    if (selectedJob?.id !== jobId) return true;
    const actionLabel = action === 'verified' ? '已采用 Round 1 译文' : '已保存为最终译文';
    showToast(actionLabel);
    await loadRisks({ preservePage: true });
    const refreshedSurface = fromDetailTab ? $('[data-detail-risk-list]') : $('#risk-list');
    const refreshedCard = refreshedSurface?.querySelector(`.risk[data-key="${CSS.escape(item.key)}"]`)
      || refreshedSurface?.querySelector('.risk');
    if (refreshedCard) {
      setActiveRisk(refreshedCard);
      refreshedCard.focus();
      refreshedCard.scrollIntoView?.({ block: 'nearest' });
    }
    return true;
  } catch (error) {
    feedback.textContent = error.message;
    showToast(error.message, 'error');
    buttons.forEach(button => { button.disabled = false; });
    return false;
  } finally {
    riskSaving = false;
  }
}

function parseSrtTimestampMs(value) {
  const match = String(value || '').trim().match(/^(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})$/);
  if (!match) return null;
  const [, h, m, s, msRaw] = match;
  const ms = Number(msRaw.padEnd(3, '0'));
  return ((Number(h) * 3600 + Number(m) * 60 + Number(s)) * 1000) + ms;
}

function riskClipPath(card, job = selectedJob) {
  if (!job?.id || !card || !(job.artifacts?.video || job.artifacts?.prepared_video)) return '';
  const startMs = parseSrtTimestampMs(card.dataset?.start);
  const endMs = parseSrtTimestampMs(card.dataset?.end);
  if (startMs === null || endMs === null || endMs <= startMs) return '';
  const padStart = Math.max(0, startMs - 500);
  const padEnd = Math.min(padStart + 30000, Math.max(padStart + 1000, endMs + 500));
  return `/api/jobs/${encodeURIComponent(job.id)}/media-clip?start_ms=${padStart}&end_ms=${padEnd}`;
}

function clearRiskClipPrefetch(keepJobId = '') {
  const keepPrefix = keepJobId ? `/api/jobs/${encodeURIComponent(keepJobId)}/media-clip?` : '';
  for (const [path, entry] of [...riskClipPrefetchCache.entries()]) {
    if (keepPrefix && path.startsWith(keepPrefix)) continue;
    entry.controller?.abort();
    riskClipPrefetchCache.delete(path);
  }
}

function prefetchRiskClipCard(card) {
  if (!card || localSessionExpired || typeof fetchMediaClip !== 'function') return;
  if (!card.querySelector?.('.risk-clip-slot')) return;
  const path = riskClipPath(card);
  if (!path || riskClipPrefetchCache.has(path)) return;
  while (riskClipPrefetchCache.size >= RISK_CLIP_PREFETCH_MAX) {
    const oldestKey = riskClipPrefetchCache.keys().next().value;
    const oldest = riskClipPrefetchCache.get(oldestKey);
    oldest?.controller?.abort();
    riskClipPrefetchCache.delete(oldestKey);
  }
  const controller = new AbortController();
  const entry = { controller, blob: null, promise: null };
  entry.promise = fetchMediaClip(path, { signal: controller.signal }).then(blob => {
    if (riskClipPrefetchCache.get(path) === entry) entry.blob = blob;
    return blob;
  }).catch(() => {
    if (riskClipPrefetchCache.get(path) === entry) riskClipPrefetchCache.delete(path);
    return null;
  });
  riskClipPrefetchCache.set(path, entry);
}

function prefetchRiskClipAround(card) {
  if (!card || localSessionExpired || !selectedJob) return;
  if (!(selectedJob.artifacts?.video || selectedJob.artifacts?.prepared_video)) return;
  const surface = card.closest?.('.risk-list');
  const cards = surface ? [...surface.querySelectorAll('.risk')] : [card];
  const idx = cards.indexOf(card);
  prefetchRiskClipCard(card);
  if (idx >= 0 && idx + 1 < cards.length) prefetchRiskClipCard(cards[idx + 1]);
}

function syncRiskClipSubtitleOverlay(card) {
  const overlay = card?.querySelector?.('.risk-clip-subtitle');
  if (!overlay) return;
  const text = String(card.querySelector?.('textarea')?.value || '').trim();
  overlay.textContent = text;
  overlay.hidden = !text;
}

function releaseRiskClip(card) {
  const entry = riskClipResources.get(card);
  if (!entry) return;
  entry.controller?.abort();
  if (entry.url) URL.revokeObjectURL(entry.url);
  riskClipResources.delete(card);
}

function releaseAllRiskClips({ keepPrefetchJobId = '' } = {}) {
  for (const card of [...riskClipResources.keys()]) {
    const video = card.querySelector('.risk-clip-slot video');
    if (video) { try { video.pause(); } catch (_) {} video.removeAttribute('src'); video.load?.(); }
    releaseRiskClip(card);
  }
  clearRiskClipPrefetch(keepPrefetchJobId);
}

async function playRiskClip(card) {
  if (!selectedJob || !card) return;
  const slot = card.querySelector('.risk-clip-slot');
  const button = card.querySelector('[data-preview-clip="1"]');
  if (!slot) {
    showToast('当前任务没有本地源视频，无法预览片段', 'error');
    return;
  }
  const existingVideo = slot.querySelector('video');
  if (existingVideo && !slot.hidden) {
    if (!existingVideo.paused) {
      existingVideo.pause();
    } else {
      document.querySelectorAll('.risk-clip-slot video').forEach(v => { if (v !== existingVideo) v.pause(); });
      existingVideo.playbackRate = riskClipPlaybackRate;
      existingVideo.loop = riskClipLoop;
      existingVideo.currentTime = 0;
      existingVideo.play?.().catch(() => {});
    }
    return;
  }
  const path = riskClipPath(card);
  if (!path) {
    showToast('当前字幕时间轴无效，无法预览片段', 'error');
    return;
  }
  document.querySelectorAll('.risk-clip-slot video').forEach(v => { try { v.pause(); } catch (_) {} });
  releaseRiskClip(card);
  const controller = new AbortController();
  const state = { controller, url: '' };
  riskClipResources.set(card, state);
  const originalLabel = button ? button.textContent : '';
  const prefetched = riskClipPrefetchCache.get(path);
  const needWait = !(prefetched && prefetched.blob);
  if (button && needWait) { button.disabled = true; button.textContent = '加载片段…'; }
  try {
    let blob = prefetched?.blob || null;
    if (!blob && prefetched?.promise) {
      blob = await prefetched.promise;
    }
    if (!blob) {
      blob = await fetchMediaClip(path, { signal: controller.signal });
      if (riskClipPrefetchCache.size >= RISK_CLIP_PREFETCH_MAX) {
        const oldestKey = riskClipPrefetchCache.keys().next().value;
        riskClipPrefetchCache.get(oldestKey)?.controller?.abort();
        riskClipPrefetchCache.delete(oldestKey);
      }
      riskClipPrefetchCache.set(path, { controller: null, blob, promise: Promise.resolve(blob) });
    }
    if (riskClipResources.get(card) !== state || !card.isConnected) return;
    state.url = URL.createObjectURL(blob);
    const isSlow = riskClipPlaybackRate < 1;
    slot.innerHTML = `<div class="risk-clip-player">
      <div class="risk-clip-stage">
        <video controls autoplay playsinline preload="auto"></video>
        <div class="risk-clip-subtitle" aria-live="off"></div>
      </div>
      <div class="risk-clip-controls">
        <button type="button" class="risk-clip-toggle${isSlow ? ' is-active' : ''}" data-clip-speed="1" aria-pressed="${isSlow ? 'true' : 'false'}" title="切换 0.75× 慢速听辨">0.75× 慢速</button>
        <button type="button" class="risk-clip-toggle${riskClipLoop ? ' is-active' : ''}" data-clip-loop="1" aria-pressed="${riskClipLoop ? 'true' : 'false'}" title="单句循环播放">循环</button>
        <button type="button" class="risk-clip-close" aria-label="关闭预览" title="关闭预览">×</button>
      </div>
    </div>`;
    const video = slot.querySelector('video');
    video.loop = riskClipLoop;
    video.playbackRate = riskClipPlaybackRate;
    video.addEventListener?.('loadedmetadata', () => {
      video.playbackRate = riskClipPlaybackRate;
      video.loop = riskClipLoop;
    });
    video.src = state.url;
    syncRiskClipSubtitleOverlay(card);
    slot.hidden = false;
    const speedBtn = slot.querySelector('[data-clip-speed="1"]');
    const loopBtn = slot.querySelector('[data-clip-loop="1"]');
    speedBtn.onclick = () => {
      riskClipPlaybackRate = riskClipPlaybackRate < 1 ? 1 : 0.75;
      const slowNow = riskClipPlaybackRate < 1;
      video.playbackRate = riskClipPlaybackRate;
      speedBtn.classList.toggle('is-active', slowNow);
      speedBtn.setAttribute('aria-pressed', slowNow ? 'true' : 'false');
    };
    loopBtn.onclick = () => {
      riskClipLoop = !riskClipLoop;
      video.loop = riskClipLoop;
      loopBtn.classList.toggle('is-active', riskClipLoop);
      loopBtn.setAttribute('aria-pressed', riskClipLoop ? 'true' : 'false');
    };
    slot.querySelector('.risk-clip-close').onclick = () => {
      try { video.pause(); } catch (_) {}
      video.removeAttribute('src');
      video.load?.();
      slot.hidden = true;
      slot.innerHTML = '';
      releaseRiskClip(card);
    };
    prefetchRiskClipAround(card);
  } catch (error) {
    if (error?.name !== 'AbortError') showToast(error.message || '片段预览加载失败', 'error');
    releaseRiskClip(card);
  } finally {
    if (button && card.isConnected) {
      button.disabled = false;
      button.textContent = originalLabel || '▶ 听原声';
    }
  }
}

function renderRiskCardMarkup(item, idPrefix = 'risk') {
  const hasSourceVideo = Boolean(selectedJob?.artifacts?.video || selectedJob?.artifacts?.prepared_video);
  const stateLabel = RISK_STATE_LABELS[item.state] || item.state;
  const reasons = (item.reasons || []).map(riskReasonLabel).join('、') || '需人工确认';
  const hasRound2 = Boolean(item.round2_text && String(item.round2_text).trim());
  const canGenerateRound2 = !hasRound2 && item.review_route !== 'source_evidence_needed' &&
    (item.automatic_state === 'on_demand' || item.review_route === 'diagnostic_only');
  const hasTranslated = Boolean(item.translated && String(item.translated).trim());
  const sourceLanguage = item.source_language || selectedJob?.options?.source_language || 'en';
  const sourceLabel = sourceLanguageLabel(sourceLanguage);
  const primaryEvidence = item.primary_evidence ?? item.capcut_en ?? '';
  const secondaryEvidence = item.secondary_evidence ?? item.whisper_en ?? '';
  const hasCapcut = Boolean(String(primaryEvidence).trim());
  const hasWhisper = Boolean(String(secondaryEvidence).trim());
  const initialText = item.manual_text || (hasTranslated ? item.translated : (hasRound2 ? item.round2_text : ''));
  const evidenceParts = [];
  const canonicalSource = String(item.source_text ?? item.english ?? '');
  if (item.application_policy) {
    const policyMessage = item.review_route === 'source_evidence_needed'
      ? '原文依据不足，先确认原文；重复二审不能补出缺失的事实。'
      : item.accepted && item.decision_origin === 'deterministic_evidence'
      ? '已按逐字证据修正；其余句义仍需核对。'
      : '语义改写仅供比较，未自动覆盖首轮。需要时可按需生成建议。';
    evidenceParts.push(`<div class="evidence-row"><span class="evidence-label">复核状态</span><span class="evidence-text">${escapeHtml(policyMessage)}</span></div>`);
  }
  for (const [label, neighbor] of [['前句', item.neighbor_before], ['后句', item.neighbor_after]]) {
    if (!neighbor || typeof neighbor.source_text !== 'string') continue;
    evidenceParts.push(`<div class="evidence-row"><span class="evidence-label">${label}（只读）</span><span class="evidence-text">${escapeHtml(neighbor.source_text)}<br>${escapeHtml(neighbor.round1_chinese || '')}</span></div>`);
  }
  for (const signal of (Array.isArray(item.semantic_evidence) ? item.semantic_evidence : []).slice(0, 6)) {
    if (typeof signal?.source_span !== 'string' || !signal.source_span || !canonicalSource.includes(signal.source_span)) continue;
    evidenceParts.push(`<div class="evidence-row"><span class="evidence-label">原文证据片段</span><span class="evidence-text">${escapeHtml(signal.source_span)} — ${escapeHtml(signal.explanation || '')}</span></div>`);
  }
  for (const fact of (Array.isArray(item.context_evidence?.supported) ? item.context_evidence.supported : []).slice(0, 6)) {
    if (typeof fact.source_span !== 'string' || !fact.source_span || !Number.isInteger(fact.source_id)) continue;
    evidenceParts.push(`<div class="evidence-row"><span class="evidence-label">上下文原文 [${fact.source_id}]</span><span class="evidence-text">${escapeHtml(fact.source_span)}</span></div>`);
  }
  const reviewErrors = item.round2_errors ?? item.errors;
  for (const error of (Array.isArray(reviewErrors) ? reviewErrors : []).slice(0, 8)) {
    if (typeof error?.source_span !== 'string' || !error.source_span || !canonicalSource.includes(error.source_span)) continue;
    evidenceParts.push(`<div class="evidence-row"><span class="evidence-label">复核局部修正建议</span><span class="evidence-text">${escapeHtml(error.type || '')} / ${escapeHtml(error.severity || '')}：原文 ${escapeHtml(error.source_span)}；${escapeHtml(error.translation_span || '')} → ${escapeHtml(error.replacement || '')}</span></div>`);
  }
  if (hasCapcut) evidenceParts.push(`<div class="evidence-row"><span class="evidence-label">主要${sourceLabel}证据</span><span class="evidence-text">${escapeHtml(primaryEvidence)}</span></div>`);
  if (hasWhisper) evidenceParts.push(`<div class="evidence-row"><span class="evidence-label">辅助${sourceLabel}证据</span><span class="evidence-text">${escapeHtml(secondaryEvidence)}</span></div>`);
  if (hasTranslated && hasRound2) {
    const diff = diffTokens(item.translated, item.round2_text);
    evidenceParts.push(`<div class="evidence-row evidence-zh diff-before"><span class="evidence-label">Round 1 译文</span><span class="evidence-text">${diff.left}</span></div>`);
    evidenceParts.push(`<div class="evidence-row evidence-zh diff-after"><span class="evidence-label">Round 2 建议</span><span class="evidence-text">${diff.right}</span></div>`);
  } else if (hasTranslated) {
    evidenceParts.push(`<div class="evidence-row evidence-zh"><span class="evidence-label">Round 1 译文</span><span class="evidence-text">${escapeHtml(item.translated)}</span></div>`);
  }
  if (item.local_evidence_text) evidenceParts.push(`<div class="evidence-row local-evidence"><span class="evidence-label">局部 Whisper 复核</span><span class="evidence-text">${escapeHtml(item.local_evidence_text)}</span></div>`);
  const riskId = escapeHtml(item.key).replace(/[^a-zA-Z0-9_-]/g, '-');
  const editorId = `${idPrefix}-editor-${riskId}`;
  const titleId = `${idPrefix}-title-${riskId}`;
  return `<article class="risk risk-${escapeHtml(item.state)}" data-key="${escapeHtml(item.key)}"
    data-start="${escapeHtml(item.start)}" data-end="${escapeHtml(item.end)}" tabindex="0"
    aria-labelledby="${titleId}">
    <div class="risk-head">
      <div class="risk-title"><span class="risk-id" id="${titleId}">字幕 #${escapeHtml(item.subtitle_id || '—')}</span>
        <span class="risk-time">${escapeHtml(item.start)} → ${escapeHtml(item.end)}</span></div>
      <div class="risk-meta"><span class="risk-state risk-state-${escapeHtml(item.state)}">${escapeHtml(stateLabel)}</span>
        ${item.automatic_state === 'resolved' ? '<span class="auto-result">Round 2 已生成</span>' : ''}
        ${item.auto_resolved && item.auto_resolved_reason ? `<span class="auto-triage" title="自动放行依据">${escapeHtml(TRIAGE_REASON_LABELS[item.auto_resolved_reason] || item.auto_resolved_reason)}</span>` : ''}
        ${item.spot_check ? '<span class="spot-check" title="5% 抽检样本，请人工确认">抽检样本</span>' : ''}
        <span class="risk-reasons" title="风险原因">${escapeHtml(reasons)}</span></div>
    </div>
    <div class="evidence">${evidenceParts.join('')}</div>
    <div class="risk-edit"><label class="risk-edit-label" for="${editorId}">最终中文字幕</label>
      <textarea id="${editorId}" name="manual_text" autocomplete="off" placeholder="输入修正后的中文译文…">${escapeHtml(initialText)}</textarea></div>
    <div class="memory-controls">
      <label class="memory-approval"><input type="checkbox" data-memory-approve>
        <span>批准为同游戏、同语言的相关句翻译参考</span></label>
      <label class="memory-error-label">修改类型
        <select data-memory-error-type>
          <option value="人名">人名</option><option value="术语">术语</option>
          <option value="漏译">漏译</option><option value="指代/上下文">指代/上下文</option>
          <option value="语气/表达">语气/表达</option><option value="其他" selected>其他</option>
        </select></label>
      <small>勾选后原文与改译可能随相关句发送给模型；不勾选仍保存修改记录，不用于后续翻译参考。</small>
    </div>
    <div class="risk-actions">
      <button type="button" class="fix" data-action="resolved">保存（Enter）</button>
      <button type="button" data-action="verified" title="快捷键 1">用 Round 1</button>
      ${hasRound2 ? '<button type="button" data-action="resolved" data-use-round2="1" title="快捷键 2">用 Round 2</button>' : ''}
      ${hasSourceVideo ? '<button type="button" class="clip-preview-btn" data-preview-clip="1" title="快捷键 P">▶ 听原声</button>' : ''}
      ${canGenerateRound2 ? '<button type="button" data-generate-round2="1">生成 Round 2 建议</button>' : ''}
    </div>${hasSourceVideo ? '<div class="risk-clip-slot" hidden></div>' : ''}<p class="risk-note" aria-live="polite"></p></article>`;
}

function bindRiskCards(target) {
  target.querySelectorAll('.risk').forEach(card => {
    card.addEventListener('click', () => setActiveRisk(card));
    card.addEventListener('keydown', event => {
      if (event.target !== card) return;
      if (event.key === 'Enter' || event.key === ' ') {
        event.preventDefault();
        setActiveRisk(card);
        card.querySelector('textarea')?.focus();
        return;
      }
      if (!['ArrowDown', 'ArrowUp'].includes(event.key)) return;
      event.preventDefault();
      const cards = [...target.querySelectorAll('.risk')];
      const index = cards.indexOf(card);
      const next = cards[index + (event.key === 'ArrowDown' ? 1 : -1)];
      if (!next) return;
      setActiveRisk(next);
      next.focus();
    });
    card.querySelector('textarea')?.addEventListener('input', () => {
      setActiveRisk(card);
      riskDirty = true;
      syncRiskClipSubtitleOverlay(card);
    });
    card.querySelectorAll('[data-memory-approve], [data-memory-error-type]').forEach(control => {
      control.addEventListener('change', () => {
        setActiveRisk(card);
        riskDirty = true;
      });
    });
  });
  target.querySelectorAll('.risk-actions button').forEach(button => {
    button.onclick = async () => {
      const card = button.closest('.risk');
      setActiveRisk(card);
      const item = allRiskItems.find(entry => entry.key === card.dataset.key)
        || riskItems.find(entry => entry.key === card.dataset.key);
      if (!item) return;
      if (button.dataset.previewClip === '1') {
        await playRiskClip(card);
        return;
      }
      if (button.dataset.generateRound2 === '1') {
        if (globalThis.Studio?.busy()) return showToast('请先等待单句放行完成', 'warning');
        const payload = new FormData();
        try {
          await api(`/api/jobs/${selectedJob.id}/risks/${encodeURIComponent(item.key)}/round2`, { method: 'POST', body: payload });
          showToast('Round 2 建议已生成');
          await loadRisks({ preservePage: true });
        } catch (error) { showToast(error.message, 'error'); }
        return;
      }
      await saveRiskCard(card, button.dataset.action, button.dataset.useRound2 === '1');
    };
  });
  globalThis.Studio?.decorate(target);
  const surfaceKey = target.matches('[data-detail-risk-list]') ? 'detail' : 'review';
  const activeKey = activeRiskKeys[surfaceKey];
  const active = activeKey && target.querySelector(`.risk[data-key="${CSS.escape(activeKey)}"]`);
  setActiveRisk((active && !active.hidden) ? active : target.querySelector('.risk:not([hidden])'));
}

function renderRiskPage() {
  releaseAllRiskClips({ keepPrefetchJobId: selectedJob?.id || '' });
  renderReviewDelivery();
  const target = $('#risk-list');
  const pageCount = Math.max(1, Math.ceil(riskItems.length / RISK_PAGE_SIZE));
  riskPage = Math.min(Math.max(1, riskPage), pageCount);
  const startIndex = (riskPage - 1) * RISK_PAGE_SIZE;
  const visible = riskItems.slice(startIndex, startIndex + RISK_PAGE_SIZE);
  const filter = $('#risk-filter').value;
  $('#bulk-recommended').disabled = !riskItems.length;
  $('#bulk-verify').disabled = !riskItems.length;
  updateBulkReplacePreview();
  if (!visible.length) {
    const query = String($('#risk-search')?.value || '').trim();
    if (query) {
      target.innerHTML = `<div class="empty"><span class="empty-mark" aria-hidden="true">⌕</span>
        <b>没有匹配“${escapeHtml(query)}”的风险项</b>
        <small>清空搜索关键词或切换其他风险状态查看</small></div>`;
    } else {
      target.innerHTML = `<div class="empty"><span class="empty-mark" aria-hidden="true">✓</span>
        <b>${filter === 'unresolved' ? '没有待处理风险' : '没有符合筛选条件的风险项'}</b>
        <small>${filter === 'unresolved' ? '可以下载已审校中文字幕' : '尝试切换其他状态'}</small></div>`;
    }
    $('#risk-pagination').hidden = true;
    return;
  }
  target.innerHTML = visible.map(item => renderRiskCardMarkup(item, 'risk')).join('');
  $('#risk-page-status').textContent = `${riskPage} / ${pageCount} 页 · 共 ${riskItems.length} 条`;
  $('#risk-prev').disabled = riskPage <= 1;
  $('#risk-next').disabled = riskPage >= pageCount;
  $('#risk-pagination').hidden = pageCount <= 1;
  syncUrl({
    riskFilter: $('#risk-filter')?.value || 'unresolved',
    page: riskPage,
  });
  bindRiskCards(target);
}

function reviewableJobs() {
  const jobs = allJobs.filter(job => job.status === 'completed' && !job.options?.dry_run);
  if (selectedJob?.status === 'completed' && !selectedJob.options?.dry_run
      && !jobs.some(job => job.id === selectedJob.id)) {
    jobs.unshift(selectedJob);
  }
  return jobs.sort((left, right) => String(right.completed_at || right.updated_at || '')
    .localeCompare(String(left.completed_at || left.updated_at || '')));
}

function renderReviewTaskContext() {
  const select = $('#review-task-select');
  const title = $('#review-task-title');
  const meta = $('#review-task-meta');
  const cover = $('#review-task-cover');
  if (!select || !title || !meta || !cover) return;

  const jobs = reviewableJobs();
  const current = selectedJob?.status === 'completed' && !selectedJob.options?.dry_run
    ? selectedJob
    : null;
  const options = jobs.map(job => `<option value="${escapeHtml(job.id)}">${escapeHtml(jobTitle(job))} · ${escapeHtml(formatDate(job.completed_at || job.updated_at))}</option>`).join('');
  select.disabled = jobs.length === 0;
  select.innerHTML = current
    ? options
    : `<option value="" selected disabled>${jobs.length ? '选择已完成任务…' : '暂无可审校的已完成任务'}</option>${options}`;
  if (current) select.value = current.id;

  const thumbnail = current?.artifacts?.thumbnail
    ? `/api/jobs/${current.id}/artifacts/thumbnail`
    : '';
  if (thumbnail) {
    if (cover.querySelector('img')?.dataset.thumbnail !== thumbnail) {
      cover.querySelectorAll('img').forEach(releaseThumbnail);
      const image = document.createElement('img');
      image.dataset.thumbnail = thumbnail;
      image.alt = '';
      image.width = 80;
      image.height = 45;
      cover.replaceChildren(image);
    }
    cover.classList.add('has-cover');
    hydrateThumbnails(cover);
  } else {
    cover.querySelectorAll('img').forEach(releaseThumbnail);
    cover.textContent = '审';
    cover.classList.remove('has-cover');
  }

  if (!current) {
    title.textContent = jobs.length ? '选择一个已完成任务开始审校' : '还没有可审校的已完成任务';
    meta.textContent = jobs.length
      ? '可直接在这里选择任务，不必返回工作台'
      : '完成翻译与风险分析后，任务会出现在这里';
    return;
  }
  const unresolved = unresolvedReviewRequiredCount(current);
  title.textContent = jobTitle(current);
  meta.textContent = `${current.metadata?.channel || '本地字幕任务'} · 完成于 ${formatDate(current.completed_at || current.updated_at)} · ${unresolved ? `还剩 ${metricNumber(unresolved)} 条必审项` : '必审风险已清零'}`;
}

async function loadRisks({ preservePage = false } = {}) {
  const requestVersion = ++risksRequestVersion;
  const target = $('#risk-list');
  if (!selectedJob) {
    allRiskItems = [];
    riskItems = [];
    risksLoadedJobId = '';
    if ($('#risk-search')) $('#risk-search').value = '';
    resetBulkReplaceControls();
    updateBulkReplacePreview();
    renderReviewDelivery();
    renderReviewTaskContext();
    $('#risk-summary').innerHTML = '';
    $('#risk-nav-count').hidden = true;
    $('#risk-pagination').hidden = true;
    target.innerHTML = '<div class="empty">选择一个已完成任务后，风险队列会显示在这里</div>';
    return;
  }
  const requestedJobId = selectedJob.id;
  if (risksLoadedJobId && risksLoadedJobId !== requestedJobId) {
    if ($('#risk-search')) $('#risk-search').value = '';
    resetBulkReplaceControls();
  }
  target.setAttribute('aria-busy', 'true');
  if (!allRiskItems.length) {
    target.innerHTML = `<div class="loading-state" role="status">
      <span class="loading-orbit" aria-hidden="true"></span>
      <b>正在读取审校队列…</b><small>风险快照与人工状态会分别加载</small>
    </div>`;
  }
  try {
    let risks = await api(`/api/jobs/${selectedJob.id}/risks`);
    if (requestVersion !== risksRequestVersion || selectedJob?.id !== requestedJobId) return;
    allRiskItems = risks;
    risksLoadedJobId = requestedJobId;
    const unresolvedRequired = risks.filter(item =>
      item.review_required && ['pending', 'review', 'failed'].includes(item.state)
    ).length;
    const reviewCountChanged = selectedJob?.id === requestedJobId
      && selectedJob._unresolvedReviewRequired !== unresolvedRequired;
    if (selectedJob?.id === requestedJobId) {
      selectedJob._unresolvedReviewRequired = unresolvedRequired;
      selectedJob.review_pending_count = unresolvedRequired;
    }
    renderReviewTaskContext();
    const automatic = risks.filter(item => item.state === 'auto_resolved').length;
    const advisory = risks.filter(item => item.state === 'advisory').length;
    const humanDone = risks.filter(item =>
      ['resolved', 'verified'].includes(item.state)
    ).length;
    $('#risk-summary').innerHTML = `
      <div class="${unresolvedRequired ? 'attention' : 'clear'}"><span>需核对信号</span><b>${metricNumber(unresolvedRequired)}</b></div>
      <div><span>已自动处理</span><b>${metricNumber(automatic)}</b></div>
      <div><span>仅供参考（不阻塞）</span><b>${metricNumber(advisory)}</b></div>
      <div><span>已确认或保存</span><b>${metricNumber(humanDone)}</b></div>`;
    const navCount = $('#risk-nav-count');
    navCount.textContent = metricNumber(unresolvedRequired);
    navCount.hidden = unresolvedRequired === 0;
    const deliveryRisk = $('#delivery-risk-status');
    if (deliveryRisk) {
      deliveryRisk.className = unresolvedRequired ? 'wait' : 'pass';
      deliveryRisk.innerHTML = `<span aria-hidden="true">${unresolvedRequired ? '!' : '✓'}</span>${unresolvedRequired ? `还有 ${metricNumber(unresolvedRequired)} 条必须确认` : '必须处理的风险已经清零'}`;
    }
    if (reviewCountChanged && selectedJob?.status === 'completed') renderDetail();
    /* FE-P0-02：唯一筛选实现，详情 Risk 与 Review 视图共用 */
    riskItems = applyRiskFilter(risks);
    if (!preservePage) riskPage = 1;
    renderRiskPage();
    renderDetailRiskTab();
    globalThis.Studio?.loaded(requestedJobId);
    syncUrl({
      riskFilter: $('#risk-filter')?.value || 'unresolved',
      page: riskPage,
    });
  } catch (error) {
    if (requestVersion !== risksRequestVersion) return;
    allRiskItems = [];
    riskItems = [];
    risksLoadedJobId = '';
    target.innerHTML = `<div class="empty error-state">
      <span class="empty-mark" aria-hidden="true">!</span>
      <b>审校队列读取失败</b><small>${escapeHtml(error.message)}</small>
      <button type="button" data-retry="risks">重新读取审校队列</button>
    </div>`;
    renderDetailRiskTab({ error: error.message });
    globalThis.Studio?.sync();
  } finally {
    if (requestVersion === risksRequestVersion) target.removeAttribute('aria-busy');
  }
}

$('#risk-list')?.addEventListener('click', event => {
  if (event.target.closest('[data-retry="risks"]')) {
    loadRisks({ preservePage: true });
  }
});

/* ---- 表单：从 URL 创建 ---- */

function syncYoutubeAuth() {
  const selector = $('#youtube-auth');
  const row = $('#youtube-cookie-paste-row');
  const text = $('#youtube-cookies-text');
  if (!selector || !row || !text) return;
  if (!['none', 'chrome', 'file'].includes(selector.value)) selector.value = 'none';
  const usesPastedText = selector.value === 'file';
  row.hidden = !usesPastedText;
  text.required = usesPastedText;
  if (!usesPastedText) text.value = '';
}

async function pasteInitialYoutubeCookies() {
  const textarea = $('#youtube-cookies-text');
  const note = $('#url-note');
  if (!textarea) return;
  try {
    const content = await navigator.clipboard.readText();
    if (!content.trim()) throw new Error('剪贴板里没有文本');
    textarea.value = content;
    textarea.focus();
    if (note) note.textContent = `已从剪贴板读取 ${content.length} 个字符；创建任务前不会发送。`;
  } catch (_) {
    textarea.focus();
    if (note) note.textContent = '浏览器没有允许读取剪贴板，请在文本框内按 Ctrl + V。';
  }
}

$('#youtube-auth').addEventListener('change', () => {
  syncYoutubeAuth();
  saveFormMemory($('#url-form'));
});
$('#paste-youtube-cookies').addEventListener('click', pasteInitialYoutubeCookies);
syncYoutubeAuth();

function sourceLanguageLabel(value) {
  if (value === 'ja') return '日语';
  if (value === 'ko') return '韩语';
  return '英语';
}

function syncSourceLanguageCopy(form) {
  const language = form.querySelector('[name="source_language"]')?.value || 'en';
  const label = sourceLanguageLabel(language);
  const primary = form.querySelector('#capcut-upload');
  const secondary = form.querySelector('#whisper-upload');
  if (primary?.previousElementSibling?.tagName === 'LABEL') {
    primary.previousElementSibling.textContent = `${label}主字幕`;
  }
  if (secondary?.previousElementSibling?.tagName === 'LABEL') {
    secondary.previousElementSibling.textContent = `${label}辅助字幕`;
  }
}

document.querySelectorAll('[data-language-controls] select[name="source_language"]').forEach(select => {
  select.addEventListener('change', event => {
    syncSourceLanguageCopy(event.currentTarget.form);
    saveFormMemory(event.currentTarget.form);
  });
});
syncSourceLanguageCopy($('#job-form'));

$('#url-form').addEventListener('submit', async event => {
  event.preventDefault();
  const submit = event.submitter;
  setBusy(submit, true, '正在创建下载任务…');
  const note = $('#url-note');
  note.textContent = '正在创建下载任务…';
  const enteredKey = String(event.target.elements.api_key?.value || '').trim();
  if (!userSettings.api_key_configured && !enteredKey) {
    note.textContent = '请先输入并安全保存 API Key';
    event.target.elements.api_key?.focus();
    setBusy(submit, false);
    return;
  }
  let form;
  try {
    const rangeTime = value => {
      const text = String(value || '').trim();
      if (!text) return null;
      const match = /^(?:(\d{1,2}):)?(\d{1,2}):(\d{2})(?:\.(\d{1,3}))?$/.exec(text);
      if (!match || Number(match[3]) >= 60 || (match[1] !== undefined && Number(match[2]) >= 60)) throw new Error('起止时间请填写 HH:MM:SS 或 MM:SS');
      return ((Number(match[1] || 0) * 60 + Number(match[2])) * 60 + Number(match[3])) * 1000 + Number((match[4] || '').padEnd(3, '0'));
    };
    const startMs = rangeTime(event.target.elements.clip_start.value) || 0;
    const endMs = rangeTime(event.target.elements.clip_end.value);
    if (endMs !== null && endMs <= startMs) throw new Error('结束时间须大于开始时间');
    await persistUserSettingsForm(event.target);
    form = new FormData(event.target);
    form.delete("api_key");
    const rawContext = String(form.get("video_context") || "").trim();
    if (rawContext) form.set("video_context", rawContext);
    else form.delete("video_context");
    const rawGlossary = String(form.get("job_glossary_input") || "");
    form.delete("job_glossary_input");
    const parsedOverrides = globalThis.Studio?.parseTermOverrides?.(rawGlossary);
    if (parsedOverrides) form.set("job_glossary_overrides", JSON.stringify(parsedOverrides));
    else form.delete("job_glossary_overrides");
    ["download_video", "download_subtitles", "download_thumbnail", "local_whisper", "burn_after_translation", "segment_pipeline", "hardware_decode"].forEach(key => {
      if (!form.has(key)) form.set(key, "false");
    });
    saveFormMemory(event.target);
    const job = await api("/api/jobs/from-url", { method: "POST", body: form });
    note.textContent = '';
    if (event.target.elements.video_context) event.target.elements.video_context.value = '';
    if (event.target.elements.job_glossary_input) event.target.elements.job_glossary_input.value = '';
    closeNewTaskDialog();
    await loadJobs();
    await selectJob(job.id);
    showToast('下载任务已创建');
  } catch (error) {
    note.textContent = error.message.replace(/^"|"$/g, '');
    showToast(note.textContent, 'error');
  } finally {
    form?.delete('youtube_cookies_text');
    const cookieText = event.target.querySelector('[name="youtube_cookies_text"]');
    if (cookieText) cookieText.value = '';
    setBusy(submit, false);
  }
});

/* ---- 表单：直接上传 SRT ---- */

$('#job-form').addEventListener('submit', async event => {
  event.preventDefault();
  const submit = event.submitter;
  setBusy(submit, true, '正在上传素材…');
  const note = $('#form-note');
  note.textContent = '正在上传并创建任务…';
  const form = new FormData(event.target);
  try {
    const rawContext = String(form.get("video_context") || "").trim();
    if (rawContext) form.set("video_context", rawContext);
    else form.delete("video_context");
    const rawGlossary = String(form.get("job_glossary_input") || "");
    form.delete("job_glossary_input");
    const parsedOverrides = globalThis.Studio?.parseTermOverrides?.(rawGlossary);
    if (parsedOverrides) form.set("job_glossary_overrides", JSON.stringify(parsedOverrides));
    else form.delete("job_glossary_overrides");
    saveFormMemory(event.target);
    const job = await api('/api/jobs', { method: 'POST', body: form });
    note.textContent = '';
    if (event.target.elements.video_context) event.target.elements.video_context.value = '';
    if (event.target.elements.job_glossary_input) event.target.elements.job_glossary_input.value = '';
    closeNewTaskDialog();
    await loadJobs();
    await selectJob(job.id);
    showToast('素材已上传，可以配置翻译');
  } catch (error) {
    note.textContent = error.message.replace(/^"|"$/g, '');
    showToast(note.textContent, 'error');
  } finally { setBusy(submit, false); }
});

/* ---- 上传剪映字幕 ---- */

async function openCapcutApp(event) {
  const button = event.currentTarget;
  const note = document.querySelector('.capcut-launch-note');
  setBusy(button, true, '正在打开…');
  if (note) note.textContent = '';
  try {
    await api('/api/apps/capcut/open', { method: 'POST' });
    if (note) note.textContent = '已发送启动请求；如果剪映已在运行，窗口可能直接切到前台';
    showToast('正在打开剪映');
  } catch (error) {
    if (note) note.textContent = error.message;
    showToast(error.message, 'error');
  } finally {
    setBusy(button, false);
  }
}

async function continueWithAutomaticSource(event) {
  const button = event.currentTarget;
  const jobId = button.dataset.job;
  setBusy(button, true, "正在准备自动字幕…");
  try {
    await api(`/api/jobs/${jobId}/continue-with-automatic-source`, { method: "POST" });
    await selectJob(jobId);
    showToast("已使用自动字幕，可以开始翻译");
  } catch (error) {
    showToast(error.message, "error");
  } finally {
    setBusy(button, false);
  }
}

async function uploadCapcut(event) {
  event.preventDefault();
  const form = event.currentTarget;
  const submit = event.submitter;
  setBusy(submit, true, '正在解析字幕…');
  const note = form.querySelector('.form-note');
  try {
    await api(`/api/jobs/${selectedJob.id}/capcut`, { method: 'POST', body: new FormData(form) });
    selectedJob = await api(`/api/jobs/${selectedJob.id}`);
    renderDetail();
    loadJobs();
    showToast('剪映字幕已上传，可以开始翻译');
  } catch (error) {
    if (note) note.textContent = error.message;
    showToast(error.message, 'error');
  } finally { setBusy(submit, false); }
}

/* ---- 开始翻译 ---- */

async function startTranslation() {
  const jobId = selectedJob?.id;
  if (!jobId) return;
  const settings = collectTranslationSettings();
  if (!settings) return;
  const note = $('#translate-note');
  const button = document.querySelector('.start-translation');
  setBusy(button, true, '正在启动翻译…');
  try {
    await api(`/api/jobs/${jobId}/start`, { method: 'POST', body: settings.payload });
    await selectJob(jobId);
    showToast('翻译已开始，页面会实时更新进度');
  } catch (error) {
    if (note) note.textContent = error.message;
    showToast(error.message, 'error');
  } finally { setBusy(button, false); }
}

async function requestBurnedVideo(event) {
  const jobId = event?.currentTarget?.dataset.job;
  if (!jobId || deliveryRequests.has(jobId)) return;
  const job = selectedJob?.id === jobId ? selectedJob : allJobs.find(item => item.id === jobId);
  if (job?.exports?.burned_video?.status === 'completed'
      && job.artifacts?.['final.zh.burned.mp4'] && job.burned_video_current !== false) return;
  deliveryRequests.add(jobId);
  const button = event?.currentTarget;
  setBusy(button, true, '正在排队…');
  try {
    const updated = await api(`/api/jobs/${jobId}/exports/burned-video`, { method: 'POST' });
    if (selectedJob?.id === jobId) { selectedJob = updated; renderDetail(); }
    loadJobs();
    showToast('交付文件已排队');
  } catch (error) {
    const note = $('#job-action-note');
    if (note) note.textContent = error.message;
    showToast(error.message, 'error');
  } finally {
    deliveryRequests.delete(jobId);
    setBusy(button, false);
    renderReviewDelivery();
  }
}

async function cancelBurnedVideo(event) {
  const jobId = event?.currentTarget?.dataset.job;
  if (!jobId) return;
  const button = event?.currentTarget;
  setBusy(button, true, '正在取消…');
  try {
    const updated = await api(`/api/jobs/${jobId}/exports/burned-video/cancel`, { method: 'POST' });
    if (selectedJob?.id === jobId) { selectedJob = updated; renderDetail(); }
    loadJobs();
    showToast('已取消生成带字幕视频');
  } catch (error) {
    const note = $('#job-action-note');
    if (note) note.textContent = error.message;
    showToast(error.message, 'error');
  } finally {
    setBusy(button, false);
  }
}

/* ---- 停止与暂停任务 ---- */

async function cancelJob() {
  const jobId = selectedJob?.id;
  if (!jobId) return;
  try {
    await api(`/api/jobs/${jobId}/cancel`, { method: 'POST' });
    stopStream();
    selectedJob = await api(`/api/jobs/${jobId}`);
    renderDetail();
    loadJobs();
    showToast('任务已停止，已有文件已保留');
  } catch (error) {
    const note = $('#job-action-note') || $('#translate-note') || $('#capcut-note');
    if (note) note.textContent = error.message;
    showToast(error.message, 'error');
  }
}

async function pauseJob() {
  const jobId = selectedJob?.id;
  if (!jobId) return;
  try {
    await api(`/api/jobs/${jobId}/pause`, { method: 'POST' });
    stopStream();
    selectedJob = await api(`/api/jobs/${jobId}`);
    renderDetail();
    loadJobs();
    showToast('任务已暂停，已有进度已保留');
  } catch (error) {
    const note = $('#job-action-note') || $('#translate-note') || $('#capcut-note');
    if (note) note.textContent = error.message;
    showToast(error.message, 'error');
  }
}

async function resumeJob() {
  const jobId = selectedJob?.id;
  if (!jobId) return;
  try {
    await api(`/api/jobs/${jobId}/resume`, { method: 'POST' });
    await selectJob(jobId);
    showToast('任务已继续');
  } catch (error) {
    const note = $('#job-action-note') || $('#translate-note') || $('#capcut-note');
    if (note) note.textContent = error.message;
    showToast(error.message, 'error');
  }
}

async function forceResetJob() {
  if (!await confirmAction({
    title: '强制停止卡住的任务？',
    message: '这会中断当前后台进程并把任务标记为失败，已写入的阶段产物仍会保留。',
    confirmLabel: '强制停止',
    danger: true,
  })) return;
  try {
    stopStream();
    await api(`/api/jobs/${selectedJob.id}/force-reset`, { method: 'POST' });
    selectedJob = await api(`/api/jobs/${selectedJob.id}`);
    renderDetail();
    loadJobs();
    showToast('任务已强制停止，可以从失败批次重试');
  } catch (error) {
    const note = $('#job-action-note') || $('#translate-note') || $('#capcut-note');
    if (note) note.textContent = error.message;
    showToast(error.message, 'error');
  }
}

/* ---- 删除任务 ---- */

async function deleteJob() {
  if (!await confirmAction({
    title: '删除任务目录？',
    message: '将删除本任务目录中的视频、字幕、Manifest、风险记录与任务内人工修改。全局翻译记忆、其他任务快照及自行保存的备份不会清除。',
    confirmLabel: '永久删除',
    danger: true,
  })) return;
  try {
    const jobId = selectedJob.id;
    if (['queued', 'running'].includes(selectedJob.status)) {
      selectedJob = await api(`/api/jobs/${jobId}/pause`, { method: 'POST' });
      stopStream();
      renderDetail();
      loadJobs();
    }
    await api(`/api/jobs/${jobId}`, { method: 'DELETE' });
    stopStream();
    selectionVersion += 1;
    selectedJob = null;
    syncUrl({ jobId: null });
    renderDetailEmpty();
    loadJobs();
    showToast('任务及其文件已删除');
  } catch (error) {
    const note = $('#job-action-note') || $('#translate-note') || $('#capcut-note');
    if (note) note.textContent = error.message;
    showToast(error.message, 'error');
  }
}

function syncRetryYoutubeAuth(event) {
  const form = event?.target?.closest('form') || document.querySelector('.youtube-recovery-form');
  if (!form) return;
  const selector = form.querySelector('[name="youtube_auth"]');
  const row = form.querySelector('.retry-cookie-paste-row');
  const text = form.querySelector('[name="youtube_cookies_text"]');
  if (!selector || !row || !text) return;
  const usesPastedText = selector.value === 'file';
  row.hidden = !usesPastedText;
  text.required = usesPastedText;
  if (!usesPastedText) text.value = '';
}

async function pasteYoutubeCookies(event) {
  const form = event.currentTarget.closest('form');
  const textarea = form?.querySelector('[name="youtube_cookies_text"]');
  const note = form?.querySelector('.youtube-recovery-note');
  if (!textarea) return;
  try {
    const content = await navigator.clipboard.readText();
    if (!content.trim()) throw new Error('剪贴板里没有文本');
    textarea.value = content;
    textarea.focus();
    if (note) note.textContent = `已从剪贴板读取 ${content.length} 个字符；提交前不会发送。`;
  } catch (_) {
    textarea.focus();
    if (note) note.textContent = '浏览器没有允许读取剪贴板，请在文本框内按 Ctrl + V。';
  }
}

function openYoutubeRecovery(event) {
  const panel = document.querySelector('.youtube-recovery');
  if (!panel) return;
  const opening = panel.hidden;
  panel.hidden = !opening;
  event.currentTarget.setAttribute('aria-expanded', String(opening));
  if (opening) {
    syncRetryYoutubeAuth();
    panel.scrollIntoView({ behavior: 'smooth', block: 'center' });
    panel.querySelector('select')?.focus();
  }
}

async function retryDownloadWithAuth(event) {
  event.preventDefault();
  const form = event.currentTarget;
  const jobId = form.dataset.job;
  const note = form.querySelector('.youtube-recovery-note');
  const button = form.querySelector('.retry-auth-submit');
  const payload = new FormData(form);
  payload.set('restart', 'false');
  setBusy(button, true, '正在更新 Cookie…');
  note.textContent = '正在保存新的认证信息并重新排队…';
  try {
    const endpoint = form.dataset.recoveryTarget === 'source-video'
      ? `/api/jobs/${jobId}/exports/source-video/retry` : `/api/jobs/${jobId}/retry`;
    await api(endpoint, {
      method: 'POST',
      body: payload,
    });
    const memory = loadFormMemory();
    memory.youtube_auth = String(payload.get('youtube_auth') || 'none');
    localStorage.setItem('subtitle_console', JSON.stringify(memory));
    note.textContent = '';
    await selectJob(jobId);
    showToast('Cookie 已更新，正在重新下载');
  } catch (error) {
    note.textContent = error.message;
    showToast(error.message, 'error');
  } finally {
    payload.delete('youtube_cookies_text');
    const cookieText = form.querySelector('[name="youtube_cookies_text"]');
    if (cookieText) cookieText.value = '';
    setBusy(button, false);
  }
}

async function retryJob(e) {
  const jobId = e.target.closest('button').dataset.job;
  const restart = e.target.closest('button').dataset.restart === 'true';
  const isDownloadRetry = selectedJob?.status === 'failed'
    && selectedJob?.url
    && !selectedJob?.inputs?.capcut_en;
  const requiresFreshKey = selectedJob?.error_code === 'authentication_error';
  const settings = isDownloadRetry
    ? { payload: new FormData(), enteredKey: '', key: '' }
    : collectTranslationSettings({ requireFreshKey: requiresFreshKey });
  if (!settings) return;
  const button = e.target.closest('button');
  button.disabled = true;
  settings.payload.set('restart', String(restart));
  try {
    await api(`/api/jobs/${jobId}/retry`, {
      method: 'POST',
      body: settings.payload,
    });
    await selectJob(jobId);
    showToast(restart ? '任务已从头重新开始' : '任务已继续执行');
  } catch (error) {
    const note = $('#job-action-note') || $('#translate-note');
    if (note) note.textContent = error.message;
    showToast(error.message, 'error');
  } finally { button.disabled = false; }
}

/* ---- 术语表 ---- */

let glossaryData = [];

function glossarySourceLanguage() {
  return $('#glossary-source-language')?.value || 'en';
}

async function loadGlossary(query = '') {
  const requestVersion = ++glossaryRequestVersion;
  const target = $('#glossary-list');
  try {
    const params = new URLSearchParams();
    params.set('source_language', glossarySourceLanguage());
    params.set('target_language', 'zh-CN');
    if (query) params.set('q', query);
    const terms = await api(`/api/glossary?${params}`);
    if (requestVersion !== glossaryRequestVersion) return;
    glossaryData = terms;
    renderGlossary();
    const stats = await api('/api/glossary/stats');
    if (requestVersion !== glossaryRequestVersion) return;
    $('#glossary-stats').textContent = `共 ${stats.total} 条 · ${stats.by_game.map(g => `${g[0]}: ${g[1]}`).join(' / ')}`;
    syncUrl({ glossaryQuery: query });
  } catch (error) {
    if (requestVersion !== glossaryRequestVersion) return;
    target.innerHTML = `<div class="empty">${escapeHtml(error.message)}</div>`;
  }
}

function renderGlossary() {
  const target = $('#glossary-list');
  if (!glossaryData.length) {
    target.innerHTML = '<div class="empty">没有匹配的术语</div>';
    return;
  }
  target.innerHTML = glossaryData.map((term, i) => `
    <div class="glossary-item" data-index="${i}" data-en="${escapeHtml(term.english)}">
      <span class="g-en">${escapeHtml(term.english)}</span>
      <span class="g-zh">${escapeHtml(term.chinese)}</span>
      <span class="g-cat">${escapeHtml(term.category || '—')}</span>
      <div class="g-actions">
        <button type="button" class="edit" title="编辑 ${escapeHtml(term.english)}">编辑</button>
        <button type="button" class="del" title="删除 ${escapeHtml(term.english)}">删除</button>
      </div>
    </div>`).join('');
  target.querySelectorAll('.g-actions .edit').forEach(btn => btn.onclick = () => enterEditMode(btn.closest('.glossary-item')));
  target.querySelectorAll('.g-actions .del').forEach(btn => btn.onclick = () => deleteTerm(btn.closest('.glossary-item')));
}

function enterEditMode(item) {
  const index = parseInt(item.dataset.index);
  const term = glossaryData[index];
  item.classList.add('editing');
  item.innerHTML = `
    <input class="edit-en" value="${escapeHtml(term.english)}" name="edit_english" aria-label="英文术语" autocomplete="off" placeholder="英文术语…">
    <input class="edit-zh" value="${escapeHtml(term.chinese)}" name="edit_chinese" aria-label="中文译名" autocomplete="off" placeholder="中文译名…">
    <select class="edit-cat" name="edit_category" aria-label="术语分类" autocomplete="off">
      <option value="">无</option>
      <option value="character" ${term.category === 'character' ? 'selected' : ''}>角色</option>
      <option value="system" ${term.category === 'system' ? 'selected' : ''}>系统</option>
      <option value="currency" ${term.category === 'currency' ? 'selected' : ''}>货币</option>
      <option value="enemy" ${term.category === 'enemy' ? 'selected' : ''}>敌人</option>
      <option value="lore" ${term.category === 'lore' ? 'selected' : ''}>设定</option>
      <option value="location" ${term.category === 'location' ? 'selected' : ''}>地点</option>
      <option value="faction" ${term.category === 'faction' ? 'selected' : ''}>阵营</option>
    </select>
    <div class="g-actions">
      <button type="button" class="save">保存</button>
      <button type="button" class="cancel-edit">取消</button>
    </div>`;
  item.querySelector('.save').onclick = () => saveEdit(item, index, term);
  item.querySelector('.cancel-edit').onclick = () => renderGlossary();
}

async function saveEdit(item, index, oldTerm) {
  const en = item.querySelector('.edit-en').value.trim();
  const zh = item.querySelector('.edit-zh').value.trim();
  const cat = item.querySelector('.edit-cat').value;
  if (!en || !zh) return;
  try {
    await api(`/api/glossary/${encodeURIComponent(oldTerm.english)}`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ english: en, game: 'wuwa', chinese: zh, category: cat,
        source_language: glossarySourceLanguage(), target_language: 'zh-CN' }),
    });
    glossaryData[index] = { english: en, chinese: zh, game: 'wuwa', category: cat };
    renderGlossary();
    showToast(`已更新术语：${en}`);
  } catch (error) {
    $('#glossary-add-form').hidden = false;
    const note = $('#term-note');
    if (note) note.textContent = error.message;
    showToast(error.message, 'error');
  }
}

async function deleteTerm(item) {
  const en = item.dataset.en;
  if (!await confirmAction({
    title: '删除术语？',
    message: `“${en}”将不再注入之后创建的翻译任务。已有任务快照不受影响。`,
    confirmLabel: '删除术语',
    danger: true,
  })) return;
  try {
    await api(`/api/glossary/${encodeURIComponent(en)}?game=wuwa&source_language=${encodeURIComponent(glossarySourceLanguage())}&target_language=zh-CN`, { method: 'DELETE' });
    await loadGlossary($('#glossary-search').value);
    showToast(`已删除术语：${en}`);
  } catch (error) {
    $('#glossary-add-form').hidden = false;
    const note = $('#term-note');
    if (note) note.textContent = error.message;
    showToast(error.message, 'error');
  }
}

function bindGlossaryEvents() {
  $('#load-glossary').onclick = () => loadGlossary($('#glossary-search').value);
  $('#glossary-search').oninput = debounce(
    event => loadGlossary(event.target.value),
    260,
  );
  $('#glossary-source-language')?.addEventListener('change', () => {
    loadGlossary($('#glossary-search').value);
  });
  $('#add-term-toggle').onclick = () => {
    const form = $('#glossary-add-form');
    form.hidden = !form.hidden;
    $('#add-term-toggle').setAttribute('aria-expanded', String(!form.hidden));
    if (!form.hidden) $('#term-en').focus();
  };
  $('#term-save').onclick = async () => {
    const en = $('#term-en').value.trim();
    const zh = $('#term-zh').value.trim();
    const cat = $('#term-cat').value;
    const note = $('#term-note');
    if (!en || !zh) { note.textContent = '英文和中文都不能为空'; return; }
    $('#term-save').disabled = true;
    try {
      await api('/api/glossary', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({
        english: en, chinese: zh, game: 'wuwa', category: cat,
        source_language: glossarySourceLanguage(), target_language: 'zh-CN',
      }) });
      $('#term-en').value = '';
      $('#term-zh').value = '';
      note.textContent = `已保存: ${en} = ${zh}`;
      await loadGlossary($('#glossary-search').value);
      showToast(`已添加术语：${en}`);
    } catch (error) {
      note.textContent = error.message;
      showToast(error.message, 'error');
    } finally { $('#term-save').disabled = false; }
  };
}

/* ---- 提示词模板 ---- */

let promptOriginal = '';

function promptSourceLanguage() {
  return $('#prompt-source-language')?.value || 'en';
}

async function loadPrompt(confirmDiscard = true) {
  const editor = $('#prompt-editor');
  if (
    confirmDiscard
    && promptOriginal
    && editor.value !== promptOriginal
    && !await confirmAction({
      title: '放弃提示词修改？',
      message: '编辑器中的内容尚未保存，重新加载后无法恢复。',
      confirmLabel: '放弃并重新加载',
      danger: true,
    })
  ) return;
  try {
    const data = await api(
      `/api/prompt-template?source_language=${encodeURIComponent(promptSourceLanguage())}&target_language=zh-CN`
    );
    editor.value = data.content;
    promptOriginal = data.content;
    $('#prompt-note').textContent = `已加载 · ${data.content.length} 字符`;
  } catch (error) {
    editor.value = '';
    $('#prompt-note').textContent = error.message;
  }
}

async function savePrompt() {
  const content = $('#prompt-editor').value;
  const note = $('#prompt-note');
  $('#save-prompt').disabled = true;
  try {
    await api('/api/prompt-template', { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({
      content,
      source_language: promptSourceLanguage(),
      target_language: 'zh-CN',
    }) });
    promptOriginal = content;
    note.textContent = `已保存 · ${content.length} 字符`;
    showToast('提示词模板已保存，将用于之后开始的任务');
  } catch (error) {
    note.textContent = error.message;
    showToast(error.message, 'error');
  } finally { $('#save-prompt').disabled = false; }
}

async function renameSelectedJob() {
  if (!selectedJob) return;
  const customName = $('#task-custom-name')?.value.trim() || '';
  try {
    selectedJob = await api(`/api/jobs/${selectedJob.id}`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ custom_name: customName }),
    });
    renderDetail();
    await loadJobs();
    showToast(customName ? '任务名称已保存' : '已恢复自动任务名称');
  } catch (error) { showToast(error.message, 'error'); }
}

async function archiveSelectedJob() {
  if (!selectedJob) return;
  try {
    selectedJob = await api(`/api/jobs/${selectedJob.id}`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ archived: !selectedJob.archived }),
    });
    renderDetail();
    await loadJobs();
    showToast(selectedJob.archived ? '任务已归档' : '任务已取消归档');
  } catch (error) { showToast(error.message, 'error'); }
}

async function openJobFolder(event) {
  const jobId = event?.currentTarget?.dataset.job;
  if (!jobId) return;
  try {
    await api(`/api/jobs/${jobId}/open-folder`, { method: 'POST' });
  } catch (error) { showToast(error.message, 'error'); }
}

async function openDownloadsFolder() {
  try {
    await api('/api/downloads/open', { method: 'POST' });
  } catch (error) { showToast(error.message, 'error'); }
}

async function cleanupSelectedJob(kind) {
  if (!selectedJob) return;
  const targetId = selectedJob.id;
  try {
    const preview = await api(`/api/jobs/${targetId}/cleanup/${kind}/preview`);
    if (selectedJob?.id !== targetId) return;
    if (!preview.remove.length) { showToast('没有可清理的文件'); return; }
    const list = rows => rows.slice(0, 8).map(row => row.path).join('\n')
      + (rows.length > 8 ? `\n另有 ${rows.length - 8} 个文件` : '');
    const message = `将删除 ${preview.remove.length} 个文件，约 ${formatBytes(preview.remove_bytes)}：\n${list(preview.remove)}\n\n将保留 ${preview.keep.length} 个文件：\n${list(preview.keep)}${kind === 'technical' ? '\n\n删除技术文件后不能重新生成审校视图或按检查点恢复。' : ''}`;
    if (!await confirmAction({
      title: kind === 'video' ? '清理源媒体但保留成品？' : '清理技术文件？',
      message, confirmLabel: kind === 'video' ? '清理源媒体' : '清理文件', danger: true,
    })) return;
    const result = await api(`/api/jobs/${targetId}/cleanup/${kind}`, {
      method: 'POST', headers: {'Content-Type':'application/json'},
      body: JSON.stringify({preview_fingerprint: preview.fingerprint}),
    });
    if (selectedJob?.id === targetId) { selectedJob = result.job; renderDetail(); }
    await loadJobs();
    showToast(`已清理 ${result.removed.length} 个文件，释放约 ${formatBytes(result.removed_bytes || 0)}`);
  } catch (error) { showToast(error.message, 'error'); }
}

async function organizeSelectedJob() {
  if (!selectedJob) return;
  try {
    const result = await api(`/api/jobs/${selectedJob.id}/organize`, { method: 'POST' });
    selectedJob = result.job;
    renderDetail();
    await loadJobs();
    const moved = result.moved.length + result.moved_directories.length;
    showToast(moved ? `已整理 ${moved} 项过程文件` : '文件已经整理好了');
  } catch (error) { showToast(error.message, 'error'); }
}

function bindPromptEvents() {
  $('#load-prompt').onclick = () => loadPrompt(true);
  $('#save-prompt').onclick = savePrompt;
  $('#prompt-source-language')?.addEventListener('change', () => loadPrompt(true));
  $('#prompt-editor').addEventListener('input', () => {
    if (!promptOriginal) return;
    $('#prompt-note').textContent = $('#prompt-editor').value === promptOriginal
      ? `已加载 · ${promptOriginal.length} 字符`
      : '有尚未保存的修改';
  });
  $('#prompt-editor').addEventListener('keydown', event => {
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 's') {
      event.preventDefault();
      savePrompt();
    }
  });
}

/* ---- 导航 ---- */

function normalizeNavigationView(view) {
  return NAVIGATION_VIEWS.has(view) ? view : 'workbench';
}

function focusViewHeading(panel) {
  const heading = panel.querySelector('h2');
  if (!heading) return;
  heading.setAttribute('tabindex', '-1');
  requestAnimationFrame(() => heading.focus({ preventScroll: true }));
}

function announceView(panel) {
  const announcer = $('#view-announcer');
  const heading = panel.querySelector('h2');
  if (announcer && heading) announcer.textContent = `已打开：${heading.textContent.trim()}`;
}

async function activateView(view, { sync = true, focus = sync } = {}) {
  view = normalizeNavigationView(view);
  const openReviewFocus = view === 'review';
  if (openReviewFocus) view = 'workbench';
  const leavingReview = view !== 'review' && document.getElementById('review')?.classList.contains('active');
  const leavingDetailRisk = view !== 'workbench'
    && document.getElementById('workbench')?.classList.contains('active')
    && activeDetailTab === 'risk';
  if ((leavingReview || leavingDetailRisk || (view !== 'workbench' && document.body.classList.contains('focus-mode'))) && !await confirmDiscardRiskEdit()) return;
  if (leavingReview || leavingDetailRisk || (view !== 'review' && view !== 'workbench')) riskDirty = false;
  const button = Array.from(document.querySelectorAll('.nav'))
    .find(candidate => candidate.dataset.view === view);
  const panel = document.getElementById(view);
  if (!button || !panel) return;
  document.querySelectorAll('.nav, .view').forEach(element => element.classList.remove('active'));
  document.querySelectorAll('.nav').forEach(element => {
    element.setAttribute('aria-pressed', 'false');
    element.removeAttribute('aria-current');
  });
  button.classList.add('active');
  button.setAttribute('aria-pressed', 'true');
  button.setAttribute('aria-current', 'page');
  panel.classList.add('active');
  document.body.classList.toggle('workbench-active', view === 'workbench');
  globalThis.Studio?.view(view);
  if (focus) {
    focusViewHeading(panel);
    announceView(panel);
  }
  if (sync) syncUrl({ view, jobId: selectedJob?.id });
  if (view === 'glossary') loadGlossary($('#glossary-search')?.value || '');
  if (openReviewFocus) {
    if (!allJobs.length) await loadJobs();
    globalThis.Studio?.focusReview?.();
    renderReviewTaskContext();
    loadRisks();
  }
  if (view === 'prompt' && !promptOriginal) loadPrompt(false);
  if (view === 'settings') populateSettingsForm();
}

document.querySelectorAll('.nav').forEach(button => {
  button.onclick = () => activateView(button.dataset.view);
});

function filterFaqItems() {
  const input = $('#faq-search');
  const count = $('#faq-result-count');
  const empty = $('#faq-empty');
  if (!input || !count || !empty) return;

  const query = input.value.trim().toLocaleLowerCase('zh-CN');
  let visible = 0;
  document.querySelectorAll('.faq-group').forEach(group => {
    let visibleInGroup = 0;
    group.querySelectorAll('.faq-item').forEach(item => {
      const text = `${item.dataset.faqKeywords || ''} ${item.textContent || ''}`
        .toLocaleLowerCase('zh-CN');
      const matches = !query || text.includes(query);
      item.hidden = !matches;
      if (matches) {
        visible += 1;
        visibleInGroup += 1;
      }
    });
    group.hidden = visibleInGroup === 0;
  });

  count.textContent = query ? `找到 ${visible} 个相关问题` : `${visible} 个常见问题`;
  empty.hidden = visible !== 0;
  syncUrl({ faqQuery: input.value });
}

async function runHelpAction(action) {
  if (action === 'new-task') {
    await activateView('workbench');
    openNewTaskDialog('url', document.activeElement);
    const input = $('#video-url');
    input?.focus();
    return;
  }
  if (action === 'download-options') {
    await activateView('workbench');
    openNewTaskDialog('url', document.activeElement);
    const settings = document.querySelector('.advanced-settings');
    if (settings) settings.open = true;
    const auth = $('#youtube-auth');
    auth?.focus();
    return;
  }
  if (action === 'glossary') {
    await activateView('glossary');
    $('#glossary-search')?.focus();
    return;
  }
  if (action === 'review') {
    await activateView('review');
  }
}

async function openFaqForCode(code) {
  await activateView('faq');
  const input = $('#faq-search');
  if (input) input.value = '';
  filterFaqItems();
  const item = Array.from(document.querySelectorAll('.faq-item[data-faq-code]'))
    .find(node => node.dataset.faqCode === code);
  if (!item) return;
  item.open = true;
  item.scrollIntoView({ block: 'center' });
  item.classList.add('faq-item-flash');
  setTimeout(() => item.classList.remove('faq-item-flash'), 1600);
}

/* 错误横幅随任务列表和详情重绘动态生成，init 期的直接绑定拿不到，故用委托。 */
document.addEventListener('click', async (event) => {
  const faqButton = event.target.closest('.job-error-faq[data-faq-code]');
  if (faqButton) {
    event.stopPropagation();
    await openFaqForCode(faqButton.dataset.faqCode);
    return;
  }
  const viewButton = event.target.closest('[data-error-view]');
  if (viewButton) {
    event.stopPropagation();
    await activateView(viewButton.dataset.errorView);
  }
});

$('#faq-search')?.addEventListener('input', debounce(filterFaqItems, 120));
document.querySelectorAll('[data-help-action]').forEach(button => {
  button.addEventListener('click', () => runHelpAction(button.dataset.helpAction));
});
filterFaqItems();

$('#app-settings-form').addEventListener('submit', saveAppSettings);
$('#forget-api-key')?.addEventListener('click', forgetSavedApiKey);
$('#reset-app-settings').onclick = resetAppSettings;

["base_url", "model", "round2_model", "proxy", "batch_size", "api_key"]
  .forEach(name => {
    const input = $(`#url-form [name="${name}"]`);
    input?.addEventListener("change", async () => {
      try {
        await persistUserSettingsForm($("#url-form"));
      } catch (error) {
        $("#url-note").textContent = error.message;
      }
    });
  });
$("#url-local-whisper")?.addEventListener("change", async () => {
  try {
    await persistUserSettingsForm($("#url-form"));
  } catch (error) {
    $("#url-note").textContent = error.message;
  }
});

$('#refresh').onclick = async () => {
  await Promise.all([loadJobs(), refreshSelectedJob()]);
};
$('#job-search').oninput = debounce(loadJobs, 180);
$('#job-status-filter').onchange = () => {
  jobSummaryFilter = '';
  loadJobs();
};
$('#job-status-summary')?.addEventListener('click', event => {
  const button = event.target.closest('[data-job-summary-filter]');
  if (!button) return;
  const next = button.dataset.jobSummaryFilter || '';
  jobSummaryFilter = jobSummaryFilter === next ? '' : next;
  const select = $('#job-status-filter');
  if (select) select.value = '';
  loadJobs();
});
$('#continue-last').onclick = async () => {
  const remembered = localStorage.getItem('subtitle_last_job');
  const candidate = allJobs.find(job => job.id === remembered) || allJobs[0];
  if (candidate) await selectJob(candidate.id);
  else showToast('还没有可以继续的任务', 'error');
};
$('#load-risks').onclick = loadRisks;
$('#review-task-select').onchange = async event => {
  const jobId = event.target.value;
  if (!jobId || jobId === selectedJob?.id) return;
  await selectJob(jobId, { preserveRiskPage: true });
};
$('#risk-filter').onchange = async () => {
  if (!await confirmDiscardRiskEdit()) return;
  riskDirty = false;
  loadRisks();
};
$('#risk-prev').onclick = async () => {
  if (!await confirmDiscardRiskEdit()) return;
  riskDirty = false;
  riskPage -= 1;
  renderRiskPage();
  $('#risk-list').scrollIntoView({ behavior: 'smooth', block: 'start' });
};
$('#risk-next').onclick = async () => {
  if (!await confirmDiscardRiskEdit()) return;
  riskDirty = false;
  riskPage += 1;
  renderRiskPage();
  $('#risk-list').scrollIntoView({ behavior: 'smooth', block: 'start' });
};

async function bulkReview(useRecommended) {
  if (globalThis.Studio?.busy()) return showToast("请等待单句放行完成", "warning");
  if (!selectedJob || !riskItems.length) return;
  const total = riskItems.length;
  const label = useRecommended ? '采用每条推荐结果' : '全部确认 Round 1 无误';
  if (!await confirmAction({
    title: `批量处理 ${total} 条字幕？`,
    message: `将对当前筛选结果${label}。已人工编辑但尚未保存的文本不会包含在本次操作中。`,
    confirmLabel: useRecommended ? '批量采用推荐' : '全部确认 Round 1',
  })) return;
  const button = useRecommended ? $('#bulk-recommended') : $('#bulk-verify');
  setBusy(button, true, '批量保存中…');
  try {
    const items = riskItems.map(item => {
      const round2 = String(item.round2_text || '').trim();
      const round1 = String(item.translated || '').trim();
      const text = useRecommended && round2 ? round2 : round1;
      const state = useRecommended && round2 ? 'resolved' : 'verified';
      return { key: item.key, state, text };
    });
    await api(`/api/jobs/${selectedJob.id}/risks/bulk`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ items }),
    });
    riskDirty = false;
    await refreshSelectedJob(selectedJob.id);
    await loadRisks();
    showToast(`已批量处理 ${total} 条字幕`);
  } catch (error) {
    showToast(`批量处理未完成：${error.message}`, 'error');
    await loadRisks();
  } finally {
    setBusy(button, false);
  }
}

function riskCurrentDisplayText(item) {
  const manual = String(item?.manual_text || '').trim();
  if (manual) return manual;
  const translated = String(item?.translated || '').trim();
  if (translated) return translated;
  return String(item?.round2_text || '').trim();
}

function countBulkRiskReplaceMatches(items, rawFind) {
  const findText = String(rawFind ?? '').trim();
  if (!findText) return 0;
  let count = 0;
  for (const item of Array.isArray(items) ? items : []) {
    if (!['pending', 'review', 'failed'].includes(item?.state)) continue;
    const currentText = riskCurrentDisplayText(item);
    if (currentText && currentText.includes(findText)) count += 1;
  }
  return count;
}

function resetBulkReplaceControls() {
  const findInput = $('#bulk-replace-find');
  const replaceInput = $('#bulk-replace-with');
  const badge = $('#bulk-replace-count');
  if (findInput) findInput.value = '';
  if (replaceInput) replaceInput.value = '';
  if (badge) {
    badge.textContent = '';
    badge.hidden = true;
    badge.classList.remove('is-hit', 'is-miss');
  }
}

function updateBulkReplacePreview() {
  const findInput = $('#bulk-replace-find');
  const replaceInput = $('#bulk-replace-with');
  const applyBtn = $('#bulk-replace-apply');
  const badge = $('#bulk-replace-count');
  const hasUnresolved = allRiskItems.some(item => ['pending', 'review', 'failed'].includes(item?.state));
  if (findInput) findInput.disabled = !hasUnresolved;
  if (replaceInput) replaceInput.disabled = !hasUnresolved;
  const findText = String(findInput?.value || '').trim();
  if (!hasUnresolved || !findText) {
    if (badge) {
      badge.textContent = '';
      badge.hidden = true;
      badge.classList.remove('is-hit', 'is-miss');
    }
    if (applyBtn) applyBtn.disabled = !hasUnresolved;
    return 0;
  }
  const hits = countBulkRiskReplaceMatches(allRiskItems, findText);
  if (badge) {
    badge.textContent = hits > 0 ? `命中 ${hits} 条` : '未命中';
    badge.hidden = false;
    badge.classList.toggle('is-hit', hits > 0);
    badge.classList.toggle('is-miss', hits === 0);
  }
  if (applyBtn) applyBtn.disabled = hits === 0;
  return hits;
}

function planBulkRiskReplace(items, rawFind, rawReplace) {
  const findText = String(rawFind ?? '').trim();
  const replaceText = String(rawReplace ?? '').trim();
  const matches = [];
  const emptyAfter = [];
  if (!findText || findText === replaceText) {
    return { findText, replaceText, matches, emptyAfter };
  }
  for (const item of Array.isArray(items) ? items : []) {
    if (!['pending', 'review', 'failed'].includes(item?.state)) continue;
    const currentText = riskCurrentDisplayText(item);
    if (!currentText || !currentText.includes(findText)) continue;
    const nextText = currentText.split(findText).join(replaceText).trim();
    const planned = {
      key: item.key,
      subtitle_id: item.subtitle_id,
      before: currentText,
      after: nextText,
    };
    matches.push(planned);
    if (!nextText) emptyAfter.push(planned);
  }
  return { findText, replaceText, matches, emptyAfter };
}

async function bulkReplaceRiskText() {
  if (globalThis.Studio?.busy()) return showToast("请等待单句放行完成", "warning");
  if (!selectedJob) return;
  const findInput = $('#bulk-replace-find');
  const replaceInput = $('#bulk-replace-with');
  const findText = String(findInput?.value || '').trim();
  const replaceText = String(replaceInput?.value || '').trim();
  if (!findText) {
    showToast('请先输入要查找的译文词', 'error');
    findInput?.focus?.();
    return;
  }
  if (findText === replaceText) {
    showToast('查找词与替换词相同，无需修改', 'error');
    return;
  }
  const { matches, emptyAfter } = planBulkRiskReplace(allRiskItems, findText, replaceText);
  if (!matches.length) {
    showToast(`当前待审风险中没有包含“${findText}”的译文`, 'error');
    return;
  }
  if (emptyAfter.length) {
    const emptyIds = emptyAfter.slice(0, 5).map(item => `#${item.subtitle_id ?? item.key}`).join('、');
    showToast(`替换后将导致字幕 ${emptyIds} 为空，请改为非空译文或逐条编辑`, 'error');
    return;
  }
  const previewIds = matches
    .slice(0, 10)
    .map(item => `#${item.subtitle_id ?? item.key}`)
    .join('、');
  const suffix = matches.length > 10 ? ` 等 ${matches.length} 条` : '';
  const actionSummary = replaceText
    ? `把“${findText}”批量替换为“${replaceText}”`
    : `批量删除译文中的“${findText}”`;
  if (!await confirmAction({
    title: `批量改译 ${matches.length} 条待审字幕？`,
    message: `将对当前任务的待审风险项（${previewIds}${suffix}）${actionSummary}，并标记为已修正。仅影响当前任务字幕，不会写入全局术语表或翻译记忆；已人工编辑但尚未保存的文本不会包含在本次操作中。`,
    confirmLabel: `批量改译 ${matches.length} 条`,
  })) return;
  const button = $('#bulk-replace-apply');
  setBusy(button, true, '批量改译中…');
  try {
    const payloadItems = matches.map(item => ({
      key: item.key,
      state: 'resolved',
      text: item.after,
    }));
    for (let offset = 0; offset < payloadItems.length; offset += 1000) {
      await api(`/api/jobs/${selectedJob.id}/risks/bulk`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ items: payloadItems.slice(offset, offset + 1000) }),
      });
    }
    riskDirty = false;
    resetBulkReplaceControls();
    await refreshSelectedJob(selectedJob.id);
    await loadRisks();
    showToast(`已批量改译 ${matches.length} 条待审字幕`);
  } catch (error) {
    showToast(`批量改译未完成：${error.message}`, 'error');
    await loadRisks();
  } finally {
    setBusy(button, false);
  }
}

if ($('#risk-search')) {
  $('#risk-search').addEventListener('input', () => {
    riskPage = 1;
    riskItems = applyRiskFilter(allRiskItems);
    renderRiskPage();
    globalThis.Studio?.sync();
    if (typeof renderDetailRiskTab === 'function') renderDetailRiskTab();
  });
}
$('#bulk-recommended').onclick = () => bulkReview(true);
$('#bulk-verify').onclick = () => bulkReview(false);
if ($('#bulk-replace-find')) {
  $('#bulk-replace-find').addEventListener('input', () => updateBulkReplacePreview());
}
if ($('#bulk-replace-apply')) $('#bulk-replace-apply').onclick = () => bulkReplaceRiskText();
if ($('#bulk-replace-with')) {
  $('#bulk-replace-with').addEventListener('keydown', event => {
    if (event.key === 'Enter' && !event.isComposing) {
      event.preventDefault();
      bulkReplaceRiskText();
    }
  });
}

document.addEventListener('keydown', event => {
  if (event.defaultPrevented || event.isComposing || document.querySelector('dialog[open]')) return;
  if (!document.getElementById('review')?.classList.contains('active') && !document.body.classList.contains('focus-mode')) return;
  const reviewRiskList = $('#risk-list');
  const card = reviewRiskList?.querySelector('.risk.is-active') || reviewRiskList?.querySelector('.risk');
  if (!card || card.hidden || document.body.classList.contains('cleared') || event.repeat && event.key === 'Enter') return;
  const activeTag = document.activeElement?.tagName;
  const typing = ['INPUT', 'TEXTAREA', 'SELECT'].includes(activeTag);
  if (activeTag === 'TEXTAREA' && !card.contains(document.activeElement)) return;
  if (event.key === 'Enter' && activeTag === 'TEXTAREA' && !event.shiftKey) {
    event.preventDefault();
    saveRiskCard(card, 'resolved');
  } else if (event.key === 'Escape' && activeTag === 'TEXTAREA') {
    event.preventDefault();
    document.activeElement.blur();
    setActiveRisk(card);
    card.focus();
  } else if (!typing && !event.ctrlKey && !event.metaKey && !event.altKey) {
    if (event.key === '1') {
      event.preventDefault();
      saveRiskCard(card, 'verified');
    } else if (event.key === '2') {
      const button = card.querySelector('[data-use-round2="1"]');
      if (button) {
        event.preventDefault();
        saveRiskCard(card, 'resolved', true);
      }
    } else if (event.key === 'e' || event.key === 'E') {
      const textarea = card.querySelector('textarea');
      if (textarea) {
        event.preventDefault();
        setActiveRisk(card);
        textarea.focus();
        textarea.setSelectionRange?.(textarea.value.length, textarea.value.length);
      }
    } else if (event.key === 'p' || event.key === 'P') {
      event.preventDefault();
      playRiskClip(card);
    } else if (event.key === 'j' || event.key === 'J' || event.key === 'k' || event.key === 'K'
        || event.key === 'ArrowDown' || event.key === 'ArrowUp') {
      if (event.target === card && (event.key === 'ArrowDown' || event.key === 'ArrowUp')) return;
      const cards = [...reviewRiskList.querySelectorAll('.risk')];
      const idx = cards.indexOf(card);
      const delta = (event.key === 'j' || event.key === 'J' || event.key === 'ArrowDown') ? 1 : -1;
      const next = cards[idx + delta];
      if (next) {
        event.preventDefault();
        setActiveRisk(next);
        next.focus();
        next.scrollIntoView?.({ block: 'nearest' });
      }
    }
  }
});

/* ---- 初始化 ---- */

function healthDiagnosticSummary(health) {
  const diagnostics = [];
  const stuckJobs = Array.isArray(health.stuck_jobs) ? health.stuck_jobs : [];
  const recentFailures = Array.isArray(health.recent_failures) ? health.recent_failures : [];
  const diskPercent = Number(health.disk?.percent);
  if (stuckJobs.length) diagnostics.push(`疑似卡住 ${stuckJobs.length} 个`);
  if (recentFailures.length) {
    diagnostics.push(`近期失败 ${recentFailures.slice(0, 3).join(' / ')}`);
  }
  if (Number.isFinite(diskPercent) && diskPercent >= 80) {
    diagnostics.push(`任务磁盘 ${Math.round(diskPercent)}%`);
  }
  return diagnostics;
}

async function refreshHealth() {
  const health = await api('/api/health');
  if (localSessionExpired) return;
  const warnings = Array.isArray(health.warnings) ? health.warnings : [];
  const diagnostics = healthDiagnosticSummary(health);
  const status = $('#health');
  if (health.version && $('#app-version')) {
    $('#app-version').textContent = `v${health.version}`;
  }
  const details = [...diagnostics, ...warnings];
  status.textContent = details.length
    ? `在线 · ${details.join(' · ')}`
    : '127.0.0.1 / 在线';
  status.title = diagnostics.length
    ? `诊断：${diagnostics.join(' · ')}。点击任务卡片查看详情或重试。`
    : warnings.length
      ? '基础翻译仍可使用；缺失的可选能力会在需要时不可用。'
      : '下载、转码与本地识别能力均已就绪。';
  applyCapabilityLimits(health);
  globalThis.Studio?.sync();
}
refreshHealth().catch(() => {
  $('#health').textContent = localSessionExpired ? '会话已失效' : '服务不可用';
});
applyMemory();
syncYoutubeAuth();
applyAppSettings(loadAppSettings());
populateSettingsForm();
window.dispatchEvent(new CustomEvent('phoebe-pet-settings', {
  detail: {
    motionReduced: Boolean(appSettings.motion_reduced),
    petId: appSettings.pet_id,
  },
}));
updatePhoebeAssistant(null);
document.querySelectorAll('.form-note').forEach(note => note.setAttribute('aria-live', 'polite'));
bindGlossaryEvents();
bindPromptEvents();

let scrollFrame = 0;
const COMPACT_ENTER_Y = 230;
const COMPACT_EXIT_Y = 90;

function syncCompactHeader() {
  const compact = document.body.classList.contains('header-compact');
  if (!compact && window.scrollY >= COMPACT_ENTER_Y) {
    document.body.classList.add('header-compact');
  } else if (compact && window.scrollY <= COMPACT_EXIT_Y) {
    document.body.classList.remove('header-compact');
  }
}

window.addEventListener('scroll', () => {
  if (scrollFrame) return;
  scrollFrame = requestAnimationFrame(() => {
    syncCompactHeader();
    scrollFrame = 0;
  });
}, { passive: true });
syncCompactHeader();

async function initialize() {
  const params = new URLSearchParams(window.location.search);
  const requestedView = normalizeNavigationView(params.get('view'));
  const hydratedFields = [
    ['#job-search', 'jobs_q'],
    ['#job-status-filter', 'jobs_status'],
    ['#risk-filter', 'risk'],
    ['#faq-search', 'faq_q'],
    ['#glossary-search', 'glossary_q'],
  ];
  hydratedFields.forEach(([selector, parameter]) => {
    const element = $(selector);
    const value = params.get(parameter);
    if (element && value !== null) element.value = value;
  });
  const requestedPage = Number.parseInt(params.get('page') || '1', 10);
  riskPage = Number.isFinite(requestedPage) && requestedPage > 0 ? requestedPage : 1;
  filterFaqItems();
  await loadUserSettings();
  populateSettingsForm();
  await activateView(requestedView, { sync: false });
  const jobs = await loadJobs();
  startGlobalJobStream();
  const requestedJob = params.get('job');
  if (requestedJob && jobs.some(job => job.id === requestedJob)) {
    await selectJob(requestedJob, { preserveRiskPage: true });
  } else if (globalThis.Studio && ['workbench', 'review'].includes(requestedView)) {
    const initial = globalThis.Studio.initial(jobs, requestedView);
    if (initial && !selectedJob) await selectJob(initial.id, { preserveRiskPage: true });
  }
}

globalThis.Studio?.boot();
initialize().catch(error => {
  if (error.status === 401) showSessionRecovery();
  else showToast('工作台加载失败，请确认本地服务后刷新', 'error');
});

window.addEventListener('beforeunload', event => {
  globalJobEventSource?.close();
  eventSource?.close();
  thumbnailRequests.forEach((_state, image) => releaseThumbnail(image));
  releaseAllRiskClips();
  if (globalThis.Studio?.busy() || riskDirty || (promptOriginal && $('#prompt-editor').value !== promptOriginal)) {
    event.preventDefault();
    event.returnValue = '';
  }
});

function formatRangeTime(milliseconds) {
  const total = Math.floor(Number(milliseconds || 0) / 1000);
  return [Math.floor(total / 3600), Math.floor(total / 60) % 60, total % 60].map(value => String(value).padStart(2, '0')).join(':');
}

document.addEventListener('click', async event => {
  const button = event.target.closest('.source-media-action');
  if (!button) return;
  setBusy(button, true);
  try {
    const suffix = button.dataset.mediaAction === 'cancel' ? '/cancel' : '';
    await api(`/api/jobs/${encodeURIComponent(button.dataset.job)}/exports/source-video${suffix}`, {method: 'POST'});
    await loadJobs();
    if (selectedJob?.id === button.dataset.job) await selectJob(button.dataset.job);
  } catch (error) { showToast(error.message, 'error'); }
  finally { setBusy(button, false); }
});
