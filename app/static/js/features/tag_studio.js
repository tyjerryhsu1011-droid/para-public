// 標籤管理中心（Tag Studio）公開入口：殼層組裝、WD 背景輪詢與狀態匯出

import { api, escapeHtml } from '../api.js';
import { dom } from '../core/dom.js';
import { confirmDanger, openModal } from '../core/modal_manager.js';
import { applyTagsPayload, events, findTagById, state } from '../core/store.js';
import { icon, ICONS } from '../ui/icons.js';
import { toast } from '../ui/toast.js';
import { openLogicRulesSheet } from './logic_rules_sheet.js';
import {
  openCleanupSubmodal as showCleanupSubmodal,
  openMergeSubmodal as showMergeSubmodal,
  openQuickCreateSubmodal as showQuickCreateSubmodal,
  openSamplesPickerSubmodal as showSamplesPickerSubmodal,
} from './tag_studio_modals.js';
import { renderStudioDetail } from './tag_studio/studio_detail.js';
import { renderStudioBanner, renderStudioList, renderWdHeaderAndProgress } from './tag_studio/studio_list.js';
import {
  getActiveStudioTask,
  getFilteredTags,
  getMountedStudio,
  getRunningTagStudioTaskInfo,
  getStatsCounts,
  getTagStudioBadgeState,
  hasRunningTagStudioTask,
  normalizeFilterMode,
  notifyStudioState,
  reloadTagsFromServer,
  resetTagStudioSessions,
  setMountedStudio,
  setTagStudioStateChangeHandler,
  stopActiveTagStudioTask,
} from './tag_studio/studio_state.js';

export {
  getRunningTagStudioTaskInfo,
  getTagStudioBadgeState,
  hasRunningTagStudioTask,
  resetTagStudioSessions,
  setTagStudioStateChangeHandler,
  stopActiveTagStudioTask,
};

export async function openTagStudio({
  initialTagId = null,
  initialFilter = 'all', // 'all' | 'has_wd' | 'pinned' | 'skip_ai' | 'empty'
  initialTab = 'wd',
  onOpenCover,
  onOpenTriageForTagAi,
  onOpenAiChat,
  bumpActivity,
  getExternalBusyTask,
} = {}) {
  const studioOpts = { onOpenCover, onOpenTriageForTagAi, onOpenAiChat, bumpActivity, getExternalBusyTask };
  let wdStatus = null;
  try {
    const [fresh, wd] = await Promise.all([
      api.listTags(false),
      api.getWdStatus().catch(() => null),
    ]);
    applyTagsPayload(fresh);
    wdStatus = wd;
  } catch { /* 使用記憶體現有資料 */ }

  let filterMode = normalizeFilterMode(initialFilter);
  let sortMode = 'pinned'; // 'pinned' | 'count_desc' | 'ai_desc' | 'name_asc'
  let keyword = '';
  const curTask = getActiveStudioTask();
  const autoResumeTagId = !initialTagId && curTask?.tagId && findTagById(curTask.tagId)
    ? curTask.tagId
    : null;
  let activeTagId = initialTagId || autoResumeTagId || null;
  let mobileView = (initialTagId || autoResumeTagId) ? 'detail' : 'list';
  let detailTab = initialTab === 'prompt' ? 'prompt' : 'wd';
  let activeWdPanel = null;
  let wdPollTimer = null;
  let wdWasRunning = Boolean(wdStatus?.running);
  let closed = false;

  function unmountWdPanel() {
    if (activeWdPanel) {
      activeWdPanel.unmount();
      activeWdPanel = null;
    }
  }

  function stopWdPolling() {
    if (wdPollTimer) {
      clearInterval(wdPollTimer);
      wdPollTimer = null;
    }
  }

  function ensureWdPolling() {
    if (wdStatus?.running && !wdPollTimer && !closed) {
      wdPollTimer = setInterval(async () => {
        if (closed || state.modalType !== 'tag-studio') {
          stopWdPolling();
          return;
        }
        try {
          const next = await api.getWdStatus();
          if (closed) return;
          const justFinished = wdWasRunning && !next.running;
          wdWasRunning = Boolean(next.running);
          wdStatus = next;
          renderWdHeaderAndProgress(wdStatus);
          activeWdPanel?.setStatus?.(wdStatus);
          if (justFinished) {
            stopWdPolling();
            if (next.last_summary) toast(next.last_summary, Boolean(next.last_error));
            activeWdPanel?.refresh?.();
          }
        } catch { /* 略過單次輪詢失敗 */ }
      }, 1200);
    } else if (!wdStatus?.running && wdPollTimer) {
      stopWdPolling();
    }
  }

  async function refreshTagsAndWd() {
    wdStatus = await reloadTagsFromServer(wdStatus);
  }

  function renderBanner() {
    renderStudioBanner({
      activeTagId,
      mobileView,
      getExternalBusyTask,
      onJumpToTag: (tid) => getMountedStudio()?.jumpToTag?.(tid),
    });
  }

  function renderList() {
    renderStudioList({
      activeTagId,
      keyword,
      filterMode,
      sortMode,
      onSelectTag: (nextId) => {
        activeTagId = nextId;
        mobileView = 'detail';
        renderBanner();
        renderDetail();
      },
      onPinToggled: (tid) => {
        renderList();
        if (activeTagId === tid) renderDetail();
      },
    });
  }

  function renderDetail() {
    renderStudioDetail({
      activeTagId,
      detailTab,
      keyword,
      filterMode,
      sortMode,
      wdStatus,
      onUnmountWdPanel: unmountWdPanel,
      onMountWdPanel: (panel) => { activeWdPanel = panel; },
      onTabChange: (nextTab) => {
        detailTab = nextTab;
        renderDetail();
      },
      onSelectTag: (nextId) => {
        activeTagId = nextId;
      },
      onAfterDeleteTag: async () => {
        activeTagId = null;
        mobileView = 'list';
        await refreshTagsAndWd();
        renderShell();
      },
      onOpenCover,
      onOpenMerge: (t) => showMergeSubmodal(t, {
        onMerged: async (targetId) => {
          activeTagId = targetId;
          await refreshTagsAndWd();
          renderShell();
        },
      }),
      onOpenSamplesPicker: (t) => showSamplesPickerSubmodal(t, {
        onSaved: () => {
          renderList();
          renderDetail();
        },
      }),
      onOpenCleanup: () => showCleanupSubmodal({
        onReload: async () => {
          await refreshTagsAndWd();
          renderShell();
        },
      }),
      onOpenTriageForTagAi,
      onOpenAiChat,
      onReloadShell: async () => {
        await refreshTagsAndWd();
        renderShell();
      },
      onRefreshBanner: renderBanner,
      onRefreshList: renderList,
      onRefreshDetail: renderDetail,
      onWdStatusChange: (nextStatus) => {
        if (nextStatus) wdStatus = nextStatus;
        renderWdHeaderAndProgress(wdStatus);
      },
      onReopenTag: (tid, tab) => {
        const mounted = getMountedStudio();
        if (mounted?.isConnected?.()) {
          if (tab) detailTab = tab;
          mounted.jumpToTag(tid);
        } else {
          openTagStudio({ ...studioOpts, initialTagId: tid, initialTab: tab || 'wd' });
        }
      },
      bumpActivity,
      getExternalBusyTask,
    });
  }

  function bindHeaderEvents() {
    const root = dom.modalRoot;
    root.querySelector('#ts-mobile-back')?.addEventListener('click', () => {
      mobileView = 'list';
      root.querySelector('.ts-sheet')?.classList.remove('is-mobile-detail');
      renderBanner();
    });

    const searchInput = root.querySelector('#ts-search-input');
    searchInput?.addEventListener('input', () => {
      keyword = searchInput.value;
      renderList();
    });

    root.querySelectorAll('[data-ts-filter]').forEach((btn) => {
      btn.addEventListener('click', () => {
        filterMode = btn.dataset.tsFilter;
        root.querySelectorAll('[data-ts-filter]').forEach((b) => {
          b.classList.toggle('active', b.dataset.tsFilter === filterMode);
        });
        renderList();
      });
    });

    root.querySelector('#ts-sort-select')?.addEventListener('change', (e) => {
      sortMode = e.target.value;
      renderList();
    });

    root.querySelector('#ts-new-tag-btn')?.addEventListener('click', () => {
      showQuickCreateSubmodal({
        onCreated: (created) => {
          activeTagId = created.id;
          mobileView = 'detail';
          renderShell();
        },
      });
    });

    root.querySelector('#ts-logic-rules-btn')?.addEventListener('click', () => {
      openLogicRulesSheet({
        useSubmodal: true,
        presetSourceTagId: activeTagId || '',
        onChanged: () => {
          const lbl = dom.modalRoot.querySelector('#ts-logic-rules-btn span:last-child');
          if (lbl) lbl.textContent = `邏輯門${state.logicRulesCount > 0 ? ` ${state.logicRulesCount}` : ''}`;
        },
      });
    });

    root.querySelector('#ts-wd-extract-btn')?.addEventListener('click', async (e) => {
      const btn = e.currentTarget;
      if (wdStatus?.running) {
        btn.disabled = true;
        try {
          const res = await api.cancelWdExtract();
          wdStatus = res.status || wdStatus;
          toast('已送出停止指令');
          renderWdHeaderAndProgress(wdStatus);
        } catch (err) {
          toast(err.detail || '無法停止', true);
        } finally {
          btn.disabled = false;
        }
        return;
      }

      const unscanned = Number(wdStatus?.unscanned_images || 0);
      if (unscanned > 0) {
        btn.disabled = true;
        try {
          const res = await api.startWdExtract({ force: false, auto_apply_rules: false });
          wdStatus = res.status || wdStatus;
          wdWasRunning = true;
          toast('已開始背景萃取');
          renderWdHeaderAndProgress(wdStatus);
          ensureWdPolling();
        } catch (err) {
          toast(err.detail || '無法啟動萃取', true);
          btn.disabled = false;
        }
        return;
      }

      btn.disabled = true;
      try {
        const dry = await api.runWdClassify({ only_untagged: false, dry_run: true });
        if (dry.added_links === 0 && dry.removed_links === 0) {
          toast('全庫已符合規則');
          return;
        }
        const ok = await confirmDanger({
          title: `套用 ${dry.active_rules_count} 條純碼規則？`,
          message: `更新 ${dry.updated_media} 張（+${dry.added_links}${dry.removed_links ? ` / −${dry.removed_links}` : ''}）`,
          confirmText: '套用',
        });
        if (!ok) return;
        const res = await api.runWdClassify({ only_untagged: false, dry_run: false });
        toast(`完成：更新 ${res.updated_media} 張（+${res.added_links}）`);
        await refreshTagsAndWd();
        events.emit('media:changed');
        renderWdHeaderAndProgress(wdStatus);
        renderList();
        if (detailTab === 'wd') activeWdPanel?.refresh?.();
      } catch (err) {
        toast(err.detail || '純碼分析失敗', true);
      } finally {
        btn.disabled = false;
      }
    });
  }

  function renderShell() {
    unmountWdPanel();
    const counts = getStatsCounts();
    const list = getFilteredTags({ keyword, filterMode, sortMode });
    if (!activeTagId && list.length > 0 && window.innerWidth >= 960) {
      activeTagId = list[0].id;
    } else if (activeTagId && !findTagById(activeTagId)) {
      activeTagId = list[0]?.id || null;
      if (!activeTagId) mobileView = 'list';
    }

    const shellHandle = {
      getActiveTagId: () => activeTagId,
      jumpToTag: (tid) => {
        if (!tid || !findTagById(tid)) return;
        activeTagId = tid;
        mobileView = 'detail';
        dom.modalRoot.querySelector('.ts-sheet')?.classList.add('is-mobile-detail');
        renderBanner();
        renderList();
        renderDetail();
      },
      refreshBanner: renderBanner,
      refreshList: renderList,
      refreshDetail: renderDetail,
      isConnected: () => state.modalType === 'tag-studio' && Boolean(dom.modalRoot.querySelector('.ts-sheet')),
    };

    const taskNow = getActiveStudioTask();

    openModal(
      'tag-studio',
      `
      <div class="sheet ts-sheet ${mobileView === 'detail' ? 'is-mobile-detail' : ''}">
        <div class="sheet-header ts-header">
          <div class="ts-header-top">
            <div class="ts-header-left">
              <button type="button" class="icon-btn ts-mobile-back" id="ts-mobile-back" aria-label="返回清單">${ICONS.back}</button>
              <div class="ts-title-wrap">
                <div class="ai-chat-title-row">
                  <h2 class="sheet-title">標籤管理</h2>
                  <span id="ts-guard-badge" class="ai-guard-pill ${taskNow ? '' : 'hidden'}">運行中</span>
                </div>
                <div class="ts-subtitle">共 ${counts.all} 標 · 待審 ${state.aiPendingReviewCount}</div>
              </div>
            </div>
            <button type="button" class="icon-btn ts-close-btn" data-close-modal aria-label="關閉">${ICONS.close}</button>
          </div>
          <div class="ts-header-actions">
            <button type="button" class="btn btn-secondary btn-sm" id="ts-logic-rules-btn">${icon('logicGate')}<span>邏輯門${state.logicRulesCount > 0 ? ` ${state.logicRulesCount}` : ''}</span></button>
            <button type="button" class="btn btn-secondary btn-sm" id="ts-wd-extract-btn">${icon('bolt')}<span>純碼分析</span></button>
            <button type="button" class="btn btn-primary btn-sm" id="ts-new-tag-btn">${icon('plus')}<span>新標籤</span></button>
          </div>
        </div>

        <div id="ts-wd-progress-bar" class="ts-wd-progress-bar hidden"></div>
        <div id="ts-ai-banner" class="ai-bg-banner ts-ai-banner hidden"></div>

        <div class="ts-layout">
          <aside class="ts-sidebar">
            <div class="ts-controls">
              <div class="search-input-wrap" style="margin-bottom:8px">
                <span class="search-input-icon">${ICONS.search}</span>
                <input id="ts-search-input" class="input" type="search" value="${escapeHtml(keyword)}" placeholder="搜尋標籤…" autocomplete="off">
              </div>
              <div class="ts-filter-row" id="ts-filter-row">
                ${[
                  ['all', `全部 ${counts.all}`],
                  ['has_wd', `${icon('bolt', 'is-xs')}<span>純碼 ${counts.has_wd}</span>`],
                  ['pinned', `${icon('starFilled', 'is-xs')}<span>釘選 ${counts.pinned}</span>`],
                  ['skip_ai', `免AI ${counts.skip_ai}`],
                  ['empty', `空標籤 ${counts.empty}`],
                ].map(([k, lbl]) => `
                  <button type="button" class="ts-filter-chip ${filterMode === k ? 'active' : ''}" data-ts-filter="${k}">${lbl}</button>
                `).join('')}
              </div>
              <div class="ts-sort-row">
                <span class="ts-sort-label">排序</span>
                <select id="ts-sort-select" class="ts-sort-select">
                  <option value="pinned" ${sortMode === 'pinned' ? 'selected' : ''}>釘選與順序</option>
                  <option value="count_desc" ${sortMode === 'count_desc' ? 'selected' : ''}>項目數</option>
                  <option value="ai_desc" ${sortMode === 'ai_desc' ? 'selected' : ''}>AI 數</option>
                  <option value="name_asc" ${sortMode === 'name_asc' ? 'selected' : ''}>名稱 A→Z</option>
                </select>
              </div>
            </div>
            <div class="ts-list" id="ts-list"></div>
          </aside>

          <section class="ts-detail" id="ts-detail"></section>
        </div>

        <div id="ts-wd-inspector" class="wd-inspector hidden"></div>
      </div>
    `,
      () => {
        closed = true;
        unmountWdPanel();
        stopWdPolling();
        if (getMountedStudio() === shellHandle) setMountedStudio(null);
        notifyStudioState();
        const runningNow = getActiveStudioTask();
        if (runningNow) {
          toast(`「${runningNow.tagName}」轉背景執行`);
        }
      },
      {
        preventBackdropClose: () => Boolean(getActiveStudioTask()),
        onBackdropBlocked: () => {
          toast('作業運行中，點右上角關閉轉背景');
        },
      },
    );

    setMountedStudio(shellHandle);
    bindHeaderEvents();
    renderWdHeaderAndProgress(wdStatus);
    renderBanner();
    renderList();
    renderDetail();
    ensureWdPolling();
  }

  renderShell();
}
