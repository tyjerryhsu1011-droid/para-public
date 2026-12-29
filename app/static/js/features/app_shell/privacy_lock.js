// 瞬時隱私黑幕、媒體清場、手動／自動上鎖與頁面生命週期監控

import { api, maskMediaSession } from '../../api.js';
import { dom, IS_NATIVE_APP } from '../../core/dom.js';
import { closeAllModals } from '../../core/modal_manager.js';
import { state } from '../../core/store.js';
import { ensureThumbPipeline, observeThumbImages, purgeThumbBlobCache } from '../../core/thumb_cache.js';
import { clearUndoStack } from '../../core/undo_stack.js';
import { renderClipboardBar, stopDownloadPolling } from '../downloads.js';
import { closeInlineExpandOverlay } from '../expand_sheet.js';

export function createPrivacyLockController({
  onClearViews,
  onCloseActiveCover,
  onStopAiPolling,
  onSyncHistory,
  onResumeBackgroundJobs,
  onCheckClipboard,
  isAnyAiBusy,
  onRenderAuth,
}) {
  let idleCheckTimer = null;

  function bumpActivity() {
    state.lastActiveAt = Date.now();
  }

  ['pointerdown', 'keydown', 'scroll', 'touchstart'].forEach((evt) => {
    window.addEventListener(evt, bumpActivity, { passive: true });
  });

  function showShield() { dom.shield.classList.add('active'); }
  function hideShield() { dom.shield.classList.remove('active'); }

  // 電腦端採僅手動上鎖，方便背景跑 AI 分圖；遠端手機端維持嚴格自動上鎖
  function isManualLockOnlyMode() {
    return Boolean((state.auth.manual_lock_only ?? state.auth.is_local) && !IS_NATIVE_APP);
  }

  function scrubRenderedMedia() {
    onClearViews?.();
    purgeThumbBlobCache();
    // 僅收起浮層 DOM，保留純記憶體 AI 產出與背景任務（解鎖後可無縫接回慢速模型結果）
    closeInlineExpandOverlay({ silent: true });
    clearUndoStack();
    document.querySelectorAll('video').forEach((v) => {
      try { v.pause(); v.removeAttribute('src'); v.load(); } catch { /* 忽略 */ }
    });
    document.querySelectorAll('img[data-private="1"]').forEach((img) => {
      delete img.dataset.loadedSrc;
      delete img.dataset.loadedResolved;
      delete img.dataset.queuedGen;
      img.removeAttribute('src');
    });
    maskMediaSession();
  }

  function lockLocally({ notifyServer = true, useBeacon = false } = {}) {
    scrubRenderedMedia();
    onCloseActiveCover?.();
    closeAllModals();
    stopDownloadPolling();
    onStopAiPolling?.();
    state.auth.authenticated = false;
    state.hasLoadedHome = false;
    state.selectMode = false;
    state.selectedIds.clear();
    state.items = [];
    state.tags = [];
    state.collections = [];
    state.activeCollectionName = '';
    state.untagged = null;
    state.totalCount = 0;
    state.aiPendingReviewCount = 0;
    state.query = { untagged: false, tagIds: [], match: 'all', aiFilter: 'all', excludeTags: [] };
    state.clipUrl = '';
    renderClipboardBar();
    dom.content.innerHTML = '';
    dom.bottomBar.innerHTML = '';
    dom.appRoot.classList.add('hidden');
    onSyncHistory?.();

    if (notifyServer) {
      if (useBeacon && navigator.sendBeacon) navigator.sendBeacon('/api/auth/lock');
      else api.lockSession().catch(() => {});
    }
    onRenderAuth?.();
  }

  function handleHiddenTransition() {
    showShield();
    scrubRenderedMedia();
    if (!window.__paraSuppressAutoLock && state.auth.authenticated) {
      lockLocally({ notifyServer: true, useBeacon: true });
    }
  }

  function startIdleMonitor() {
    if (idleCheckTimer) clearInterval(idleCheckTimer);
    idleCheckTimer = setInterval(() => {
      if (!state.auth.authenticated || window.__paraSuppressAutoLock || isManualLockOnlyMode()) return;
      const ttlMs = Math.max(30, Number(state.auth.idle_lock_seconds) || 300) * 1000;
      if (Date.now() - state.lastActiveAt >= ttlMs) {
        showShield();
        lockLocally({ notifyServer: true, useBeacon: false });
        requestAnimationFrame(() => hideShield());
      }
    }, 5000);
  }

  function attachLifecycleListeners() {
    document.addEventListener('visibilitychange', () => {
      if (IS_NATIVE_APP || isManualLockOnlyMode()) {
        if (document.visibilityState === 'hidden') {
          document.querySelectorAll('video').forEach((v) => { try { v.pause(); } catch { /* 忽略 */ } });
          maskMediaSession();
        } else if (document.visibilityState === 'visible') {
          maskMediaSession();
          hideShield();
          if (state.auth.authenticated) {
            ensureThumbPipeline();
            observeThumbImages(document);
            onResumeBackgroundJobs?.();
            if (state.view === 'home') onCheckClipboard?.();
          }
        }
        return;
      }
      if (document.visibilityState === 'hidden') {
        handleHiddenTransition();
      } else if (document.visibilityState === 'visible') {
        if (state.auth.authenticated) {
          ensureThumbPipeline();
          observeThumbImages(document);
          if (state.view === 'home') onCheckClipboard?.();
        }
        requestAnimationFrame(() => hideShield());
      }
    });

    window.addEventListener('beforeunload', (e) => {
      if (state.auth.authenticated && isAnyAiBusy?.()) {
        e.preventDefault();
        e.returnValue = '';
      }
    });

    window.addEventListener('pagehide', () => {
      if (!IS_NATIVE_APP && !isManualLockOnlyMode()) handleHiddenTransition();
    });

    window.addEventListener('focus', () => {
      if (state.auth.authenticated && state.view === 'home') onCheckClipboard?.();
    });
  }

  return {
    bumpActivity,
    showShield,
    hideShield,
    isManualLockOnlyMode,
    lockLocally,
    startIdleMonitor,
    attachLifecycleListeners,
  };
}
