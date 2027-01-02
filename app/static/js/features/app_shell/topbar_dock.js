// 雙端外殼：電腦版 X 風格窄版純圖示左側 Rail（>=960px）＋手機版固定 5 顆純圖示底列（<960px）＋極簡頂列與批次工作台

import { api, escapeHtml } from '../../api.js';
import { dom } from '../../core/dom.js';
import { closeModal, openModal } from '../../core/modal_manager.js';
import { getGalleryTitle, getUntaggedFallback, state } from '../../core/store.js';
import { refreshAllVisibleThumbsForModeChange } from '../../core/thumb_cache.js';
import { icon, ICONS } from '../../ui/icons.js';
import { toast } from '../../ui/toast.js';
import { getDownloadBadgeHtml } from '../downloads.js';

export function createTopbarDock({
  onOpenHome,
  onOpenAllMedia,
  onOpenUntagged,
  onOpenAiPending,
  onOpenAiPendingTriage,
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

  function hasActiveFilterState() {
    if (state.view !== 'gallery') return false;
    const isUntagged = Boolean(state.query.untagged);
    const wdTagCount = (state.query.wdTags || []).length;
    return (
      (!isUntagged && state.query.tagIds.length >= 2)
      || wdTagCount > 0
      || state.sort !== 'newest'
      || state.typeFilter !== 'all'
      || (state.query.aiFilter && state.query.aiFilter !== 'all')
    );
  }

  function getActiveNavSection() {
    if (state.view === 'home') return 'home';
    if (state.query.untagged) return 'untagged';
    const hasNoTags = state.query.tagIds.length === 0 && (state.query.wdTags || []).length === 0;
    if (hasNoTags && state.query.aiFilter === 'ai_pending') return 'ai_pending';
    if (hasNoTags && (!state.query.aiFilter || state.query.aiFilter === 'all')) return 'all';
    return 'gallery';
  }

  function syncWdAnalyzeIndicators() {
    applyDotToButton(dom.topbar?.querySelector('#tb-analyze-untagged-btn'), wdAnalyzeRunning, wdAnalyzeRunning);
    const aiRunning = wdAnalyzeRunning || Boolean(state.aiStatus?.running);
    applyDotToButton(dom.topbar?.querySelector('#tb-ai-center-btn'), aiRunning, aiRunning);
    applyDotToButton(dom.sideRail?.querySelector('#rail-ai-pending'), aiRunning, aiRunning);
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
      toast(err?.detail || '分析特徵失敗', true);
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
    const chatActive = anyStreaming || Boolean(gen?.hasContent);
    applyDotToButton(dom.topbar?.querySelector('#tb-ai-chat-btn'), chatActive, anyStreaming);
    applyDotToButton(dom.sideRail?.querySelector('#rail-ai-chat'), chatActive, anyStreaming);
    const studioDot = Boolean(studio?.streaming || studio?.hasContent);
    applyDotToButton(dom.sideRail?.querySelector('#rail-studio'), studioDot, Boolean(studio?.streaming));
  }

  function updateAppRootClasses() {
    dom.appRoot.classList.toggle('view-home', state.view === 'home');
    dom.appRoot.classList.toggle('view-gallery', state.view === 'gallery');
    dom.appRoot.classList.toggle('is-select-mode', state.view === 'gallery' && state.selectMode);
    dom.appRoot.classList.toggle('is-preview-blur', state.thumbPreviewMode !== 'clear');
  }

  function formatCompactCount(n) {
    const num = Number(n) || 0;
    if (num <= 0) return '';
    return num > 99 ? '99+' : String(num);
  }

  function renderSideRail() {
    if (!dom.sideRail) return;
    const active = getActiveNavSection();
    const untaggedCount = getUntaggedFallback().count || 0;
    const aiPending = state.aiPendingReviewCount || 0;
    const badgeHtml = getDownloadBadgeHtml();
    const filterActive = hasActiveFilterState();

    dom.sideRail.innerHTML = `
      <div class="rail-inner">
        <button type="button" class="rail-brand-btn" id="rail-logo" aria-label="回標籤牆" title="Para · 標籤牆">
          <img class="brand-icon" src="/icons/icon-192.png" alt="">
        </button>

        <div class="rail-group">
          <button type="button" class="rail-btn ${active === 'home' ? 'is-active' : ''}" id="rail-home" aria-label="標籤牆" title="標籤牆">
            ${ICONS.grid}
          </button>
          <button type="button" class="rail-btn ${active === 'all' ? 'is-active' : ''}" id="rail-all" aria-label="全部圖影" title="全部圖影 (${state.totalCount})">
            ${ICONS.image}
          </button>
          <button type="button" class="rail-btn ${active === 'untagged' ? 'is-active' : ''}" id="rail-untagged" aria-label="未加標籤" title="未加標籤 (${untaggedCount})">
            ${ICONS.inbox}
            ${untaggedCount > 0 ? `<span class="rail-badge">${formatCompactCount(untaggedCount)}</span>` : ''}
          </button>
          <button type="button" class="rail-btn ${active === 'ai_pending' ? 'is-active' : ''}" id="rail-ai-pending" aria-label="AI 待審核" title="AI 待審核 (${aiPending})">
            ${ICONS.ai}
            ${aiPending > 0 ? `<span class="rail-badge is-blue">${formatCompactCount(aiPending)}</span>` : ''}
          </button>
        </div>

        <div class="rail-sep" aria-hidden="true"></div>

        <div class="rail-group">
          <button type="button" class="rail-btn ${filterActive ? 'has-active-filter' : ''}" id="rail-search" aria-label="搜尋篩選" title="搜尋篩選">
            ${ICONS.filter}
            ${filterActive ? '<span class="rail-filter-dot" aria-hidden="true"></span>' : ''}
          </button>
          <button type="button" class="rail-btn" id="rail-studio" aria-label="標籤管理" title="標籤管理">
            ${ICONS.tag}
          </button>
          <button type="button" class="rail-btn" id="rail-ai-chat" aria-label="AI 創作" title="AI 創作">
            ${ICONS.flask}
          </button>
          <button type="button" class="rail-btn" id="rail-downloads" aria-label="下載紀錄" title="下載紀錄">
            ${ICONS.download}
            <span data-dl-badge-slot>${badgeHtml}</span>
          </button>
          <button type="button" class="rail-btn" id="rail-settings" aria-label="設定" title="設定">
            ${ICONS.settings}
          </button>
        </div>

        <div class="rail-bottom">
          <button type="button" class="rail-btn is-primary-add" id="rail-add" aria-label="新增內容" title="新增內容">
            ${ICONS.plus}
          </button>
          <button type="button" class="rail-btn" id="rail-lock" aria-label="上鎖" title="立即上鎖">
            ${ICONS.lock}
          </button>
        </div>
      </div>
    `;

    dom.sideRail.querySelector('#rail-logo')?.addEventListener('click', () => onOpenHome?.());
    dom.sideRail.querySelector('#rail-home')?.addEventListener('click', () => onOpenHome?.());
    dom.sideRail.querySelector('#rail-all')?.addEventListener('click', () => onOpenAllMedia?.());
    dom.sideRail.querySelector('#rail-untagged')?.addEventListener('click', () => onOpenUntagged?.());
    dom.sideRail.querySelector('#rail-ai-pending')?.addEventListener('click', () => onOpenAiPending?.());
    dom.sideRail.querySelector('#rail-search')?.addEventListener('click', () => onOpenSearch?.());
    dom.sideRail.querySelector('#rail-studio')?.addEventListener('click', () => onOpenStudio?.());
    dom.sideRail.querySelector('#rail-ai-chat')?.addEventListener('click', () => onOpenAiChat?.());
    dom.sideRail.querySelector('#rail-downloads')?.addEventListener('click', () => onOpenDownloads?.());
    dom.sideRail.querySelector('#rail-settings')?.addEventListener('click', () => onOpenSettings?.());
    dom.sideRail.querySelector('#rail-add')?.addEventListener('click', () => {
      onOpenAdd?.({ initialTab: 'url', useDefaultTags: state.view === 'gallery' });
    });
    dom.sideRail.querySelector('#rail-lock')?.addEventListener('click', () => onLock?.());
  }

  function openMobileMoreSheet() {
    const untaggedCount = getUntaggedFallback().count || 0;
    const aiPending = state.aiPendingReviewCount || 0;
    const dlActive = state.jobs.filter((j) => j.status === 'queued' || j.status === 'downloading').length;
    const dlError = state.jobs.filter((j) => j.status === 'error').length;
    const dlSub = dlActive > 0 ? `${dlActive} 進行中` : (dlError > 0 ? `${dlError} 失敗` : '');

    openModal('mobile-more', `
      <div class="sheet">
        <div class="sheet-header">
          <h2 class="sheet-title">更多功能</h2>
          <button type="button" class="icon-btn" data-close-modal aria-label="關閉">${ICONS.close}</button>
        </div>
        <div class="sheet-body">
          <div class="action-list">
            <button type="button" class="action-item" id="mm-untagged">
              <span class="ico-row">${icon('inbox', 'is-md')}<span>未加標籤</span></span>
              <span class="mm-val">${untaggedCount}</span>
            </button>
            <button type="button" class="action-item" id="mm-ai-pending">
              <span class="ico-row">${icon('ai', 'is-md')}<span>AI 待審核</span></span>
              <span class="mm-val ${aiPending > 0 ? 'is-blue' : ''}">${aiPending}</span>
            </button>
            ${aiPending > 0 ? `
              <button type="button" class="action-item" id="mm-ai-triage">
                <span class="ico-row">${icon('bolt', 'is-md')}<span>極速整理 AI 待審核</span></span>
                <span class="mm-val">${ICONS.chevronRight}</span>
              </button>
            ` : ''}
            <button type="button" class="action-item" id="mm-studio">
              <span class="ico-row">${icon('tag', 'is-md')}<span>標籤管理</span></span>
              <span class="mm-val">${state.tags.length}</span>
            </button>
            <button type="button" class="action-item" id="mm-ai-chat">
              <span class="ico-row">${icon('flask', 'is-md')}<span>AI 創作</span></span>
              <span class="mm-val">${ICONS.chevronRight}</span>
            </button>
            <button type="button" class="action-item" id="mm-ai-center">
              <span class="ico-row">${icon('sliders', 'is-md')}<span>AI 中心</span></span>
              <span class="mm-val">${ICONS.chevronRight}</span>
            </button>
            <button type="button" class="action-item" id="mm-downloads">
              <span class="ico-row">${icon('download', 'is-md')}<span>下載紀錄</span></span>
              <span class="mm-val ${dlError > 0 ? 'is-err' : ''}">${escapeHtml(dlSub || String(state.jobs.length || ''))}</span>
            </button>
            <button type="button" class="action-item" id="mm-settings">
              <span class="ico-row">${icon('settings', 'is-md')}<span>設定</span></span>
              <span class="mm-val">${ICONS.chevronRight}</span>
            </button>
          </div>
        </div>
      </div>
    `);

    dom.modalRoot.querySelector('#mm-untagged')?.addEventListener('click', () => { closeModal(); onOpenUntagged?.(); });
    dom.modalRoot.querySelector('#mm-ai-pending')?.addEventListener('click', () => { closeModal(); onOpenAiPending?.(); });
    dom.modalRoot.querySelector('#mm-ai-triage')?.addEventListener('click', () => { closeModal(); onOpenAiPendingTriage?.(); });
    dom.modalRoot.querySelector('#mm-studio')?.addEventListener('click', () => { closeModal(); onOpenStudio?.(); });
    dom.modalRoot.querySelector('#mm-ai-chat')?.addEventListener('click', () => { closeModal(); onOpenAiChat?.(); });
    dom.modalRoot.querySelector('#mm-ai-center')?.addEventListener('click', () => { closeModal(); onOpenAiCenter?.(); });
    dom.modalRoot.querySelector('#mm-downloads')?.addEventListener('click', () => { closeModal(); onOpenDownloads?.(); });
    dom.modalRoot.querySelector('#mm-settings')?.addEventListener('click', () => { closeModal(); onOpenSettings?.(); });
  }

  function renderTopbar(countOverride = null) {
    updateAppRootClasses();
    renderSideRail();
    const isBlur = state.thumbPreviewMode !== 'clear';
    const blurBtnHtml = `
      <button type="button" class="topbar-icon-btn ${isBlur ? 'is-active' : ''}" id="tb-blur-toggle" aria-label="${isBlur ? '切換清晰縮圖' : '切換霧化預覽'}" title="${isBlur ? '霧化中（點擊切換清晰）' : '清晰（點擊切換霧化）'}">
        ${isBlur ? ICONS.eyeOff : ICONS.eye}
      </button>
    `;
    const mobileLockBtnHtml = `
      <button type="button" class="topbar-icon-btn mobile-only-btn" id="tb-lock-btn" aria-label="上鎖" title="上鎖">
        ${ICONS.lock}
      </button>
    `;

    if (state.view === 'home') {
      const badgeHtml = getDownloadBadgeHtml();
      const aiPending = state.aiPendingReviewCount || 0;
      dom.topbar.innerHTML = `
        <div class="topbar-left">
          <div class="brand-mark mobile-only-flex">
            <img class="brand-icon" src="/icons/icon-192.png" alt="">
            <span class="brand-text">Para</span>
          </div>
          <h1 class="page-title desktop-only-inline">標籤牆</h1>
          ${state.hasLoadedHome ? `<span class="page-count">${state.totalCount}</span>` : ''}
        </div>
        <div class="topbar-right">
          ${blurBtnHtml}
          ${aiPending > 0 ? `
            <button type="button" class="topbar-icon-btn is-accent desktop-only-btn" id="tb-home-triage-btn" aria-label="極速整理 AI 待審核" title="極速整理 AI 待審核 (${aiPending})">
              ${ICONS.bolt}
            </button>
          ` : ''}
          <button type="button" class="topbar-icon-btn desktop-only-btn" id="tb-ai-center-btn" aria-label="AI 中心" title="AI 中心">
            ${ICONS.ai}
          </button>
          <button type="button" class="topbar-icon-btn is-accent mobile-only-btn" id="tb-ai-chat-btn" aria-label="AI 創作" title="AI 創作">
            ${ICONS.flask}
          </button>
          <button type="button" class="topbar-icon-btn mobile-only-btn" id="tb-downloads-btn" aria-label="下載紀錄" title="下載紀錄">
            ${ICONS.download}
            <span data-dl-badge-slot>${badgeHtml}</span>
          </button>
          ${mobileLockBtnHtml}
        </div>
      `;
      dom.topbar.querySelector('#tb-blur-toggle')?.addEventListener('click', togglePreviewBlurMode);
      dom.topbar.querySelector('#tb-home-triage-btn')?.addEventListener('click', () => onOpenAiPendingTriage?.());
      dom.topbar.querySelector('#tb-ai-center-btn')?.addEventListener('click', () => onOpenAiCenter?.());
      dom.topbar.querySelector('#tb-ai-chat-btn')?.addEventListener('click', () => onOpenAiChat?.());
      dom.topbar.querySelector('#tb-downloads-btn')?.addEventListener('click', () => onOpenDownloads?.());
      dom.topbar.querySelector('#tb-lock-btn')?.addEventListener('click', () => onLock?.());
      syncTopbarAiBadge();
      syncWdAnalyzeIndicators();
      return;
    }

    const title = getGalleryTitle();
    const displayCount = countOverride !== null ? countOverride : state.items.length;
    const isUntaggedView = Boolean(state.query.untagged);

    dom.topbar.innerHTML = `
      <div class="topbar-left">
        <button type="button" class="topbar-icon-btn" id="tb-back" aria-label="返回標籤牆" title="返回標籤牆">
          ${ICONS.back}
        </button>
        <h1 class="page-title">${escapeHtml(title)}</h1>
        <span class="page-count">${displayCount}</span>
      </div>
      <div class="topbar-right">
        ${blurBtnHtml}
        ${isUntaggedView ? `
          <button type="button" class="topbar-icon-btn is-accent" id="tb-analyze-untagged-btn" aria-label="分析未加標籤圖片特徵" title="分析特徵（未加標籤）">
            ${ICONS.sparkle}
          </button>
        ` : ''}
        ${state.items.length > 0 ? `
          <button type="button" class="topbar-icon-btn ${state.selectMode ? 'is-active' : ''}" id="tb-select-btn" aria-label="${state.selectMode ? '結束多選' : '多選'}" title="${state.selectMode ? '結束多選' : '多選'}">
            ${ICONS.checkSquare}
          </button>
          <button type="button" class="topbar-icon-btn is-accent" id="tb-triage-btn" aria-label="極速整理" title="極速整理">
            ${ICONS.bolt}
          </button>
        ` : ''}
        ${mobileLockBtnHtml}
      </div>
    `;
    dom.topbar.querySelector('#tb-back')?.addEventListener('click', () => onNavigateBack?.());
    dom.topbar.querySelector('#tb-blur-toggle')?.addEventListener('click', togglePreviewBlurMode);
    dom.topbar.querySelector('#tb-analyze-untagged-btn')?.addEventListener('click', () => {
      runWdAnalyzeAction({ only_untagged: true });
    });
    dom.topbar.querySelector('#tb-select-btn')?.addEventListener('click', () => {
      if (state.selectMode) onExitSelectMode?.();
      else onOpenSelectMode?.();
    });
    dom.topbar.querySelector('#tb-triage-btn')?.addEventListener('click', () => onOpenTriage?.());
    dom.topbar.querySelector('#tb-lock-btn')?.addEventListener('click', () => onLock?.());
    syncTopbarAiBadge();
    syncWdAnalyzeIndicators();
  }

  function renderBottomBar() {
    updateAppRootClasses();

    // 批次多選工作台（雙端共用；電腦版以浮動工作列呈現）
    if (state.view === 'gallery' && state.selectMode) {
      const selCount = state.selectedIds.size;
      const aiSelectedCount = state.items.filter((it) => state.selectedIds.has(it.id) && it.has_ai_tags).length;
      const quickTags = state.tags.filter((t) => !t.is_format_tag).slice(0, 16);
      dom.bottomBar.innerHTML = `
        <div class="bottom-bar-inner">
          <div class="dock-batch-stack" role="toolbar" aria-label="批次操作">
            <div class="dock-batch-top">
              <span class="batch-count" id="bb-batch-count">已選 ${selCount} 張</span>
              <div class="dock-batch-sel-btns">
                <button type="button" class="btn btn-ghost btn-sm" id="bb-batch-all">${selCount === state.items.length && selCount > 0 ? '全不選' : '全選'}</button>
                <button type="button" class="btn btn-ghost btn-sm" id="bb-batch-range">選區間</button>
                <button type="button" class="btn btn-secondary btn-sm" id="bb-batch-cancel">結束多選</button>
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
              <button type="button" class="btn btn-primary btn-sm" id="bb-batch-tags" ${selCount === 0 ? 'disabled' : ''}>${icon('tag')}<span class="btn-lbl">上標籤</span></button>
              <button type="button" class="btn btn-secondary btn-sm" id="bb-batch-confirm" ${selCount === 0 ? 'disabled' : ''}>${icon('check')}<span class="btn-lbl">${aiSelectedCount > 0 ? `AI 標籤正確 (${aiSelectedCount})` : 'AI 標籤正確'}</span></button>
              <button type="button" class="btn btn-secondary btn-sm" id="bb-batch-strip-ai" ${selCount === 0 || aiSelectedCount === 0 ? 'disabled' : ''}>${icon('broom')}<span class="btn-lbl">${aiSelectedCount > 0 ? `移除 AI 標籤 (${aiSelectedCount})` : '移除 AI 標籤'}</span></button>
              <button type="button" class="btn btn-secondary btn-sm" id="bb-batch-ai" ${selCount === 0 ? 'disabled' : ''}>${icon('bolt')}<span class="btn-lbl">分析特徵</span></button>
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

    // 手機版固定 5 顆純圖示底列（全頁面位置一致，電腦版由 CSS 隱藏）
    const active = getActiveNavSection();
    const filterActive = hasActiveFilterState();
    const aiPending = state.aiPendingReviewCount || 0;
    const dlError = state.jobs.some((j) => j.status === 'error');
    const moreAttention = aiPending > 0 || dlError;

    dom.bottomBar.innerHTML = `
      <div class="bottom-bar-inner">
        <div class="dock-row">
          <button type="button" class="dock-btn ${active === 'home' ? 'is-accent' : ''}" id="bb-home" aria-label="標籤牆" title="標籤牆">
            <span class="dock-btn-icon">${ICONS.grid}</span>
          </button>
          <button type="button" class="dock-btn ${active === 'all' ? 'is-accent' : ''}" id="bb-all" aria-label="全部圖影" title="全部圖影">
            <span class="dock-btn-icon">${ICONS.image}</span>
          </button>
          <button type="button" class="dock-btn is-accent" id="bb-add" aria-label="新增內容" title="新增內容">
            <span class="dock-btn-icon">${ICONS.plus}</span>
          </button>
          <button type="button" class="dock-btn ${filterActive ? 'has-active-filter' : ''}" id="bb-filter" aria-label="搜尋篩選" title="篩選">
            <span class="dock-btn-icon">${ICONS.filter}</span>
            ${filterActive ? '<span class="dock-filter-dot" aria-hidden="true"></span>' : ''}
          </button>
          <button type="button" class="dock-btn" id="bb-more" aria-label="更多功能" title="更多">
            <span class="dock-btn-icon">${ICONS.menu}</span>
            ${moreAttention ? `<span class="dock-filter-dot${dlError ? ' is-error' : ''}" aria-hidden="true"></span>` : ''}
          </button>
        </div>
      </div>
    `;

    dom.bottomBar.querySelector('#bb-home')?.addEventListener('click', () => onOpenHome?.());
    dom.bottomBar.querySelector('#bb-all')?.addEventListener('click', () => onOpenAllMedia?.());
    dom.bottomBar.querySelector('#bb-add')?.addEventListener('click', () => {
      onOpenAdd?.({ initialTab: 'url', useDefaultTags: state.view === 'gallery' });
    });
    dom.bottomBar.querySelector('#bb-filter')?.addEventListener('click', () => onOpenSearch?.());
    dom.bottomBar.querySelector('#bb-more')?.addEventListener('click', () => openMobileMoreSheet());
    syncTopbarAiBadge();
    syncWdAnalyzeIndicators();
  }

  return {
    applyDotToButton,
    renderSideRail,
    renderTopbar,
    renderBottomBar,
    syncTopbarAiBadge,
    syncWdAnalyzeIndicators,
    stopWdAnalyzePolling,
    runWdAnalyzeAction,
  };
}
