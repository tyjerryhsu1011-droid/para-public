// Tag Studio 草稿會話池、標籤篩選統計與狀態匯出

import { api } from '../../api.js';
import { applyTagsPayload, events, state } from '../../core/store.js';

export const SUBJECTIVE_RE = /(好看|喜歡|最愛|精選|不錯|色情|瑟瑟|很色|推薦|收藏)/;

const studioSessions = new Map();
const wdDraftStore = new Map();
let _studioStateListener = null;

export function getStudioSession(tagId) {
  return studioSessions.get(tagId) || null;
}

export function getOrCreateTagSession(tagId) {
  let s = studioSessions.get(tagId);
  if (!s) {
    s = { draft: null };
    studioSessions.set(tagId, s);
  }
  return s;
}

export function getWdDraftStore() {
  return wdDraftStore;
}

export function setTagStudioStateChangeHandler(fn) {
  _studioStateListener = typeof fn === 'function' ? fn : null;
}

export function notifyStudioState() {
  _studioStateListener?.();
}

export function getTagStudioBadgeState() {
  let hasDraft = false;
  for (const s of studioSessions.values()) {
    if (s.draft?.dirty) {
      hasDraft = true;
      break;
    }
  }
  return {
    streaming: false,
    hasContent: hasDraft,
  };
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
