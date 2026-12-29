// 頂部導覽列、底部拇指 Dock、預覽霧化切換與 WD 分析狀態控制

import { api, escapeHtml } from '../../api.js';
import { dom } from '../../core/dom.js';
import { getGalleryTitle, state } from '../../core/store.js';
import { refreshAllVisibleThumbsForModeChange } from '../../core/thumb_cache.js';
import { icon, ICONS } from '../../ui/icons.js';
import { toast } from '../../ui/toast.js';
import { getDownloadBadgeHtml } from '../downloads.js';

export function createTopbarDock({
  onOpenStudio,
  onOpenAiCenter,
  onOpenAdd,
  onOpenTriage,
  onOpenAiChat,
  onOpenSearch,
  onOpenDownloads,
  onOpenSettings,
  onLock,
  onNavigateBack,
  onOpenSelectMode,
  onToggleSelectAll,
  onSelectRange,
  onExitSelectMode,
  onOpenBatchEdit,
  onBatchQuickAddTag,
  onBatchStripAi,
  onBatchConfirm,
  onBatchDelete,
  onSyncTagsMeta,
  onRefreshCurrentView,
  getAiBadgeInfo,
}) {
  let wdAnalyzePollTimer = null;
  let wdAnalyzeRunning = false;

  function applyDotToButton(btn, showDot, isStreaming) {
    if (!btn) return;
    let dot = btn.querySelector('.ai-btn-dot');
    if (!showDot) {
      dot?.remove();
      btn.classList.remove('has-ai-running');
      return;
    }
    if (!dot) {
      dot = document.createElement('span');
      dot.className = 'ai-btn-dot';
      dot.setAttribute('aria-hidden', 'true');
      btn.appendChild(dot);
    }
    dot.classList.toggle('is-streaming', Boolean(isStreaming));
    btn.classList.toggle('has-ai-running', Boolean(isStreaming));
  }

  function syncWdAnalyzeIndicators() {
    applyDotToButton(dom.bottomBar?.querySelector('#bb-analyze-untagged-btn'), wdAnalyzeRunning, wdAnalyzeRunning);
    const aiRunning = wdAnalyzeRunning || Boolean(state.aiStatus?.running);
    applyDotToButton(dom.topbar?.querySelector('#tb-ai-center-btn'), aiRunning, aiRunning);
  }

  function stopWdAnalyzePolling() {
    if (wdAnalyzePollTimer) {
      clearInterval(wdAnalyzePollTimer);
      wdAnalyzePollTimer = null;
    }
    wdAnalyzeRunning = false;
  }

  function startWdAnalyzePolling() {
    wdAnalyzeRunning = true;
    syncWdAnalyzeIndicators();
    if (wdAnalyzePollTimer) return;
    wdAnalyzePollTimer = setInterval(async () => {
      if (!state.auth.authenticated) {
        stopWdAnalyzePolling();
        return;
      }
      try {
        const st = await api.getWdStatus();
        if (!st.running) {
          stopWdAnalyzePolling();
          syncWdAnalyzeIndicators();
          if (st.last_summary) toast(st.last_summary, Boolean(st.last_error));
          await onSyncTagsMeta?.();
          onRefreshCurrentView?.();
        }
      } catch { /* 略過單次輪詢 */ }
    }, 1500);
  }

  async function runWdAnalyzeAction(payload = {}) {
    try {
      const res = await api.analyzeWdMedia(payload);
      if (res.mode === 'async') {
        startWdAnalyzePolling();
        return;
      }
      const added = Number(res.result?.added_links || 0);
      const upd = Number(res.result?.updated_media || 0);
      toast(added > 0 ? `完成：更新 ${upd} 張（+${added} 標）` : '無新增符合項目');
      await onSyncTagsMeta?.();
      onRefreshCurrentView?.();
    } catch (err) {
      toast(err?.detail || '分析失敗', true);
    }
  }

  async function togglePreviewBlurMode() {
    const next = state.thumbPreviewMode === 'blur' ? 'clear' : 'blur';
    state.thumbPreviewMode = next;
    renderTopbar();
    refreshAllVisibleThumbsForModeChange();
    try {
      await api.patchSettings({ thumb_preview_mode: next });
    } catch { /* 本次仍保留切換 */ }
    toast(next === 'blur' ? '預覽：霧化' : '預覽：清晰');
  }

  function syncTopbarAiBadge() {
    const info = getAiBadgeInfo?.();
    if (!info) return;
    const { gen, studio, anyStreaming } = info;
    applyDotToButton(dom.topbar?.querySelector('#tb-ai-chat-btn'), anyStreaming || Boolean(gen?.hasContent), anyStreaming);
    applyDotToButton(dom.bottomBar?.querySelector('#bb-ai-chat-btn'), anyStreaming || Boolean(gen?.hasContent), anyStreaming);
    applyDotToButton(
      dom.topbar?.querySelector('#tb-tag-studio-btn'),
      Boolean(studio?.streaming || studio?.hasContent),
      Boolean(studio?.streaming),
    );
  }

  function updateAppRootClasses() {
    dom.appRoot.classList.toggle('view-home', state.view === 'home');
    dom.appRoot.classList.toggle('view-gallery', state.view === 'gallery');
    dom.appRoot.classList.toggle('is-select-mode', state.view === 'gallery' && state.selectMode);
  }

  function renderTopbar(countOverride = null) {
    updateAppRootClasses();
    const isBlur = state.thumbPreviewMode !== 'clear';
    const blurBtnHtml = `
      <button type="button" class="topbar-pill-btn is-icon-only ${isBlur ? 'is-blur-on' : ''}" id="tb-blur-toggle" aria-label="${isBlur ? '切換清晰縮圖' : '切換霧化預覽'}" title="${isBlur ? '霧化' : '清晰'}">
        ${isBlur ? ICONS.eyeOff : ICONS.eye}
      </button>
    `;

    if (state.view === 'home') {
      dom.topbar.innerHTML = `
        <div class="topbar-left">
          <div class="brand-mark">
            <img class="brand-icon" src="/icons/icon-192.png" alt="">
            <span class="brand-text">Para</span>
          </div>
          ${state.hasLoadedHome ? `<span class="page-count">${state.totalCount}</span>` : ''}
        </div>
        <div class="topbar-right">
          ${blurBtnHtml}
          <button type="button" class="topbar-pill-btn" id="tb-tag-studio-btn" title="標籤管理中心">
            ${ICONS.tag}
            <span>標籤</span>
          </button>
          <button type="button" class="topbar-pill-btn" id="tb-ai-center-btn" title="AI 中心">
            ${ICONS.ai}
            <span>AI</span>
          </button>
          <button type="button" class="topbar-pill-btn is-icon-only" id="tb-add-btn" aria-label="新增" title="新增">
            ${ICONS.plus}
          </button>
        </div>
      `;
      dom.topbar.querySelector('#tb-blur-toggle')?.addEventListener('click', togglePreviewBlurMode);
      dom.topbar.querySelector('#tb-tag-studio-btn')?.addEventListener('click', () => onOpenStudio?.());
      dom.topbar.querySelector('#tb-ai-center-btn')?.addEventListener('click', () => onOpenAiCenter?.());
      dom.topbar.querySelector('#tb-add-btn')?.addEventListener('click', () => onOpenAdd?.({ initialTab: 'url' }));
      syncTopbarAiBadge();
      syncWdAnalyzeIndicators();
      return;
    }

    const title = getGalleryTitle();
    const displayCount = countOverride !== null ? countOverride : state.items.length;
    dom.topbar.innerHTML = `
      <div class="topbar-left">
        <h1 class="page-title">${escapeHtml(title)}</h1>
        <span class="page-count">${displayCount}</span>
      </div>
      <div class="topbar-right">
        ${blurBtnHtml}
        ${state.items.length > 0 ? `
          <button type="button" class="topbar-pill-btn is-triage" id="tb-triage-btn" title="極速整理">
            ${ICONS.bolt}
            <span>整理</span>
          </button>
        ` : ''}
        <button type="button" class="topbar-ai-btn" id="tb-ai-chat-btn" aria-label="AI 創作" title="AI 創作">
          ${ICONS.flask}
          <span>AI</span>
        </button>
      </div>
    `;
    dom.topbar.querySelector('#tb-blur-toggle')?.addEventListener('click', togglePreviewBlurMode);
    dom.topbar.querySelector('#tb-triage-btn')?.addEventListener('click', () => onOpenTriage?.());
    dom.topbar.querySelector('#tb-ai-chat-btn')?.addEventListener('click', () => onOpenAiChat?.());
    syncTopbarAiBadge();
  }

  function renderBottomBar() {
    const badgeHtml = getDownloadBadgeHtml();

    if (state.view === 'home') {
      dom.bottomBar.innerHTML = `
        <div class="bottom-bar-inner">
          <div class="dock-row">
            <button type="button" class="dock-btn" id="bb-search" aria-label="搜尋篩選">
              <span class="dock-btn-icon">${ICONS.search}</span>
              <span class="dock-btn-label">篩選</span>
            </button>
            <button type="button" class="dock-btn" id="bb-downloads" aria-label="下載">
              <span class="dock-btn-icon">${ICONS.download}</span>
              <span data-dl-badge-slot>${badgeHtml}</span>
              <span class="dock-btn-label">下載</span>
            </button>
            <button type="button" class="dock-primary-btn" id="bb-ai-chat-btn" aria-label="AI 創作">
              ${ICONS.flask}<span>AI</span>
            </button>
            <button type="button" class="dock-btn" id="bb-settings" aria-label="設定">
              <span class="dock-btn-icon">${ICONS.settings}</span>
              <span class="dock-btn-label">設定</span>
            </button>
            <button type="button" class="dock-btn" id="bb-lock" aria-label="上鎖">
              <span class="dock-btn-icon">${ICONS.lock}</span>
              <span class="dock-btn-label">上鎖</span>
            </button>
          </div>
        </div>
      `;
      dom.bottomBar.querySelector('#bb-search').addEventListener('click', () => onOpenSearch?.());
      dom.bottomBar.querySelector('#bb-downloads').addEventListener('click', () => onOpenDownloads?.());
      dom.bottomBar.querySelector('#bb-ai-chat-btn').addEventListener('click', () => onOpenAiChat?.());
      dom.bottomBar.querySelector('#bb-settings').addEventListener('click', () => onOpenSettings?.());
      dom.bottomBar.querySelector('#bb-lock').addEventListener('click', () => onLock?.());
      syncTopbarAiBadge();
      return;
    }

    // 瀑布流：批次多選工作台
    if (state.selectMode) {
      updateAppRootClasses();
      const selCount = state.selectedIds.size;
      const quickTags = state.tags.filter((t) => !t.is_format_tag).slice(0, 16);
      dom.bottomBar.innerHTML = `
        <div class="bottom-bar-inner">
          <div class="dock-batch-stack" role="toolbar" aria-label="批次操作">
            <div class="dock-batch-top">
              <span class="batch-count" id="bb-batch-count">已選 ${selCount}</span>
              <div class="dock-batch-sel-btns">
                <button type="button" class="btn btn-ghost btn-sm" id="bb-batch-all">${selCount === state.items.length && selCount > 0 ? '全不選' : '全選'}</button>
                <button type="button" class="btn btn-ghost btn-sm" id="bb-batch-range">選區間</button>
                <button type="button" class="btn btn-secondary btn-sm" id="bb-batch-cancel">完成</button>
              </div>
            </div>
            <div class="dock-quick-tags" id="bb-quick-tags">
              ${quickTags.map((t) => `
                <button type="button" class="dock-qtag-chip ${t.pinned ? 'is-pinned' : ''}" data-qtag-id="${escapeHtml(t.id)}" ${selCount === 0 ? 'disabled' : ''}>
                  ${icon('plus', 'is-xs')}<span>${escapeHtml(t.name)}</span>
                </button>
              `).join('')}
              <button type="button" class="dock-qtag-chip is-more" id="bb-qtag-more" ${selCount === 0 ? 'disabled' : ''}>
                ${icon('tag', 'is-xs')}<span>${quickTags.length > 0 ? '全部 / 新建' : '新建標籤'}</span>
              </button>
            </div>
            <div class="dock-batch-row">
              <button type="button" class="btn btn-primary btn-sm" id="bb-batch-tags" ${selCount === 0 ? 'disabled' : ''}>${icon('tag')}<span>上標籤</span></button>
              <button type="button" class="btn btn-secondary btn-sm" id="bb-batch-confirm" ${selCount === 0 ? 'disabled' : ''}>${icon('check')}<span>審核</span></button>
              <button type="button" class="btn btn-secondary btn-sm" id="bb-batch-strip-ai" ${selCount === 0 ? 'disabled' : ''}>${icon('broom')}<span>剝AI</span></button>
              <button type="button" class="btn btn-secondary btn-sm" id="bb-batch-ai" ${selCount === 0 ? 'disabled' : ''}>${icon('bolt')}<span>分析</span></button>
              <span class="dock-batch-sep" aria-hidden="true"></span>
              <button type="button" class="viewer-del-mini" id="bb-batch-delete" title="刪除" aria-label="刪除" ${selCount === 0 ? 'disabled' : ''}>${ICONS.trash}</button>
            </div>
          </div>
        </div>
      `;
      dom.bottomBar.querySelector('#bb-batch-all').addEventListener('click', () => onToggleSelectAll?.());
      dom.bottomBar.querySelector('#bb-batch-range').addEventListener('click', () => onSelectRange?.());
      dom.bottomBar.querySelector('#bb-batch-cancel').addEventListener('click', () => onExitSelectMode?.());
      dom.bottomBar.querySelector('#bb-batch-tags').addEventListener('click', () => onOpenBatchEdit?.());
      dom.bottomBar.querySelector('#bb-qtag-more')?.addEventListener('click', () => onOpenBatchEdit?.());
      dom.bottomBar.querySelectorAll('[data-qtag-id]').forEach((btn) => {
        btn.addEventListener('click', () => onBatchQuickAddTag?.(btn.dataset.qtagId));
      });
      dom.bottomBar.querySelector('#bb-batch-strip-ai').addEventListener('click', () => onBatchStripAi?.());
      dom.bottomBar.querySelector('#bb-batch-confirm').addEventListener('click', () => onBatchConfirm?.());
      dom.bottomBar.querySelector('#bb-batch-delete').addEventListener('click', () => onBatchDelete?.());
      dom.bottomBar.querySelector('#bb-batch-ai').addEventListener('click', async () => {
        const ids = [...state.selectedIds];
        if (ids.length === 0) return;
        onExitSelectMode?.();
        await runWdAnalyzeAction({ media_ids: ids });
      });
      return;
    }

    updateAppRootClasses();

    const isUntaggedView = Boolean(state.query.untagged);
    const isAllMediaView = !isUntaggedView && state.query.tagIds.length === 0;
    const hasActiveFilter = (
      (!isUntaggedView && state.query.tagIds.length >= 2)
      || state.sort !== 'newest'
      || state.typeFilter !== 'all'
      || (state.query.aiFilter && state.query.aiFilter !== 'all')
    );

    // 中央拇指主鈕：無標籤 =「分析」；全部圖影 =「多選」；單標籤／集合 =「＋新增」
    let centerBtnHtml = '';
    let fourthBtnHtml = '';
    if (isUntaggedView) {
      centerBtnHtml = `
        <button type="button" class="dock-primary-btn" id="bb-analyze-untagged-btn" aria-label="分析無標籤圖片">
          ${ICONS.bolt}<span>分析</span>
        </button>
      `;
      fourthBtnHtml = `
        <button type="button" class="dock-btn" id="bb-select-btn" aria-label="多選">
          <span class="dock-btn-icon">${ICONS.checkSquare}</span>
          <span class="dock-btn-label">多選</span>
        </button>
      `;
    } else if (isAllMediaView) {
      centerBtnHtml = `
        <button type="button" class="dock-primary-btn" id="bb-dock-select" aria-label="多選">
          ${ICONS.checkSquare}<span>多選</span>
        </button>
      `;
      fourthBtnHtml = `
        <button type="button" class="dock-btn" id="bb-add-here" aria-label="新增">
          <span class="dock-btn-icon">${ICONS.plus}</span>
          <span class="dock-btn-label">新增</span>
        </button>
      `;
    } else {
      centerBtnHtml = `
        <button type="button" class="dock-primary-btn" id="bb-add-here" aria-label="新增">
          ${ICONS.plus}<span>新增</span>
        </button>
      `;
      fourthBtnHtml = `
        <button type="button" class="dock-btn" id="bb-select-btn" aria-label="多選">
          <span class="dock-btn-icon">${ICONS.checkSquare}</span>
          <span class="dock-btn-label">多選</span>
        </button>
      `;
    }

    dom.bottomBar.innerHTML = `
      <div class="bottom-bar-inner">
        <div class="dock-row">
          <button type="button" class="dock-btn" id="bb-back" aria-label="返回">
            <span class="dock-btn-icon">${ICONS.back}</span>
            <span class="dock-btn-label">返回</span>
          </button>
          <button type="button" class="dock-btn ${hasActiveFilter ? 'has-active-filter' : ''}" id="bb-filter" aria-label="篩選">
            <span class="dock-btn-icon">${ICONS.filter}</span>
            ${hasActiveFilter ? '<span class="dock-filter-dot" aria-hidden="true"></span>' : ''}
            <span class="dock-btn-label">篩選</span>
          </button>
          ${centerBtnHtml}
          ${fourthBtnHtml}
          <button type="button" class="dock-btn" id="bb-downloads" aria-label="下載">
            <span class="dock-btn-icon">${ICONS.download}</span>
            <span data-dl-badge-slot>${badgeHtml}</span>
            <span class="dock-btn-label">下載</span>
          </button>
        </div>
      </div>
    `;

    dom.bottomBar.querySelector('#bb-back')?.addEventListener('click', () => onNavigateBack?.());
    dom.bottomBar.querySelector('#bb-filter')?.addEventListener('click', () => onOpenSearch?.());
    dom.bottomBar.querySelector('#bb-select-btn')?.addEventListener('click', () => onOpenSelectMode?.());
    dom.bottomBar.querySelector('#bb-dock-select')?.addEventListener('click', () => onOpenSelectMode?.());
    dom.bottomBar.querySelector('#bb-analyze-untagged-btn')?.addEventListener('click', () => {
      runWdAnalyzeAction({ only_untagged: true });
    });
    dom.bottomBar.querySelector('#bb-add-here')?.addEventListener('click', () => {
      onOpenAdd?.({ initialTab: 'url', useDefaultTags: true });
    });
    dom.bottomBar.querySelector('#bb-downloads')?.addEventListener('click', () => onOpenDownloads?.());
    syncWdAnalyzeIndicators();
  }

  return {
    applyDotToButton,
    renderTopbar,
    renderBottomBar,
    syncTopbarAiBadge,
    syncWdAnalyzeIndicators,
    stopWdAnalyzePolling,
    runWdAnalyzeAction,
  };
}
