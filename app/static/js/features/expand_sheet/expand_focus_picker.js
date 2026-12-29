// 擴寫焦點座標選取與 object-fit: contain 準心定位計算

import { toast } from '../../ui/toast.js';
import { getInlineMount, notifyExpandState } from './expand_state.js';

// 精準換算 object-fit: contain 後的實際顯示圖片矩形（排除上下／左右黑邊）
export function computeRenderedMediaRect(el, fallbackEl) {
  const target = el || fallbackEl;
  if (!target) return null;
  const r = target.getBoundingClientRect();
  if (r.width <= 1 || r.height <= 1) return null;
  const nw = el?.naturalWidth || el?.videoWidth || 0;
  const nh = el?.naturalHeight || el?.videoHeight || 0;
  if (!nw || !nh) {
    return { left: r.left, top: r.top, width: r.width, height: r.height };
  }
  const boxRatio = r.width / r.height;
  const mediaRatio = nw / nh;
  let w = r.width;
  let h = r.height;
  let left = r.left;
  let top = r.top;
  if (mediaRatio > boxRatio) {
    h = r.width / mediaRatio;
    top = r.top + (r.height - h) / 2;
  } else {
    w = r.height * mediaRatio;
    left = r.left + (r.width - w) / 2;
  }
  return { left, top, width: w, height: h };
}

export function positionFocusPin(hostEl, sess, getMediaEl) {
  const pin = hostEl?.querySelector('#exp-focus-pin');
  if (!pin) return;
  if (!sess.focusPoint) {
    pin.classList.add('hidden');
    return;
  }
  const mediaEl = typeof getMediaEl === 'function' ? getMediaEl() : null;
  const rect = computeRenderedMediaRect(mediaEl, hostEl);
  if (!rect) {
    pin.classList.add('hidden');
    return;
  }
  const hostRect = hostEl.getBoundingClientRect();
  const px = rect.left - hostRect.left + (rect.width * sess.focusPoint.x) / 100;
  const py = rect.top - hostRect.top + (rect.height * sess.focusPoint.y) / 100;
  pin.style.left = `${px.toFixed(1)}px`;
  pin.style.top = `${py.toFixed(1)}px`;
  pin.classList.remove('hidden');
}

export function repositionExpandFocusPin() {
  const m = getInlineMount();
  if (!m) return;
  positionFocusPin(m.hostEl, m.sess, m.opts.getMediaEl);
}

export function isExpandPickingFocus() {
  return Boolean(getInlineMount()?.sess?.pickingFocus);
}

export function exitExpandPickingFocus() {
  const m = getInlineMount();
  if (!m?.sess?.pickingFocus) return false;
  m.sess.pickingFocus = false;
  m.sess.uiRender?.();
  return true;
}

export function bindFocusPickerEvents(hostEl, sess, { getMediaEl, onChanged } = {}) {
  const pickerLayer = hostEl.querySelector('#exp-focus-picker-layer');
  pickerLayer?.addEventListener('click', (e) => {
    e.stopPropagation();
    if (e.target.closest('button')) return;
    const mediaEl = typeof getMediaEl === 'function' ? getMediaEl() : null;
    const rect = computeRenderedMediaRect(mediaEl, hostEl);
    if (!rect || rect.width <= 1 || rect.height <= 1) return;
    const rx = Math.max(0, Math.min(100, ((e.clientX - rect.left) / rect.width) * 100));
    const ry = Math.max(0, Math.min(100, ((e.clientY - rect.top) / rect.height) * 100));
    sess.focusPoint = { x: Math.round(rx * 10) / 10, y: Math.round(ry * 10) / 10 };
    sess.pickingFocus = false;
    notifyExpandState();
    onChanged?.();
    toast(`焦點 ${Math.round(rx)}%, ${Math.round(ry)}%`);
  });

  hostEl.querySelector('#exp-focus-clear-btn')?.addEventListener('click', (e) => {
    e.stopPropagation();
    sess.focusPoint = null;
    sess.pickingFocus = false;
    notifyExpandState();
    onChanged?.();
    toast('已清除焦點');
  });

  hostEl.querySelector('#exp-focus-cancel-btn')?.addEventListener('click', (e) => {
    e.stopPropagation();
    sess.pickingFocus = false;
    onChanged?.();
  });
}
