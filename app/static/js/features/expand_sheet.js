// 圖片懸浮極簡擴寫公開入口：Viewer 內聯掛載與非 Viewer 場景彈窗回退

import { escapeHtml } from '../api.js';
import { dom } from '../core/dom.js';
import { closeModal, openModal } from '../core/modal_manager.js';
import {
  exitExpandPickingFocus,
  isExpandPickingFocus,
  positionFocusPin,
  repositionExpandFocusPin,
} from './expand_sheet/expand_focus_picker.js';
import { mountExpandWorkspace } from './expand_sheet/expand_inline_view.js';
import {
  clearExpandSessionPool,
  getExpandBadgeState,
  getInlineMount,
  getModalOpenToken,
  getRunningExpandSessionInfo,
  hasRunningExpandSession,
  nextModalOpenToken,
  notifyExpandState,
  resumeExpandBackgroundJobs,
  setExpandStateChangeHandler,
  setInlineMount,
} from './expand_sheet/expand_state.js';

export {
  exitExpandPickingFocus,
  getExpandBadgeState,
  getRunningExpandSessionInfo,
  hasRunningExpandSession,
  isExpandPickingFocus,
  repositionExpandFocusPin,
  resumeExpandBackgroundJobs,
  setExpandStateChangeHandler,
};

export function isInlineExpandOpen() {
  const m = getInlineMount();
  return Boolean(m && m.hostEl && !m.hostEl.classList.contains('hidden'));
}

export function openInlineExpandOverlay(hostEl, mediaItem, opts = {}) {
  if (!hostEl || !mediaItem) return;
  // 先靜默解除舊 DOM 綁定，確保換圖時背景串流持續執行
  const prevMount = getInlineMount();
  if (prevMount) {
    prevMount.cleanupListeners();
    prevMount.handle.unmount({ silent: true });
    setInlineMount(null);
  }

  hostEl.classList.remove('hidden');
  const handle = mountExpandWorkspace(hostEl, mediaItem, {
    ...opts,
    isInline: true,
    onCloseOverlay: () => closeInlineExpandOverlay({ silent: false }),
    onOpenFallbackSheet: (targetItem, fallbackOpts) => openExpandSheet(targetItem, fallbackOpts),
  });

  const resizeHandler = () => positionFocusPin(hostEl, handle.sess, opts.getMediaEl);
  window.addEventListener('resize', resizeHandler);
  const mediaEl = typeof opts.getMediaEl === 'function' ? opts.getMediaEl() : null;
  const mediaLoadHandler = () => positionFocusPin(hostEl, handle.sess, opts.getMediaEl);
  mediaEl?.addEventListener('load', mediaLoadHandler);

  setInlineMount({
    hostEl,
    sess: handle.sess,
    opts,
    handle,
    cleanupListeners() {
      window.removeEventListener('resize', resizeHandler);
      mediaEl?.removeEventListener('load', mediaLoadHandler);
    },
  });
  opts.onOpenChange?.(true);
  notifyExpandState();
}

export function closeInlineExpandOverlay({ silent = false } = {}) {
  const m = getInlineMount();
  if (!m) return false;
  setInlineMount(null);
  m.cleanupListeners();
  m.handle.unmount({ silent });
  if (m.hostEl) {
    m.hostEl.innerHTML = '';
    m.hostEl.classList.add('hidden');
    m.hostEl.classList.remove('is-picking-focus', 'has-prompt-open');
  }
  m.opts.onOpenChange?.(false);
  notifyExpandState();
  return true;
}

export function resetExpandSessions() {
  nextModalOpenToken();
  closeInlineExpandOverlay({ silent: true });
  clearExpandSessionPool();
}

// Triage 等非 Viewer 場景的通用回退入口
export async function openExpandSheet(mediaItem, opts = {}) {
  if (!mediaItem) return;
  const myToken = nextModalOpenToken();
  const isVideo = mediaItem.kind === 'video';
  let mountedHandle = null;
  let resizeHandler = null;

  openModal(
    'expand',
    `
      <div class="exp-modal-stage">
        <div class="exp-modal-media-wrap">
          ${isVideo
            ? `<video id="exp-modal-media" class="exp-modal-img" src="${escapeHtml(mediaItem.stream_url)}" muted playsinline loop controls></video>`
            : `<img id="exp-modal-media" class="exp-modal-img" src="${escapeHtml(mediaItem.stream_url)}" alt="" draggable="false">`
          }
        </div>
        <div id="exp-modal-overlay-host" class="exp-overlay is-in-modal"></div>
      </div>
    `,
    () => {
      if (resizeHandler) {
        window.removeEventListener('resize', resizeHandler);
        resizeHandler = null;
      }
      mountedHandle?.unmount({ silent: false });
      mountedHandle = null;
    },
    {
      preventBackdropClose: () => Boolean(mountedHandle?.sess?.streaming),
      onBackdropBlocked: () => {},
    },
  );

  if (myToken !== getModalOpenToken()) return;
  const host = dom.modalRoot.querySelector('#exp-modal-overlay-host');
  const mediaEl = dom.modalRoot.querySelector('#exp-modal-media');
  if (!host) return;

  mountedHandle = mountExpandWorkspace(host, mediaItem, {
    ...opts,
    isInline: false,
    getMediaEl: () => dom.modalRoot.querySelector('#exp-modal-media'),
    onCloseOverlay: () => closeModal(),
    onJumpToMedia: (targetItem) => openExpandSheet(targetItem, opts),
    onOpenFallbackSheet: (targetItem) => openExpandSheet(targetItem, opts),
  });

  resizeHandler = () => positionFocusPin(host, mountedHandle.sess, () => dom.modalRoot.querySelector('#exp-modal-media'));
  window.addEventListener('resize', resizeHandler);
  mediaEl?.addEventListener('load', resizeHandler);
}
