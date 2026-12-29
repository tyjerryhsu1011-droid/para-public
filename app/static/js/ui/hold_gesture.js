// 3 秒長按蓄力手勢（選用快捷，Tag Studio 為主要明示入口）

export function attachHold3s(el, onTriggered, { ignoreSelector = '' } = {}) {
  const HOLD_MS = 3000;
  const VISUAL_DELAY_MS = 220;
  const MOVE_TOLERANCE_PX = 12;

  let visualTimer = null;
  let holdTimer = null;
  let clearSuppressTimer = null;
  let downAt = 0;
  let startX = 0;
  let startY = 0;
  let activePointerId = null;
  let suppressNextClick = false;

  const markSuppress = () => {
    suppressNextClick = true;
    if (clearSuppressTimer) clearTimeout(clearSuppressTimer);
    clearSuppressTimer = setTimeout(() => {
      suppressNextClick = false;
      clearSuppressTimer = null;
    }, 650);
  };

  const cancel = (releaseMove = false) => {
    if (visualTimer) { clearTimeout(visualTimer); visualTimer = null; }
    if (holdTimer) { clearTimeout(holdTimer); holdTimer = null; }
    if (activePointerId !== null && !releaseMove && performance.now() - downAt >= 380) {
      markSuppress();
    }
    activePointerId = null;
    el.classList.remove('is-holding-3s');
  };

  el.addEventListener('contextmenu', (e) => {
    if (ignoreSelector && e.target.closest(ignoreSelector)) return;
    e.preventDefault();
  });

  el.addEventListener('pointerdown', (e) => {
    if (e.pointerType === 'mouse' && e.button !== 0) return;
    if (ignoreSelector && e.target.closest(ignoreSelector)) return;
    cancel(true);
    activePointerId = e.pointerId;
    downAt = performance.now();
    startX = e.clientX;
    startY = e.clientY;

    visualTimer = setTimeout(() => {
      if (activePointerId !== null) el.classList.add('is-holding-3s');
    }, VISUAL_DELAY_MS);

    holdTimer = setTimeout(() => {
      if (activePointerId === null) return;
      activePointerId = null;
      el.classList.remove('is-holding-3s');
      markSuppress();
      try { navigator.vibrate?.(35); } catch { /* 忽略 */ }
      onTriggered();
    }, HOLD_MS);
  });

  el.addEventListener('pointermove', (e) => {
    if (activePointerId === null || e.pointerId !== activePointerId) return;
    if (Math.hypot(e.clientX - startX, e.clientY - startY) > MOVE_TOLERANCE_PX) cancel(true);
  });
  el.addEventListener('pointerup', (e) => {
    if (activePointerId !== null && e.pointerId === activePointerId) cancel(false);
  });
  el.addEventListener('pointercancel', () => cancel(true));
  el.addEventListener('pointerleave', (e) => {
    if (e.pointerType === 'mouse' && activePointerId !== null) cancel(true);
  });

  return () => {
    if (suppressNextClick) {
      suppressNextClick = false;
      if (clearSuppressTimer) { clearTimeout(clearSuppressTimer); clearSuppressTimer = null; }
      return true;
    }
    return false;
  };
}
