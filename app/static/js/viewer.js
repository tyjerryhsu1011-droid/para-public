// 全螢幕沉浸媒體瀏覽器（手勢滑動、縮放、靜音影片、AI/人工標籤區分、文字擴寫、前後張預載與 LQIP）

import { escapeHtml, maskMediaSession } from './api.js';
import { getCachedThumbUrl } from './core/thumb_cache.js';
import { icon } from './ui/icons.js';

export function createViewer({
  rootEl,
  getTagDetails,
  getAiButtonBadges,
  canHandleKey,
  onEscape,
  onClose,
  onItemChange,
  onRecordView,
  onEditTags,
  onQuickOrganize,
  onOpenSource,
  onExpand,
  onDelete,
}) {
  let items = [];
  let index = 0;
  let openFlag = false;
  let hudVisible = true;
  let tagStripExpanded = false;
  let videoMuted = true;

  let scale = 1;
  let panX = 0;
  let panY = 0;

  let activeVideoEl = null;
  let activeImgEl = null;
  const preloadedImgs = new Map(); // mediaId -> Image

  function currentItem() {
    return items[index] || null;
  }

  function clearPreloads() {
    for (const im of preloadedImgs.values()) {
      try { im.src = ''; } catch { /* 忽略 */ }
    }
    preloadedImgs.clear();
  }

  function preloadNeighbors() {
    const want = new Set();
    for (const delta of [1, -1]) {
      const target = items[index + delta];
      if (target && target.kind === 'image') {
        want.add(target.id);
        if (!preloadedImgs.has(target.id)) {
          const im = new Image();
          im.decoding = 'async';
          im.src = target.stream_url;
          preloadedImgs.set(target.id, im);
        }
      }
    }
    for (const [id, im] of [...preloadedImgs.entries()]) {
      if (!want.has(id)) {
        try { im.src = ''; } catch { /* 忽略 */ }
        preloadedImgs.delete(id);
      }
    }
  }

  function clearActiveMedia() {
    if (activeVideoEl) {
      try {
        activeVideoEl.pause();
        activeVideoEl.removeAttribute('src');
        activeVideoEl.load();
      } catch { /* 忽略 */ }
      activeVideoEl = null;
    }
    if (activeImgEl) {
      activeImgEl.removeAttribute('src');
      activeImgEl = null;
    }
    maskMediaSession();
  }

  function resetTransform() {
    scale = 1;
    panX = 0;
    panY = 0;
    applyImageTransform(false);
  }

  function applyImageTransform(animate = false) {
    if (!activeImgEl) return;
    activeImgEl.style.transition = animate ? 'transform 0.2s cubic-bezier(0.22, 1, 0.36, 1)' : 'none';
    activeImgEl.style.transform = `translate3d(${panX}px, ${panY}px, 0) scale(${scale})`;
  }

  function buildTagStripHtml(item) {
    const details = (typeof getTagDetails === 'function' ? getTagDetails(item) : []) || [];
    if (details.length === 0) {
      return `<button type="button" class="viewer-tag-pill viewer-tag-toggle is-untagged" id="vw-tag-toggle"><span>無標籤</span></button>`;
    }
    const toggleBtn = `
      <button type="button" class="viewer-tag-pill viewer-tag-toggle${tagStripExpanded ? ' is-open' : ''}" id="vw-tag-toggle" aria-expanded="${tagStripExpanded ? 'true' : 'false'}">
        <span>標籤 (${details.length})</span>
        ${icon(tagStripExpanded ? 'chevronDown' : 'chevronUp', 'is-xs')}
      </button>
    `;
    if (!tagStripExpanded) return toggleBtn;
    const pills = details.map((d) => {
      if (d.source === 'ai') {
        return `<span class="viewer-tag-pill is-ai" title="${escapeHtml(d.evidence || 'AI 自動標記')}">${icon('ai', 'is-xs')}<span>${escapeHtml(d.name)}</span></span>`;
      }
      if (d.source === 'auto_format') {
        return `<span class="viewer-tag-pill is-format"><span>${escapeHtml(d.name)}</span></span>`;
      }
      return `<span class="viewer-tag-pill"><span>${escapeHtml(d.name)}</span></span>`;
    }).join('');
    return toggleBtn + pills;
  }

  function syncCurrentTagStrip() {
    const strip = rootEl.querySelector('#vw-tag-strip');
    const item = currentItem();
    if (!strip || !item) return;
    strip.innerHTML = buildTagStripHtml(item);
  }

  function syncAiButtonBadges() {
    if (!openFlag || typeof getAiButtonBadges !== 'function') return;
    const item = currentItem();
    if (!item) return;
    const info = getAiButtonBadges(item) || {};
    const applyDot = (btn, st) => {
      if (!btn) return;
      let dot = btn.querySelector('.ai-btn-dot');
      if (!st?.streaming && !st?.hasContent) {
        dot?.remove();
        btn.classList.remove('has-ai-running');
        return;
      }
      if (!dot) {
        dot = document.createElement('span');
        dot.className = 'ai-btn-dot';
        dot.setAttribute('aria-hidden', 'true');
        btn.appendChild(dot);
      }
      dot.classList.toggle('is-streaming', Boolean(st.streaming));
      btn.classList.toggle('has-ai-running', Boolean(st.streaming));
    };
    applyDot(rootEl.querySelector('#vw-expand-btn'), info.chat);
  }

  function updateHudState() {
    rootEl.classList.toggle('hud-hidden', !hudVisible);
    const muteBtn = rootEl.querySelector('#vw-mute-btn');
    if (muteBtn) {
      muteBtn.innerHTML = videoMuted
        ? `<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M11 5 6 9H2v6h4l5 4V5z"/><line x1="23" y1="9" x2="17" y2="15"/><line x1="17" y1="9" x2="23" y2="15"/></svg><span>靜音</span>`
        : `<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M11 5 6 9H2v6h4l5 4V5z"/><path d="M15.54 8.46a5 5 0 0 1 0 7.07"/><path d="M19.07 4.93a10 10 0 0 1 0 14.14"/></svg><span>開聲</span>`;
    }
  }

  function renderCurrent() {
    clearActiveMedia();
    const item = currentItem();
    if (!item) {
      close();
      return;
    }

    videoMuted = true;
    scale = 1;
    panX = 0;
    panY = 0;

    const isVideo = item.kind === 'video';
    const lqipUrl = !isVideo ? getCachedThumbUrl(item.thumb_url) : null;
    let sourceHost = '';
    if (item.source_url) {
      try { sourceHost = new URL(item.source_url).hostname.replace(/^www\./i, ''); } catch { sourceHost = '來源'; }
    }

    rootEl.innerHTML = `
      <div class="viewer-hud-top">
        <div class="viewer-counter">${index + 1} / ${items.length}</div>
        ${item.source_url && onOpenSource ? `
          <button type="button" class="viewer-source-btn" id="vw-source-btn" title="檢視或複製來源網址" aria-label="來源網址">
            ${icon('link', 'is-xs')}
            <span>${escapeHtml(sourceHost || '來源')}</span>
          </button>
        ` : ''}
      </div>

      ${index > 0 ? `<button type="button" class="viewer-nav-arrow prev" id="vw-prev-btn" aria-label="上一則"><svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="m15 18-6-6 6-6"/></svg></button>` : ''}
      ${index < items.length - 1 ? `<button type="button" class="viewer-nav-arrow next" id="vw-next-btn" aria-label="下一則"><svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="m9 18 6-6-6-6"/></svg></button>` : ''}

      <div class="viewer-stage" id="vw-stage">
        <div class="viewer-media-wrap${isVideo ? ' is-video' : ''}" id="vw-media-wrap">
          ${isVideo
            ? `<video id="vw-video" class="viewer-video" src="${item.stream_url}" muted playsinline loop controls controlsList="nodownload" preload="auto"></video>`
            : `${lqipUrl ? `<img class="viewer-lqip" id="vw-lqip" src="${lqipUrl}" alt="" aria-hidden="true">` : ''}<img id="vw-img" class="viewer-img" src="${item.stream_url}" alt="" draggable="false">`
          }
        </div>
      </div>

      <div class="viewer-tag-dock${isVideo ? ' is-video' : ''}" id="vw-tag-strip" aria-label="此項目標籤">
        ${buildTagStripHtml(item)}
      </div>

      <div class="viewer-hud-bottom">
        <div class="viewer-hud-bar">
          ${isVideo ? `<button type="button" class="viewer-pill-btn" id="vw-mute-btn"></button>` : ''}
          <button type="button" class="viewer-pill-btn" id="vw-tags-btn">
            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M20.59 13.41 13.42 20.58a2 2 0 0 1-2.83 0L2 12V2h10l8.59 8.59a2 2 0 0 1 0 2.82z"/><line x1="7" y1="7" x2="7.01" y2="7"/></svg>
            <span>標籤</span>
          </button>
          ${onQuickOrganize ? `
            <button type="button" class="viewer-pill-btn" id="vw-triage-btn" aria-label="快速整理">
              ${icon('bolt', 'is-sm')}
              <span>整理</span>
            </button>
          ` : ''}
          ${onExpand ? `
            <button type="button" class="viewer-pill-btn viewer-ai-btn" id="vw-expand-btn" aria-label="帶入主頁 AI 對話 (E)">
              ${icon('flask', 'is-sm')}
              <span>AI 對話</span>
            </button>
          ` : ''}
          <span class="viewer-hud-spacer" aria-hidden="true"></span>
          <button type="button" class="viewer-del-mini" id="vw-delete-btn" title="刪除" aria-label="刪除">
            <svg viewBox="0 0 24 24"><polyline points="3 6 5 6 21 6"/><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/><path d="M10 11v6M14 11v6"/><path d="M9 6V4a1 1 0 0 1 1-1h4a1 1 0 0 1 1 1v2"/></svg>
          </button>
        </div>
      </div>
    `;

    activeVideoEl = rootEl.querySelector('#vw-video');
    activeImgEl = rootEl.querySelector('#vw-img');
    const lqipEl = rootEl.querySelector('#vw-lqip');

    if (activeImgEl && lqipEl) {
      const clearLqip = () => lqipEl.remove();
      if (activeImgEl.complete && activeImgEl.naturalWidth > 0) clearLqip();
      else activeImgEl.addEventListener('load', clearLqip, { once: true });
    }

    if (activeVideoEl) {
      activeVideoEl.muted = true;
      const syncSession = () => maskMediaSession();
      activeVideoEl.addEventListener('loadedmetadata', syncSession);
      activeVideoEl.addEventListener('play', syncSession);
      activeVideoEl.addEventListener('playing', syncSession);
      activeVideoEl.addEventListener('volumechange', () => {
        if (!activeVideoEl) return;
        videoMuted = activeVideoEl.muted || activeVideoEl.volume === 0;
        updateHudState();
      });
      activeVideoEl.play().catch(() => {});
    }

    updateHudState();
    syncAiButtonBadges();
    bindViewerEvents();
    preloadNeighbors();
    onRecordView?.(item.id);
    onItemChange?.(item);
  }

  function step(delta) {
    const next = index + delta;
    if (next < 0 || next >= items.length) return false;
    index = next;
    renderCurrent();
    return true;
  }

  function bindViewerEvents() {
    rootEl.querySelector('#vw-prev-btn')?.addEventListener('click', (e) => { e.stopPropagation(); step(-1); });
    rootEl.querySelector('#vw-next-btn')?.addEventListener('click', (e) => { e.stopPropagation(); step(1); });
    rootEl.querySelector('#vw-mute-btn')?.addEventListener('click', (e) => {
      e.stopPropagation();
      if (!activeVideoEl) return;
      videoMuted = !videoMuted;
      activeVideoEl.muted = videoMuted;
      if (!videoMuted && activeVideoEl.volume === 0) activeVideoEl.volume = 1;
      updateHudState();
    });
    const openTagsHandler = (e) => {
      e.stopPropagation();
      const item = currentItem();
      if (item) onEditTags?.(item);
    };
    rootEl.querySelector('#vw-tags-btn')?.addEventListener('click', openTagsHandler);
    rootEl.querySelector('#vw-triage-btn')?.addEventListener('click', (e) => {
      e.stopPropagation();
      const item = currentItem();
      if (item && onQuickOrganize) onQuickOrganize(item);
    });
    rootEl.querySelector('#vw-source-btn')?.addEventListener('click', (e) => {
      e.stopPropagation();
      const item = currentItem();
      if (item?.source_url) onOpenSource?.(item);
    });
    rootEl.querySelector('#vw-tag-strip')?.addEventListener('click', (e) => {
      if (e.target.closest('#vw-tag-toggle')) {
        e.stopPropagation();
        const item = currentItem();
        const details = (typeof getTagDetails === 'function' && item ? getTagDetails(item) : []) || [];
        if (details.length === 0) {
          openTagsHandler(e);
          return;
        }
        tagStripExpanded = !tagStripExpanded;
        syncCurrentTagStrip();
        return;
      }
      if (e.target.closest('.viewer-tag-pill')) openTagsHandler(e);
    });
    rootEl.querySelector('#vw-expand-btn')?.addEventListener('click', (e) => {
      e.stopPropagation();
      const item = currentItem();
      if (!item || !onExpand) return;
      if (activeVideoEl) { try { activeVideoEl.pause(); } catch { /* 忽略 */ } }
      onExpand(item);
    });
    rootEl.querySelector('#vw-delete-btn')?.addEventListener('click', (e) => {
      e.stopPropagation();
      const item = currentItem();
      if (item) onDelete?.(item);
    });

    bindGestures();
  }

  function bindGestures() {
    const stage = rootEl.querySelector('#vw-stage');
    const wrap = rootEl.querySelector('#vw-media-wrap');
    if (!stage || !wrap) return;

    const pointers = new Map();
    let mode = null;
    let startX = 0;
    let startY = 0;
    let lastDx = 0;
    let lastDy = 0;
    let startPanX = 0;
    let startPanY = 0;
    let startScale = 1;
    let pinchStartDist = 0;
    let moved = false;
    let lastTapTime = 0;
    let singleTapTimer = null;

    function getDist() {
      const pts = [...pointers.values()];
      if (pts.length < 2) return 0;
      return Math.hypot(pts[1].x - pts[0].x, pts[1].y - pts[0].y);
    }

    stage.addEventListener('pointerdown', (e) => {
      if (activeVideoEl) {
        if (e.clientY > window.innerHeight - 134) return;
        const vRect = activeVideoEl.getBoundingClientRect();
        if (e.clientY >= vRect.bottom - 56 && e.clientY <= vRect.bottom) return;
      }
      pointers.set(e.pointerId, { x: e.clientX, y: e.clientY });
      stage.setPointerCapture?.(e.pointerId);

      if (pointers.size === 1) {
        startX = e.clientX;
        startY = e.clientY;
        lastDx = 0;
        lastDy = 0;
        startPanX = panX;
        startPanY = panY;
        moved = false;
        mode = scale > 1.02 ? 'pan' : null;
      } else if (pointers.size === 2 && activeImgEl) {
        mode = 'pinch';
        moved = true;
        pinchStartDist = getDist();
        startScale = scale;
      }
    });

    stage.addEventListener('pointermove', (e) => {
      if (!pointers.has(e.pointerId)) return;
      pointers.set(e.pointerId, { x: e.clientX, y: e.clientY });

      if (mode === 'pinch' && pointers.size >= 2 && activeImgEl && pinchStartDist > 0) {
        scale = Math.max(1, Math.min(4, startScale * (getDist() / pinchStartDist)));
        if (scale <= 1.02) { panX = 0; panY = 0; }
        applyImageTransform(false);
        return;
      }

      if (pointers.size !== 1) return;
      const dx = e.clientX - startX;
      const dy = e.clientY - startY;
      if (Math.hypot(dx, dy) > 8) moved = true;

      if (mode === 'pan' && activeImgEl) {
        const maxX = (window.innerWidth * (scale - 1)) / 2;
        const maxY = (window.innerHeight * (scale - 1)) / 2;
        panX = Math.max(-maxX, Math.min(maxX, startPanX + dx));
        panY = Math.max(-maxY, Math.min(maxY, startPanY + dy));
        applyImageTransform(false);
        return;
      }

      if (!mode && moved) mode = Math.abs(dx) >= Math.abs(dy) ? 'swipeX' : 'swipeY';

      if (mode === 'swipeX') {
        lastDx = dx;
        wrap.style.transition = 'none';
        wrap.style.transform = `translate3d(${dx}px, 0, 0)`;
      } else if (mode === 'swipeY' && dy > 0) {
        lastDy = dy;
        const progress = Math.min(1, dy / 260);
        wrap.style.transition = 'none';
        wrap.style.transform = `translate3d(0, ${dy}px, 0) scale(${1 - progress * 0.14})`;
        wrap.style.opacity = String(1 - progress * 0.55);
      }
    });

    function onPointerEnd(e) {
      if (!pointers.has(e.pointerId)) return;
      pointers.delete(e.pointerId);

      if (pointers.size > 0) {
        if (pointers.size === 1 && mode === 'pinch') {
          mode = scale > 1.02 ? 'pan' : null;
          const pt = [...pointers.values()][0];
          startX = pt.x;
          startY = pt.y;
          startPanX = panX;
          startPanY = panY;
        }
        return;
      }

      if (!moved) {
        const now = Date.now();
        if (activeImgEl && now - lastTapTime < 280) {
          clearTimeout(singleTapTimer);
          lastTapTime = 0;
          if (scale > 1.05) resetTransform();
          else {
            scale = 2.4;
            panX = 0;
            panY = 0;
            applyImageTransform(true);
          }
        } else {
          lastTapTime = now;
          const tapX = e.clientX;
          const tapY = e.clientY;
          singleTapTimer = setTimeout(() => {
            if (activeImgEl && scale <= 1.05) {
              const vw = window.innerWidth || 1;
              const vh = window.innerHeight || 1;
              const inMiddleBand = tapY > vh * 0.14 && tapY < vh * 0.84;
              if (inMiddleBand && tapX < vw * 0.34 && index > 0) {
                step(-1);
                return;
              }
              if (inMiddleBand && tapX > vw * 0.66 && index < items.length - 1) {
                step(1);
                return;
              }
            }
            hudVisible = !hudVisible;
            updateHudState();
          }, activeImgEl ? 200 : 0);
        }
        mode = null;
        return;
      }

      if (mode === 'swipeX') {
        const threshold = Math.min(90, window.innerWidth * 0.2);
        if (lastDx < -threshold && index < items.length - 1) step(1);
        else if (lastDx > threshold && index > 0) step(-1);
        else {
          wrap.style.transition = 'transform 0.2s cubic-bezier(0.22, 1, 0.36, 1)';
          wrap.style.transform = 'translate3d(0, 0, 0)';
        }
      } else if (mode === 'swipeY') {
        if (lastDy > 95) close();
        else {
          wrap.style.transition = 'transform 0.2s cubic-bezier(0.22, 1, 0.36, 1), opacity 0.2s ease';
          wrap.style.transform = 'translate3d(0, 0, 0) scale(1)';
          wrap.style.opacity = '1';
        }
      } else if (mode === 'pinch' && scale < 1.05) {
        resetTransform();
      }
      mode = null;
    }

    stage.addEventListener('pointerup', onPointerEnd);
    stage.addEventListener('pointercancel', onPointerEnd);
  }

  function onKeyDown(e) {
    if (!openFlag) return;
    if (typeof canHandleKey === 'function' && !canHandleKey()) return;
    const active = document.activeElement;
    if (active && (active.tagName === 'INPUT' || active.tagName === 'TEXTAREA' || active.isContentEditable)) {
      return;
    }

    if (e.key === 'Escape') {
      e.preventDefault();
      if (typeof onEscape === 'function' && onEscape() === true) return;
      close();
    }
    else if (e.key === 'ArrowLeft') { e.preventDefault(); step(-1); }
    else if (e.key === 'ArrowRight') { e.preventDefault(); step(1); }
    else if (e.key === ' ' && activeVideoEl) {
      e.preventDefault();
      if (activeVideoEl.paused) activeVideoEl.play().catch(() => {});
      else activeVideoEl.pause();
    } else if ((e.key === 'm' || e.key === 'M') && activeVideoEl) {
      e.preventDefault();
      videoMuted = !videoMuted;
      activeVideoEl.muted = videoMuted;
      updateHudState();
    } else if (e.key === 't' || e.key === 'T') {
      const item = currentItem();
      if (item) { e.preventDefault(); onEditTags?.(item); }
    } else if ((e.key === 'e' || e.key === 'E') && onExpand) {
      const item = currentItem();
      if (item) { e.preventDefault(); onExpand(item); }
    } else if (e.key === 'Delete') {
      const item = currentItem();
      if (item) onDelete?.(item);
    }
  }

  window.addEventListener('keydown', onKeyDown);

  function open(itemList, startIndex) {
    items = [...itemList];
    index = Math.max(0, Math.min(items.length - 1, startIndex));
    openFlag = true;
    hudVisible = true;
    tagStripExpanded = false;
    rootEl.classList.remove('hidden');
    document.body.style.overflow = 'hidden';
    renderCurrent();
  }

  function close() {
    if (!openFlag) return;
    openFlag = false;
    clearActiveMedia();
    clearPreloads();
    rootEl.innerHTML = '';
    rootEl.classList.add('hidden');
    document.body.style.overflow = '';
    onClose?.();
  }

  function updateItemTags(mediaId, nextTagIds, nextTagDetails = null) {
    const target = items.find((x) => x.id === mediaId);
    if (target) {
      target.tag_ids = Array.isArray(nextTagIds) ? [...nextTagIds] : [];
      if (Array.isArray(nextTagDetails)) target.tag_details = [...nextTagDetails];
    }
    if (openFlag && currentItem()?.id === mediaId) syncCurrentTagStrip();
  }

  function refreshCurrentTags() {
    if (openFlag) syncCurrentTagStrip();
  }

  function removeItemAndAdvance(mediaId) {
    const idx = items.findIndex((x) => x.id === mediaId);
    if (idx === -1) return;
    items.splice(idx, 1);
    if (items.length === 0) {
      close();
      return;
    }
    if (index >= items.length) index = items.length - 1;
    renderCurrent();
  }

  function forceClear() {
    clearActiveMedia();
    clearPreloads();
    if (openFlag) {
      openFlag = false;
      rootEl.innerHTML = '';
      rootEl.classList.add('hidden');
      document.body.style.overflow = '';
    }
  }

  return {
    open,
    close,
    step,
    getCurrentItem: currentItem,
    updateItemTags,
    refreshCurrentTags,
    refreshAiBadges: syncAiButtonBadges,
    removeItemAndAdvance,
    forceClear,
    isOpen: () => openFlag,
  };
}
