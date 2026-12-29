// 統一三層彈窗管理（Modal / Submodal / Confirm），消除重複綁定與 MutationObserver 繞道

import { escapeHtml } from '../api.js';
import { dom } from './dom.js';
import { state } from './store.js';

let _modalOnClose = null;
let _submodalOnClose = null;
let _confirmResolver = null;
let _onDepthChange = null;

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
  if (_modalOnClose) {
    const prev = _modalOnClose;
    _modalOnClose = null;
    prev();
  }
  state.modalType = type;
  _modalOnClose = onClose;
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
}

export function closeModal() {
  const cb = _modalOnClose;
  _modalOnClose = null;
  state.modalType = null;
  dom.modalRoot.onclick = null;
  dom.modalRoot.innerHTML = '';
  dom.modalRoot.classList.add('hidden');
  notifyDepth();
  cb?.();
}

export function openSubmodal(html, onClose = null, options = {}) {
  if (_submodalOnClose) {
    const prev = _submodalOnClose;
    _submodalOnClose = null;
    prev();
  }
  _submodalOnClose = onClose;
  dom.submodalRoot.classList.toggle('is-clear-backdrop', Boolean(options?.clearBackdrop));
  dom.submodalRoot.innerHTML = html;
  dom.submodalRoot.classList.remove('hidden');
  notifyDepth();
  dom.submodalRoot.onclick = (e) => {
    if (e.target === dom.submodalRoot) closeSubmodal();
  };
  dom.submodalRoot.querySelectorAll('[data-close-submodal]').forEach((btn) => {
    btn.addEventListener('click', closeSubmodal);
  });
}

export function closeSubmodal() {
  const cb = _submodalOnClose;
  _submodalOnClose = null;
  dom.submodalRoot.onclick = null;
  dom.submodalRoot.innerHTML = '';
  dom.submodalRoot.classList.remove('is-clear-backdrop');
  dom.submodalRoot.classList.add('hidden');
  notifyDepth();
  cb?.();
}

export function closeConfirmDialog(result = false) {
  const resolve = _confirmResolver;
  _confirmResolver = null;
  dom.confirmRoot.onclick = null;
  dom.confirmRoot.innerHTML = '';
  dom.confirmRoot.classList.add('hidden');
  notifyDepth();
  resolve?.(Boolean(result));
}

export function confirmDanger({ title, message, confirmText = '確認刪除', severe = false }) {
  return new Promise((resolve) => {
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
  });
}

export function closeAllModals() {
  if (_confirmResolver) closeConfirmDialog(false);
  else {
    dom.confirmRoot.onclick = null;
    dom.confirmRoot.innerHTML = '';
    dom.confirmRoot.classList.add('hidden');
  }
  if (_submodalOnClose) {
    const scb = _submodalOnClose;
    _submodalOnClose = null;
    scb();
  }
  dom.submodalRoot.onclick = null;
  dom.submodalRoot.innerHTML = '';
  dom.submodalRoot.classList.remove('is-clear-backdrop');
  dom.submodalRoot.classList.add('hidden');

  if (_modalOnClose) {
    const mcb = _modalOnClose;
    _modalOnClose = null;
    mcb();
  }
  state.modalType = null;
  state.downloadsOpen = false;
  dom.modalRoot.onclick = null;
  dom.modalRoot.innerHTML = '';
  dom.modalRoot.classList.add('hidden');
  notifyDepth();
}
