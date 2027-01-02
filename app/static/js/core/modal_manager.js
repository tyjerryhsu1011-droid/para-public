// 統一三層彈窗管理（Modal / Submodal / Confirm）：焦點陷阱、關閉歸還焦點與桌面右側抽屜分類

import { escapeHtml } from '../api.js';
import { dom } from './dom.js';
import { state } from './store.js';

let _modalOnClose = null;
let _submodalOnClose = null;
let _confirmResolver = null;
let _onDepthChange = null;
let _modalReturnFocus = null;
let _submodalReturnFocus = null;
let _confirmReturnFocus = null;
let _fullscreenOverlayProvider = null;

export function setFullscreenOverlayProvider(fn) {
  _fullscreenOverlayProvider = typeof fn === 'function' ? fn : null;
}

// 內容較豐富的寬視窗維持置中大視窗，其餘工具彈窗在電腦版改為右側抽屜
const WIDE_MODAL_TYPES = new Set([
  'tag-studio',
  'ai-chat',
  'wd-stats',
  'logic-rules',
  'duplicates',
  'ai-media-picker',
]);

const FOCUSABLE_SELECTOR = [
  'a[href]',
  'button:not([disabled])',
  'input:not([disabled]):not([type="hidden"])',
  'select:not([disabled])',
  'textarea:not([disabled])',
  '[tabindex]:not([tabindex="-1"])',
].join(', ');

function getFocusableElements(root) {
  if (!root) return [];
  return [...root.querySelectorAll(FOCUSABLE_SELECTOR)].filter((el) => {
    if (el.closest('.hidden')) return false;
    const style = window.getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden') return false;
    // 排除位於 display:none 祖先內的元素（如收合中的右側抽屜），避免 Tab 焦點穿透背景
    return el.getClientRects().length > 0;
  });
}

function focusFirstIn(root) {
  if (!root) return;
  requestAnimationFrame(() => {
    if (root.classList.contains('hidden')) return;
    if (root.contains(document.activeElement)) return;
    const focusables = getFocusableElements(root);
    if (focusables.length > 0) {
      focusables[0].focus({ preventScroll: true });
    } else {
      root.setAttribute('tabindex', '-1');
      root.focus({ preventScroll: true });
    }
  });
}

function restoreFocus(el) {
  if (!el || typeof el.focus !== 'function' || !document.contains(el)) return;
  requestAnimationFrame(() => {
    try { el.focus({ preventScroll: true }); } catch { /* 忽略 */ }
  });
}

function getTopActiveDialogRoot() {
  if (isConfirmOpen()) return dom.confirmRoot;
  if (isSubmodalOpen()) return dom.submodalRoot;
  if (isModalOpen()) return dom.modalRoot;
  const overlay = _fullscreenOverlayProvider?.();
  if (overlay && !overlay.classList.contains('hidden')) return overlay;
  return null;
}

// 統一攔截 Tab 鍵，將焦點鎖定在最上層開啟的彈窗內
document.addEventListener('keydown', (e) => {
  if (e.key !== 'Tab') return;
  const activeRoot = getTopActiveDialogRoot();
  if (!activeRoot) return;
  const focusables = getFocusableElements(activeRoot);
  if (focusables.length === 0) {
    e.preventDefault();
    return;
  }
  const first = focusables[0];
  const last = focusables[focusables.length - 1];
  const current = document.activeElement;
  if (!activeRoot.contains(current)) {
    e.preventDefault();
    (e.shiftKey ? last : first).focus();
    return;
  }
  if (e.shiftKey && current === first) {
    e.preventDefault();
    last.focus();
  } else if (!e.shiftKey && current === last) {
    e.preventDefault();
    first.focus();
  }
});

export function setModalDepthSyncHandler(fn) {
  _onDepthChange = fn;
}

function notifyDepth() {
  _onDepthChange?.();
}

export function isModalOpen() {
  return state.modalType !== null || !dom.modalRoot.classList.contains('hidden');
}

export function isSubmodalOpen() {
  return !dom.submodalRoot.classList.contains('hidden');
}

export function isConfirmOpen() {
  return !dom.confirmRoot.classList.contains('hidden');
}

export function openModal(type, html, onClose = null, options = {}) {
  const alreadyOpen = isModalOpen();
  if (!alreadyOpen) {
    _modalReturnFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null;
  }
  if (_modalOnClose) {
    const prev = _modalOnClose;
    _modalOnClose = null;
    prev();
  }
  state.modalType = type;
  _modalOnClose = onClose;
  const isWide = Boolean(options?.wide) || WIDE_MODAL_TYPES.has(type);
  dom.modalRoot.classList.toggle('is-drawer-modal', !isWide);
  dom.modalRoot.innerHTML = html;
  dom.modalRoot.classList.remove('hidden');
  notifyDepth();
  const guardFn = typeof options?.preventBackdropClose === 'function'
    ? options.preventBackdropClose
    : () => Boolean(options?.preventBackdropClose);
  dom.modalRoot.onclick = (e) => {
    if (e.target === dom.modalRoot) {
      if (guardFn()) {
        options?.onBackdropBlocked?.();
        return;
      }
      closeModal();
    }
  };
  dom.modalRoot.querySelectorAll('[data-close-modal]').forEach((btn) => {
    btn.addEventListener('click', closeModal);
  });
  focusFirstIn(dom.modalRoot);
}

export function closeModal() {
  const cb = _modalOnClose;
  const ret = _modalReturnFocus;
  _modalOnClose = null;
  _modalReturnFocus = null;
  state.modalType = null;
  dom.modalRoot.onclick = null;
  dom.modalRoot.innerHTML = '';
  dom.modalRoot.classList.remove('is-drawer-modal');
  dom.modalRoot.classList.add('hidden');
  notifyDepth();
  cb?.();
  if (!isConfirmOpen() && !isSubmodalOpen()) restoreFocus(ret);
}

export function openSubmodal(html, onClose = null, options = {}) {
  if (!isSubmodalOpen()) {
    _submodalReturnFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null;
  }
  if (_submodalOnClose) {
    const prev = _submodalOnClose;
    _submodalOnClose = null;
    prev();
  }
  _submodalOnClose = onClose;
  dom.submodalRoot.classList.toggle('is-clear-backdrop', Boolean(options?.clearBackdrop));
  dom.submodalRoot.classList.toggle('is-drawer-modal', !options?.wide);
  dom.submodalRoot.innerHTML = html;
  dom.submodalRoot.classList.remove('hidden');
  notifyDepth();
  dom.submodalRoot.onclick = (e) => {
    if (e.target === dom.submodalRoot) closeSubmodal();
  };
  dom.submodalRoot.querySelectorAll('[data-close-submodal]').forEach((btn) => {
    btn.addEventListener('click', closeSubmodal);
  });
  focusFirstIn(dom.submodalRoot);
}

export function closeSubmodal() {
  const cb = _submodalOnClose;
  const ret = _submodalReturnFocus;
  _submodalOnClose = null;
  _submodalReturnFocus = null;
  dom.submodalRoot.onclick = null;
  dom.submodalRoot.innerHTML = '';
  dom.submodalRoot.classList.remove('is-clear-backdrop', 'is-drawer-modal');
  dom.submodalRoot.classList.add('hidden');
  notifyDepth();
  cb?.();
  if (!isConfirmOpen()) restoreFocus(ret);
}

export function closeConfirmDialog(result = false) {
  const resolve = _confirmResolver;
  const ret = _confirmReturnFocus;
  _confirmResolver = null;
  _confirmReturnFocus = null;
  dom.confirmRoot.onclick = null;
  dom.confirmRoot.innerHTML = '';
  dom.confirmRoot.classList.add('hidden');
  notifyDepth();
  resolve?.(Boolean(result));
  restoreFocus(ret);
}

export function confirmDanger({ title, message, confirmText = '確認刪除', severe = false }) {
  return new Promise((resolve) => {
    _confirmReturnFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    _confirmResolver = resolve;
    dom.confirmRoot.innerHTML = `
      <div class="confirm-card">
        <h3 class="confirm-title">${escapeHtml(title)}</h3>
        <p class="confirm-desc">${escapeHtml(message)}</p>
        <div class="confirm-actions">
          <button type="button" class="btn btn-secondary" id="cf-cancel">取消</button>
          <button type="button" class="btn ${severe ? 'btn-danger-solid' : 'btn-danger-outline'}" id="cf-ok">${escapeHtml(confirmText)}</button>
        </div>
      </div>
    `;
    dom.confirmRoot.classList.remove('hidden');
    notifyDepth();

    dom.confirmRoot.onclick = (e) => {
      if (e.target === dom.confirmRoot) closeConfirmDialog(false);
    };
    dom.confirmRoot.querySelector('#cf-cancel').addEventListener('click', () => closeConfirmDialog(false));
    dom.confirmRoot.querySelector('#cf-ok').addEventListener('click', () => closeConfirmDialog(true));
    focusFirstIn(dom.confirmRoot);
  });
}

export function closeAllModals() {
  if (_confirmResolver) closeConfirmDialog(false);
  else {
    _confirmReturnFocus = null;
    dom.confirmRoot.onclick = null;
    dom.confirmRoot.innerHTML = '';
    dom.confirmRoot.classList.add('hidden');
  }
  if (_submodalOnClose) {
    const scb = _submodalOnClose;
    _submodalOnClose = null;
    scb();
  }
  _submodalReturnFocus = null;
  dom.submodalRoot.onclick = null;
  dom.submodalRoot.innerHTML = '';
  dom.submodalRoot.classList.remove('is-clear-backdrop', 'is-drawer-modal');
  dom.submodalRoot.classList.add('hidden');

  if (_modalOnClose) {
    const mcb = _modalOnClose;
    _modalOnClose = null;
    mcb();
  }
  _modalReturnFocus = null;
  state.modalType = null;
  state.downloadsOpen = false;
  dom.modalRoot.onclick = null;
  dom.modalRoot.innerHTML = '';
  dom.modalRoot.classList.remove('is-drawer-modal');
  dom.modalRoot.classList.add('hidden');
  notifyDepth();
}
