// 媒體瀑布流視圖：4 態檔型篩選、AI 狀態濾鏡、Shift/長按區間選取、強化批次清理、原地 DOM 更新防回頂

import { api, escapeHtml, formatDuration } from '../api.js';
import { dom } from '../core/dom.js';
import { confirmDanger } from '../core/modal_manager.js';
import {
  events,
  findTagById,
  getDefaultAddTagIds,
  getSingleContextTag,
  getTagDetailsWithNames,
  state,
} from '../core/store.js';
import {
  ensureThumbPipeline,
  getRenderGen,
  invalidateMediaThumbs,
  observeThumbImages,
  resetViewMediaPipeline,
} from '../core/thumb_cache.js';
import { performUndo, pushUndo } from '../core/undo_stack.js';
import { icon, ICONS } from '../ui/icons.js';
import { toast } from '../ui/toast.js';
import { formatLogicNotice } from './logic_rules_sheet.js';

const CHUNK_SIZE = 48;

export function createGalleryView({
  renderTopbar,
  renderBottomBar,
  renderClipboard,
  openViewerAt,
  openAddSheet,
  openTagSearchSheet,
  openBatchTagsSheet,
  openTriage,
  onNavigateHome,
  scheduleHistorySync,
}) {
  let galleryRequestSeq = 0;
  let masonrySentinelObserver = null;
  let masonryResizeTimer = null;
  let batchQuickBusy = false;

  // 以 Map + 差量 Set 加速大量圖片多選同步（避免全選 5,000 張時全量掃描 DOM）
  const tileElMap = new Map();
  const renderedSelectedIds = new Set();

  const masonryState = {
    gen: 0,
    isGrid: false,
    gridEl: null,
    colCount: 0,
    colHeights: [],
    colEls: [],
    renderedCount: 0,
    sentinelEl: null,
  };

  function getMasonryColumnCount() {
    const w = window.innerWidth;
    if (w >= 1880) return 7;
    if (w >= 1560) return 6;
    if (w >= 1280) return 5;
    if (w >= 960) return 4;
    if (w >= 640) return 3;
    return 2;
  }

  function openGallery({
    untagged = false,
    tagIds = [],
    wdTags = [],
    match = 'all',
    aiFilter = 'all',
    sort = 'newest',
    typeFilter = 'all',
    collectionName = '',
    excludeTags = [],
  } = {}) {
    if (state.view === 'home') {
      state.homeScrollY = window.scrollY || 0;
    }
    state.view = 'gallery';
    state.activeCollectionName = collectionName || '';
    const cleanWdTags = Array.isArray(wdTags) ? wdTags.map((t) => String(t || '').trim().toLowerCase()).filter(Boolean) : [];
    state.query = {
      untagged: Boolean(untagged),
      tagIds: untagged ? [] : [...tagIds],
      wdTags: untagged ? [] : [...new Set(cleanWdTags)],
      match: match === 'any' ? 'any' : 'all',
      aiFilter: aiFilter || 'all',
      excludeTags: Array.isArray(excludeTags) ? [...excludeTags] : [],
    };
    state.items = [];
    state.sort = sort || 'newest';
    state.typeFilter = typeFilter || 'all';
    state.randomSeed = null;
    state.selectMode = false;
    state.selectedIds.clear();
    state.lastSelectedIdx = -1;

    resetViewMediaPipeline();
    const singleTag = getSingleContextTag();
    const isPlainAll = !state.query.untagged && state.query.tagIds.length === 0 && state.query.wdTags.length === 0;
    const initialCount = singleTag ? (singleTag.count ?? 0) : (isPlainAll ? state.totalCount : 0);
    renderTopbar(initialCount);
    renderBottomBar();
    renderClipboard();
    dom.content.innerHTML = '<div class="loading-hint">載入中…</div>';
    window.scrollTo(0, 0);
    scheduleHistorySync();

    loadGallery();
  }

  async function loadGallery({ preserveScroll = false } = {}) {
    const savedScrollY = preserveScroll ? window.scrollY : 0;
    const reqId = ++galleryRequestSeq;
    try {
      const res = await api.queryMedia({
        tagIds: state.query.tagIds,
        wdTags: state.query.wdTags,
        untagged: state.query.untagged,
        match: state.query.match,
        sort: state.sort,
        type: state.typeFilter,
        aiFilter: state.query.aiFilter,
        excludeTags: state.query.excludeTags,
        seed: state.randomSeed,
      });
      if (reqId !== galleryRequestSeq || state.view !== 'gallery') return;

      state.items = res.items || [];
      const validIds = new Set(state.items.map((i) => i.id));
      for (const id of [...state.selectedIds]) {
        if (!validIds.has(id)) state.selectedIds.delete(id);
      }
      renderTopbar();
      renderBottomBar();
      renderMasonry();
      if (preserveScroll && savedScrollY > 0) {
        const need = savedScrollY + window.innerHeight;
        while (
          masonryState.renderedCount < state.items.length
          && document.documentElement.scrollHeight < need
        ) {
          appendMasonryChunk();
        }
        requestAnimationFrame(() => window.scrollTo(0, savedScrollY));
      }
    } catch (err) {
      if (reqId !== galleryRequestSeq) return;
      if (err.status === 401) return;
      const reason = err?.detail || '無法讀取媒體清單，請稍後再試';
      if (state.items.length > 0) {
        toast(reason, true);
        return;
      }
      dom.content.innerHTML = `
        <div class="empty-state">
          <div class="empty-state-icon">${ICONS.warn}</div>
          <h3>圖片清單載入失敗</h3>
          <p>${escapeHtml(reason)}</p>
          <div class="empty-actions">
            <button type="button" class="btn btn-primary" id="gal-retry">再試一次</button>
            ${onNavigateHome ? '<button type="button" class="btn btn-secondary" id="gal-back-home">回標籤牆</button>' : ''}
          </div>
        </div>
      `;
      dom.content.querySelector('#gal-retry')?.addEventListener('click', () => {
        dom.content.innerHTML = '<div class="loading-hint">載入中…</div>';
        loadGallery();
      });
      dom.content.querySelector('#gal-back-home')?.addEventListener('click', () => onNavigateHome?.());
    }
  }

  function applyTileSelectedState(tile, isSel) {
    if (!tile) return;
    tile.classList.toggle('selected', isSel);
    const chk = tile.querySelector('.select-check');
    if (chk) {
      chk.innerHTML = isSel ? ICONS.check : '';
      chk.setAttribute('aria-pressed', isSel ? 'true' : 'false');
    }
  }

  function syncSelectionUi() {
    const masonryEl = dom.content.querySelector('.masonry, .untagged-grid');
    if (!masonryEl) return;
    masonryEl.classList.toggle('select-mode', state.selectMode);

    if (!state.selectMode) {
      for (const id of renderedSelectedIds) {
        applyTileSelectedState(tileElMap.get(id), false);
      }
      renderedSelectedIds.clear();
      return;
    }

    for (const id of [...renderedSelectedIds]) {
      if (!state.selectedIds.has(id)) {
        applyTileSelectedState(tileElMap.get(id), false);
        renderedSelectedIds.delete(id);
      }
    }
    for (const id of state.selectedIds) {
      if (!renderedSelectedIds.has(id)) {
        const tile = tileElMap.get(id);
        if (tile) {
          applyTileSelectedState(tile, true);
          renderedSelectedIds.add(id);
        }
      }
    }
  }

  function enterSelectMode() {
    if (state.items.length === 0) {
      toast('目前清單沒有可勾選的項目');
      return;
    }
    state.selectMode = true;
    state.selectedIds.clear();
    state.lastSelectedIdx = -1;
    syncSelectionUi();
    renderBottomBar();
    scheduleHistorySync();
  }

  function exitSelectMode() {
    state.selectMode = false;
    state.selectedIds.clear();
    state.lastSelectedIdx = -1;
    syncSelectionUi();
    renderBottomBar();
    scheduleHistorySync();
  }

  function selectRangeBetweenIndices(a, b) {
    const lo = Math.max(0, Math.min(a, b));
    const hi = Math.min(state.items.length - 1, Math.max(a, b));
    for (let i = lo; i <= hi; i += 1) {
      state.selectedIds.add(state.items[i].id);
    }
    syncSelectionUi();
    updateBatchControls();
  }

  function selectRangeFromSelectedBounds() {
    const idxs = [];
    state.items.forEach((it, i) => {
      if (state.selectedIds.has(it.id)) idxs.push(i);
    });
    if (idxs.length < 2) {
      toast('請先勾選區間的頭與尾共 2 張，再點「選區間」');
      return;
    }
    selectRangeBetweenIndices(idxs[0], idxs[idxs.length - 1]);
    toast(`已連選 ${state.selectedIds.size} 項`);
  }

  function toggleSelectAll() {
    if (state.selectedIds.size === state.items.length && state.items.length > 0) {
      state.selectedIds.clear();
    } else {
      for (const it of state.items) state.selectedIds.add(it.id);
    }
    syncSelectionUi();
    updateBatchControls();
  }

  function updateBatchControls() {
    const count = state.selectedIds.size;
    const countEl = dom.bottomBar.querySelector('#bb-batch-count');
    if (countEl) countEl.textContent = `已選 ${count} 張`;
    ['#bb-batch-tags', '#bb-batch-strip-ai', '#bb-batch-confirm', '#bb-batch-ai', '#bb-batch-delete', '#bb-qtag-more'].forEach((sel) => {
      const el = dom.bottomBar.querySelector(sel);
      if (el) el.disabled = count === 0;
    });
    const aiSelectedCount = state.items.filter((it) => state.selectedIds.has(it.id) && it.has_ai_tags).length;
    const stripBtn = dom.bottomBar.querySelector('#bb-batch-strip-ai');
    if (stripBtn) {
      stripBtn.disabled = count === 0 || aiSelectedCount === 0;
      const lbl = stripBtn.querySelector('.btn-lbl');
      if (lbl) lbl.textContent = aiSelectedCount > 0 ? `移除 AI 標籤 (${aiSelectedCount})` : '移除 AI 標籤';
    }
    const confirmBtn = dom.bottomBar.querySelector('#bb-batch-confirm');
    if (confirmBtn) {
      const lbl = confirmBtn.querySelector('.btn-lbl');
      if (lbl) lbl.textContent = aiSelectedCount > 0 ? `AI 標籤正確 (${aiSelectedCount})` : 'AI 標籤正確';
    }
    dom.bottomBar.querySelectorAll('[data-qtag-id]').forEach((el) => {
      el.disabled = count === 0 || batchQuickBusy;
    });
    const allBtn = dom.bottomBar.querySelector('#bb-batch-all');
    if (allBtn) allBtn.textContent = (count === state.items.length && count > 0) ? '全不選' : '全選';
  }

  function renderTileTagStrip(tile, item) {
    if (!tile || !item) return;
    let strip = tile.querySelector('.tile-tags-strip');
    if (!strip) {
      strip = document.createElement('div');
      strip.className = 'tile-tags-strip';
      tile.appendChild(strip);
    }
    const contentTags = getTagDetailsWithNames(item).filter((d) => !d.is_format_tag);
    if (contentTags.length === 0) {
      strip.innerHTML = '<span class="tile-tag-mini is-empty">未加標籤</span>';
    } else {
      const head = contentTags.slice(0, 2);
      const rest = contentTags.length - head.length;
      strip.innerHTML = head
        .map((d) => `<span class="tile-tag-mini${d.source === 'ai' ? ' is-ai' : ''}">${escapeHtml(d.name)}</span>`)
        .join('') + (rest > 0 ? `<span class="tile-tag-mini">+${rest}</span>` : '');
    }

    // 同步原地刷新 AI 徽章（例如升級為人工或新加標籤後）
    const existingAi = tile.querySelector('.tile-ai-pill');
    if (item.has_ai_tags) {
      const isLow = item.ai_min_confidence !== null && item.ai_min_confidence !== undefined && item.ai_min_confidence < 0.72;
      const badge = existingAi || document.createElement('span');
      badge.className = `tile-ai-pill${isLow ? ' is-low' : ''}`;
      badge.innerHTML = `${icon('ai', 'is-xs')}<span>${item.ai_tag_count || 1}</span>`;
      if (!existingAi) tile.appendChild(badge);
    } else if (existingAi) {
      existingAi.remove();
    }
  }

  function applyLocalBatchTagsInPlace(mediaIds, { addTagIds = [], removeTagIds = [] } = {}) {
    const idSet = new Set(mediaIds);
    const addSet = new Set(addTagIds);
    const remSet = new Set(removeTagIds);
    for (const item of state.items) {
      if (!idSet.has(item.id)) continue;
      let details = Array.isArray(item.tag_details) && item.tag_details.length > 0
        ? item.tag_details.map((d) => ({ ...d }))
        : (item.tag_ids || []).map((tid) => ({ tag_id: tid, source: 'manual', confidence: null, evidence: '' }));

      if (remSet.size > 0) {
        details = details.filter((d) => !remSet.has(d.tag_id));
      }
      for (const tid of addSet) {
        const hit = details.find((d) => d.tag_id === tid);
        if (hit) {
          if (hit.source === 'ai') {
            hit.source = 'manual';
            hit.confidence = null;
          }
        } else {
          details.push({ tag_id: tid, source: 'manual', confidence: null, evidence: '' });
        }
      }
      item.tag_details = details;
      item.tag_ids = details.map((d) => d.tag_id);
      item.has_ai_tags = details.some((d) => d.source === 'ai');
      item.ai_tag_count = details.filter((d) => d.source === 'ai').length;

      const tile = dom.content.querySelector(`.media-tile[data-media-id="${CSS.escape(item.id)}"]`);
      if (tile) renderTileTagStrip(tile, item);
    }
  }

  function applyServerItemTagsMap(itemTagsMap) {
    if (!itemTagsMap || typeof itemTagsMap !== 'object') return;
    for (const item of state.items) {
      const next = itemTagsMap[item.id];
      if (!next) continue;
      const details = Array.isArray(next.tag_details) ? next.tag_details : [];
      item.tag_details = details;
      item.tag_ids = Array.isArray(next.tag_ids) ? [...next.tag_ids] : details.map((d) => d.tag_id);
      item.has_ai_tags = details.some((d) => d.source === 'ai');
      item.ai_tag_count = details.filter((d) => d.source === 'ai').length;
      const tile = dom.content.querySelector(`.media-tile[data-media-id="${CSS.escape(item.id)}"]`);
      if (tile) renderTileTagStrip(tile, item);
    }
  }

  function snapshotItemsForUndo(mediaIds) {
    const idSet = new Set(mediaIds);
    return state.items
      .filter((x) => idSet.has(x.id))
      .map((x) => ({
        id: x.id,
        tag_ids: [...(x.tag_ids || [])],
        tag_details: (x.tag_details || []).map((d) => ({ ...d })),
        reviewed_at: x.reviewed_at ?? null,
      }));
  }

  async function restoreItemsSnapshots(snaps) {
    const restoredMap = {};
    for (const s of snaps) {
      const r = await api.setMediaTags(s.id, s.tag_ids, {
        tag_entries: s.tag_details,
        reviewed_at: s.reviewed_at ?? null,
        update_reviewed: true,
        apply_logic: false,
      });
      restoredMap[s.id] = {
        tag_ids: r.tag_ids,
        tag_details: r.tag_details,
        reviewed_at: r.reviewed_at ?? s.reviewed_at ?? null,
      };
    }
    events.emit('tags:changed', { silent: true });
    if (
      state.query.untagged
      || state.query.aiFilter === 'ai_pending'
      || state.query.aiFilter === 'ai_pending_in_tag'
      || state.query.aiFilter === 'unreviewed'
    ) {
      loadGallery({ preserveScroll: true });
    } else {
      applyServerItemTagsMap(restoredMap);
    }
  }

  async function batchQuickAddTag(tagId) {
    if (batchQuickBusy) return;
    const ids = [...state.selectedIds];
    if (ids.length === 0) return;
    const tag = findTagById(tagId);
    if (!tag) return;

    const prevSnaps = snapshotItemsForUndo(ids);

    batchQuickBusy = true;
    updateBatchControls();
    try {
      const res = await api.batchUpdateMediaTags({
        media_ids: ids,
        add_tag_ids: [tagId],
      });
      state.selectedIds.clear();
      state.lastSelectedIdx = -1;

      if (state.query.untagged) {
        removeTilesInPlace(ids);
      } else if (res.item_tags_map) {
        applyServerItemTagsMap(res.item_tags_map);
      } else {
        applyLocalBatchTagsInPlace(ids, { addTagIds: [tagId] });
      }
      if (state.selectMode) {
        syncSelectionUi();
        updateBatchControls();
      }
      events.emit('tags:changed', { silent: true });

      const changedSnaps = prevSnaps.filter((s) => {
        const nextIds = res.item_tags_map?.[s.id]?.tag_ids;
        if (!Array.isArray(nextIds)) return true;
        return nextIds.length !== s.tag_ids.length || nextIds.some((tid, i) => tid !== s.tag_ids[i]);
      });

      if (changedSnaps.length > 0) {
        pushUndo({
          label: `套用「${tag.name}」`,
          undo: () => restoreItemsSnapshots(changedSnaps),
        });
      }
      const logicHint = formatLogicNotice(res);
      toast(
        `已為 ${ids.length} 項加上「${tag.name}」${logicHint}`,
        changedSnaps.length > 0
          ? { undoLabel: '撤銷', onUndo: () => performUndo() }
          : undefined,
      );
    } catch (err) {
      toast(err.detail || '套用標籤失敗', true);
    } finally {
      batchQuickBusy = false;
      updateBatchControls();
    }
  }

  function removeTilesInPlace(mediaIds) {
    const removeSet = new Set(mediaIds);
    state.items = state.items.filter((x) => !removeSet.has(x.id));
    for (const id of removeSet) {
      state.selectedIds.delete(id);
      renderedSelectedIds.delete(id);
      const tile = tileElMap.get(id) || dom.content.querySelector(`.media-tile[data-media-id="${CSS.escape(id)}"]`);
      tile?.remove();
      tileElMap.delete(id);
    }
    // 重新對齊剩餘 tile 的 dataset.idx
    const indexMap = new Map(state.items.map((it, i) => [it.id, i]));
    dom.content.querySelectorAll('.media-tile').forEach((tile) => {
      const idx = indexMap.get(tile.dataset.mediaId);
      if (idx !== undefined) tile.dataset.idx = String(idx);
    });
    // 同步已渲染張數並重掛 sentinel，避免刪除後跳過後續圖片
    masonryState.renderedCount = dom.content.querySelectorAll('.media-tile').length;
    if (masonryState.renderedCount < state.items.length) {
      masonryState.sentinelEl?.classList.remove('hidden');
      if (masonrySentinelObserver && masonryState.sentinelEl) {
        masonrySentinelObserver.unobserve(masonryState.sentinelEl);
        masonrySentinelObserver.observe(masonryState.sentinelEl);
      }
    }
    renderTopbar();
    if (state.items.length === 0) {
      if (state.selectMode) {
        state.selectMode = false;
        state.selectedIds.clear();
        renderedSelectedIds.clear();
        renderBottomBar();
      }
      renderMasonry();
    }
  }

  function createMediaTileElement(item, idx, ratio, isFixedGrid = false) {
    const selected = state.selectMode && state.selectedIds.has(item.id);
    const durText = item.kind === 'video' ? (formatDuration(item.duration) || '影片') : '';

    const tile = document.createElement('div');
    tile.className = `media-tile${selected ? ' selected' : ''}`;
    tile.dataset.mediaId = item.id;
    tile.dataset.idx = String(idx);
    tile.tabIndex = 0;
    tile.setAttribute('role', 'button');
    tile.setAttribute('aria-label', item.kind === 'video' ? `開啟影片 ${idx + 1}` : `開啟圖片 ${idx + 1}`);
    // 未加標籤規整長方格由 CSS 控制固定 3:4，避免 inline style 蓋過
    if (!isFixedGrid) {
      const aspect = (item.width > 0 && item.height > 0)
        ? `${item.width} / ${item.height}`
        : `1 / ${ratio.toFixed(3)}`;
      tile.style.aspectRatio = aspect;
    }

    const img = document.createElement('img');
    img.dataset.private = '1';
    img.dataset.src = item.thumb_url;
    img.alt = '';
    img.decoding = 'async';
    tile.appendChild(img);

    if (item.kind === 'video') {
      const pill = document.createElement('span');
      pill.className = 'video-pill';
      pill.innerHTML = `${ICONS.playSmall}<span>${escapeHtml(durText)}</span>`;
      tile.appendChild(pill);
    } else if (item.is_gif) {
      const gpill = document.createElement('span');
      gpill.className = 'video-pill is-gif-pill';
      gpill.textContent = 'GIF';
      tile.appendChild(gpill);
    }

    if (item.has_ai_tags) {
      const aiBadge = document.createElement('span');
      const isLow = item.ai_min_confidence !== null && item.ai_min_confidence !== undefined && item.ai_min_confidence < 0.72;
      aiBadge.className = `tile-ai-pill${isLow ? ' is-low' : ''}`;
      aiBadge.innerHTML = `${icon('ai', 'is-xs')}<span>${item.ai_tag_count || 1}</span>`;
      tile.appendChild(aiBadge);
    } else if (item.reviewed_at) {
      const revBadge = document.createElement('span');
      revBadge.className = 'tile-rev-pill';
      revBadge.innerHTML = icon('check', 'is-xs');
      tile.appendChild(revBadge);
    }

    renderTileTagStrip(tile, item);

    const chk = document.createElement('button');
    chk.type = 'button';
    chk.className = 'select-check';
    chk.setAttribute('aria-label', '勾選此項目');
    chk.setAttribute('aria-pressed', selected ? 'true' : 'false');
    if (selected) chk.innerHTML = ICONS.check;
    tile.appendChild(chk);

    tileElMap.set(item.id, tile);
    if (selected) renderedSelectedIds.add(item.id);

    return { tile, img };
  }

  function appendMasonryChunk() {
    if (masonryState.gen !== getRenderGen()) return;
    const start = masonryState.renderedCount;
    const end = Math.min(state.items.length, start + CHUNK_SIZE);
    if (start >= end) {
      if (masonrySentinelObserver) { masonrySentinelObserver.disconnect(); masonrySentinelObserver = null; }
      masonryState.sentinelEl?.classList.add('hidden');
      return;
    }

    const newImgs = [];

    if (masonryState.isGrid && masonryState.gridEl) {
      const frag = document.createDocumentFragment();
      for (let idx = start; idx < end; idx += 1) {
        const { tile, img } = createMediaTileElement(state.items[idx], idx, 1.333, true);
        frag.appendChild(tile);
        newImgs.push(img);
      }
      masonryState.gridEl.appendChild(frag);
    } else {
      const colCount = masonryState.colCount;
      const frags = Array.from({ length: colCount }, () => document.createDocumentFragment());

      for (let idx = start; idx < end; idx += 1) {
        const item = state.items[idx];
        let ratio = 1.25;
        if (item.width > 0 && item.height > 0) {
          ratio = Math.max(0.45, Math.min(2.6, item.height / item.width));
        }
        let shortest = 0;
        for (let c = 1; c < colCount; c += 1) {
          if (masonryState.colHeights[c] < masonryState.colHeights[shortest]) shortest = c;
        }
        masonryState.colHeights[shortest] += ratio;
        const { tile, img } = createMediaTileElement(item, idx, ratio, false);
        frags[shortest].appendChild(tile);
        newImgs.push(img);
      }

      for (let c = 0; c < colCount; c += 1) masonryState.colEls[c].appendChild(frags[c]);
    }

    ensureThumbPipeline();
    for (const img of newImgs) {
      observeThumbImages(img.parentElement, masonryState.gen);
    }

    masonryState.renderedCount = end;

    if (masonryState.renderedCount >= state.items.length) {
      if (masonrySentinelObserver) { masonrySentinelObserver.disconnect(); masonrySentinelObserver = null; }
      masonryState.sentinelEl?.classList.add('hidden');
    } else if (masonrySentinelObserver && masonryState.sentinelEl) {
      masonrySentinelObserver.unobserve(masonryState.sentinelEl);
      masonrySentinelObserver.observe(masonryState.sentinelEl);
    }
  }

  function renderMasonry() {
    const gen = resetViewMediaPipeline();
    if (masonrySentinelObserver) { masonrySentinelObserver.disconnect(); masonrySentinelObserver = null; }
    tileElMap.clear();
    renderedSelectedIds.clear();

    if (state.items.length === 0) {
      const hasAiFilter = state.query.aiFilter && state.query.aiFilter !== 'all';
      dom.content.innerHTML = `
        <div class="empty-state">
          <div class="empty-state-icon">${ICONS.image}</div>
          <h3>${hasAiFilter ? '這個篩選條件下已全部清空' : '這裡目前沒有符合條件的項目'}</h3>
          <p>${hasAiFilter ? '你可以切回「全部」查看其他圖影，或返回首頁' : '可貼上網址背景下載、上傳圖影，或調整篩選條件'}</p>
          <div class="empty-actions">
            ${hasAiFilter ? `<button type="button" class="btn btn-secondary" id="gal-clear-ai-filter">顯示全部</button>` : ''}
            <button type="button" class="btn btn-primary" id="gal-empty-add">新增內容</button>
          </div>
        </div>
      `;
      dom.content.querySelector('#gal-clear-ai-filter')?.addEventListener('click', () => {
        state.query.aiFilter = 'all';
        loadGallery();
      });
      dom.content.querySelector('#gal-empty-add')?.addEventListener('click', () => {
        openAddSheet({ initialTab: 'url', initialTagIds: getDefaultAddTagIds() });
      });
      return;
    }

    const isFixedGrid = state.query.untagged === true;
    const colCount = getMasonryColumnCount();
    state.masonryCols = colCount;
    masonryState.gen = gen;
    masonryState.isGrid = isFixedGrid;
    masonryState.colCount = colCount;
    masonryState.colHeights = new Array(colCount).fill(0);
    masonryState.colEls = [];
    masonryState.renderedCount = 0;

    dom.content.innerHTML = '';
    const masonryEl = document.createElement('div');
    if (isFixedGrid) {
      masonryEl.className = `untagged-grid${state.selectMode ? ' select-mode' : ''}`;
      masonryState.gridEl = masonryEl;
    } else {
      masonryEl.className = `masonry${state.selectMode ? ' select-mode' : ''}`;
      masonryState.gridEl = null;
      for (let c = 0; c < colCount; c += 1) {
        const colEl = document.createElement('div');
        colEl.className = 'masonry-col';
        masonryEl.appendChild(colEl);
        masonryState.colEls.push(colEl);
      }
    }

    const sentinelEl = document.createElement('div');
    sentinelEl.id = 'masonry-sentinel';
    sentinelEl.className = 'masonry-sentinel';
    sentinelEl.setAttribute('aria-hidden', 'true');
    masonryState.sentinelEl = sentinelEl;

    dom.content.appendChild(masonryEl);
    dom.content.appendChild(sentinelEl);

    // 手機長按 420ms 直接進選取模式
    let lpTimer = null;
    let lpTriggered = false;
    let lpStartX = 0;
    let lpStartY = 0;
    masonryEl.addEventListener('pointerdown', (e) => {
      if (state.selectMode || e.pointerType === 'mouse') return;
      const tile = e.target.closest('.media-tile');
      if (!tile) return;
      lpTriggered = false;
      lpStartX = e.clientX;
      lpStartY = e.clientY;
      lpTimer = setTimeout(() => {
        lpTriggered = true;
        state.selectMode = true;
        state.selectedIds.clear();
        state.selectedIds.add(tile.dataset.mediaId);
        state.lastSelectedIdx = Number(tile.dataset.idx);
        try { navigator.vibrate?.(25); } catch { /* 忽略 */ }
        syncSelectionUi();
        renderBottomBar();
        scheduleHistorySync();
      }, 420);
    });
    const cancelLp = () => { if (lpTimer) { clearTimeout(lpTimer); lpTimer = null; } };
    masonryEl.addEventListener('pointermove', (e) => {
      if (lpTimer && Math.hypot(e.clientX - lpStartX, e.clientY - lpStartY) > 10) cancelLp();
    });
    masonryEl.addEventListener('pointerup', cancelLp);
    masonryEl.addEventListener('pointercancel', cancelLp);

    masonryEl.addEventListener('click', (e) => {
      if (lpTriggered) { lpTriggered = false; return; }
      const tile = e.target.closest('.media-tile');
      if (!tile) return;
      const id = tile.dataset.mediaId;
      const idx = Number(tile.dataset.idx);
      const clickedCheck = Boolean(e.target.closest('.select-check'));

      // 懸停點勾選框或按住 Ctrl/Cmd 直接進入多選模式
      if (!state.selectMode && (clickedCheck || e.ctrlKey || e.metaKey)) {
        e.preventDefault();
        state.selectMode = true;
        state.selectedIds.add(id);
        state.lastSelectedIdx = idx;
        syncSelectionUi();
        renderBottomBar();
        scheduleHistorySync();
        return;
      }

      if (state.selectMode) {
        if (e.shiftKey && state.lastSelectedIdx >= 0) {
          selectRangeBetweenIndices(state.lastSelectedIdx, idx);
        } else {
          if (state.selectedIds.has(id)) state.selectedIds.delete(id);
          else state.selectedIds.add(id);
          state.lastSelectedIdx = idx;
          syncSelectionUi();
          updateBatchControls();
        }
      } else {
        openViewerAt(idx);
      }
    });

    masonryEl.addEventListener('keydown', (e) => {
      if (e.key !== 'Enter' && e.key !== ' ') return;
      if (e.target.closest('.select-check')) return;
      const tile = e.target.closest('.media-tile');
      if (!tile) return;
      e.preventDefault();
      const id = tile.dataset.mediaId;
      const idx = Number(tile.dataset.idx);
      if (state.selectMode) {
        if (state.selectedIds.has(id)) state.selectedIds.delete(id);
        else state.selectedIds.add(id);
        state.lastSelectedIdx = idx;
        syncSelectionUi();
        updateBatchControls();
      } else {
        openViewerAt(idx);
      }
    });

    masonrySentinelObserver = new IntersectionObserver(
      (entries) => {
        if (entries.some((e) => e.isIntersecting)) appendMasonryChunk();
      },
      { rootMargin: '600px 0px' },
    );
    masonrySentinelObserver.observe(sentinelEl);
    appendMasonryChunk();
  }

  async function batchStripAiSelected() {
    const ids = [...state.selectedIds];
    if (ids.length === 0) return;
    const singleTag = getSingleContextTag();
    const inRealTag = singleTag && singleTag.id !== '__untagged__';
    const selectedItems = state.items.filter((x) => state.selectedIds.has(x.id));
    const affectedItems = inRealTag
      ? selectedItems.filter((x) => (x.tag_details || []).some((d) => d.tag_id === singleTag.id && d.source === 'ai'))
      : selectedItems.filter((x) => x.has_ai_tags);

    if (affectedItems.length === 0) {
      toast(inRealTag ? `所選項目中沒有「${singleTag.name}」的 AI 標籤` : '所選項目中沒有 AI 標籤');
      return;
    }

    let stripOnlyCurrentTag = false;
    if (inRealTag) {
      stripOnlyCurrentTag = await confirmDanger({
        title: `移除所選 ${affectedItems.length} 張的 AI 標籤`,
        message: `僅移除「${singleTag.name}」的 AI 標籤並加入否決名單，完成後可按復原還原。`,
        confirmText: `移除「${singleTag.name}」的 AI 標籤`,
      });
      if (!stripOnlyCurrentTag) return;
    }

    const affectedIds = affectedItems.map((x) => x.id);
    const prevSnaps = snapshotItemsForUndo(affectedIds);

    try {
      await api.batchUpdateMediaTags({
        media_ids: affectedIds,
        strip_all_ai: !stripOnlyCurrentTag,
        strip_ai_tag_ids: stripOnlyCurrentTag ? [singleTag.id] : [],
      });
      if (prevSnaps.length > 0) {
        pushUndo({
          label: `移除 ${affectedIds.length} 張的 AI 標籤`,
          undo: () => restoreItemsSnapshots(prevSnaps),
        });
      }
      toast(`已移除 ${affectedIds.length} 張的 AI 標籤（並加入否決防重貼）`, {
        undoLabel: '復原',
        onUndo: () => performUndo(),
      });
      exitSelectMode();
      events.emit('tags:changed', { silent: true });
      if (state.query.aiFilter === 'ai_pending' || state.query.aiFilter === 'ai_pending_in_tag' || stripOnlyCurrentTag) {
        removeTilesInPlace(affectedIds);
      } else {
        loadGallery({ preserveScroll: true });
      }
    } catch (err) {
      toast(err.detail || '移除 AI 標籤失敗', true);
    }
  }

  async function batchConfirmSelected() {
    const ids = [...state.selectedIds];
    if (ids.length === 0) return;
    const prevSnaps = snapshotItemsForUndo(ids);
    try {
      await api.batchUpdateMediaTags({
        media_ids: ids,
        confirm_all_ai: true,
        mark_reviewed: true,
      });
      if (prevSnaps.length > 0) {
        pushUndo({
          label: `確認 ${ids.length} 張標籤`,
          undo: () => restoreItemsSnapshots(prevSnaps),
        });
      }
      toast(`已將 ${ids.length} 張標記為 AI 標籤正確`, {
        undoLabel: '復原',
        onUndo: () => performUndo(),
      });
      exitSelectMode();
      events.emit('tags:changed', { silent: true });
      if (state.query.aiFilter === 'ai_pending' || state.query.aiFilter === 'ai_pending_in_tag' || state.query.aiFilter === 'unreviewed') {
        removeTilesInPlace(ids);
      } else {
        loadGallery({ preserveScroll: true });
      }
    } catch (err) {
      toast(err.detail || '確認失敗', true);
    }
  }

  async function batchDeleteSelected() {
    const ids = [...state.selectedIds];
    if (ids.length === 0) return;
    const ok = await confirmDanger({
      title: `確定要刪除已選取的 ${ids.length} 個檔案嗎？`,
      message: '這些檔案將移入私密回收區，7 天內隨時可復原。',
      confirmText: '確認刪除',
    });
    if (!ok) return;
    try {
      const res = await api.deleteMedia(ids);
      const trashIds = res.trash_ids || [];
      invalidateMediaThumbs(ids);
      exitSelectMode();
      removeTilesInPlace(ids);
      events.emit('tags:changed', { silent: true });
      if (trashIds.length > 0) {
        pushUndo({
          label: `刪除 ${ids.length} 項`,
          undo: async () => {
            await api.restoreTrash(trashIds);
            toast(`已從回收區救回 ${ids.length} 項`);
            events.emit('media:changed');
          },
        });
      }
      toast(`已將 ${ids.length} 個項目移至私密回收區`, {
        undoLabel: '救回',
        onUndo: () => performUndo(),
      });
    } catch (err) {
      toast(err.detail || '批次刪除失敗', true);
    }
  }

  window.addEventListener('resize', () => {
    if (state.view !== 'gallery' || state.items.length === 0 || state.query.untagged) return;
    clearTimeout(masonryResizeTimer);
    masonryResizeTimer = setTimeout(() => {
      if (getMasonryColumnCount() !== state.masonryCols) renderMasonry();
    }, 180);
  });

  // 桌面版選取模式 Ctrl+A 全選
  window.addEventListener('keydown', (e) => {
    if (state.view !== 'gallery' || !state.selectMode) return;
    if ((e.ctrlKey || e.metaKey) && (e.key === 'a' || e.key === 'A')) {
      const active = document.activeElement;
      if (active && (active.tagName === 'INPUT' || active.tagName === 'TEXTAREA')) return;
      e.preventDefault();
      toggleSelectAll();
    }
  });

  return {
    openGallery,
    loadGallery,
    renderMasonry,
    syncSelectionUi,
    enterSelectMode,
    exitSelectMode,
    updateBatchControls,
    selectRangeFromSelectedBounds,
    toggleSelectAll,
    removeTilesInPlace,
    batchQuickAddTag,
    batchStripAiSelected,
    batchConfirmSelected,
    batchDeleteSelected,
    openBatchEdit: () => {
      const ids = [...state.selectedIds];
      if (ids.length === 0) return;
      const prevSnaps = snapshotItemsForUndo(ids);
      openBatchTagsSheet(ids, {
        onDone: ({ addTagIds = [], removeTagIds = [], res = null }) => {
          state.selectedIds.clear();
          state.lastSelectedIdx = -1;
          events.emit('tags:changed', { silent: true });

          const removedActive = state.query.tagIds.some((tid) => removeTagIds.includes(tid));
          const shouldRemoveFromView =
            (state.query.untagged && addTagIds.length > 0)
            || (removedActive && state.query.match === 'all');

          if (shouldRemoveFromView) {
            removeTilesInPlace(ids);
          } else if (res?.item_tags_map) {
            applyServerItemTagsMap(res.item_tags_map);
          } else {
            applyLocalBatchTagsInPlace(ids, { addTagIds, removeTagIds });
          }
          if (state.selectMode) {
            syncSelectionUi();
            updateBatchControls();
          }
          if (prevSnaps.length > 0) {
            pushUndo({
              label: `批量編輯 ${ids.length} 項標籤`,
              undo: () => restoreItemsSnapshots(prevSnaps),
            });
          }
        },
      });
    },
  };
}
