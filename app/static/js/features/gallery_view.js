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
  scheduleHistorySync,
}) {
  let galleryRequestSeq = 0;
  let masonrySentinelObserver = null;
  let masonryResizeTimer = null;
  let batchQuickBusy = false;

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
        requestAnimationFrame(() => window.scrollTo(0, savedScrollY));
      }
    } catch (err) {
      if (reqId !== galleryRequestSeq) return;
      if (err.status !== 401) toast(err.detail || '載入項目失敗', true);
    }
  }

  function syncSelectionUi() {
    const masonryEl = dom.content.querySelector('.masonry, .untagged-grid');
    if (!masonryEl) return;
    masonryEl.classList.toggle('select-mode', state.selectMode);
    masonryEl.querySelectorAll('.media-tile').forEach((tile) => {
      const isSel = state.selectMode && state.selectedIds.has(tile.dataset.mediaId);
      tile.classList.toggle('selected', isSel);
      const chk = tile.querySelector('.select-check');
      if (chk) chk.innerHTML = isSel ? ICONS.check : '';
    });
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
    if (countEl) countEl.textContent = `已選 ${count} 項`;
    ['#bb-batch-tags', '#bb-batch-strip-ai', '#bb-batch-confirm', '#bb-batch-ai', '#bb-batch-delete', '#bb-qtag-more'].forEach((sel) => {
      const el = dom.bottomBar.querySelector(sel);
      if (el) el.disabled = count === 0;
    });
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
      strip.innerHTML = '<span class="tile-tag-mini is-empty">無標</span>';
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
      }));
  }

  async function restoreItemsSnapshots(snaps) {
    const restoredMap = {};
    for (const s of snaps) {
      const r = await api.setMediaTags(s.id, s.tag_ids, {
        tag_entries: s.tag_details,
        apply_logic: false,
      });
      restoredMap[s.id] = { tag_ids: r.tag_ids, tag_details: r.tag_details };
    }
    events.emit('tags:changed', { silent: true });
    if (state.query.untagged) {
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
      dom.content.querySelector(`.media-tile[data-media-id="${CSS.escape(id)}"]`)?.remove();
    }
    // 重新對齊剩餘 tile 的 dataset.idx
    const indexMap = new Map(state.items.map((it, i) => [it.id, i]));
    dom.content.querySelectorAll('.media-tile').forEach((tile) => {
      const idx = indexMap.get(tile.dataset.mediaId);
      if (idx !== undefined) tile.dataset.idx = String(idx);
    });
    renderTopbar();
    if (state.items.length === 0) {
      if (state.selectMode) {
        state.selectMode = false;
        state.selectedIds.clear();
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
    // 無標籤規整長方格由 CSS 控制固定 3:4，避免 inline style 蓋過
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

    const chk = document.createElement('span');
    chk.className = 'select-check';
    if (selected) chk.innerHTML = ICONS.check;
    tile.appendChild(chk);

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

      if (!state.selectMode && (e.ctrlKey || e.metaKey)) {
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
          const isSel = state.selectedIds.has(id);
          tile.classList.toggle('selected', isSel);
          const chk = tile.querySelector('.select-check');
          if (chk) chk.innerHTML = isSel ? ICONS.check : '';
          updateBatchControls();
        }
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
    let stripOnlyCurrentTag = false;
    if (inRealTag) {
      stripOnlyCurrentTag = await confirmDanger({
        title: `剝除所選 ${ids.length} 項的 AI 標籤`,
        message: `點「僅拔除『${singleTag.name}』的 AI 標」只清本標籤；取消則不動作。（若要全拔請到全部圖影或 Triage 模式）`,
        confirmText: `僅拔除「${singleTag.name}」的 AI 標`,
      });
      if (!stripOnlyCurrentTag) return;
    }

    try {
      await api.batchUpdateMediaTags({
        media_ids: ids,
        strip_all_ai: !stripOnlyCurrentTag,
        strip_ai_tag_ids: stripOnlyCurrentTag ? [singleTag.id] : [],
      });
      toast(`已剝除 ${ids.length} 項的 AI 錯標（並加入否決防重貼）`);
      exitSelectMode();
      events.emit('tags:changed', { silent: true });
      if (state.query.aiFilter === 'ai_pending' || state.query.aiFilter === 'ai_pending_in_tag' || stripOnlyCurrentTag) {
        removeTilesInPlace(ids);
      } else {
        loadGallery({ preserveScroll: true });
      }
    } catch (err) {
      toast(err.detail || '剝除失敗', true);
    }
  }

  async function batchConfirmSelected() {
    const ids = [...state.selectedIds];
    if (ids.length === 0) return;
    try {
      await api.batchUpdateMediaTags({
        media_ids: ids,
        confirm_all_ai: true,
        mark_reviewed: true,
      });
      toast(`已將 ${ids.length} 項標記為人工已審核`);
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
