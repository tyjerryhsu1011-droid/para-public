// 極速手動整理工作台（Triage Mode）：大圖永不遮擋、AI/人工清楚分色、單手/單鍵 1 秒 1 張、完整撤銷安全網

import { api, escapeHtml, maskMediaSession } from '../api.js';
import { dom } from '../core/dom.js';
import { openSubmodal } from '../core/modal_manager.js';
import { events, getTagDetailsWithNames, state, upsertTagInState } from '../core/store.js';
import { getCachedThumbUrl, invalidateMediaThumbs } from '../core/thumb_cache.js';
import { performUndo, pushUndo } from '../core/undo_stack.js';
import { icon, ICONS } from '../ui/icons.js';
import { toast } from '../ui/toast.js';
import { formatLogicNotice } from './logic_rules_sheet.js';

export function createTriageController({
  canHandleKey,
  onOpenAiChat,
  onDepthChange,
  onFinished,
}) {
  let rootEl = null;
  let openFlag = false;
  let queue = [];
  let index = 0;
  let title = '極速整理';
  let videoMuted = true;
  let searchKeyword = '';
  let searchComposing = false;
  let showHelp = false;
  let stats = { confirmed: 0, stripped: 0, trashed: 0 };
  let activeVideoEl = null;
  const preloadedImgs = new Map();

  function ensureRoot() {
    if (!rootEl) {
      rootEl = document.getElementById('triage-root');
      if (!rootEl) {
        rootEl = document.createElement('div');
        rootEl.id = 'triage-root';
        rootEl.className = 'triage-root hidden';
        rootEl.setAttribute('role', 'dialog');
        rootEl.setAttribute('aria-modal', 'true');
        document.body.appendChild(rootEl);
      }
    }
    return rootEl;
  }

  function currentItem() {
    return queue[index] || null;
  }

  function clearVideo() {
    if (activeVideoEl) {
      try {
        activeVideoEl.pause();
        activeVideoEl.removeAttribute('src');
        activeVideoEl.load();
      } catch { /* 忽略 */ }
      activeVideoEl = null;
    }
    maskMediaSession();
  }

  function clearPreloads() {
    for (const im of preloadedImgs.values()) {
      try { im.src = ''; } catch { /* 忽略 */ }
    }
    preloadedImgs.clear();
  }

  function preloadNext() {
    const want = new Set();
    for (const delta of [1, 2]) {
      const it = queue[index + delta];
      if (it && it.kind === 'image') {
        want.add(it.id);
        if (!preloadedImgs.has(it.id)) {
          const im = new Image();
          im.decoding = 'async';
          im.src = it.stream_url;
          preloadedImgs.set(it.id, im);
        }
      }
    }
    for (const [id, im] of [...preloadedImgs.entries()]) {
      if (!want.has(id)) {
        try { im.src = ''; } catch { /* 忽略 */ }
        preloadedImgs.delete(id);
      }
    }
  }

  function getQuickTags() {
    return state.tags.filter((t) => !t.is_format_tag);
  }

  function snapshotItemTags(item) {
    return {
      tag_ids: [...(item.tag_ids || [])],
      tag_details: (item.tag_details || []).map((d) => ({ ...d })),
      reviewed_at: item.reviewed_at ?? null,
    };
  }

  function applyLocalTagResponse(item, res) {
    item.tag_ids = Array.isArray(res.tag_ids) ? [...res.tag_ids] : [];
    item.tag_details = Array.isArray(res.tag_details) ? [...res.tag_details] : [];
    item.has_ai_tags = item.tag_details.some((d) => d.source === 'ai');
    item.ai_tag_count = item.tag_details.filter((d) => d.source === 'ai').length;
    item.reviewed_at = res.reviewed_at ?? item.reviewed_at;
    // 同步回 state.items
    const mainIt = state.items.find((x) => x.id === item.id);
    if (mainIt && mainIt !== item) {
      Object.assign(mainIt, {
        tag_ids: [...item.tag_ids],
        tag_details: [...item.tag_details],
        has_ai_tags: item.has_ai_tags,
        ai_tag_count: item.ai_tag_count,
        reviewed_at: item.reviewed_at,
      });
    }
  }

  async function toggleTagOnCurrent(tagId) {
    const item = currentItem();
    if (!item) return;
    const prev = snapshotItemTags(item);
    const hasTag = (item.tag_ids || []).includes(tagId);
    const patch = hasTag ? { remove_tag_ids: [tagId] } : { add_tag_ids: [tagId] };

    // Optimistic UI
    if (hasTag) {
      item.tag_ids = item.tag_ids.filter((id) => id !== tagId);
      item.tag_details = (item.tag_details || []).filter((d) => d.tag_id !== tagId);
    } else {
      item.tag_ids = [...item.tag_ids, tagId];
      item.tag_details = [...(item.tag_details || []), { tag_id: tagId, source: 'manual', confidence: null, evidence: '' }];
    }
    item.has_ai_tags = item.tag_details.some((d) => d.source === 'ai');
    renderControlsOnly();

    try {
      const res = await api.patchMediaTags(item.id, patch);
      applyLocalTagResponse(item, res);
      pushUndo({
        label: hasTag ? '移除標籤' : '加上標籤',
        undo: async () => {
          const restored = await api.setMediaTags(item.id, prev.tag_ids, {
            tag_entries: prev.tag_details,
            reviewed_at: prev.reviewed_at,
            update_reviewed: true,
            apply_logic: false,
          });
          applyLocalTagResponse(item, restored);
          if (openFlag) renderControlsOnly();
          events.emit('tags:changed', { silent: true });
        },
      });
      renderControlsOnly();
      events.emit('tags:changed', { silent: true });
      const logicHint = formatLogicNotice(res);
      if (logicHint) toast(`已自動套用${logicHint}`);
    } catch (err) {
      applyLocalTagResponse(item, prev);
      renderControlsOnly();
      toast(err.detail || '更新標籤失敗', true);
    }
  }

  async function stripAllAiOnCurrent() {
    const item = currentItem();
    if (!item || !item.has_ai_tags) {
      toast('這張沒有 AI 貼標');
      return;
    }
    const prev = snapshotItemTags(item);
    try {
      const res = await api.patchMediaTags(item.id, { strip_all_ai: true });
      applyLocalTagResponse(item, res);
      stats.stripped += 1;
      pushUndo({
        label: '移除 AI 標籤',
        undo: async () => {
          const restored = await api.setMediaTags(item.id, prev.tag_ids, {
            tag_entries: prev.tag_details,
            reviewed_at: prev.reviewed_at,
            update_reviewed: true,
            apply_logic: false,
          });
          applyLocalTagResponse(item, restored);
          if (openFlag) renderControlsOnly();
          events.emit('tags:changed', { silent: true });
        },
      });
      renderControlsOnly();
      events.emit('tags:changed', { silent: true });
      toast('已移除本圖全部 AI 標籤（並加入否決防重貼）', {
        undoLabel: '復原 (Z)',
        onUndo: () => triggerUndo(),
      });
    } catch (err) {
      toast(err.detail || '移除 AI 標籤失敗', true);
    }
  }

  async function confirmCurrent({ advance = true } = {}) {
    const item = currentItem();
    if (!item) return;
    const prev = snapshotItemTags(item);
    try {
      const res = await api.patchMediaTags(item.id, { confirm_all_ai: true, mark_reviewed: true });
      applyLocalTagResponse(item, res);
      stats.confirmed += 1;
      const savedIdx = index;
      pushUndo({
        label: '確認審核',
        undo: async () => {
          const restored = await api.setMediaTags(item.id, prev.tag_ids, {
            tag_entries: prev.tag_details,
            reviewed_at: prev.reviewed_at,
            update_reviewed: true,
          });
          applyLocalTagResponse(item, restored);
          if (openFlag) {
            index = Math.min(savedIdx, queue.length - 1);
            renderAll();
          }
          events.emit('tags:changed', { silent: true });
        },
      });
      events.emit('tags:changed', { silent: true });
      if (advance) {
        if (index < queue.length - 1) {
          index += 1;
          renderAll();
        } else {
          renderDoneScreen();
        }
      } else {
        renderControlsOnly();
        toast('已將 AI 標籤轉為人工確認');
      }
    } catch (err) {
      toast(err.detail || '確認失敗', true);
    }
  }

  async function trashCurrent() {
    const item = currentItem();
    if (!item) return;
    const removedIdx = index;
    try {
      const res = await api.deleteMedia([item.id]);
      const trashIds = res.trash_ids || [];
      invalidateMediaThumbs([item.id]);
      queue.splice(removedIdx, 1);
      stats.trashed += 1;
      state.items = state.items.filter((x) => x.id !== item.id);

      if (trashIds.length > 0) {
        pushUndo({
          label: '移入回收區',
          undo: async () => {
            await api.restoreTrash(trashIds);
            toast('已從回收區救回該項目');
            events.emit('media:changed');
          },
        });
      }
      events.emit('tags:changed', { silent: true });
      toast('已移入 7 天回收區', {
        undoLabel: '救回 (Z)',
        onUndo: () => triggerUndo(),
      });

      if (queue.length === 0) {
        renderDoneScreen();
      } else {
        if (index >= queue.length) index = queue.length - 1;
        renderAll();
      }
    } catch (err) {
      toast(err.detail || '移入回收區失敗', true);
    }
  }

  async function triggerUndo() {
    const undone = await performUndo();
    if (undone) {
      toast(`已復原：${undone.label || '上一步'}`);
    } else if (undone === null) {
      toast('目前沒有可復原的操作');
    }
  }

  function step(delta) {
    const next = index + delta;
    if (next < 0 || next >= queue.length) return false;
    index = next;
    renderAll();
    return true;
  }

  function buildSearchResultsHtml(item) {
    const itemTagSet = new Set(item.tag_ids || []);
    const allQuickTags = getQuickTags();
    const q = searchKeyword.trim().toLowerCase();
    const extraTags = q
      ? allQuickTags.filter((t) => t.name.toLowerCase().includes(q))
      : allQuickTags;
    const exactExists = q && allQuickTags.some((t) => t.name.toLowerCase() === q);
    return `
      ${q && !exactExists ? `
        <button type="button" class="tcp-quick-create" id="tr-quick-create">
          ${ICONS.plus}<span>建立並套用「${escapeHtml(searchKeyword.trim())}」</span>
        </button>
      ` : ''}
      <div class="tr-extra-grid">
        ${extraTags.slice(0, 48).map((t) => `
          <button type="button" class="tag-chip ${itemTagSet.has(t.id) ? 'active' : ''}" data-tr-toggle="${escapeHtml(t.id)}">
            <span>${escapeHtml(t.name)}</span>
          </button>
        `).join('')}
      </div>
    `;
  }

  function refreshSearchResults() {
    const item = currentItem();
    const host = rootEl?.querySelector('#tr-search-results');
    if (!item || !host) return;
    host.innerHTML = buildSearchResultsHtml(item);
    bindSearchResultEvents(host);
  }

  function bindSearchResultEvents(host) {
    host.querySelectorAll('[data-tr-toggle]').forEach((btn) => {
      btn.addEventListener('click', () => toggleTagOnCurrent(btn.dataset.trToggle));
    });
    host.querySelector('#tr-quick-create')?.addEventListener('click', async () => {
      const name = searchKeyword.trim();
      if (!name) return;
      try {
        const created = await api.createTag(name);
        upsertTagInState(created);
        searchKeyword = '';
        await toggleTagOnCurrent(created.id);
        toast(`已建立並套用「${created.name}」`);
      } catch (err) {
        toast(err.detail || '建立失敗', true);
      }
    });
  }

  function buildControlsHtml(item) {
    const details = getTagDetailsWithNames(item);

    return `
      <div class="tr-section">
        <div class="tr-section-head">
          <span>本圖標籤</span>
          <div class="tr-mini-acts">
            ${item.has_ai_tags ? `
              <button type="button" class="tr-mini-btn is-ai" id="tr-confirm-stay" title="AI 標籤全部正確 (C)">${icon('check', 'is-xs')}<span>AI 標籤正確</span></button>
              <button type="button" class="tr-mini-btn is-danger" id="tr-strip-ai" title="移除全部 AI 標籤 (X)">${icon('broom', 'is-xs')}<span>移除 AI 標籤</span></button>
            ` : ''}
            <button type="button" class="tr-mini-btn tr-mobile-more-btn" id="tr-more-tags-btn">${icon('search', 'is-xs')}<span>全部 / 新建</span></button>
          </div>
        </div>
        <div class="tr-current-tags">
          ${details.length === 0
            ? `<span class="tr-tag-empty">目前未加標籤 — 從下方點選或搜尋標籤</span>`
            : details.map((d) => {
                if (d.source === 'ai') {
                  const pct = d.confidence ? `${Math.round(d.confidence * 100)}%` : '';
                  const lowDot = d.confidence && d.confidence < 0.72 ? '<span class="tr-low-dot" title="低把握度易誤判"></span>' : '';
                  return `
                    <button type="button" class="tr-pill is-ai" data-tr-remove="${escapeHtml(d.tag_id)}" title="${escapeHtml(d.evidence ? `AI 依據：${d.evidence}（點擊移除並否決）` : '點擊移除並加入否決黑名單')}">
                      ${lowDot}${icon('ai', 'is-xs')}<span>${escapeHtml(d.name)}${pct ? ` ${pct}` : ''}</span><span class="tr-pill-x">${icon('close', 'is-xs')}</span>
                    </button>
                  `;
                }
                if (d.source === 'auto_format') {
                  return `<span class="tr-pill is-fmt">${escapeHtml(d.name)}</span>`;
                }
                return `
                  <button type="button" class="tr-pill is-manual" data-tr-remove="${escapeHtml(d.tag_id)}" title="點擊移除">
                    ${icon('check', 'is-xs')}<span>${escapeHtml(d.name)}</span><span class="tr-pill-x">${icon('close', 'is-xs')}</span>
                  </button>
                `;
              }).join('')
          }
        </div>
        ${item.ai_summary ? `<div class="tr-ai-summary">AI 看到：${escapeHtml(item.ai_summary)}</div>` : ''}
      </div>

      <div class="tr-section">
        <div class="tr-section-head"><span>看點備註（給 AI 參考）</span></div>
        <textarea id="tr-user-note" class="textarea tr-note-ta" rows="2" maxlength="500" placeholder="寫幾句這張圖的看點、神態或形容詞…">${escapeHtml(item.user_note || '')}</textarea>
      </div>

      <div class="tr-section tr-desktop-search-sec">
        <div class="search-input-wrap" style="margin-bottom:8px">
          <span class="search-input-icon">${ICONS.search}</span>
          <input id="tr-tag-search" class="input" type="search" value="${escapeHtml(searchKeyword)}" placeholder="搜尋標籤或新建 (按 / 聚焦)…" autocomplete="off">
        </div>
        <div id="tr-search-results">${buildSearchResultsHtml(item)}</div>
      </div>
    `;
  }

  function renderControlsOnly() {
    const item = currentItem();
    if (!rootEl || !item) return;
    const panel = rootEl.querySelector('#tr-controls-body');
    if (!panel) return;
    const focusedSearch = document.activeElement?.id === 'tr-tag-search';
    const selStart = focusedSearch ? document.activeElement.selectionStart : null;
    panel.innerHTML = buildControlsHtml(item);
    bindControlsEvents(panel);
    if (focusedSearch) {
      const inp = panel.querySelector('#tr-tag-search');
      if (inp) {
        inp.focus();
        if (selStart !== null) inp.setSelectionRange(selStart, selStart);
      }
    }
  }

  function bindControlsEvents(panel) {
    panel.querySelectorAll('[data-tr-remove]').forEach((btn) => {
      btn.addEventListener('click', () => toggleTagOnCurrent(btn.dataset.trRemove));
    });
    const resultsHost = panel.querySelector('#tr-search-results');
    if (resultsHost) bindSearchResultEvents(resultsHost);
    panel.querySelector('#tr-strip-ai')?.addEventListener('click', stripAllAiOnCurrent);
    panel.querySelector('#tr-confirm-stay')?.addEventListener('click', () => confirmCurrent({ advance: false }));

    const noteEl = panel.querySelector('#tr-user-note');
    noteEl?.addEventListener('change', async () => {
      const item = currentItem();
      if (!item) return;
      const nextNote = String(noteEl.value || '').trim();
      if (nextNote === String(item.user_note || '')) return;
      try {
        const res = await api.updateMediaNote(item.id, nextNote);
        item.user_note = res.user_note;
        const mainIt = state.items.find((x) => x.id === item.id);
        if (mainIt) mainIt.user_note = res.user_note;
        toast('已儲存看點備註');
      } catch (err) {
        toast(err?.detail || '備註儲存失敗', true);
      }
    });

    const searchEl = panel.querySelector('#tr-tag-search');
    searchEl?.addEventListener('compositionstart', () => {
      searchComposing = true;
    });
    searchEl?.addEventListener('compositionend', () => {
      searchComposing = false;
      searchKeyword = searchEl.value;
      refreshSearchResults();
    });
    searchEl?.addEventListener('input', (e) => {
      searchKeyword = searchEl.value;
      // 僅更新候選結果區塊，絕不重繪輸入框本體以免打斷中文輸入法
      if (searchComposing || e.isComposing) return;
      refreshSearchResults();
    });
    searchEl?.addEventListener('keydown', (e) => {
      if (e.key === 'Escape') {
        e.stopPropagation();
        searchEl.blur();
      } else if (e.key === 'Enter') {
        if (searchComposing || e.isComposing) return;
        e.preventDefault();
        const item = currentItem();
        const q = searchKeyword.trim().toLowerCase();
        const exact = q ? getQuickTags().find((t) => t.name.toLowerCase() === q) : null;
        if (exact && (item?.tag_ids || []).includes(exact.id)) {
          toast(`此圖已有「${exact.name}」`);
          return;
        }
        const host = panel.querySelector('#tr-search-results');
        const firstUnattached = host?.querySelector('.tr-extra-grid [data-tr-toggle]:not(.active)');
        const createBtn = host?.querySelector('#tr-quick-create');
        (firstUnattached || createBtn)?.click();
      }
    });

    panel.querySelector('#tr-more-tags-btn')?.addEventListener('click', openMobileAllTagsHalfSheet);
  }

  function openMobileAllTagsHalfSheet() {
    const item = currentItem();
    if (!item) return;
    let kw = '';
    const renderSheet = () => {
      const itemSet = new Set(item.tag_ids || []);
      const q = kw.trim().toLowerCase();
      const list = state.tags.filter((t) => !t.is_format_tag && (!q || t.name.toLowerCase().includes(q)));
      const exact = q && state.tags.some((t) => t.name.toLowerCase() === q);
      const body = dom.submodalRoot.querySelector('#trm-body');
      if (!body) return;
      body.innerHTML = `
        ${q && !exact ? `<button type="button" class="tcp-quick-create" id="trm-create">${ICONS.plus}<span>建立並套用「${escapeHtml(kw.trim())}」</span></button>` : ''}
        <div class="tag-chip-grid">
          ${list.map((t) => `
            <button type="button" class="tag-chip ${itemSet.has(t.id) ? 'active' : ''}" data-trm-tag="${escapeHtml(t.id)}">
              <span>${escapeHtml(t.name)}</span>
            </button>
          `).join('')}
        </div>
      `;
      body.querySelectorAll('[data-trm-tag]').forEach((btn) => {
        btn.addEventListener('click', async () => {
          await toggleTagOnCurrent(btn.dataset.trmTag);
          renderSheet();
        });
      });
      body.querySelector('#trm-create')?.addEventListener('click', async () => {
        try {
          const created = await api.createTag(kw.trim());
          upsertTagInState(created);
          kw = '';
          const inp = dom.submodalRoot.querySelector('#trm-input');
          if (inp) inp.value = '';
          await toggleTagOnCurrent(created.id);
          renderSheet();
        } catch (err) {
          toast(err.detail || '建立失敗', true);
        }
      });
    };

    openSubmodal(`
      <div class="sheet tr-half-sheet is-translucent-tags">
        <div class="sheet-header">
          <h2 class="sheet-title">快速點選標籤（不遮原圖）</h2>
          <button type="button" class="icon-btn" data-close-submodal aria-label="關閉">${ICONS.close}</button>
        </div>
        <div class="sheet-body">
          <div class="search-input-wrap" style="margin-bottom:10px">
            <span class="search-input-icon">${ICONS.search}</span>
            <input id="trm-input" class="input" type="search" placeholder="搜尋或輸入新建…" autocomplete="off">
          </div>
          <div id="trm-body"></div>
        </div>
      </div>
    `, null, { clearBackdrop: true });
    const inp = dom.submodalRoot.querySelector('#trm-input');
    let mComposing = false;
    inp?.addEventListener('compositionstart', () => { mComposing = true; });
    inp?.addEventListener('compositionend', () => { mComposing = false; kw = inp.value; renderSheet(); });
    inp?.addEventListener('input', (e) => { kw = inp.value; if (!mComposing && !e.isComposing) renderSheet(); });
    renderSheet();
  }

  function renderAll() {
    clearVideo();
    const host = ensureRoot();
    const item = currentItem();
    if (!item) {
      renderDoneScreen();
      return;
    }

    const total = queue.length;
    const pct = total > 0 ? Math.round(((index + 1) / total) * 100) : 100;
    const isVideo = item.kind === 'video';
    const lqipUrl = !isVideo ? getCachedThumbUrl(item.thumb_url) : null;
    videoMuted = true;

    host.innerHTML = `
      <div class="tr-shell">
        <div class="tr-topbar">
          <div class="tr-progress-track"><div class="tr-progress-fill" style="width:${pct}%"></div></div>
          <div class="tr-topbar-inner">
            <button type="button" class="btn btn-ghost btn-sm" id="tr-exit-btn">${icon('arrowLeft', 'is-sm')}<span>離開</span></button>
            <div class="tr-counter">
              <strong>${escapeHtml(title)}</strong> · ${index + 1} / ${total}
              <span class="tr-stat-mini">（已確認 ${stats.confirmed}）</span>
            </div>
            <div class="tr-top-right">
              ${isVideo ? `<button type="button" class="btn btn-ghost btn-sm" id="tr-mute-btn">靜音</button>` : ''}
              <button type="button" class="btn btn-ghost btn-sm" id="tr-chat-btn">${icon('flask', 'is-sm')}<span>帶入 AI</span></button>
              <button type="button" class="btn btn-ghost btn-sm tr-help-toggle" id="tr-help-btn" title="快捷鍵說明 (?)">?</button>
            </div>
          </div>
        </div>

        <div class="tr-workspace">
          <div class="tr-stage" id="tr-stage">
            ${index > 0 ? `<button type="button" class="viewer-nav-arrow prev" id="tr-prev-arrow" aria-label="上一張">${ICONS.back}</button>` : ''}
            ${index < total - 1 ? `<button type="button" class="viewer-nav-arrow next" id="tr-next-arrow" aria-label="下一張">${ICONS.chevronRight}</button>` : ''}
            ${isVideo
              ? `<video id="tr-video" class="tr-video" src="${item.stream_url}" muted playsinline loop controls controlsList="nodownload" preload="auto"></video>`
              : `${lqipUrl ? `<img class="viewer-lqip" id="tr-lqip" src="${lqipUrl}" alt="">` : ''}<img id="tr-img" class="tr-img" src="${item.stream_url}" alt="" draggable="false">`
            }
            ${showHelp ? `
              <div class="tr-help-overlay" id="tr-help-overlay">
                <div class="tr-help-card">
                  <h4>極速整理鍵盤快捷鍵</h4>
                  <div class="tr-help-grid">
                    <span><kbd>Enter</kbd> / <kbd>Space</kbd> 確認並下一張</span>
                    <span><kbd>→</kbd> / <kbd>J</kbd> 略過下一張</span>
                    <span><kbd>←</kbd> / <kbd>K</kbd> 回上一張</span>
                    <span><kbd>X</kbd> 移除本圖全部 AI 標籤</span>
                    <span><kbd>C</kbd> AI 標籤正確（停留）</span>
                    <span><kbd>/</kbd> 搜尋其他標籤</span>
                    <span><kbd>E</kbd> 帶入 AI 創作</span>
                    <span><kbd>Z</kbd> 復原上一步</span>
                    <span><kbd>Del</kbd> 進回收區並下一張</span>
                  </div>
                </div>
              </div>
            ` : ''}
          </div>

          <aside class="tr-panel">
            <div class="tr-controls-body" id="tr-controls-body">${buildControlsHtml(item)}</div>
            <div class="tr-action-bar">
              <button type="button" class="btn btn-danger-mini tr-act-del" id="tr-del-btn" title="移入回收區 (Del)">${ICONS.trash}</button>
              <button type="button" class="btn btn-secondary btn-sm" id="tr-skip-btn">略過</button>
              <button type="button" class="btn btn-primary tr-act-confirm" id="tr-confirm-next-btn">${icon('check', 'is-sm')}<span>確認並下一張</span></button>
            </div>
          </aside>
        </div>
      </div>
    `;

    activeVideoEl = host.querySelector('#tr-video');
    const imgEl = host.querySelector('#tr-img');
    const lqipEl = host.querySelector('#tr-lqip');
    if (imgEl && lqipEl) {
      const done = () => lqipEl.remove();
      if (imgEl.complete && imgEl.naturalWidth > 0) done();
      else imgEl.addEventListener('load', done, { once: true });
    }
    if (activeVideoEl) {
      activeVideoEl.muted = true;
      activeVideoEl.play().catch(() => {});
    }

    host.querySelector('#tr-exit-btn')?.addEventListener('click', close);
    host.querySelector('#tr-prev-arrow')?.addEventListener('click', () => step(-1));
    host.querySelector('#tr-next-arrow')?.addEventListener('click', () => step(1));
    host.querySelector('#tr-skip-btn')?.addEventListener('click', () => {
      if (!step(1)) renderDoneScreen();
    });
    host.querySelector('#tr-confirm-next-btn')?.addEventListener('click', () => confirmCurrent({ advance: true }));
    host.querySelector('#tr-del-btn')?.addEventListener('click', trashCurrent);
    host.querySelector('#tr-chat-btn')?.addEventListener('click', () => onOpenAiChat?.(item));
    host.querySelector('#tr-help-btn')?.addEventListener('click', () => {
      showHelp = !showHelp;
      renderAll();
    });
    host.querySelector('#tr-help-overlay')?.addEventListener('click', () => {
      showHelp = false;
      renderAll();
    });
    host.querySelector('#tr-mute-btn')?.addEventListener('click', (e) => {
      if (!activeVideoEl) return;
      videoMuted = !videoMuted;
      activeVideoEl.muted = videoMuted;
      e.currentTarget.textContent = videoMuted ? '靜音' : '開聲';
    });

    // 手機左右滑切換
    const stage = host.querySelector('#tr-stage');
    if (stage) {
      let sx = 0;
      let sy = 0;
      let tracking = false;
      stage.addEventListener('pointerdown', (e) => {
        if (e.target.closest('button, video')) return;
        sx = e.clientX;
        sy = e.clientY;
        tracking = true;
      });
      stage.addEventListener('pointerup', (e) => {
        if (!tracking) return;
        tracking = false;
        const dx = e.clientX - sx;
        const dy = e.clientY - sy;
        if (Math.abs(dx) > 64 && Math.abs(dx) > Math.abs(dy) * 1.4) {
          if (dx < 0) step(1);
          else step(-1);
        }
      });
    }

    bindControlsEvents(host.querySelector('#tr-controls-body'));
    preloadNext();
  }

  function renderDoneScreen() {
    clearVideo();
    const host = ensureRoot();
    host.innerHTML = `
      <div class="tr-done-screen">
        <div class="tr-done-card">
          <div class="tr-done-icon">${icon('checkCircle', 'is-hero')}</div>
          <h2>本輪整理完成！</h2>
          <p class="tr-done-stats">
            確認人工標籤 <strong>${stats.confirmed}</strong> 張 · 移除 AI 標籤 <strong>${stats.stripped}</strong> 次 · 移入回收區 <strong>${stats.trashed}</strong> 張
          </p>
          <button type="button" class="btn btn-primary btn-block" id="tr-done-close">返回圖庫</button>
        </div>
      </div>
    `;
    host.querySelector('#tr-done-close')?.addEventListener('click', close);
  }

  function onKeyDown(e) {
    if (!openFlag) return;
    if (typeof canHandleKey === 'function' && !canHandleKey()) return;
    const active = document.activeElement;
    if (active && (active.tagName === 'INPUT' || active.tagName === 'TEXTAREA' || active.isContentEditable)) {
      return;
    }

    const k = e.key;
    if (k === 'Escape') { e.preventDefault(); close(); return; }
    if (k === '?') { e.preventDefault(); showHelp = !showHelp; renderAll(); return; }
    if (k === 'Enter') { e.preventDefault(); confirmCurrent({ advance: true }); return; }
    if (k === ' ') {
      e.preventDefault();
      if (activeVideoEl) {
        if (activeVideoEl.paused) activeVideoEl.play().catch(() => {});
        else activeVideoEl.pause();
      } else {
        confirmCurrent({ advance: true });
      }
      return;
    }
    if (k === 'ArrowRight' || k === 'j' || k === 'J' || k === 'd' || k === 'D') {
      e.preventDefault();
      if (!step(1)) renderDoneScreen();
      return;
    }
    if (k === 'ArrowLeft' || k === 'k' || k === 'K' || k === 'a' || k === 'A') {
      e.preventDefault();
      step(-1);
      return;
    }
    if (k === 'x' || k === 'X') { e.preventDefault(); stripAllAiOnCurrent(); return; }
    if (k === 'c' || k === 'C') { e.preventDefault(); confirmCurrent({ advance: false }); return; }
    if (k === '/' || k === 't' || k === 'T') {
      e.preventDefault();
      rootEl?.querySelector('#tr-tag-search')?.focus();
      return;
    }
    if (k === 'e' || k === 'E') {
      const it = currentItem();
      if (it) { e.preventDefault(); close(); onOpenAiChat?.(it); }
      return;
    }
    if (k === 'z' || k === 'Z') {
      e.preventDefault();
      triggerUndo();
      return;
    }
    if (k === 'Delete' || k === 'Backspace') {
      e.preventDefault();
      trashCurrent();
      return;
    }
    if ((k === 'm' || k === 'M') && activeVideoEl) {
      e.preventDefault();
      videoMuted = !videoMuted;
      activeVideoEl.muted = videoMuted;
    }
  }

  window.addEventListener('keydown', onKeyDown);

  function open(itemList, { startIndex = 0, label = '極速整理' } = {}) {
    if (!Array.isArray(itemList) || itemList.length === 0) {
      toast('目前清單沒有可整理的項目');
      return;
    }
    const host = ensureRoot();
    queue = [...itemList];
    index = Math.max(0, Math.min(queue.length - 1, startIndex));
    title = label;
    searchKeyword = '';
    showHelp = false;
    stats = { confirmed: 0, stripped: 0, trashed: 0 };
    openFlag = true;
    host.classList.remove('hidden');
    document.body.style.overflow = 'hidden';
    onDepthChange?.();
    renderAll();
  }

  function close() {
    if (!openFlag) return;
    openFlag = false;
    clearVideo();
    clearPreloads();
    if (rootEl) {
      rootEl.innerHTML = '';
      rootEl.classList.add('hidden');
    }
    document.body.style.overflow = '';
    onDepthChange?.();
    onFinished?.();
  }

  function forceClear() {
    clearVideo();
    clearPreloads();
    if (openFlag) {
      openFlag = false;
      if (rootEl) {
        rootEl.innerHTML = '';
        rootEl.classList.add('hidden');
      }
      document.body.style.overflow = '';
    }
  }

  return { open, close, forceClear, isOpen: () => openFlag };
}
