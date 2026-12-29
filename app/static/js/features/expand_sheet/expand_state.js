// 擴寫工作區記憶體會話池、背景 SSE 續跑、中止控制與串流執行器

import { cancelServerStreamJob, consumeAiSseStream, fetchServerStreamJobs } from '../../core/sse_stream.js';
import { state } from '../../core/store.js';
import { toast } from '../../ui/toast.js';

export const PULSE_HTML = '<span class="ai-typing-pulse" aria-hidden="true"><span></span><span></span><span></span></span>';

export const DETAIL_LEVELS = [
  { key: 'short', label: '精簡', desktopLabel: '精簡', mobileLabel: '精簡' },
  { key: 'medium', label: '標準', desktopLabel: '標準', mobileLabel: '標準' },
  { key: 'long', label: '詳細', desktopLabel: '詳細', mobileLabel: '詳細' },
];

// 純記憶體會話池（key = mediaItem.id），退出保留且背景續跑；上鎖由 resetExpandSessions() 全清
const expandSessions = new Map();
let _expandStateListener = null;
let _inlineMount = null;
let _modalOpenToken = 0;

export function getInlineMount() {
  return _inlineMount;
}

export function setInlineMount(val) {
  _inlineMount = val;
}

export function nextModalOpenToken() {
  _modalOpenToken += 1;
  return _modalOpenToken;
}

export function getModalOpenToken() {
  return _modalOpenToken;
}

export function setExpandStateChangeHandler(fn) {
  _expandStateListener = typeof fn === 'function' ? fn : null;
}

export function notifyExpandState() {
  _expandStateListener?.();
}

export function getDetailMeta(lenKey) {
  return DETAIL_LEVELS.find((d) => d.key === lenKey) || DETAIL_LEVELS[1];
}

export function nextDetailLevel(lenKey) {
  const idx = DETAIL_LEVELS.findIndex((d) => d.key === lenKey);
  return DETAIL_LEVELS[(idx + 1 + DETAIL_LEVELS.length) % DETAIL_LEVELS.length].key;
}

export function getOrCreateSession(mediaItem) {
  let sess = expandSessions.get(mediaItem.id);
  if (!sess) {
    sess = {
      mediaId: mediaItem.id,
      mediaItem,
      mode: 'story_expand',
      length: 'medium',
      keywords: '',
      focusPoint: null, // null | { x: 0..100, y: 0..100 }
      text: '',
      errorText: '',
      streaming: false,
      abortController: null,
      activeJobId: null,
      detachedJobId: null,
      detachedBasePrefix: '',
      userAborted: false,
      keepAliveTimer: null,
      canvasCollapsed: false,
      promptBarOpen: false,
      pickingFocus: false,
      loadedSavedOnce: false,
      uiRender: null,
    };
    expandSessions.set(mediaItem.id, sess);
  } else {
    sess.mediaItem = mediaItem;
  }
  const cached = state.expandCache.get(`${mediaItem.id}:story_expand`);
  if (cached?.text && !sess.text) sess.text = cached.text;
  if (cached?.keywords && !sess.keywords) sess.keywords = cached.keywords;
  return sess;
}

export function getOtherRunningSession(currentMediaId) {
  for (const sess of expandSessions.values()) {
    if (sess.streaming && sess.mediaId !== currentMediaId) return sess;
  }
  return null;
}

export function stopSessionStream(sess, { cancelServer = true } = {}) {
  if (!sess) return;
  sess.userAborted = true;
  const jid = sess.activeJobId || sess.detachedJobId;
  sess.activeJobId = null;
  sess.detachedJobId = null;
  sess.detachedBasePrefix = '';
  if (sess.abortController) {
    try { sess.abortController.abort(); } catch { /* 忽略 */ }
    sess.abortController = null;
  }
  if (sess.keepAliveTimer) {
    clearInterval(sess.keepAliveTimer);
    sess.keepAliveTimer = null;
  }
  sess.streaming = false;
  if (cancelServer && jid) cancelServerStreamJob(jid);
  notifyExpandState();
}

export function clearExpandSessionPool() {
  for (const sess of expandSessions.values()) {
    stopSessionStream(sess);
    sess.uiRender = null;
  }
  expandSessions.clear();
  notifyExpandState();
}

export function resumeExpandBackgroundJobs() {
  for (const sess of expandSessions.values()) {
    if (sess.streaming || !sess.detachedJobId) continue;
    const jobId = sess.detachedJobId;
    const basePrefix = sess.detachedBasePrefix || '';
    sess.detachedJobId = null;
    sess.detachedBasePrefix = '';
    sess.activeJobId = jobId;
    sess.streaming = true;
    sess.userAborted = false;
    sess.errorText = '';
    sess.abortController = new AbortController();
    notifyExpandState();
    sess.uiRender?.();

    consumeAiSseStream(`/api/ai/stream-jobs/${encodeURIComponent(jobId)}/attach`, {
      method: 'GET',
      signal: sess.abortController.signal,
      onEvent: (ev) => {
        if (ev.type === 'delta') {
          sess.text = (sess.text || '') + (ev.text || '');
          sess.uiRender?.();
        } else if (ev.type === 'replace') {
          sess.text = basePrefix + (ev.text || '');
          if (ev.notice) toast(ev.notice);
          sess.uiRender?.();
        }
      },
    })
      .then((res) => {
        if (res.unauthorized) {
          sess.detachedJobId = jobId;
          sess.detachedBasePrefix = basePrefix;
          return;
        }
        sess.activeJobId = null;
        if (sess.text) {
          state.expandCache.set(`${sess.mediaId}:story_expand`, { text: sess.text, keywords: sess.keywords });
        }
      })
      .catch(() => {
        if (!sess.userAborted) {
          sess.detachedJobId = jobId;
          sess.detachedBasePrefix = basePrefix;
        }
      })
      .finally(() => {
        sess.streaming = false;
        sess.abortController = null;
        notifyExpandState();
        sess.uiRender?.();
      });
  }

  // 若頁面重新載入，仍同步 PC 端最近完成的 expand 任務到 expandCache
  fetchServerStreamJobs().then((jobs) => {
    for (const j of jobs) {
      if (j.kind === 'expand' && j.scope_key?.startsWith('expand:') && j.text) {
        const mid = j.scope_key.slice('expand:'.length);
        if (!state.expandCache.has(`${mid}:story_expand`)) {
          state.expandCache.set(`${mid}:story_expand`, { text: j.text, keywords: '' });
        }
      }
    }
  });
}

export function hasRunningExpandSession() {
  for (const sess of expandSessions.values()) {
    if (sess.streaming || sess.detachedJobId) return true;
  }
  return false;
}

export function getRunningExpandSessionInfo(reopenFn) {
  for (const sess of expandSessions.values()) {
    if (sess.streaming) {
      return {
        label: '圖片擴寫',
        mediaItem: sess.mediaItem,
        open: () => reopenFn?.(sess.mediaItem),
        stop: () => {
          stopSessionStream(sess);
          sess.uiRender?.();
        },
      };
    }
  }
  return null;
}

export function getExpandBadgeState(mediaId) {
  if (!mediaId) return { streaming: false, hasContent: false };
  const sess = expandSessions.get(mediaId);
  if (!sess) return { streaming: false, hasContent: false };
  const hasContent = Boolean(
    (sess.keywords || '').trim()
    || (sess.text || '').trim()
    || sess.focusPoint,
  );
  return { streaming: Boolean(sess.streaming), hasContent };
}

export async function runPolishStream({
  sess,
  mediaItem,
  onUnauthorized,
  bumpActivity,
  getExternalBusyTask,
  onBlocked,
}) {
  if (sess.streaming) return;
  const srcText = (sess.text || '').trim();
  if (srcText.length < 12) {
    toast('文字過短', true);
    return;
  }
  const other = getOtherRunningSession(sess.mediaId);
  const extBusy = !other && typeof getExternalBusyTask === 'function' ? getExternalBusyTask() : null;
  if (other || extBusy) {
    sess.canvasCollapsed = false;
    toast('尚有任務執行中', true);
    onBlocked?.();
    return;
  }

  const backupText = sess.text;
  sess.canvasCollapsed = false;
  sess.text = '';
  sess.errorText = '';
  sess.streaming = true;
  sess.userAborted = false;
  sess.activeJobId = null;
  sess.detachedJobId = null;
  sess.abortController = new AbortController();
  if (sess.keepAliveTimer) clearInterval(sess.keepAliveTimer);
  sess.keepAliveTimer = setInterval(() => bumpActivity?.(), 15000);
  notifyExpandState();
  sess.uiRender?.();
  bumpActivity?.();

  let gotContent = false;
  try {
    const res = await consumeAiSseStream('/api/ai/polish/stream', {
      body: { text: srcText },
      signal: sess.abortController.signal,
      onUnauthorized,
      onEvent: (ev) => {
        if (ev.type === 'job' && ev.job_id) {
          sess.activeJobId = String(ev.job_id);
        } else if (ev.type === 'delta') {
          gotContent = true;
          sess.text = (sess.text || '') + (ev.text || '');
          sess.uiRender?.();
          bumpActivity?.();
        } else if (ev.type === 'replace') {
          gotContent = Boolean((ev.text || '').trim());
          sess.text = ev.text || '';
          if (ev.notice) toast(ev.notice);
          sess.uiRender?.();
        }
      },
    });
    if (res.unauthorized && sess.activeJobId) {
      sess.detachedJobId = sess.activeJobId;
      sess.detachedBasePrefix = '';
      return;
    }
    if (!gotContent) sess.text = backupText;
    sess.activeJobId = null;
    state.expandCache.set(`${mediaItem.id}:story_expand`, {
      text: sess.text,
      keywords: sess.keywords,
    });
  } catch (err) {
    if (!sess.userAborted && sess.activeJobId && err?.name !== 'AbortError') {
      sess.detachedJobId = sess.activeJobId;
      sess.detachedBasePrefix = '';
    } else {
      if (!gotContent) sess.text = backupText;
      if (err?.name !== 'AbortError') {
        sess.errorText = err?.message || '精修失敗';
        toast(sess.errorText, true);
      }
    }
  } finally {
    if (sess.keepAliveTimer) {
      clearInterval(sess.keepAliveTimer);
      sess.keepAliveTimer = null;
    }
    sess.streaming = false;
    sess.abortController = null;
    notifyExpandState();
    sess.uiRender?.();
  }
}

export async function runExpandStream({
  sess,
  mediaItem,
  continueWriting = false,
  readKeywords,
  onUnauthorized,
  bumpActivity,
  getExternalBusyTask,
  onBlocked,
  onViewFinished,
}) {
  if (sess.streaming) {
    stopSessionStream(sess);
    sess.uiRender?.();
    return;
  }

  const other = getOtherRunningSession(sess.mediaId);
  const extBusy = !other && typeof getExternalBusyTask === 'function' ? getExternalBusyTask() : null;
  if (other || extBusy) {
    sess.canvasCollapsed = false;
    toast('尚有任務執行中', true);
    onBlocked?.();
    return;
  }

  if (typeof readKeywords === 'function') {
    sess.keywords = readKeywords();
  }
  sess.pickingFocus = false;
  sess.promptBarOpen = false;
  sess.canvasCollapsed = false;

  const prevText = continueWriting ? (sess.text || '') : '';
  const basePrefix = continueWriting
    ? (prevText && !prevText.endsWith('\n\n') ? `${prevText}\n\n` : prevText)
    : '';
  sess.text = continueWriting ? basePrefix : '';
  sess.errorText = '';

  sess.streaming = true;
  sess.userAborted = false;
  sess.activeJobId = null;
  sess.detachedJobId = null;
  sess.abortController = new AbortController();
  if (sess.keepAliveTimer) clearInterval(sess.keepAliveTimer);
  sess.keepAliveTimer = setInterval(() => bumpActivity?.(), 15000);
  notifyExpandState();
  sess.uiRender?.();
  bumpActivity?.();

  let finishedCleanly = false;
  try {
    const payload = {
      mode: 'story_expand',
      keywords: sess.keywords,
      length: sess.length,
      prev_text: prevText,
    };
    if (sess.focusPoint) {
      payload.focus_x = sess.focusPoint.x;
      payload.focus_y = sess.focusPoint.y;
    }
    const res = await consumeAiSseStream(`/api/ai/media/${encodeURIComponent(mediaItem.id)}/expand/stream`, {
      body: payload,
      signal: sess.abortController.signal,
      onUnauthorized,
      onEvent: (ev) => {
        if (ev.type === 'job' && ev.job_id) {
          sess.activeJobId = String(ev.job_id);
        } else if (ev.type === 'status') {
          bumpActivity?.();
        } else if (ev.type === 'delta') {
          sess.text = (sess.text || '') + (ev.text || '');
          sess.uiRender?.();
          bumpActivity?.();
        } else if (ev.type === 'replace') {
          sess.text = basePrefix + (ev.text || '');
          if (ev.notice) toast(ev.notice);
          sess.uiRender?.();
          bumpActivity?.();
        }
      },
    });
    if (res.unauthorized && sess.activeJobId) {
      sess.detachedJobId = sess.activeJobId;
      sess.detachedBasePrefix = basePrefix;
      return;
    }
    sess.activeJobId = null;
    state.expandCache.set(`${mediaItem.id}:story_expand`, {
      text: sess.text,
      keywords: sess.keywords,
    });
    finishedCleanly = true;
  } catch (err) {
    if (!sess.userAborted && sess.activeJobId && err?.name !== 'AbortError') {
      sess.detachedJobId = sess.activeJobId;
      sess.detachedBasePrefix = basePrefix;
    } else if (err?.name !== 'AbortError') {
      sess.errorText = err?.message || '擴寫失敗';
      toast(sess.errorText, true);
    }
  } finally {
    if (sess.keepAliveTimer) {
      clearInterval(sess.keepAliveTimer);
      sess.keepAliveTimer = null;
    }
    sess.streaming = false;
    sess.abortController = null;
    if (sess.text) {
      state.expandCache.set(`${mediaItem.id}:story_expand`, {
        text: sess.text,
        keywords: sess.keywords,
      });
    }
    notifyExpandState();
    if (sess.uiRender) {
      sess.uiRender();
    } else if (finishedCleanly) {
      toast('擴寫完成', {
        undoLabel: '查看',
        durationMs: 6000,
        onUndo: () => onViewFinished?.(sess),
      });
    }
  }
}
