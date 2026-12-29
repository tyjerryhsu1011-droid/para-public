// 輕量互動式吐司（支援一般提示與 5 秒可點擊撤銷按鈕）

import { escapeHtml } from '../api.js';
import { dom } from '../core/dom.js';

export function toast(message, optsOrIsError = false) {
  const opts = typeof optsOrIsError === 'boolean' ? { isError: optsOrIsError } : (optsOrIsError || {});
  const isError = Boolean(opts.isError);
  const onUndo = typeof opts.onUndo === 'function' ? opts.onUndo : null;
  const undoLabel = opts.undoLabel || '撤銷';
  const duration = Number(opts.durationMs) || (onUndo ? 5200 : (isError ? 3400 : 2400));

  const el = document.createElement('div');
  el.className = `toast${isError ? ' is-error' : ''}${onUndo ? ' has-action' : ''}`;
  el.innerHTML = `
    <span class="toast-msg">${escapeHtml(message)}</span>
    ${onUndo ? `<button type="button" class="toast-action-btn">${escapeHtml(undoLabel)}</button>` : ''}
  `;
  dom.toastRoot.appendChild(el);

  let timer = null;
  let closed = false;
  const dismiss = () => {
    if (closed) return;
    closed = true;
    if (timer) clearTimeout(timer);
    el.style.opacity = '0';
    el.style.transition = 'opacity 0.2s ease';
    setTimeout(() => el.remove(), 220);
  };

  const arm = () => {
    if (timer) clearTimeout(timer);
    timer = setTimeout(dismiss, duration);
  };
  arm();

  if (onUndo) {
    el.addEventListener('pointerenter', () => {
      if (timer) clearTimeout(timer);
    });
    el.addEventListener('pointerleave', arm);
    const btn = el.querySelector('.toast-action-btn');
    btn?.addEventListener('click', async () => {
      btn.disabled = true;
      if (opts.busyLabel || undoLabel === '撤銷') {
        btn.textContent = opts.busyLabel || '復原中…';
      }
      try {
        await onUndo();
      } finally {
        dismiss();
      }
    });
  }
}
