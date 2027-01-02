// 標籤搜尋篩選、單張打標籤與「同頁加減三態」批次標籤抽屜

import { api, escapeHtml } from '../api.js';
import { dom } from '../core/dom.js';
import { closeModal, closeSubmodal, openModal, openSubmodal } from '../core/modal_manager.js';
import { events, getSingleContextTag, getTagDetailsWithNames, getUntaggedFallback, state } from '../core/store.js';
import { performUndo, pushUndo } from '../core/undo_stack.js';
import { icon, ICONS } from '../ui/icons.js';
import { mountTagChipPicker } from '../ui/tag_chip_picker.js';
import { toast } from '../ui/toast.js';
import { openCollectionEditorModal } from './collections_sheet.js';
import { formatLogicNotice } from './logic_rules_sheet.js';
import {
  ensureWdDictLoaded,
  hasNonAscii,
  isWdDictLoaded,
  lookupWdZh,
  searchWdDictCandidates,
} from './wd_stats/wd_i18n.js';

const SORT_OPTIONS = [
  { value: 'newest', label: '最新加入' },
  { value: 'hot', label: '熱度' },
  { value: 'random', label: '隨機' },
  { value: 'ai_low_conf', label: '低信心優先' },
];

const TYPE_OPTIONS = [
  { value: 'all', label: '全部' },
  { value: 'static', label: '圖片' },
  { value: 'gif', label: 'GIF' },
  { value: 'video', label: '影片' },
];

const STATUS_OPTIONS = [
  { value: 'all', label: '全部' },
  { value: 'ai_pending', label: 'AI 待審核' },
  { value: 'unreviewed', label: '未審核' },
];

export function openTagSearchSheet({ onNavigateGallery, onOpenTagStudio, onSavedCollection } = {}) {
  const isGallery = state.view === 'gallery';
  const selectedIds = new Set(isGallery && !state.query.untagged ? state.query.tagIds : []);
  const selectedWdTags = new Set(isGallery && !state.query.untagged ? (state.query.wdTags || []) : []);
  let pickerTab = (selectedWdTags.size > 0 && selectedIds.size === 0) ? 'wd' : 'para';
  let wdKeyword = '';
  let wdLibData = null; // { scanned_images, tags: [{ tag, count, ignored }] }
  let wdLibLoading = false;
  let wdLibError = '';
  let dictReady = isWdDictLoaded();
  let matchMode = isGallery ? state.query.match : 'all';
  let sortMode = isGallery && SORT_OPTIONS.some((o) => o.value === state.sort) ? state.sort : 'newest';
  let typeFilter = isGallery && TYPE_OPTIONS.some((o) => o.value === state.typeFilter) ? state.typeFilter : 'all';
  const rawAiFilter = isGallery ? (state.query.aiFilter || 'all') : 'all';
  let aiFilter = rawAiFilter === 'ai_pending_in_tag' ? 'ai_pending' : (STATUS_OPTIONS.some((o) => o.value === rawAiFilter) ? rawAiFilter : 'all');
  const untaggedCount = getUntaggedFallback().count || 0;

  openModal('tag-search', `
    <div class="sheet">
      <div class="sheet-header">
        <h2 class="sheet-title">${isGallery ? '篩選' : '搜尋篩選'}</h2>
        <div class="ts-sheet-head-actions">
          <button type="button" class="btn btn-ghost btn-sm" id="ts-open-studio">標籤管理</button>
          <button type="button" class="icon-btn" data-close-modal aria-label="關閉">${ICONS.close}</button>
        </div>
      </div>
      <div class="sheet-body">
        <div class="quick-scope-row">
          <button type="button" class="quick-scope-btn" id="ts-go-untagged">
            <span>未加標籤</span>
            <span class="quick-scope-count">${untaggedCount}</span>
          </button>
          ${state.aiPendingReviewCount > 0 ? `
            <button type="button" class="quick-scope-btn" id="ts-go-ai-pending">
              <span class="ico-row">${icon('ai', 'is-sm')}<span>AI 待審核</span></span>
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

        <div id="ts-match-wrap" class="search-match-row ${(selectedIds.size >= 2 || selectedWdTags.size >= 2) ? '' : 'hidden'}">
          <span class="search-match-label">比對</span>
          <div class="seg-group">
            <button type="button" class="seg-btn ${matchMode === 'all' ? 'active' : ''}" data-ts-match="all">同時符合</button>
            <button type="button" class="seg-btn ${matchMode === 'any' ? 'active' : ''}" data-ts-match="any">任一</button>
          </div>
        </div>

        <div class="ts-source-tabs" role="tablist" aria-label="標籤來源">
          <button type="button" class="ts-source-tab ${pickerTab === 'para' ? 'active' : ''}" data-ts-source="para" id="ts-tab-para">Para 標籤</button>
          <button type="button" class="ts-source-tab ${pickerTab === 'wd' ? 'active' : ''}" data-ts-source="wd" id="ts-tab-wd">${icon('bolt', 'is-xs')}<span>WD 標籤</span></button>
        </div>

        <div id="ts-wd-selected-bar" class="ts-wd-selected-bar hidden"></div>

        <div id="ts-picker-host" class="${pickerTab === 'para' ? '' : 'hidden'}"></div>
        <div id="ts-wd-picker-host" class="${pickerTab === 'wd' ? '' : 'hidden'}">
          <div class="tcp-wrap">
            <div class="search-input-wrap tcp-search">
              <span class="search-input-icon">${ICONS.search}</span>
              <input class="input" id="ts-wd-input" type="search" autocomplete="off" spellcheck="false" placeholder="搜中／英文 WD 標籤（如：雙馬尾、藍眼、blue eyes）…">
              <button type="button" class="search-clear-btn hidden" id="ts-wd-clear" aria-label="清除搜尋">${ICONS.close}</button>
            </div>
            <div id="ts-wd-chips" class="ts-wd-chips"></div>
          </div>
        </div>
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
  const paraHost = dom.modalRoot.querySelector('#ts-picker-host');
  const wdHost = dom.modalRoot.querySelector('#ts-wd-picker-host');
  const wdSelectedBar = dom.modalRoot.querySelector('#ts-wd-selected-bar');
  const wdInput = dom.modalRoot.querySelector('#ts-wd-input');
  const wdClearBtn = dom.modalRoot.querySelector('#ts-wd-clear');
  const wdChipsHost = dom.modalRoot.querySelector('#ts-wd-chips');
  const tabParaBtn = dom.modalRoot.querySelector('#ts-tab-para');
  const tabWdBtn = dom.modalRoot.querySelector('#ts-tab-wd');

  const syncSegActive = (attr, value) => {
    dom.modalRoot.querySelectorAll(`[${attr}]`).forEach((b) => {
      b.classList.toggle('active', b.getAttribute(attr) === value);
    });
  };

  const renderWdSelectedBar = () => {
    if (!wdSelectedBar) return;
    if (selectedWdTags.size === 0) {
      wdSelectedBar.classList.add('hidden');
      wdSelectedBar.innerHTML = '';
      return;
    }
    wdSelectedBar.classList.remove('hidden');
    wdSelectedBar.innerHTML = [...selectedWdTags].map((tag) => {
      const zh = lookupWdZh(tag);
      const label = zh || tag;
      const title = zh ? `${zh}（${tag}）· 點擊移除` : `${tag} · 點擊移除`;
      return `
        <button type="button" class="ts-wd-sel-chip" data-ts-wd-rem="${escapeHtml(tag)}" title="${escapeHtml(title)}">
          ${icon('bolt', 'is-xs')}<span>${escapeHtml(label)}</span><span class="wd-chip-x">×</span>
        </button>
      `;
    }).join('');
    wdSelectedBar.querySelectorAll('[data-ts-wd-rem]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const tag = btn.dataset.tsWdRem;
        if (!tag) return;
        selectedWdTags.delete(tag);
        renderWdChips();
        updateFooter();
      });
    });
  };

  const updateFooter = () => {
    const nPara = selectedIds.size;
    const nWd = selectedWdTags.size;
    const totalSel = nPara + nWd;
    matchWrap.classList.toggle('hidden', nPara < 2 && nWd < 2);
    if (saveColBtn) saveColBtn.disabled = nPara === 0;
    if (tabParaBtn) tabParaBtn.textContent = nPara > 0 ? `Para 標籤 (${nPara})` : 'Para 標籤';
    if (tabWdBtn) tabWdBtn.innerHTML = `${icon('bolt', 'is-xs')}<span>${nWd > 0 ? `WD 標籤 (${nWd})` : 'WD 標籤'}</span>`;
    const hasCustomFilter = totalSel > 0 || typeFilter !== 'all' || aiFilter !== 'all' || sortMode !== 'newest';
    clearBtn.disabled = !hasCustomFilter;
    applyBtn.textContent = totalSel === 0 ? '套用' : `套用 (${totalSel})`;
    renderWdSelectedBar();
  };

  const ensureWdResources = () => {
    if (!dictReady) {
      ensureWdDictLoaded().then(() => {
        dictReady = true;
        if (dom.modalRoot.contains(wdChipsHost)) {
          renderWdSelectedBar();
          if (pickerTab === 'wd') renderWdChips();
        }
      });
    }
    if (!wdLibData && !wdLibLoading) {
      wdLibLoading = true;
      wdLibError = '';
      if (pickerTab === 'wd') renderWdChips();
      api.getWdLibraryTags({ limit: 600 })
        .then((res) => {
          wdLibData = res || { scanned_images: 0, tags: [] };
          wdLibLoading = false;
          if (dom.modalRoot.contains(wdChipsHost) && pickerTab === 'wd') renderWdChips();
        })
        .catch((err) => {
          wdLibLoading = false;
          wdLibError = err?.detail || '無法讀取本庫 WD 標籤';
          if (dom.modalRoot.contains(wdChipsHost) && pickerTab === 'wd') renderWdChips();
        });
    }
  };

  function renderWdChips() {
    if (!wdChipsHost) return;
    const qRaw = wdKeyword.trim();
    const q = qRaw.toLowerCase();
    const libTags = Array.isArray(wdLibData?.tags) ? wdLibData.tags : [];

    if (!q) {
      if (wdLibLoading && libTags.length === 0) {
        wdChipsHost.innerHTML = '<div class="form-hint ts-wd-hint">載入本庫 WD 標籤中…</div>';
        return;
      }
      if (wdLibError && libTags.length === 0) {
        wdChipsHost.innerHTML = `<div class="form-hint ts-wd-hint">${escapeHtml(wdLibError)}</div>`;
        return;
      }
      if (libTags.length === 0) {
        wdChipsHost.innerHTML = '<div class="form-hint ts-wd-hint">尚未分析特徵，可先到 AI 中心掃描，或直接輸入中／英文詞條搜尋。</div>';
        return;
      }
      const visible = libTags.filter((x) => !x.ignored);
      const pool = (visible.length > 0 ? visible : libTags).slice(0, 60);
      const chipsHtml = pool.map(({ tag, count }) => {
        const zh = lookupWdZh(tag);
        const active = selectedWdTags.has(tag);
        const title = zh ? `${zh}（${tag}）· ${count} 項` : `${tag} · ${count} 項`;
        return `
          <button type="button" class="tag-chip ts-wd-chip ${active ? 'active' : ''}" data-ts-wd-tag="${escapeHtml(tag)}" title="${escapeHtml(title)}">
            <span>${escapeHtml(zh || tag)}</span>
            <span class="tag-chip-count">${count}</span>
          </button>
        `;
      }).join('');
      const hint = libTags.length > pool.length
        ? `<div class="form-hint ts-wd-hint">本庫已掃描 ${wdLibData?.scanned_images || 0} 張圖（共 ${wdLibData?.total_unique || libTags.length} 詞），輸入中／英文可搜全部</div>`
        : '';
      wdChipsHost.innerHTML = `<div class="tag-chip-grid">${chipsHtml}</div>${hint}`;
    } else {
      const libScored = [];
      const libSeen = new Set();
      for (const item of libTags) {
        const tag = String(item.tag || '');
        const zh = lookupWdZh(tag);
        const zhLow = zh ? zh.toLowerCase() : '';
        let rank = 0;
        if (tag === q || zhLow === q) rank = 100;
        else if (tag.startsWith(q) || (zhLow && zhLow.startsWith(q))) rank = 70;
        else if (tag.includes(q) || (zhLow && zhLow.includes(q))) rank = 40;
        else continue;
        libSeen.add(tag);
        libScored.push({ tag, zh, count: Number(item.count || 0), rank, inLib: true });
      }
      libScored.sort((a, b) => (b.rank - a.rank) || (b.count - a.count) || a.tag.localeCompare(b.tag));

      const results = libScored.slice(0, 32);
      if (dictReady && results.length < 24) {
        const dictCands = searchWdDictCandidates(qRaw, { excludeSet: libSeen, limit: 24 - results.length });
        for (const c of dictCands) {
          libSeen.add(c.tag);
          results.push({ tag: c.tag, zh: c.zh, count: 0, rank: 0, inLib: false });
        }
      }
      if (!hasNonAscii(qRaw) && q.length >= 2 && !libSeen.has(q)) {
        results.push({ tag: q, zh: lookupWdZh(q), count: 0, rank: -1, inLib: false, isCustom: true });
      }

      if (results.length === 0) {
        wdChipsHost.innerHTML = `<div class="form-hint ts-wd-hint">${dictReady ? `找不到「${escapeHtml(qRaw)}」，可改用英文關鍵字再試` : '正在載入離線繁中詞表…'}</div>`;
        return;
      }

      const chipsHtml = results.map(({ tag, zh, count, inLib }) => {
        const active = selectedWdTags.has(tag);
        const primary = zh || tag;
        const subEn = zh && zh.toLowerCase() !== tag ? `<span class="ts-wd-chip-en">${escapeHtml(tag)}</span>` : '';
        const countBadge = inLib ? `<span class="tag-chip-count">${count}</span>` : '';
        const title = zh ? `${zh}（${tag}）${inLib ? ` · ${count} 項` : ' · 詞表候選'}` : tag;
        return `
          <button type="button" class="tag-chip ts-wd-chip ${active ? 'active' : ''} ${inLib ? '' : 'is-dict-cand'}" data-ts-wd-tag="${escapeHtml(tag)}" title="${escapeHtml(title)}">
            <span>${escapeHtml(primary)}</span>${subEn}${countBadge}
          </button>
        `;
      }).join('');
      wdChipsHost.innerHTML = `<div class="tag-chip-grid">${chipsHtml}</div>`;
    }

    wdChipsHost.querySelectorAll('[data-ts-wd-tag]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const tag = btn.dataset.tsWdTag;
        if (!tag) return;
        if (selectedWdTags.has(tag)) selectedWdTags.delete(tag);
        else selectedWdTags.add(tag);
        btn.classList.toggle('active', selectedWdTags.has(tag));
        updateFooter();
      });
    });
  }

  const picker = mountTagChipPicker({
    container: paraHost,
    selectedIds,
    allowCreate: false,
    showCounts: true,
    placeholder: '搜尋標籤…',
    onChange: updateFooter,
  });

  dom.modalRoot.querySelectorAll('[data-ts-source]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const next = btn.dataset.tsSource;
      if (!next || next === pickerTab) return;
      pickerTab = next;
      dom.modalRoot.querySelectorAll('[data-ts-source]').forEach((b) => {
        b.classList.toggle('active', b.dataset.tsSource === pickerTab);
      });
      paraHost.classList.toggle('hidden', pickerTab !== 'para');
      wdHost.classList.toggle('hidden', pickerTab !== 'wd');
      if (pickerTab === 'wd') {
        ensureWdResources();
        renderWdChips();
        wdInput?.focus();
      } else {
        picker.focus();
      }
    });
  });

  wdInput?.addEventListener('input', () => {
    wdKeyword = wdInput.value || '';
    wdClearBtn?.classList.toggle('hidden', !wdKeyword);
    renderWdChips();
  });
  wdClearBtn?.addEventListener('click', () => {
    wdKeyword = '';
    if (wdInput) {
      wdInput.value = '';
      wdInput.focus();
    }
    wdClearBtn.classList.add('hidden');
    renderWdChips();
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
    onNavigateGallery?.({ untagged: true, tagIds: [], wdTags: [], match: 'all', aiFilter: 'all', sort: sortMode, typeFilter, collectionName: '' });
  });
  dom.modalRoot.querySelector('#ts-go-ai-pending')?.addEventListener('click', () => {
    closeModal();
    onNavigateGallery?.({ untagged: false, tagIds: [], wdTags: [], match: 'all', aiFilter: 'ai_pending', sort: 'ai_low_conf', typeFilter, collectionName: '' });
  });
  dom.modalRoot.querySelector('#ts-go-all')?.addEventListener('click', () => {
    closeModal();
    onNavigateGallery?.({ untagged: false, tagIds: [], wdTags: [], match: 'all', aiFilter: 'all', sort: sortMode, typeFilter, collectionName: '' });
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
    selectedWdTags.clear();
    wdKeyword = '';
    if (wdInput) wdInput.value = '';
    wdClearBtn?.classList.add('hidden');
    matchMode = 'all';
    sortMode = 'newest';
    typeFilter = 'all';
    aiFilter = 'all';
    syncSegActive('data-ts-match', matchMode);
    syncSegActive('data-ts-sort', sortMode);
    syncSegActive('data-ts-type', typeFilter);
    syncSegActive('data-ts-status', aiFilter);
    picker.render();
    if (pickerTab === 'wd') renderWdChips();
    updateFooter();
  });
  applyBtn.addEventListener('click', () => {
    const ids = [...selectedIds];
    const wds = [...selectedWdTags];
    closeModal();
    onNavigateGallery?.({
      untagged: false,
      tagIds: ids,
      wdTags: wds,
      match: matchMode,
      aiFilter,
      sort: sortMode,
      typeFilter,
      collectionName: '',
    });
  });

  if (pickerTab === 'wd' || selectedWdTags.size > 0) {
    ensureWdResources();
    if (pickerTab === 'wd') renderWdChips();
  }
  updateFooter();
}

export function openItemTagsSheet(item, { onUpdated, quickTriage = false, onConfirmNext = null, onSkip = null } = {}) {
  const selectedIds = new Set(item.tag_ids || []);
  const prevSnapshot = {
    tag_ids: [...(item.tag_ids || [])],
    tag_details: (item.tag_details || []).map((d) => ({ ...d })),
    reviewed_at: item.reviewed_at ?? null,
  };
  const initNote = String(item.user_note || '');

  const aiDetails = getTagDetailsWithNames(item).filter((d) => d.source === 'ai');

  openSubmodal(`
    <div class="sheet is-translucent-tags">
      <div class="sheet-header">
        <h2 class="sheet-title">${quickTriage ? '快速整理' : '標籤'}</h2>
        <button type="button" class="icon-btn" data-close-submodal aria-label="關閉">${ICONS.close}</button>
      </div>
      <div class="sheet-body">
        ${aiDetails.length > 0 ? `
          <div class="ts-ai-cleanup-box" id="it-ai-box" style="margin-bottom:12px">
            <div class="ts-ai-cleanup-head">
              <div class="ts-ai-cleanup-title">${icon('ai', 'is-md')}<span>AI 標籤 (${aiDetails.length})</span></div>
              <div class="ts-ai-cleanup-actions">
                <button type="button" class="btn btn-secondary btn-sm" id="it-confirm-ai">${icon('check')}<span>全部正確</span></button>
                <button type="button" class="btn btn-danger-mini" id="it-strip-ai">${icon('broom')}<span>全部移除</span></button>
              </div>
            </div>
            <div class="vd-ai-list" id="it-ai-list">
              ${aiDetails.map((d) => {
                const pct = d.confidence ? `${Math.round(d.confidence * 100)}%` : '';
                return `
                  <div class="vd-ai-row" data-ai-tid="${escapeHtml(d.tag_id)}">
                    <span class="vd-ai-name">${escapeHtml(d.name)}</span>
                    ${pct ? `<span class="vd-ai-conf">${pct}</span>` : ''}
                    <button type="button" class="vd-ai-act is-ok" data-it-confirm-one="${escapeHtml(d.tag_id)}" aria-label="確認 ${escapeHtml(d.name)}" title="標記為正確">${ICONS.check}</button>
                    <button type="button" class="vd-ai-act is-del" data-it-reject-one="${escapeHtml(d.tag_id)}" aria-label="移除 ${escapeHtml(d.name)}" title="移除並否決">${ICONS.close}</button>
                  </div>
                `;
              }).join('')}
            </div>
          </div>
        ` : ''}
        <div class="field" style="margin-bottom:10px">
          <label class="field-label" for="it-user-note">看點備註（給 AI 參考）</label>
          <textarea id="it-user-note" class="textarea tr-note-ta" rows="2" maxlength="500" placeholder="寫幾句這張圖的看點、神態或形容詞…">${escapeHtml(initNote)}</textarea>
        </div>
        <div id="it-picker-host"></div>
        <div id="it-hint" class="form-hint" style="margin-top:8px"></div>
      </div>
      <div class="sheet-footer">
        ${quickTriage
          ? `<button type="button" class="btn btn-secondary" id="it-skip-btn">略過</button>
             <button type="button" class="btn btn-primary" id="it-save-next-btn" style="flex:1">${icon('check', 'is-sm')}<span>確認並下一張</span></button>`
          : `<button type="button" class="btn btn-secondary" data-close-submodal>取消</button>
             <button type="button" class="btn btn-primary" id="it-save-btn" style="flex:1">套用</button>`
        }
      </div>
    </div>
  `, null, { clearBackdrop: true });

  const hintEl = dom.submodalRoot.querySelector('#it-hint');
  const updateHint = () => {
    hintEl.textContent = selectedIds.size === 0 ? '未加標籤' : `已選 ${selectedIds.size}`;
  };
  const picker = mountTagChipPicker({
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
    toast(msg, { undoLabel: '復原', onUndo: () => performUndo() });
  };

  dom.submodalRoot.querySelectorAll('[data-it-confirm-one]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const tid = btn.dataset.itConfirmOne;
      if (!tid) return;
      btn.disabled = true;
      try {
        const res = await api.patchMediaTags(item.id, { confirm_ai_tag_ids: [tid] });
        btn.closest('.vd-ai-row')?.remove();
        if (dom.submodalRoot.querySelectorAll('#it-ai-list .vd-ai-row').length === 0) {
          dom.submodalRoot.querySelector('#it-ai-box')?.remove();
        }
        applyAndPushUndo(res, '已確認此 AI 標籤');
      } catch (err) {
        toast(err.detail || '操作失敗', true);
        btn.disabled = false;
      }
    });
  });

  dom.submodalRoot.querySelectorAll('[data-it-reject-one]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const tid = btn.dataset.itRejectOne;
      if (!tid) return;
      btn.disabled = true;
      try {
        const res = await api.patchMediaTags(item.id, { remove_tag_ids: [tid] });
        selectedIds.delete(tid);
        picker.render();
        updateHint();
        btn.closest('.vd-ai-row')?.remove();
        if (dom.submodalRoot.querySelectorAll('#it-ai-list .vd-ai-row').length === 0) {
          dom.submodalRoot.querySelector('#it-ai-box')?.remove();
        }
        applyAndPushUndo(res, '已移除此 AI 標籤');
      } catch (err) {
        toast(err.detail || '移除失敗', true);
        btn.disabled = false;
      }
    });
  });

  dom.submodalRoot.querySelector('#it-strip-ai')?.addEventListener('click', async () => {
    try {
      const res = await api.patchMediaTags(item.id, { strip_all_ai: true });
      closeSubmodal();
      applyAndPushUndo(res, '已移除 AI 標籤');
    } catch (err) {
      toast(err.detail || '移除 AI 標籤失敗', true);
    }
  });

  dom.submodalRoot.querySelector('#it-confirm-ai')?.addEventListener('click', async () => {
    try {
      const res = await api.patchMediaTags(item.id, { confirm_all_ai: true, mark_reviewed: true });
      closeSubmodal();
      applyAndPushUndo(res, 'AI 標籤已確認正確');
    } catch (err) {
      toast(err.detail || '操作失敗', true);
    }
  });

  const saveNoteIfChanged = async () => {
    const noteEl = dom.submodalRoot.querySelector('#it-user-note');
    if (!noteEl) return;
    const nextNote = String(noteEl.value || '').trim();
    if (nextNote === initNote.trim()) return;
    try {
      const nres = await api.updateMediaNote(item.id, nextNote);
      item.user_note = nres.user_note;
      const mainIt = state.items.find((x) => x.id === item.id);
      if (mainIt) mainIt.user_note = nres.user_note;
    } catch { /* 不阻斷標籤套用 */ }
  };

  dom.submodalRoot.querySelector('#it-skip-btn')?.addEventListener('click', () => {
    closeSubmodal();
    onSkip?.();
  });

  const saveNextBtn = dom.submodalRoot.querySelector('#it-save-next-btn');
  saveNextBtn?.addEventListener('click', async () => {
    saveNextBtn.disabled = true;
    try {
      await saveNoteIfChanged();
      const res = await api.setMediaTags(item.id, [...selectedIds], {
        reviewed_at: Date.now() / 1000,
        update_reviewed: true,
      });
      closeSubmodal();
      applyAndPushUndo(res, `已確認標籤${formatLogicNotice(res)}`);
      onConfirmNext?.(item.id, res);
    } catch (err) {
      toast(err.detail || '更新標籤失敗', true);
      saveNextBtn.disabled = false;
    }
  });

  const saveBtn = dom.submodalRoot.querySelector('#it-save-btn');
  saveBtn?.addEventListener('click', async () => {
    saveBtn.disabled = true;
    saveBtn.textContent = '套用中…';
    try {
      await saveNoteIfChanged();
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
      onDone?.({ addTagIds: [], removeTagIds: [ctxTag.id], mediaIds, res });
      toast(`已從 ${mediaIds.length} 張移除「${ctxTag.name}」${formatLogicNotice(res)}`, {
        undoLabel: '復原',
        onUndo: () => performUndo(),
      });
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
      onDone?.({ addTagIds: [...addIds], removeTagIds: [...removeIds], mediaIds, res });
      toast(`已更新 ${mediaIds.length} 張標籤（+${addIds.size} / −${removeIds.size}）${formatLogicNotice(res)}`, {
        undoLabel: '復原',
        onUndo: () => performUndo(),
      });
    } catch (err) {
      toast(err.detail || '批次更新失敗', true);
      updateSummary();
    }
  });
}
