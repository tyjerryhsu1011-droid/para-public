// Tag Studio 會話池、背景作業管理、標籤篩選統計與全域狀態匯出

import { api } from '../../api.js';
import { applyTagsPayload, events, state } from '../../core/store.js';
import { toast } from '../../ui/toast.js';

export const SUBJECTIVE_RE = /(好看|喜歡|最愛|精選|不錯|色情|瑟瑟|很色|推薦|收藏)/;

// 純記憶體會話池（key = tag.id），切標籤／關視窗保留草稿，上鎖時全清
const studioSessions = new Map();
const wdDraftStore = new Map();
let activeStudioTask = null; // { kind: 'draft'|'dry_run', tagId, tagName, abortController, keepAliveTimer }
let _studioStateListener = null;
let _mountedStudio = null;

export function getStudioSession(tagId) {
  return studioSessions.get(tagId) || null;
}

export function getOrCreateTagSession(tagId) {
  let s = studioSessions.get(tagId);
  if (!s) {
    s = {
      draft: null,
      dryRunResults: null,
      anchorOverride: null,
    };
    studioSessions.set(tagId, s);
  }
  return s;
}

export function getWdDraftStore() {
  return wdDraftStore;
}

export function getActiveStudioTask() {
  return activeStudioTask;
}

export function setActiveStudioTask(task) {
  activeStudioTask = task;
}

export function getMountedStudio() {
  return _mountedStudio;
}

export function setMountedStudio(handle) {
  _mountedStudio = handle;
}

export function setTagStudioStateChangeHandler(fn) {
  _studioStateListener = typeof fn === 'function' ? fn : null;
}

export function notifyStudioState() {
  _studioStateListener?.();
}

export function hasRunningTagStudioTask() {
  return Boolean(activeStudioTask);
}

export function getTagStudioBadgeState() {
  let hasDraft = false;
  for (const s of studioSessions.values()) {
    if (s.draft?.dirty || s.dryRunResults) {
      hasDraft = true;
      break;
    }
  }
  return {
    streaming: Boolean(activeStudioTask),
    hasContent: hasDraft,
  };
}

export function stopActiveTagStudioTask({ silent = false, notifyBackend = true } = {}) {
  if (!activeStudioTask) return false;
  const task = activeStudioTask;
  activeStudioTask = null;
  if (task.keepAliveTimer) {
    clearInterval(task.keepAliveTimer);
    task.keepAliveTimer = null;
  }
  try { task.abortController?.abort(); } catch { /* 忽略 */ }
  if (notifyBackend) {
    api.cancelAiJob().catch(() => {});
  }
  notifyStudioState();
  _mountedStudio?.refreshBanner?.();
  _mountedStudio?.refreshList?.();
  _mountedStudio?.refreshDetail?.();
  if (!silent) {
    toast(`已停止「${task.tagName}」作業`);
  }
  return true;
}

export function getRunningTagStudioTaskInfo(reopenFn) {
  if (!activeStudioTask) return null;
  const task = activeStudioTask;
  return {
    label: `「${task.tagName}」${task.kind === 'draft' ? '起草' : '試測'}`,
    tagId: task.tagId,
    open: () => reopenFn?.({ initialTagId: task.tagId }),
    stop: () => stopActiveTagStudioTask({ silent: false, notifyBackend: true }),
  };
}

export function resetTagStudioSessions() {
  stopActiveTagStudioTask({ silent: true, notifyBackend: true });
  studioSessions.clear();
  wdDraftStore.clear();
  _mountedStudio = null;
  notifyStudioState();
}

export function normalizeFilterMode(initialFilter) {
  if (['all', 'has_wd', 'pinned', 'skip_ai', 'empty'].includes(initialFilter)) {
    return initialFilter;
  }
  return initialFilter === 'disabled' ? 'skip_ai' : 'all';
}

export function getFilteredTags({ keyword = '', filterMode = 'all', sortMode = 'pinned' } = {}) {
  const q = keyword.trim().toLowerCase();
  let list = [...state.tags];
  if (q) list = list.filter((t) => t.name.toLowerCase().includes(q));

  if (filterMode === 'has_wd') list = list.filter((t) => !t.is_format_tag && !t.ai_skip_media && t.has_wd_rule);
  else if (filterMode === 'pinned') list = list.filter((t) => t.pinned);
  else if (filterMode === 'skip_ai') list = list.filter((t) => !t.is_format_tag && (t.ai_skip_media || !t.ai_enabled));
  else if (filterMode === 'empty') list = list.filter((t) => (t.count || 0) === 0);

  list.sort((a, b) => {
    if (sortMode === 'count_desc') return (b.count || 0) - (a.count || 0) || a.name.localeCompare(b.name, 'zh-Hant');
    if (sortMode === 'ai_desc') return (b.ai_count || 0) - (a.ai_count || 0) || (b.count || 0) - (a.count || 0);
    if (sortMode === 'name_asc') return a.name.localeCompare(b.name, 'zh-Hant');
    return (a.pinned ? 0 : 1) - (b.pinned ? 0 : 1)
      || (a.is_format_tag ? 1 : 0) - (b.is_format_tag ? 1 : 0)
      || (a.sort_order || 999999) - (b.sort_order || 999999)
      || a.name.localeCompare(b.name, 'zh-Hant');
  });
  return list;
}

export function getStatsCounts() {
  const all = state.tags;
  return {
    all: all.length,
    has_wd: all.filter((t) => !t.is_format_tag && !t.ai_skip_media && t.has_wd_rule).length,
    pinned: all.filter((t) => t.pinned).length,
    skip_ai: all.filter((t) => !t.is_format_tag && (t.ai_skip_media || !t.ai_enabled)).length,
    empty: all.filter((t) => (t.count || 0) === 0).length,
  };
}

export async function reloadTagsFromServer(fallbackWdStatus = null) {
  const [data, wd] = await Promise.all([
    api.listTags(false),
    api.getWdStatus().catch(() => fallbackWdStatus),
  ]);
  applyTagsPayload(data);
  events.emit('tags:changed', { silent: false });
  return wd;
}
