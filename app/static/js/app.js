// Para 主應用組裝入口（Composition Root）：串聯外殼、視圖、瀏覽器與背景服務

import {
  api,
  escapeHtml,
  maskMediaSession,
  setUnauthorizedHandler,
} from './api.js';
import { createAiChatController } from './ai_chat.js';
import { openCoverEditor } from './cover.js';
import { dom } from './core/dom.js';
import {
  closeModal,
  confirmDanger,
  isConfirmOpen,
  isModalOpen,
  isSubmodalOpen,
  openModal,
  openSubmodal,
  closeSubmodal,
  setFullscreenOverlayProvider,
} from './core/modal_manager.js';
import {
  applyTagsPayload,
  events,
  getDefaultAddTagIds,
  getGalleryTitle,
  getTagDetailsWithNames,
  state,
  upsertCollectionInState,
  upsertTagInState,
} from './core/store.js';
import {
  fetchPrivateThumb,
  invalidateMediaThumbs,
  invalidateThumbUrl,
  observeThumbImages,
  setThumbUnauthorizedHandler,
} from './core/thumb_cache.js';
import { performUndo, pushUndo } from './core/undo_stack.js';
import { openAddSheet } from './features/add_sheet.js';
import { openAiCenterSheet } from './features/ai_center_sheet.js';
import { initNavHistory } from './features/app_shell/nav_history.js';
import { createPrivacyLockController } from './features/app_shell/privacy_lock.js';
import { createTopbarDock } from './features/app_shell/topbar_dock.js';
import { renderAuthScreen } from './features/auth_view.js';
import {
  checkClipboardQuietly,
  openDownloadsSheet,
  renderClipboardBar,
  syncDownloadStatusQuietly,
} from './features/downloads.js';
import { createGalleryView } from './features/gallery_view.js';
import { createHomeView } from './features/home_view.js';
import { openLogicRulesSheet } from './features/logic_rules_sheet.js';
import { openSettingsSheet } from './features/settings_sheet.js';
import { openBatchTagsSheet, openItemTagsSheet, openTagSearchSheet } from './features/tag_sheets.js';
import {
  getTagStudioBadgeState,
  openTagStudio,
  setTagStudioStateChangeHandler,
} from './features/tag_studio.js';
import { createTriageController } from './features/triage.js';
import { icon, ICONS } from './ui/icons.js';
import { toast } from './ui/toast.js';
import { createViewer } from './viewer.js';

let aiPollTimer = null;
let wasAiRunning = false;
let activeCoverEditor = null;

// ── 子系統與跨功能組裝 ──────────────────────────────────────────────
function openCoverForTag(tag, initialItem = null, initialTimestamp = 0) {
  if (activeCoverEditor) { activeCoverEditor.close(); activeCoverEditor = null; }
  const prevCoverUrl = tag?.cover_url || null;
  const isCollection = Boolean(tag?.is_collection);
  activeCoverEditor = openCoverEditor({
    container: dom.submodalRoot,
    tag,
    initialItem,
    initialTimestamp,
    onToast: toast,
    onSaved: (updated) => {
      activeCoverEditor = null;
      if (prevCoverUrl) invalidateThumbUrl(prevCoverUrl);
      if (updated?.cover_url) invalidateThumbUrl(updated.cover_url);
      if (updated) {
        if (isCollection || updated.is_collection) upsertCollectionInState(updated);
        else upsertTagInState(updated);
      }
      if (state.view === 'home') homeView.renderHome();
      navHistory.scheduleHistorySync();
    },
  });
  navHistory.scheduleHistorySync();
}

function openStudioEntry({ initialTagId = null, initialFilter = 'all', initialTab = 'wd' } = {}) {
  openTagStudio({
    initialTagId,
    initialFilter,
    initialTab,
    onOpenCover: (t) => openCoverForTag(t),
    onOpenTriageForTagAi: (t) => startTriageForQuery({
      untagged: false,
      tagIds: [t.id],
      aiFilter: 'ai_pending_in_tag',
      sort: 'ai_low_conf',
      label: `檢查 AI 標籤：${t.name}`,
    }),
    getExternalBusyTask: () => aiChat.getStreamingSessionInfo(),
  });
}

function openSearchEntry() {
  openTagSearchSheet({
    onNavigateGallery: (q) => galleryView.openGallery(q),
    onOpenTagStudio: () => openStudioEntry(),
    onSavedCollection: () => syncTagsMetaQuietly().then(() => {
      if (state.view === 'home') homeView.renderHome();
    }),
  });
}

function openAiCenterEntry() {
  openAiCenterSheet({
    onOpenTagStudio: () => openStudioEntry({ initialTab: 'wd' }),
    onOpenLogicRules: () => openLogicRulesSheet({
      useSubmodal: true,
      onOpenTagStudio: () => {
        closeModal();
        openStudioEntry({ initialTab: 'wd' });
      },
    }),
    onOpenAiChat: () => aiChat.open(),
  });
}

function openSettingsEntry() {
  openSettingsSheet({
    onOpenAiCenter: () => {
      closeModal();
      openAiCenterEntry();
    },
  });
}

function openDownloadsEntry() {
  openDownloadsSheet({
    onOpenMedia: (mediaItems) => {
      if (!Array.isArray(mediaItems) || mediaItems.length === 0) return;
      closeModal();
      viewer.open(mediaItems, 0);
      navHistory.scheduleHistorySync();
    },
  });
}

function openMediaSourceSubmodal(item) {
  const rawUrl = String(item?.source_url || '').trim();
  if (!rawUrl) return;
  let safeHref = '';
  try {
    const u = new URL(rawUrl);
    if (u.protocol === 'http:' || u.protocol === 'https:') safeHref = u.href;
  } catch { /* 忽略 */ }
  openSubmodal(`
    <div class="sheet dl-source-sheet">
      <div class="sheet-header">
        <h2 class="sheet-title">來源網址</h2>
        <button type="button" class="icon-btn" data-close-submodal aria-label="關閉">${ICONS.close}</button>
      </div>
      <div class="sheet-body">
        <div class="dl-url-raw">${escapeHtml(rawUrl)}</div>
        <div class="dl-url-acts" style="margin-top:12px">
          <button type="button" class="btn btn-primary btn-sm" id="src-copy-btn">${icon('copy', 'is-sm')}<span>複製連結</span></button>
          ${safeHref ? `<a class="btn btn-secondary btn-sm" href="${escapeHtml(safeHref)}" target="_blank" rel="noopener noreferrer">${icon('externalLink', 'is-sm')}<span>另開原網頁</span></a>` : ''}
        </div>
      </div>
    </div>
  `);
  dom.submodalRoot.querySelector('#src-copy-btn')?.addEventListener('click', async () => {
    try {
      await navigator.clipboard.writeText(rawUrl);
      toast('已複製來源網址');
    } catch {
      toast('瀏覽器不支援自動複製，請直接選取上方網址', true);
    }
  });
}

function stopAiPolling() {
  if (aiPollTimer) { clearInterval(aiPollTimer); aiPollTimer = null; }
  wasAiRunning = false;
}

async function syncAiStatusQuietly(forcePoll = false) {
  if (!state.auth.authenticated) return;
  try {
    const st = await api.getAiStatus(false);
    const prevRunning = wasAiRunning;
    state.aiStatus = st;
    wasAiRunning = Boolean(st.running);
    topbarDock.syncWdAnalyzeIndicators();

    if ((st.running || forcePoll) && !aiPollTimer && st.running) {
      aiPollTimer = setInterval(() => syncAiStatusQuietly(false), 2500);
    }
    if (!st.running && aiPollTimer) {
      clearInterval(aiPollTimer);
      aiPollTimer = null;
    }
    if (prevRunning && !st.running) {
      if (st.last_summary) toast(st.last_summary, Boolean(st.last_error));
      await syncTagsMetaQuietly();
      refreshCurrentView();
    }
  } catch { /* 靜默 */ }
}

async function syncTagsMetaQuietly() {
  if (!state.auth.authenticated) return;
  try {
    const data = await api.listTags();
    applyTagsPayload(data);
    if (state.view === 'home') topbarDock.renderTopbar();
    if (state.view === 'gallery' && state.selectMode) topbarDock.renderBottomBar();
    if (viewer?.isOpen()) viewer.refreshCurrentTags();
  } catch { /* 靜默 */ }
}

function refreshCurrentView() {
  if (state.view === 'home') homeView.loadHome();
  else galleryView.loadGallery({ preserveScroll: true });
}

function navigateBackToHome() {
  state.selectMode = false;
  state.selectedIds.clear();
  state.activeCollectionName = '';
  homeView.loadHome({ restoreScroll: true });
  navHistory.scheduleHistorySync();
}

async function startTriageForQuery({ untagged = false, tagIds = [], aiFilter = 'all', sort = 'ai_low_conf', label = '極速整理' } = {}) {
  try {
    const res = await api.queryMedia({ untagged, tagIds, aiFilter, sort });
    const list = res.items || [];
    if (list.length === 0) {
      toast('目前這個條件下沒有待整理項目');
      return;
    }
    triage.open(list, { startIndex: 0, label });
  } catch (err) {
    toast(err.detail || '無法載入整理清單', true);
  }
}

const topbarDock = createTopbarDock({
  onOpenHome: () => {
    if (state.view === 'home') {
      window.scrollTo({ top: 0, behavior: 'smooth' });
      return;
    }
    navigateBackToHome();
  },
  onOpenAllMedia: () => galleryView.openGallery({ untagged: false, tagIds: [], aiFilter: 'all', sort: 'newest' }),
  onOpenUntagged: () => galleryView.openGallery({ untagged: true, tagIds: [], aiFilter: 'all', sort: 'newest' }),
  onOpenAiPending: () => galleryView.openGallery({ untagged: false, tagIds: [], aiFilter: 'ai_pending', sort: 'ai_low_conf' }),
  onOpenAiPendingTriage: () => startTriageForQuery({ untagged: false, tagIds: [], aiFilter: 'ai_pending', sort: 'ai_low_conf', label: 'AI 待審核整理' }),
  onOpenStudio: () => openStudioEntry(),
  onOpenAiCenter: () => openAiCenterEntry(),
  onOpenAdd: (opts = {}) => openAddSheet({
    initialTab: opts.initialTab || 'url',
    initialTagIds: opts.useDefaultTags ? getDefaultAddTagIds() : opts.initialTagIds,
  }),
  onOpenTriage: () => triage.open(state.items, { startIndex: 0, label: getGalleryTitle() }),
  onOpenAiChat: () => aiChat.open(),
  onOpenSearch: () => openSearchEntry(),
  onOpenDownloads: () => openDownloadsEntry(),
  onOpenSettings: () => openSettingsEntry(),
  onLock: () => {
    privacyLock.showShield();
    privacyLock.lockLocally({ notifyServer: true });
    requestAnimationFrame(() => privacyLock.hideShield());
  },
  onNavigateBack: navigateBackToHome,
  onOpenSelectMode: () => galleryView.enterSelectMode(),
  onToggleSelectAll: () => galleryView.toggleSelectAll(),
  onSelectRange: () => galleryView.selectRangeFromSelectedBounds(),
  onExitSelectMode: () => galleryView.exitSelectMode(),
  onOpenBatchEdit: () => galleryView.openBatchEdit(),
  onBatchQuickAddTag: (tagId) => galleryView.batchQuickAddTag(tagId),
  onBatchStripAi: () => galleryView.batchStripAiSelected(),
  onBatchConfirm: () => galleryView.batchConfirmSelected(),
  onBatchDelete: () => galleryView.batchDeleteSelected(),
  onSyncTagsMeta: syncTagsMetaQuietly,
  onRefreshCurrentView: refreshCurrentView,
  getAiBadgeInfo: () => {
    if (typeof aiChat === 'undefined') return null;
    const studio = getTagStudioBadgeState();
    return {
      gen: aiChat.getSessionBadgeState(null),
      studio,
      anyStreaming: aiChat.isAnyStreaming(),
    };
  },
});

const privacyLock = createPrivacyLockController({
  onClearViews: () => {
    viewer.forceClear();
    triage.forceClear();
  },
  onCloseActiveCover: () => {
    if (activeCoverEditor) { activeCoverEditor.close(); activeCoverEditor = null; }
  },
  onStopAiPolling: () => {
    stopAiPolling();
    topbarDock.stopWdAnalyzePolling();
  },
  onSyncHistory: () => navHistory.scheduleHistorySync(),
  onResumeBackgroundJobs: () => {
    aiChat.resumeBackgroundJobs();
  },
  onCheckClipboard: () => checkClipboardQuietly({ onPickTags: (url) => openAddSheet({ initialTab: 'url', initialUrl: url }) }),
  isAnyAiBusy: () => aiChat.isAnyStreaming(),
  onRenderAuth: () => renderAuthScreen({ onAuthenticated: enterAuthenticatedApp, onRetry: bootstrap }),
});

privacyLock.attachLifecycleListeners();

function syncAllAiSessionIndicators() {
  topbarDock.syncTopbarAiBadge();
  if (typeof viewer !== 'undefined') viewer.refreshAiBadges();
}

setTagStudioStateChangeHandler(syncAllAiSessionIndicators);

const aiChat = createAiChatController({
  openModal,
  closeModal,
  submodalRoot: dom.submodalRoot,
  openSubmodalOverlay: (html) => openSubmodal(html),
  closeSubmodal,
  getTags: () => state.tags,
  getModelName: () => state.aiStatus?.model || '',
  getAiStatus: () => state.aiStatus,
  onSaveSystemPrompt: async (promptText) => {
    await api.updateAiPrompts({ story_alchemy: promptText });
    if (state.aiStatus) state.aiStatus.story_system_prompt = promptText;
  },
  onSwitchExpandModel: async (modelName) => {
    await api.patchSettings({ ai_expand_model: modelName });
    if (state.aiStatus) state.aiStatus.expand_model = modelName;
  },
  onRefreshAiStatus: () => syncAiStatusQuietly(false),
  fetchPrivateThumb,
  observeThumbImages,
  onUnauthorized: () => { if (state.auth.authenticated) privacyLock.lockLocally({ notifyServer: false }); },
  bumpActivity: privacyLock.bumpActivity,
  onStateChange: syncAllAiSessionIndicators,
  toast,
  icons: ICONS,
});

const triage = createTriageController({
  canHandleKey: () => !isConfirmOpen() && !isSubmodalOpen() && !isModalOpen(),
  onOpenAiChat: (item) => aiChat.open({ mediaItem: item }),
  onDepthChange: () => navHistory.scheduleHistorySync(),
  onFinished: () => {
    syncTagsMetaQuietly();
    refreshCurrentView();
  },
});

const viewer = createViewer({
  rootEl: dom.viewerRoot,
  getTagDetails: (item) => getTagDetailsWithNames(item),
  getAllTags: () => state.tags,
  getAiButtonBadges: (item) => ({
    chat: aiChat.getSessionBadgeState(item),
  }),
  canHandleKey: () => !isConfirmOpen() && !isSubmodalOpen() && !isModalOpen() && !triage.isOpen(),
  onClose: () => {
    navHistory.scheduleHistorySync();
  },
  onOpenSource: (item) => openMediaSourceSubmodal(item),
  onTagsMutated: (mediaId, res) => {
    const target = state.items.find((x) => x.id === mediaId);
    if (target && res) {
      target.tag_ids = [...(res.tag_ids || [])];
      target.tag_details = [...(res.tag_details || [])];
      target.has_ai_tags = target.tag_details.some((d) => d.source === 'ai');
      target.ai_tag_count = target.tag_details.filter((d) => d.source === 'ai').length;
      if (res.reviewed_at !== undefined) target.reviewed_at = res.reviewed_at;
    }
    if (state.query.untagged && res?.tag_ids?.length > 0) {
      viewer.removeItemAndAdvance(mediaId);
      galleryView.removeTilesInPlace([mediaId]);
    }
    events.emit('tags:changed', { silent: true });
  },
  onNoteMutated: (mediaId, note) => {
    const target = state.items.find((x) => x.id === mediaId);
    if (target) target.user_note = note;
  },
  onEditTags: (item) => {
    openItemTagsSheet(item, {
      onUpdated: (mediaId, res) => {
        const target = state.items.find((x) => x.id === mediaId);
        if (target) {
          target.tag_ids = [...res.tag_ids];
          target.tag_details = [...res.tag_details];
          target.has_ai_tags = target.tag_details.some((d) => d.source === 'ai');
          target.ai_tag_count = target.tag_details.filter((d) => d.source === 'ai').length;
        }
        viewer.updateItemTags(mediaId, res.tag_ids, res.tag_details);
        if (state.query.untagged && res.tag_ids.length > 0) {
          viewer.removeItemAndAdvance(mediaId);
          galleryView.removeTilesInPlace([mediaId]);
        }
      },
    });
  },
  onQuickOrganize: (item) => {
    const openNext = (nextItem) => {
      if (!nextItem) return;
      openItemTagsSheet(nextItem, {
        quickTriage: true,
        onUpdated: (mediaId, res) => {
          const target = state.items.find((x) => x.id === mediaId);
          if (target) {
            target.tag_ids = [...res.tag_ids];
            target.tag_details = [...res.tag_details];
            target.has_ai_tags = target.tag_details.some((d) => d.source === 'ai');
            target.ai_tag_count = target.tag_details.filter((d) => d.source === 'ai').length;
          }
          viewer.updateItemTags(mediaId, res.tag_ids, res.tag_details);
        },
        onConfirmNext: (mediaId, res) => {
          if (state.query.untagged && res.tag_ids.length > 0) {
            viewer.removeItemAndAdvance(mediaId);
            galleryView.removeTilesInPlace([mediaId]);
            const cur = viewer.getCurrentItem();
            if (cur && viewer.isOpen()) openNext(cur);
            return;
          }
          if (viewer.step(1)) {
            const cur = viewer.getCurrentItem();
            if (cur && viewer.isOpen()) openNext(cur);
          } else {
            toast('已是最後一張');
          }
        },
        onSkip: () => {
          if (viewer.step(1)) {
            const cur = viewer.getCurrentItem();
            if (cur && viewer.isOpen()) openNext(cur);
          } else {
            toast('已是最後一張');
          }
        },
      });
    };
    openNext(item);
  },
  onExpand: (item) => {
    viewer.close();
    aiChat.open({ mediaItem: item });
  },
  onRecordView: (mediaId) => {
    if (!mediaId) return;
    api.recordMediaView(mediaId).catch(() => {});
  },
  onDelete: async (item) => {
    const ok = await confirmDanger({
      title: '移入回收區？',
      message: '7 天內可復原。',
      confirmText: '刪除',
    });
    if (!ok) return;
    try {
      const res = await api.deleteMedia([item.id]);
      const trashIds = res.trash_ids || [];
      invalidateMediaThumbs([item.id]);
      viewer.removeItemAndAdvance(item.id);
      galleryView.removeTilesInPlace([item.id]);
      syncTagsMetaQuietly();
      if (trashIds.length > 0) {
        pushUndo({
          label: '刪除檔案',
          undo: async () => {
            await api.restoreTrash(trashIds);
            toast('已復原');
            refreshCurrentView();
          },
        });
      }
      toast('已移入回收區', { undoLabel: '復原', onUndo: () => performUndo() });
    } catch (err) {
      toast(err.detail || '刪除失敗', true);
    }
  },
});

setFullscreenOverlayProvider(() => {
  const tr = document.getElementById('triage-root');
  if (tr && !tr.classList.contains('hidden')) return tr;
  if (dom.viewerRoot && !dom.viewerRoot.classList.contains('hidden')) return dom.viewerRoot;
  return null;
});

const homeView = createHomeView({
  renderTopbar: topbarDock.renderTopbar,
  renderBottomBar: topbarDock.renderBottomBar,
  renderClipboard: () => renderClipboardBar({ onPickTags: (url) => openAddSheet({ initialTab: 'url', initialUrl: url }) }),
  checkClipboard: () => checkClipboardQuietly({ onPickTags: (url) => openAddSheet({ initialTab: 'url', initialUrl: url }) }),
  openGallery: (opts) => galleryView.openGallery(opts),
  openAddSheet,
  openCoverForTag,
  openTagStudio: openStudioEntry,
  startTriageForQuery,
});

const galleryView = createGalleryView({
  renderTopbar: topbarDock.renderTopbar,
  renderBottomBar: topbarDock.renderBottomBar,
  renderClipboard: () => renderClipboardBar(),
  openViewerAt: (idx) => {
    if (!state.items[idx]) return;
    viewer.open(state.items, idx);
    navHistory.scheduleHistorySync();
  },
  openAddSheet,
  openTagSearchSheet: openSearchEntry,
  openBatchTagsSheet,
  onNavigateHome: navigateBackToHome,
  scheduleHistorySync: () => navHistory.scheduleHistorySync(),
});

const navHistory = initNavHistory({
  isViewerOpen: () => viewer.isOpen(),
  closeViewer: () => viewer.close(),
  isTriageOpen: () => triage.isOpen(),
  closeTriage: () => triage.close(),
  exitSelectMode: () => galleryView.exitSelectMode(),
  navigateBackToHome,
  hasActiveCoverEditor: () => Boolean(activeCoverEditor),
  closeActiveCoverEditor: () => {
    if (activeCoverEditor) {
      activeCoverEditor.close();
      activeCoverEditor = null;
      navHistory.scheduleHistorySync();
    }
  },
  onOpenAddUrl: (url) => openAddSheet({ initialTab: 'url', initialUrl: url, initialTagIds: getDefaultAddTagIds() }),
});

// ── EventBus 訂閱 ──
events.on('tags:changed', ({ silent } = {}) => {
  syncTagsMetaQuietly().then(() => {
    if (!silent && state.view === 'home') homeView.renderHome();
  });
});
events.on('media:changed', () => {
  syncTagsMetaQuietly();
  refreshCurrentView();
});
events.on('preview-mode:changed', () => topbarDock.renderTopbar());
events.on('ai:poll-now', () => syncAiStatusQuietly(true));

const onUnauth = () => { if (state.auth.authenticated) privacyLock.lockLocally({ notifyServer: false }); };
setUnauthorizedHandler(onUnauth);
setThumbUnauthorizedHandler(onUnauth);

async function enterAuthenticatedApp() {
  state.auth = await api.getAuthStatus();
  if (!state.auth.authenticated) {
    renderAuthScreen({ onAuthenticated: enterAuthenticatedApp, onRetry: bootstrap });
    return;
  }
  state.thumbPreviewMode = state.auth.thumb_preview_mode || 'blur';
  state.thumbBlurLevel = state.auth.thumb_blur_level || 'medium';
  privacyLock.bumpActivity();
  dom.authRoot.classList.add('hidden');
  dom.authRoot.innerHTML = '';
  dom.appRoot.classList.remove('hidden');
  privacyLock.startIdleMonitor();

  state.view = 'home';
  state.query = { untagged: false, tagIds: [], wdTags: [], match: 'all', aiFilter: 'all', excludeTags: [] };
  await homeView.loadHome();
  syncDownloadStatusQuietly();
  syncAiStatusQuietly();
  aiChat.resumeBackgroundJobs();

  if (state.pendingSharedUrl) {
    const shared = state.pendingSharedUrl;
    state.pendingSharedUrl = '';
    openAddSheet({ initialTab: 'url', initialUrl: shared });
  }
}

async function bootstrap() {
  privacyLock.showShield();
  maskMediaSession();
  if ('serviceWorker' in navigator) {
    navigator.serviceWorker.register('/sw.js', { scope: '/' }).catch(() => {});
  }
  try {
    state.auth = await api.getAuthStatus();
    if (state.auth.authenticated) {
      await enterAuthenticatedApp();
    } else {
      renderAuthScreen({ onAuthenticated: enterAuthenticatedApp, onRetry: bootstrap });
    }
  } catch (err) {
    dom.authRoot.classList.remove('hidden');
    dom.authRoot.innerHTML = `
      <section class="auth-card">
        <img class="auth-logo" src="/icons/icon-192.png" alt="">
        <h1 class="auth-title">無法連線</h1>
        <p class="auth-sub">${escapeHtml(err.detail || '請確認 Para 服務與連線狀態')}</p>
        <button type="button" class="btn btn-secondary" id="boot-retry">重試</button>
      </section>
    `;
    dom.authRoot.querySelector('#boot-retry')?.addEventListener('click', () => bootstrap());
  } finally {
    requestAnimationFrame(() => privacyLock.hideShield());
  }
}

bootstrap();
