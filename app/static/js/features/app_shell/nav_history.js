// 返回鍵堆疊（Android window.__paraHandleBack 與 Browser History）、全域快捷鍵與剪貼簿貼上攔截

import { IS_NATIVE_APP } from '../../core/dom.js';
import {
  closeConfirmDialog,
  closeModal,
  closeSubmodal,
  isConfirmOpen,
  isModalOpen,
  isSubmodalOpen,
  setModalDepthSyncHandler,
} from '../../core/modal_manager.js';
import { state } from '../../core/store.js';
import { performUndo } from '../../core/undo_stack.js';
import { toast } from '../../ui/toast.js';
import { extractValidExternalUrl } from '../downloads.js';
import {
  closeInlineExpandOverlay,
  exitExpandPickingFocus,
  isExpandPickingFocus,
  isInlineExpandOpen,
} from '../expand_sheet.js';

export function initNavHistory({
  isViewerOpen,
  closeViewer,
  isTriageOpen,
  closeTriage,
  exitSelectMode,
  navigateBackToHome,
  hasActiveCoverEditor,
  closeActiveCoverEditor,
  onOpenAddUrl,
}) {
  let browserHistoryDepth = 0;
  let historySyncPending = false;
  let awaitingProgrammaticPop = false;

  function getLogicalNavDepth() {
    if (!state.auth.authenticated) return 0;
    let depth = 0;
    if (state.view === 'gallery') depth += 1;
    if (state.view === 'gallery' && state.selectMode) depth += 1;
    if (isViewerOpen()) depth += 1;
    if (isInlineExpandOpen()) depth += 1;
    if (isTriageOpen()) depth += 1;
    if (isModalOpen()) depth += 1;
    if (isSubmodalOpen()) depth += 1;
    if (isConfirmOpen()) depth += 1;
    return depth;
  }

  function scheduleHistorySync() {
    if (IS_NATIVE_APP || historySyncPending) return;
    historySyncPending = true;
    queueMicrotask(() => {
      historySyncPending = false;
      if (awaitingProgrammaticPop) return;
      const target = getLogicalNavDepth();
      if (target > browserHistoryDepth) {
        while (browserHistoryDepth < target) {
          browserHistoryDepth += 1;
          window.history.pushState({ paraDepth: browserHistoryDepth }, '');
        }
      } else if (target < browserHistoryDepth) {
        awaitingProgrammaticPop = true;
        window.history.go(target - browserHistoryDepth);
      }
    });
  }

  setModalDepthSyncHandler(scheduleHistorySync);

  window.__paraHandleBack = function handleBack() {
    if (isConfirmOpen()) { closeConfirmDialog(false); return 'handled'; }
    if (isSubmodalOpen()) {
      if (hasActiveCoverEditor()) closeActiveCoverEditor();
      else closeSubmodal();
      return 'handled';
    }
    if (isModalOpen()) { closeModal(); return 'handled'; }
    if (isTriageOpen()) { closeTriage(); return 'handled'; }
    if (isExpandPickingFocus()) { exitExpandPickingFocus(); return 'handled'; }
    if (isInlineExpandOpen()) { closeInlineExpandOverlay({ silent: false }); return 'handled'; }
    if (isViewerOpen()) { closeViewer(); return 'handled'; }
    if (state.view === 'gallery' && state.selectMode) { exitSelectMode(); return 'handled'; }
    if (state.view === 'gallery') { navigateBackToHome(); return 'handled'; }
    return 'home';
  };

  if (!IS_NATIVE_APP) {
    window.addEventListener('popstate', (e) => {
      const poppedDepth = Number(e.state?.paraDepth) || 0;
      if (awaitingProgrammaticPop) {
        awaitingProgrammaticPop = false;
        browserHistoryDepth = poppedDepth;
        scheduleHistorySync();
        return;
      }
      const prevDepth = browserHistoryDepth;
      browserHistoryDepth = poppedDepth;
      if (poppedDepth < prevDepth) {
        for (let i = 0; i < prevDepth - poppedDepth; i += 1) {
          if (window.__paraHandleBack() === 'home') break;
        }
      } else {
        scheduleHistorySync();
      }
    });
  }

  window.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') {
      if (isConfirmOpen()) { e.preventDefault(); closeConfirmDialog(false); }
      else if (isSubmodalOpen()) {
        e.preventDefault();
        if (hasActiveCoverEditor()) closeActiveCoverEditor();
        else closeSubmodal();
      } else if (isModalOpen()) { e.preventDefault(); closeModal(); }
      else if (isExpandPickingFocus()) { e.preventDefault(); e.stopImmediatePropagation(); exitExpandPickingFocus(); }
      else if (isInlineExpandOpen()) { e.preventDefault(); e.stopImmediatePropagation(); closeInlineExpandOverlay({ silent: false }); }
    } else if ((e.ctrlKey || e.metaKey) && (e.key === 'z' || e.key === 'Z') && !isTriageOpen()) {
      const active = document.activeElement;
      if (active && (active.tagName === 'INPUT' || active.tagName === 'TEXTAREA')) return;
      if (state.auth.authenticated) {
        e.preventDefault();
        performUndo().then((u) => { if (u) toast(`已撤銷：${u.label}`); });
      }
    }
  });

  // 全域 Ctrl+V 快速投放外部網址
  document.addEventListener('paste', (e) => {
    if (!state.auth.authenticated || isModalOpen() || isSubmodalOpen() || isConfirmOpen() || isViewerOpen() || isTriageOpen()) return;
    const active = document.activeElement;
    if (active && (active.tagName === 'INPUT' || active.tagName === 'TEXTAREA' || active.tagName === 'SELECT' || active.isContentEditable)) return;
    const url = extractValidExternalUrl(e.clipboardData?.getData('text') || '');
    if (!url) return;
    e.preventDefault();
    onOpenAddUrl?.(url);
  });

  return {
    getLogicalNavDepth,
    scheduleHistorySync,
  };
}
