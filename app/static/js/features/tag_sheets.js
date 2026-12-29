// 標籤搜尋篩選、單張打標籤與「同頁加減三態」批次標籤抽屜

import { api, escapeHtml } from '../api.js';
import { dom } from '../core/dom.js';
import { closeModal, closeSubmodal, openModal, openSubmodal } from '../core/modal_manager.js';
import { events, getSingleContextTag, getUntaggedFallback, state } from '../core/store.js';
import { performUndo, pushUndo } from '../core/undo_stack.js';
import { icon, ICONS } from '../ui/icons.js';
import { mountTagChipPicker } from '../ui/tag_chip_picker.js';
import { toast } from '../ui/toast.js';
import { openCollectionEditorModal } from './collections_sheet.js';
import { formatLogicNotice } from './logic_rules_sheet.js';

const SORT_OPTIONS = [
  { value: 'hot', label: '熱度' },
  { value: 'newest', label: '最新' },
  { value: 'random', label: '隨機' },
  { value: 'ai_low_conf', label: '低信心' },
];

const TYPE_OPTIONS = [
  { value: 'all', label: '全' },
  { value: 'static', label: '靜圖' },
  { value: 'gif', label: 'GIF' },
  { value: 'video', label: '片' },
];

const STATUS_OPTIONS = [
  { value: 'all', label: '全部' },
  { value: 'ai_pending', label: 'AI 待審' },
  { value: 'unreviewed', label: '未審' },
];

export function openTagSearchSheet({ onNavigateGallery, onOpenTagStudio, onSavedCollection } = {}) {
  const isGallery = state.view === 'gallery';
  const selectedIds = new Set(isGallery && !state.query.untagged ? state.query.tagIds : []);
  let matchMode = isGallery ? state.query.match : 'all';
  let sortMode = isGallery && SORT_OPTIONS.some((o) => o.value === state.sort) ? state.sort : 'hot';
  let typeFilter = isGallery && TYPE_OPTIONS.some((o) => o.value === state.typeFilter) ? state.typeFilter : 'all';
  const rawAiFilter = isGallery ? (state.query.aiFilter || 'all') : 'all';
  let aiFilter = rawAiFilter === 'ai_pending_in_tag' ? 'ai_pending' : (STATUS_OPTIONS.some((o) => o.value === rawAiFilter) ? rawAiFilter : 'all');
  const untaggedCount = getUntaggedFallback().count || 0;

  openModal('tag-search', `
    <div class="sheet">
      <div class="sheet-header">
        <h2 class="sheet-title">${isGallery ? '篩選' : '搜尋篩選'}</h2>
        <div class="ts-sheet-head-actions">
          <button type="button" class="btn btn-ghost btn-sm" id="ts-open-studio">管理標籤</button>
          <button type="button" class="icon-btn" data-close-modal aria-label="關閉">${ICONS.close}</button>
        </div>
      </div>
      <div class="sheet-body">
        <div class="quick-scope-row">
          <button type="button" class="quick-scope-btn" id="ts-go-untagged">
            <span>無標籤</span>
            <span class="quick-scope-count">${untaggedCount}</span>
          </button>
          ${state.aiPendingReviewCount > 0 ? `
            <button type="button" class="quick-scope-btn is-ai-scope" id="ts-go-ai-pending">
              <span class="ico-row">${icon('ai', 'is-sm')}<span>AI 待審</span></span>
              <span class="quick-scope-count">${state.aiPendingReviewCount}</span>
            </button>
          ` : ''}
          <button type="button" class="quick-scope-btn" id="ts-go-all">
            <span>全部</span>
            <span class="quick-scope-count">${state.totalCount}</span>
          </button>
        </div>

        <div class="ts-filter-seg-block">
          <div class="ts-filter-row">
            <span class="ts-filter-label">排序</span>
            <div class="seg-group ts-seg-group">
              ${SORT_OPTIONS.map((o) => `<button type="button" class="seg-btn ${sortMode === o.value ? 'active' : ''}" data-ts-sort="${o.value}">${o.label}</button>`).join('')}
            </div>
          </div>
          <div class="ts-filter-row">
            <span class="ts-filter-label">類型</span>
            <div class="seg-group ts-seg-group">
              ${TYPE_OPTIONS.map((o) => `<button type="button" class="seg-btn ${typeFilter === o.value ? 'active' : ''}" data-ts-type="${o.value}">${o.label}</button>`).join('')}
            </div>
          </div>
          <div class="ts-filter-row">
            <span class="ts-filter-label">狀態</span>
            <div class="seg-group ts-seg-group">
              ${STATUS_OPTIONS.map((o) => `<button type="button" class="seg-btn ${aiFilter === o.value ? 'active' : ''}" data-ts-status="${o.value}">${o.label}</button>`).join('')}
            </div>
          </div>
        </div>

        <div id="ts-match-wrap" class="search-match-row ${selectedIds.size >= 2 ? '' : 'hidden'}">
          <span class="search-match-label">比對</span>
          <div class="seg-group">
            <button type="button" class="seg-btn ${matchMode === 'all' ? 'active' : ''}" data-ts-match="all">同時符合</button>
            <button type="button" class="seg-btn ${matchMode === 'any' ? 'active' : ''}" data-ts-match="any">任一</button>
          </div>
        </div>

        <div id="ts-picker-host"></div>
      </div>
      <div class="sheet-footer ts-search-footer">
        <button type="button" class="btn btn-secondary btn-sm ts-save-col-btn" id="ts-save-col-btn">${icon('layers', 'is-xs')}<span>存為集合</span></button>
        <button type="button" class="btn btn-secondary" id="ts-clear-btn">清除</button>
        <button type="button" class="btn btn-primary ts-apply-btn" id="ts-apply-btn">套用</button>
      </div>
    </div>
  `);

  const matchWrap = dom.modalRoot.querySelector('#ts-match-wrap');
  const saveColBtn = dom.modalRoot.querySelector('#ts-save-col-btn');
  const clearBtn = dom.modalRoot.querySelector('#ts-clear-btn');
  const applyBtn = dom.modalRoot.querySelector('#ts-apply-btn');

  const syncSegActive = (attr, value) => {
    dom.modalRoot.querySelectorAll(`[${attr}]`).forEach((b) => {
      b.classList.toggle('active', b.getAttribute(attr) === value);
    });
  };

  const updateFooter = () => {
    const n = selectedIds.size;
    matchWrap.classList.toggle('hidden', n < 2);
    if (saveColBtn) saveColBtn.disabled = n === 0;
    const hasCustomFilter = n > 0 || typeFilter !== 'all' || aiFilter !== 'all' || sortMode !== 'hot';
    clearBtn.disabled = !hasCustomFilter;
    applyBtn.textContent = n === 0 ? '套用' : `套用 (${n})`;
  };

  const picker = mountTagChipPicker({
    container: dom.modalRoot.querySelector('#ts-picker-host'),
    selectedIds,
    allowCreate: false,
    showCounts: true,
    placeholder: '搜尋標籤…',
    onChange: updateFooter,
  });

  const bindSeg = (attr, setter) => {
    dom.modalRoot.querySelectorAll(`[${attr}]`).forEach((btn) => {
      btn.addEventListener('click', () => {
        const val = btn.getAttribute(attr);
        setter(val);
        syncSegActive(attr, val);
        updateFooter();
      });
    });
  };
  bindSeg('data-ts-sort', (v) => { sortMode = v; });
  bindSeg('data-ts-type', (v) => { typeFilter = v; });
  bindSeg('data-ts-status', (v) => { aiFilter = v; });
  bindSeg('data-ts-match', (v) => { matchMode = v; });

  dom.modalRoot.querySelector('#ts-open-studio')?.addEventListener('click', () => {
    closeModal();
    onOpenTagStudio?.();
  });
  dom.modalRoot.querySelector('#ts-go-untagged')?.addEventListener('click', () => {
    closeModal();
    onNavigateGallery?.({ untagged: true, tagIds: [], match: 'all', aiFilter: 'all', sort: sortMode, typeFilter, collectionName: '' });
  });
  dom.modalRoot.querySelector('#ts-go-ai-pending')?.addEventListener('click', () => {
    closeModal();
    onNavigateGallery?.({ untagged: false, tagIds: [], match: 'all', aiFilter: 'ai_pending', sort: 'ai_low_conf', typeFilter, collectionName: '' });
  });
  dom.modalRoot.querySelector('#ts-go-all')?.addEventListener('click', () => {
    closeModal();
    onNavigateGallery?.({ untagged: false, tagIds: [], match: 'all', aiFilter: 'all', sort: sortMode, typeFilter, collectionName: '' });
  });
  saveColBtn?.addEventListener('click', () => {
    if (selectedIds.size === 0) return;
    openCollectionEditorModal({
      useSubmodal: true,
      initialQuery: {
        tag_ids: [...selectedIds],
        match_mode: matchMode,
        sort_mode: sortMode === 'ai_low_conf' ? 'hot' : sortMode,
        type_filter: typeFilter,
      },
      onSaved: (col) => {
        events.emit('tags:changed', { silent: true });
        onSavedCollection?.(col);
      },
    });
  });
  clearBtn.addEventListener('click', () => {
    selectedIds.clear();
    matchMode = 'all';
    sortMode = 'hot';
    typeFilter = 'all';
    aiFilter = 'all';
    syncSegActive('data-ts-match', matchMode);
    syncSegActive('data-ts-sort', sortMode);
    syncSegActive('data-ts-type', typeFilter);
    syncSegActive('data-ts-status', aiFilter);
    picker.render();
    updateFooter();
  });
  applyBtn.addEventListener('click', () => {
    const ids = [...selectedIds];
    closeModal();
    onNavigateGallery?.({
      untagged: false,
      tagIds: ids,
      match: matchMode,
      aiFilter,
      sort: sortMode,
      typeFilter,
      collectionName: '',
    });
  });

  updateFooter();
}

export function openItemTagsSheet(item, { onUpdated } = {}) {
  const selectedIds = new Set(item.tag_ids || []);
  const prevSnapshot = {
    tag_ids: [...(item.tag_ids || [])],
    tag_details: (item.tag_details || []).map((d) => ({ ...d })),
    reviewed_at: item.reviewed_at ?? null,
  };

  openSubmodal(`
    <div class="sheet is-translucent-tags">
      <div class="sheet-header">
        <h2 class="sheet-title">標籤</h2>
        <button type="button" class="icon-btn" data-close-submodal aria-label="關閉">${ICONS.close}</button>
      </div>
      <div class="sheet-body">
        ${item.has_ai_tags ? `
          <div class="ts-ai-cleanup-box" style="margin-bottom:12px">
            <div class="ts-ai-cleanup-title">${icon('ai', 'is-md')}<span>AI 標籤 (${item.ai_tag_count || 1})</span></div>
            <div class="ts-ai-cleanup-actions">
              <button type="button" class="btn btn-secondary btn-sm" id="it-confirm-ai">${icon('check')}<span>確認</span></button>
              <button type="button" class="btn btn-danger-mini" id="it-strip-ai">${icon('broom')}<span>拔除</span></button>
            </div>
          </div>
        ` : ''}
        <div id="it-picker-host"></div>
        <div id="it-hint" class="form-hint" style="margin-top:8px"></div>
      </div>
      <div class="sheet-footer">
        <button type="button" class="btn btn-secondary" data-close-submodal>取消</button>
        <button type="button" class="btn btn-primary" id="it-save-btn" style="flex:1">套用</button>
      </div>
    </div>
  `, null, { clearBackdrop: true });

  const hintEl = dom.submodalRoot.querySelector('#it-hint');
  const updateHint = () => {
    hintEl.textContent = selectedIds.size === 0 ? '無標籤' : `已選 ${selectedIds.size}`;
  };
  mountTagChipPicker({
    container: dom.submodalRoot.querySelector('#it-picker-host'),
    selectedIds,
    onChange: updateHint,
    onTagCreated: () => events.emit('tags:changed', { silent: true }),
  });
  updateHint();

  const applyAndPushUndo = (res, msg) => {
    pushUndo({
      label: msg,
      undo: async () => {
        const restored = await api.setMediaTags(item.id, prevSnapshot.tag_ids, {
          tag_entries: prevSnapshot.tag_details,
          reviewed_at: prevSnapshot.reviewed_at,
          update_reviewed: true,
          apply_logic: false,
        });
        onUpdated?.(item.id, restored);
        events.emit('tags:changed', { silent: true });
      },
    });
    onUpdated?.(item.id, res);
    events.emit('tags:changed', { silent: true });
    toast(msg, { undoLabel: '撤銷', onUndo: () => performUndo() });
  };

  dom.submodalRoot.querySelector('#it-strip-ai')?.addEventListener('click', async () => {
    try {
      const res = await api.patchMediaTags(item.id, { strip_all_ai: true });
      closeSubmodal();
      applyAndPushUndo(res, '已拔除 AI 標籤');
    } catch (err) {
      toast(err.detail || '拔除失敗', true);
    }
  });

  dom.submodalRoot.querySelector('#it-confirm-ai')?.addEventListener('click', async () => {
    try {
      const res = await api.patchMediaTags(item.id, { confirm_all_ai: true, mark_reviewed: true });
      closeSubmodal();
      applyAndPushUndo(res, '已確認標籤');
    } catch (err) {
      toast(err.detail || '操作失敗', true);
    }
  });

  const saveBtn = dom.submodalRoot.querySelector('#it-save-btn');
  saveBtn.addEventListener('click', async () => {
    saveBtn.disabled = true;
    saveBtn.textContent = '套用中…';
    try {
      const res = await api.setMediaTags(item.id, [...selectedIds]);
      closeSubmodal();
      applyAndPushUndo(res, `已更新標籤${formatLogicNotice(res)}`);
    } catch (err) {
      toast(err.detail || '更新標籤失敗', true);
      saveBtn.disabled = false;
      saveBtn.textContent = '套用';
    }
  });
}

export function openBatchTagsSheet(mediaIds, { onDone } = {}) {
  const addIds = new Set();
  const removeIds = new Set();
  const ctxTag = getSingleContextTag();
  const showQuickRemoveCtx = ctxTag && ctxTag.id !== '__untagged__';

  openModal('batch-tags', `
    <div class="sheet">
      <div class="sheet-header">
        <h2 class="sheet-title">批量標籤（${mediaIds.length}）</h2>
        <button type="button" class="icon-btn" data-close-modal aria-label="關閉">${ICONS.close}</button>
      </div>
      <div class="sheet-body">
        <p class="form-hint" style="margin:0 0 10px">
          <strong style="color:#7be098">+ 加入</strong> · <strong style="color:#ff827a">− 移除</strong>
        </p>
        ${showQuickRemoveCtx ? `
          <button type="button" class="btn btn-danger-outline btn-sm btn-block" id="bt-quick-rem-ctx" style="margin-bottom:12px">
            移除「${escapeHtml(ctxTag.name)}」(${mediaIds.length})
          </button>
        ` : ''}
        <div id="bt-picker-host"></div>
        <div id="bt-summary" class="form-hint" style="margin-top:10px"></div>
      </div>
      <div class="sheet-footer">
        <button type="button" class="btn btn-secondary" data-close-modal>取消</button>
        <button type="button" class="btn btn-primary" id="bt-apply-btn" style="flex:1" disabled>套用</button>
      </div>
    </div>
  `);

  const summaryEl = dom.modalRoot.querySelector('#bt-summary');
  const applyBtn = dom.modalRoot.querySelector('#bt-apply-btn');

  const updateSummary = () => {
    const a = addIds.size;
    const r = removeIds.size;
    applyBtn.disabled = a === 0 && r === 0;
    const parts = [];
    if (a > 0) parts.push(`+${a}`);
    if (r > 0) parts.push(`−${r}`);
    summaryEl.textContent = parts.length > 0 ? parts.join(' / ') : '';
  };

  mountTagChipPicker({
    container: dom.modalRoot.querySelector('#bt-picker-host'),
    mode: 'tristate',
    addIds,
    removeIds,
    onChange: updateSummary,
    onTagCreated: () => events.emit('tags:changed', { silent: true }),
  });
  updateSummary();

  dom.modalRoot.querySelector('#bt-quick-rem-ctx')?.addEventListener('click', async () => {
    try {
      const res = await api.batchUpdateMediaTags({ media_ids: mediaIds, remove_tag_ids: [ctxTag.id] });
      closeModal();
      toast(`已從 ${mediaIds.length} 項移除「${ctxTag.name}」${formatLogicNotice(res)}`, {
        undoLabel: '撤銷',
        onUndo: () => performUndo(),
      });
      onDone?.({ addTagIds: [], removeTagIds: [ctxTag.id], mediaIds, res });
    } catch (err) {
      toast(err.detail || '移除失敗', true);
    }
  });

  applyBtn.addEventListener('click', async () => {
    applyBtn.disabled = true;
    applyBtn.textContent = '套用中…';
    try {
      const res = await api.batchUpdateMediaTags({
        media_ids: mediaIds,
        add_tag_ids: [...addIds],
        remove_tag_ids: [...removeIds],
      });
      closeModal();
      toast(`已更新 ${mediaIds.length} 項標籤（+${addIds.size} / −${removeIds.size}）${formatLogicNotice(res)}`, {
        undoLabel: '撤銷',
        onUndo: () => performUndo(),
      });
      onDone?.({ addTagIds: [...addIds], removeTagIds: [...removeIds], mediaIds, res });
    } catch (err) {
      toast(err.detail || '批次更新失敗', true);
      updateSummary();
    }
  });
}
