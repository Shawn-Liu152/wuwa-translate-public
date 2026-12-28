/* Shared infrastructure for the subtitle workbench.
   Business rules stay in app.js; transport and modal behavior live here. */
(() => {
  'use strict';

  class ApiError extends Error {
    constructor(message, { status = 0, code = '', retryable = false } = {}) {
      super(message);
      this.name = 'ApiError';
      this.status = status;
      this.code = code;
      this.retryable = retryable;
    }
  }

  const wait = milliseconds => new Promise(resolve => {
    window.setTimeout(resolve, milliseconds);
  });

  let localSessionPromise = null;
  let csrfToken = '';
  let proofToken = '';
  let sessionExpired = false;
  let sessionEpoch = 0;
  let downloadSequence = 0;

  function localApiUrl(path) {
    const url = new URL(path, window.location.origin);
    if (url.origin !== window.location.origin || !url.pathname.startsWith('/api/')) {
      throw new TypeError('请求必须指向本工作台');
    }
    return url;
  }

  function expireLocalSession(error, epoch) {
    if (epoch !== sessionEpoch || !(error?.status === 401
        || (error?.status === 403 && ['local_csrf_invalid', 'local_proof_invalid'].includes(error.code)))) return;
    localSessionPromise = null;
    csrfToken = '';
    if (sessionExpired) return;
    sessionExpired = true;
    window.dispatchEvent(new CustomEvent('subtitle-session-expired'));
  }

  async function reconnectLocalSession() {
    const epoch = ++sessionEpoch;
    localSessionPromise = null;
    csrfToken = '';
    try {
      await establishLocalSession();
      sessionExpired = false;
      localSessionPromise = Promise.resolve();
    } catch (error) {
      expireLocalSession(error, epoch);
      throw error;
    }
  }

  async function parseError(response) {
    const raw = await response.text();
    let payload = null;
    try {
      payload = JSON.parse(raw);
    } catch (_) {
      payload = null;
    }
    const message = payload?.detail || payload?.error || raw
      || `请求失败（HTTP ${response.status}）`;
    return new ApiError(String(message), {
      status: response.status,
      code: String(payload?.code || ''),
      retryable: response.status === 429 || response.status >= 500,
    });
  }

  function takeBootstrapFromFragment() {
    const parameters = new URLSearchParams(window.location.hash.slice(1));
    const bootstrap = String(parameters.get('bootstrap') || '').trim();
    if (bootstrap) {
      // APP-AUTH-001: fragments never reach HTTP logs; remove it immediately
      // so it is not retained in copied URLs or normal browser history.
      window.history.replaceState(
        null,
        '',
        `${window.location.pathname}${window.location.search}`,
      );
    }
    return bootstrap;
  }

  async function establishLocalSession() {
    const bootstrap = takeBootstrapFromFragment();
    if (!bootstrap && !proofToken) throw new ApiError('页面安全凭据已丢失。请等待任务结束或暂停任务后退出工作台，再正常启动。', {
      status: 401, code: 'local_session_invalid',
    });
    const response = await fetch(
      bootstrap ? '/api/session/bootstrap' : '/api/session',
      bootstrap
        ? {
          method: 'POST',
          headers: { 'X-Subtitle-Bootstrap': bootstrap },
          credentials: 'same-origin',
          cache: 'no-store',
          redirect: 'error',
        }
        : {
          method: 'GET',
          headers: { 'X-Subtitle-Proof': proofToken },
          credentials: 'same-origin',
          cache: 'no-store',
          redirect: 'error',
        },
    );
    if (!response.ok) throw await parseError(response);
    const payload = await response.json();
    if (bootstrap) proofToken = String(payload?.proof_token || '');
    csrfToken = String(payload?.csrf_token || '');
    if (!csrfToken || !proofToken) {
      throw new ApiError('工作台安全会话初始化失败，请关闭页面后重新启动', {
        status: 401,
        code: 'local_session_invalid',
      });
    }
  }

  function ensureLocalSession() {
    if (sessionExpired) return Promise.reject(new ApiError('会话已失效，请重新连接', {
      status: 401, code: 'local_session_expired',
    }));
    if (!localSessionPromise) {
      const epoch = sessionEpoch;
      localSessionPromise = establishLocalSession().catch(error => {
        if (epoch === sessionEpoch) localSessionPromise = null;
        expireLocalSession(error, epoch);
        throw error;
      });
    }
    return localSessionPromise;
  }

  async function apiRequest(path, options = {}) {
    const url = localApiUrl(path);
    const epoch = sessionEpoch;
    const method = String(options.method || 'GET').toUpperCase();
    const timeoutMs = Number(options.timeoutMs || 60000);
    const attempts = method === 'GET' ? 2 : 1;
    let lastError = null;

    await ensureLocalSession();

    for (let attempt = 0; attempt < attempts; attempt += 1) {
      const controller = new AbortController();
      const timeout = window.setTimeout(() => controller.abort(), timeoutMs);
      try {
        const headers = new Headers(options.headers || {});
        headers.set('X-Subtitle-Proof', proofToken);
        if (!['GET', 'HEAD', 'OPTIONS'].includes(method)) {
          headers.set('X-Subtitle-CSRF', csrfToken);
        }
        const response = await fetch(url.pathname + url.search, {
          ...options,
          headers,
          credentials: 'same-origin',
          redirect: 'error',
          signal: options.signal || controller.signal,
        });
        if (!response.ok) throw await parseError(response);
        if (response.status === 204) return null;
        return await response.json();
      } catch (error) {
        expireLocalSession(error, epoch);
        if (error?.name === 'AbortError') {
          lastError = new ApiError(
            '请求等待时间过长，请检查本地服务或网络后重试',
            { code: 'request_timeout', retryable: method === 'GET' },
          );
        } else if (error instanceof ApiError) {
          lastError = error;
        } else {
          lastError = new ApiError(
            '无法连接本地服务，请确认工作台仍在运行',
            { code: 'network_error', retryable: method === 'GET' },
          );
        }
        if (attempt + 1 < attempts && lastError.retryable) {
          await wait(250 * (attempt + 1));
          continue;
        }
        throw lastError;
      } finally {
        window.clearTimeout(timeout);
      }
    }
    throw lastError;
  }

  // Fetch streams allow an origin-bound proof header; native EventSource cannot.
  function createEventStream(path) {
    const listeners = new Map();
    let closed = false;
    let controller = null;
    let activeReader = null;
    let retryTimer = 0;
    let retryMs = 1500;
    let lastId = '';
    const url = localApiUrl(path);
    let cursor = Number(url.searchParams.get('after') || 0);
    const stream = {
      onopen: null, onerror: null, onmessage: null,
      addEventListener(type, listener) {
        if (!listeners.has(type)) listeners.set(type, new Set());
        listeners.get(type).add(listener);
      },
      close() {
        closed = true;
        window.clearTimeout(retryTimer);
        controller?.abort();
        activeReader?.cancel().catch(() => {});
      },
    };
    const emit = (type, data = '') => {
      const event = { type, data, lastEventId: lastId };
      stream[`on${type}`]?.(event);
      listeners.get(type)?.forEach(listener => listener(event));
    };
    async function connect() {
      if (closed) return;
      const epoch = sessionEpoch;
      let reader;
      try {
        await ensureLocalSession();
        if (closed) return;
        controller = new AbortController();
        const headers = new Headers({ 'X-Subtitle-Proof': proofToken, Accept: 'text/event-stream' });
        if (lastId) headers.set('Last-Event-ID', lastId);
        if (url.searchParams.has('after')) url.searchParams.set('after', String(cursor));
        const response = await fetch(url.pathname + url.search, {
          headers, signal: controller.signal, credentials: 'same-origin', cache: 'no-store', redirect: 'error',
        });
        if (!response.ok) throw await parseError(response);
        if (!response.headers.get('content-type')?.includes('text/event-stream') || !response.body) {
          throw new Error('实时连接响应格式错误');
        }
        emit('open');
        reader = response.body.getReader();
        activeReader = reader;
        const decoder = new TextDecoder();
        let buffer = '';
        let eventType = 'message';
        let data = [];
        let eventSize = 0;
        const line = value => {
          if (!value) {
            if (data.length) {
              const text = data.join('\n');
              if (eventType === 'message') {
                try { const seq = Number(JSON.parse(text).seq); if (Number.isFinite(seq)) cursor = Math.max(cursor, seq); } catch (_) { /* non-JSON event */ }
              }
              emit(eventType, text);
            }
            eventType = 'message'; data = []; eventSize = 0;
            return;
          }
          eventSize += value.length;
          if (eventSize > 262144) throw new Error('实时事件过大');
          const colon = value.indexOf(':');
          const field = colon < 0 ? value : value.slice(0, colon);
          const content = colon < 0 ? '' : value.slice(colon + 1).replace(/^ /, '');
          if (field === 'data') data.push(content);
          else if (field === 'event') eventType = content || 'message';
          else if (field === 'id' && !content.includes('\0')) lastId = content;
          else if (field === 'retry' && /^\d+$/.test(content)) retryMs = Math.max(500, Math.min(30000, Number(content)));
        };
        while (!closed) {
          const result = await reader.read();
          if (result.done) break;
          buffer += decoder.decode(result.value, { stream: true });
          let end;
          while ((end = buffer.indexOf('\n')) >= 0) {
            line(buffer.slice(0, end).replace(/\r$/, ''));
            buffer = buffer.slice(end + 1);
            if (closed) break;
          }
          if (buffer.length > 262144) throw new Error('实时事件过大');
        }
      } catch (error) {
        expireLocalSession(error, epoch);
      } finally {
        if (reader) { try { await reader.cancel(); } catch (_) {} reader.releaseLock(); }
        if (activeReader === reader) activeReader = null;
        if (!closed) {
          emit('error');
          if (!closed && !sessionExpired) retryTimer = window.setTimeout(connect, retryMs);
        }
      }
    }
    connect();
    return stream;
  }

  async function fetchThumbnail(path, { signal, maxBytes = 2 * 1024 * 1024 } = {}) {
    const url = localApiUrl(path);
    await ensureLocalSession();
    const epoch = sessionEpoch;
    let reader;
    try {
      const response = await fetch(url.pathname + url.search, { headers: { 'X-Subtitle-Proof': proofToken }, signal, credentials: 'same-origin', cache: 'no-store', redirect: 'error' });
      if (!response.ok) throw await parseError(response);
      const type = response.headers.get('content-type') || '';
      if (!/^image\/(png|jpeg|webp|gif)(;|$)/i.test(type)) throw new Error('封面图片格式不支持');
      if (Number(response.headers.get('content-length')) > maxBytes) throw new Error('封面图片过大');
      reader = response.body.getReader();
      const chunks = []; let size = 0;
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        size += value.byteLength;
        if (size > maxBytes) throw new Error('封面图片过大');
        chunks.push(value);
      }
      return new Blob(chunks, { type });
    } catch (error) { expireLocalSession(error, epoch); throw error; }
    finally { if (reader) { try { await reader.cancel(); } catch (_) {} reader.releaseLock(); } }
  }

  async function fetchMediaClip(path, { signal, maxBytes = 8 * 1024 * 1024 } = {}) {
    const url = localApiUrl(path);
    await ensureLocalSession();
    const epoch = sessionEpoch;
    let reader;
    try {
      const response = await fetch(url.pathname + url.search, {
        headers: { 'X-Subtitle-Proof': proofToken },
        signal,
        credentials: 'same-origin',
        cache: 'no-store',
        redirect: 'error',
      });
      if (!response.ok) throw await parseError(response);
      const type = response.headers.get('content-type') || '';
      if (!/^video\/mp4(;|$)/i.test(type)) throw new Error('预览片段格式不支持');
      if (Number(response.headers.get('content-length')) > maxBytes) throw new Error('预览片段过大');
      reader = response.body.getReader();
      const chunks = []; let size = 0;
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        size += value.byteLength;
        if (size > maxBytes) throw new Error('预览片段过大');
        chunks.push(value);
      }
      return new Blob(chunks, { type: 'video/mp4' });
    } catch (error) { expireLocalSession(error, epoch); throw error; }
    finally { if (reader) { try { await reader.cancel(); } catch (_) {} reader.releaseLock(); } }
  }

  async function downloadArtifact(path) {
    const url = new URL(path, window.location.origin);
    if (url.origin !== window.location.origin || !/^\/api\/jobs\/[^/]+\/artifacts\/[^/]+$/.test(url.pathname)) throw new TypeError('下载地址无效');
    const { ticket } = await apiRequest(`${url.pathname}/download-ticket`, { method: 'POST' });
    if (!ticket) throw new Error('下载凭据无效');
    const frame = document.createElement('iframe');
    frame.name = `subtitle-download-${++downloadSequence}`;
    frame.hidden = true;
    frame.title = '下载文件';
    let frameTimeout = 0;
    try {
      await new Promise((resolve, reject) => {
        frameTimeout = window.setTimeout(() => reject(new Error('下载连接初始化超时，请重试')), 5000);
        frame.addEventListener('load', () => {
          if (frame.contentDocument?.querySelector('meta[name="referrer"]')?.content === 'same-origin') resolve();
        }, { once: true });
        frame.addEventListener('error', () => reject(new Error('下载连接初始化失败，请重试')), { once: true });
        // Parent requests stay no-referrer. Native form navigation needs a
        // non-opaque Origin, so only this empty same-origin download frame
        // uses same-origin referrers. No capability is embedded in srcdoc.
        frame.srcdoc = '<!doctype html><meta name="referrer" content="same-origin">';
        document.body.append(frame);
      });
      window.clearTimeout(frameTimeout);
      const frameDocument = frame.contentDocument;
      const form = frameDocument.createElement('form');
      form.method = 'POST'; form.action = '/api/artifact-download'; form.hidden = true;
      form.target = frame.name;
      const input = frameDocument.createElement('input');
      input.type = 'hidden'; input.name = 'ticket'; input.value = ticket;
      form.append(input); frameDocument.body.append(form);
      form.submit();
      // Keep error responses inside the hidden frame; a native attachment does
      // not trigger its load event. Remove the transient frame after delivery.
      window.setTimeout(() => frame.remove(), 120000);
    } catch (error) {
      frame.remove();
      throw error;
    } finally { window.clearTimeout(frameTimeout); }
  }

  let activeDialogResolve = null;

  function closeActiveDialog(value) {
    if (activeDialogResolve) {
      activeDialogResolve(value);
      activeDialogResolve = null;
    }
  }

  function confirmAction({
    title = '确认操作',
    message = '',
    confirmLabel = '确认',
    cancelLabel = '取消',
    danger = false,
  } = {}) {
    const dialog = document.getElementById('confirm-dialog');
    if (!dialog || typeof dialog.showModal !== 'function') {
      return Promise.resolve(window.confirm(message || title));
    }
    if (dialog.open) dialog.close('cancel');
    dialog.querySelector('#confirm-title').textContent = title;
    dialog.querySelector('#confirm-message').textContent = message;
    const accept = dialog.querySelector('#confirm-accept');
    const cancel = dialog.querySelector('#confirm-cancel');
    accept.textContent = confirmLabel;
    cancel.textContent = cancelLabel;
    accept.classList.toggle('danger', danger);

    return new Promise(resolve => {
      activeDialogResolve = resolve;
      dialog.addEventListener('close', () => {
        closeActiveDialog(dialog.returnValue === 'confirm');
      }, { once: true });
      dialog.addEventListener('cancel', event => {
        event.preventDefault();
        dialog.close('cancel');
      }, { once: true });
      dialog.showModal();
    });
  }

  function debounce(callback, delay = 180) {
    let timer = 0;
    return (...args) => {
      window.clearTimeout(timer);
      timer = window.setTimeout(() => callback(...args), delay);
    };
  }

  /* ---- Render scheduler -----------------------------------------------
     Coalesces many state updates into a single animation frame so
     high-frequency SSE progress events cannot queue up DOM work.
     Keying by a render target makes the last-scheduled task win. */
  function createScheduler({ raf = null, timer = null } = {}) {
    const scheduleFrame = raf
      || (typeof window !== 'undefined'
        && typeof window.requestAnimationFrame === 'function'
        ? callback => window.requestAnimationFrame(callback)
        : callback => (timer || setTimeout)(callback, 16));
    const pending = new Map();
    let frameHandle = 0;
    let flushCount = 0;

    function flush() {
      frameHandle = 0;
      if (!pending.size) return;
      const work = new Map(pending);
      pending.clear();
      flushCount += 1;
      work.forEach(task => {
        try {
          task();
        } catch (error) {
          if (typeof console !== 'undefined') console.error('[scheduler]', error);
        }
      });
    }

    return {
      schedule(key, task) {
        pending.set(key, task);
        if (frameHandle) return;
        frameHandle = scheduleFrame(flush);
      },
      cancel(key) {
        pending.delete(key);
      },
      get pendingSize() {
        return pending.size;
      },
      get flushCount() {
        return flushCount;
      },
    };
  }

  /* ---- Transport -------------------------------------------------------
     GET dedupe by resource key: concurrent callers share one in-flight
     promise; cancel() aborts a superseded request. Mutations are never
     coalesced. */
  function createTransport({ request } = {}) {
    if (typeof request !== 'function') {
      throw new TypeError('createTransport 需要 request 函数');
    }
    const inflight = new Map();
    let requestCount = 0;
    let coalescedCount = 0;

    function get(path, options = {}) {
      const key = options.key || path;
      const existing = inflight.get(key);
      if (existing) {
        coalescedCount += 1;
        return existing.promise;
      }
      requestCount += 1;
      const controller = new AbortController();
      const entry = {
        controller,
        promise: request(path, { ...options, signal: controller.signal }),
      };
      inflight.set(key, entry);
      entry.promise.then(
        () => {
          if (inflight.get(key) === entry) inflight.delete(key);
        },
        () => {
          if (inflight.get(key) === entry) inflight.delete(key);
        },
      );
      return entry.promise;
    }

    return {
      get,
      cancel(key) {
        const entry = inflight.get(key);
        if (!entry) return false;
        try {
          entry.controller.abort();
        } catch (_) {
          /* already settled */
        }
        inflight.delete(key);
        return true;
      },
      isInflight(key) {
        return inflight.has(key);
      },
      stats() {
        return {
          inflight: inflight.size,
          requestCount,
          coalescedCount,
        };
      },
    };
  }

  /* ---- Store -----------------------------------------------------------
     Tiny observable snapshot; app.js keeps owning the state shape, this
     only centralises read/write and notification. */
  function createStore(initialState = {}) {
    let state = { ...initialState };
    const listeners = new Set();
    return {
      get() {
        return state;
      },
      set(patch) {
        const next = typeof patch === 'function' ? patch(state) : patch;
        state = { ...state, ...next };
        listeners.forEach(listener => {
          try {
            listener(state);
          } catch (error) {
            if (typeof console !== 'undefined') console.error('[store]', error);
          }
        });
        return state;
      },
      subscribe(listener) {
        listeners.add(listener);
        return () => listeners.delete(listener);
      },
    };
  }

  window.SubtitleWorkbenchCore = Object.freeze({
    ApiError,
    apiRequest,
    createEventStream,
    fetchThumbnail,
    fetchMediaClip,
    downloadArtifact,
    reconnectLocalSession,
    confirmAction,
    debounce,
    createScheduler,
    createTransport,
    createStore,
  });
})();
