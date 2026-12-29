// 集中式前端狀態與輕量事件匯流排

import { UNTAGGED_ID } from '../api.js';
import { consumeShareTargetUrl } from './dom.js';

export const state = {
  auth: {
    initialized: true,
    is_local: false,
    device_paired: false,
    authenticated: false,
    has_passkey: false,
    can_use_passkey: false,
    idle_lock_seconds: 300,
    tailscale_origin: '',
    thumb_preview_mode: 'blur',
    thumb_blur_level: 'medium',
  },
  view: 'home', // 'home' | 'gallery'
  hasLoadedHome: false,
  untagged: null,
  totalCount: 0,
  aiPendingReviewCount: 0,
  unreviewedCount: 0,
  untaggedAiSkippedCount: 0,
  logicRulesCount: 0,
  tags: [],
  collections: [],
  activeCollectionName: '',
  query: {
    untagged: false,
    tagIds: [],
    match: 'all',
    aiFilter: 'all',
    excludeTags: [],
  },
  items: [],
  sort: 'newest', // 'hot' | 'newest' | 'oldest' | 'random' | 'ai_low_conf'
  typeFilter: 'all', // 'all' | 'static' | 'gif' | 'video' | 'image'
  randomSeed: null,
  selectMode: false,
  selectedIds: new Set(),
  lastSelectedIdx: -1,
  jobs: [],
  downloadsOpen: false,
  aiStatus: null,
  modalType: null,
  homeScrollY: 0,
  masonryCols: 0,
  lastActiveAt: Date.now(),
  pendingSharedUrl: consumeShareTargetUrl(),
  clipUrl: '',
  dismissedClipUrls: new Set(),
  thumbPreviewMode: 'blur', // 'blur' | 'clear'
  thumbBlurLevel: 'medium', // 'light' | 'medium' | 'strong'
  // 純記憶體單張文字擴寫快取（鎖定即歸零）
  expandCache: new Map(),
};

// ── 輕量 EventBus ──
const _listeners = new Map();

export const events = {
  on(name, fn) {
    if (!_listeners.has(name)) _listeners.set(name, new Set());
    _listeners.get(name).add(fn);
    return () => _listeners.get(name)?.delete(fn);
  },
  emit(name, payload) {
    const set = _listeners.get(name);
    if (!set) return;
    for (const fn of [...set]) {
      try {
        fn(payload);
      } catch (err) {
        console.error(`[para:event ${name}]`, err);
      }
    }
  },
};

// ── 標籤狀態輔助函式 ──
export function getUntaggedFallback() {
  return state.untagged || {
    id: UNTAGGED_ID,
    name: '無標籤',
    count: 0,
    image_count: 0,
    video_count: 0,
    has_custom_cover: false,
    cover_url: null,
    focal_x: 50,
    focal_y: 50,
  };
}

export function findTagById(id) {
  if (id === UNTAGGED_ID) return getUntaggedFallback();
  return state.tags.find((t) => t.id === id) || null;
}

export function getTagNames(tagIds) {
  if (!Array.isArray(tagIds) || tagIds.length === 0) return [];
  const names = [];
  for (const id of tagIds) {
    const t = findTagById(id);
    if (t) names.push(t.name);
  }
  return names;
}

export function getTagDetailsWithNames(item) {
  const details = Array.isArray(item?.tag_details) && item.tag_details.length > 0
    ? item.tag_details
    : (item?.tag_ids || []).map((id) => ({ tag_id: id, source: 'manual', confidence: null, evidence: '' }));
  const out = [];
  for (const d of details) {
    const t = findTagById(d.tag_id);
    if (!t) continue;
    out.push({
      tag_id: d.tag_id,
      name: t.name,
      source: d.source || (t.is_format_tag ? 'auto_format' : 'manual'),
      confidence: d.confidence,
      evidence: d.evidence || '',
      is_format_tag: Boolean(t.is_format_tag),
    });
  }
  return out;
}

export function getSingleContextTag() {
  if (state.query.untagged) return getUntaggedFallback();
  if (state.query.tagIds.length === 1) return findTagById(state.query.tagIds[0]);
  return null;
}

export function getDefaultAddTagIds() {
  if (state.view === 'gallery' && !state.query.untagged && state.query.tagIds.length > 0) {
    return [...state.query.tagIds];
  }
  return [];
}

export function getGalleryTitle() {
  if (state.activeCollectionName) return state.activeCollectionName;
  if (state.query.untagged) return '無標籤';
  if (state.query.tagIds.length === 0) {
    if (state.query.aiFilter === 'ai_pending') return 'AI 待審核';
    if (state.query.aiFilter === 'unreviewed') return '尚未整理';
    return '全部圖影';
  }
  const names = state.query.tagIds.map((id) => findTagById(id)?.name).filter(Boolean);
  if (names.length === 0) return '篩選結果';
  if (names.length === 1) return names[0];
  const sep = state.query.match === 'any' ? ' / ' : ' + ';
  if (names.length <= 2) return names.join(sep);
  return `${names[0]}${sep}${names[1]} +${names.length - 2}`;
}

export function applyTagsPayload(data) {
  state.untagged = data.untagged || getUntaggedFallback();
  state.totalCount = Number(data.total_count) || 0;
  state.aiPendingReviewCount = Number(data.ai_pending_review_count) || 0;
  state.unreviewedCount = Number(data.unreviewed_count) || 0;
  state.untaggedAiSkippedCount = Number(data.untagged_ai_skipped_count) || 0;
  state.logicRulesCount = Number(data.logic_rules_count) || 0;
  state.tags = data.tags || [];
  if (Array.isArray(data.collections)) state.collections = data.collections;
  state.hasLoadedHome = true;
}

export function upsertTagInState(tag) {
  if (!tag) return;
  if (tag.id === UNTAGGED_ID) {
    state.untagged = tag;
    return;
  }
  const idx = state.tags.findIndex((t) => t.id === tag.id);
  if (idx >= 0) state.tags[idx] = { ...state.tags[idx], ...tag };
  else state.tags.push(tag);
}

export function upsertCollectionInState(col) {
  if (!col || !col.id) return;
  const idx = state.collections.findIndex((c) => c.id === col.id);
  if (idx >= 0) state.collections[idx] = { ...state.collections[idx], ...col };
  else state.collections.push(col);
}

export function tagsSignature(untagged, totalCount, tags, aiPending = 0, collections = null) {
  const u = untagged || {};
  const list = (tags || [])
    .map((t) => `${t.id}:${t.name}:${t.count}:${t.ai_count || 0}:${t.pinned ? 1 : 0}:${t.has_prompt ? 1 : 0}:${t.has_wd_rule ? 1 : 0}:${t.cover_url || ''}:${t.focal_x}:${t.focal_y}`)
    .join('|');
  const cols = (collections || state.collections || [])
    .map((c) => `${c.id}:${c.name}:${c.count || 0}:${(c.tag_ids || []).join(',')}:${c.match_mode || ''}:${c.sort_mode || ''}:${c.type_filter || ''}:${c.cover_url || ''}:${c.focal_x ?? 50}:${c.focal_y ?? 50}`)
    .join('|');
  return `${totalCount}|${aiPending}|${u.count || 0}:${u.cover_url || ''}|${list}|${cols}`;
}
