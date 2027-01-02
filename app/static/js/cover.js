// 標籤封面與構圖焦點編輯器（支援標籤內圖片、影片即時時間軸擷取、獨立上傳封面）

import {
  UNTAGGED_ID,
  api,
  armFilePickerSuppression,
  escapeHtml,
  formatDuration,
  formatScrubTime,
  maskMediaSession,
} from './api.js';
import { observeThumbImages } from './core/thumb_cache.js';

export function openCoverEditor({
  container,
  tag,
  initialItem = null,
  initialTimestamp = 0,
  onSaved,
  onToast,
}) {
  const isUntagged = tag.id === UNTAGGED_ID;
  const isCollection = Boolean(tag?.is_collection);
  const state = {
    tab: initialItem?.kind === 'video' ? 'video' : 'image',
    focalX: Number.isFinite(Number(tag.focal_x)) ? Number(tag.focal_x) : 50,
    focalY: Number.isFinite(Number(tag.focal_y)) ? Number(tag.focal_y) : 50,
    images: [],
    videos: [],
    loadedImages: false,
    loadedVideos: false,
    selectedImageId: initialItem?.kind === 'image' ? initialItem.id : null,
    selectedVideoId: initialItem?.kind === 'video' ? initialItem.id : null,
    videoTimestamp: Math.max(0, Number(initialTimestamp) || 0),
    videoDuration: 0,
    uploadFile: null,
    uploadPreviewUrl: null,
    saving: false,
    destroyed: false,
  };

  let pickerObserver = null;

  function disconnectPickerObserver() {
    if (pickerObserver) {
      pickerObserver.disconnect();
      pickerObserver = null;
    }
  }

  function cleanupObjectUrl() {
    if (state.uploadPreviewUrl) {
      URL.revokeObjectURL(state.uploadPreviewUrl);
      state.uploadPreviewUrl = null;
    }
  }

  function stopPreviewVideo() {
    const v = container.querySelector('#ce-preview-video');
    if (v) {
      try {
        v.pause();
        v.removeAttribute('src');
        v.load();
      } catch {
        // 忽略卸載例外
      }
    }
  }

  function close() {
    if (state.destroyed) return;
    state.destroyed = true;
    disconnectPickerObserver();
    stopPreviewVideo();
    cleanupObjectUrl();
    container.onclick = null;
    container.innerHTML = '';
    container.classList.add('hidden');
  }

  function clampFocal(val) {
    return Math.max(0, Math.min(100, Math.round(val * 10) / 10));
  }

  function applyFocalToPreview() {
    const img = container.querySelector('#ce-preview-img');
    const vid = container.querySelector('#ce-preview-video');
    const pin = container.querySelector('#ce-focal-pin');
    const hint = container.querySelector('#ce-focal-hint');
    const pos = `${state.focalX}% ${state.focalY}%`;
    if (img) img.style.objectPosition = pos;
    if (vid) vid.style.objectPosition = pos;
    if (pin) {
      pin.style.left = `${state.focalX}%`;
      pin.style.top = `${state.focalY}%`;
    }
    if (hint) {
      hint.textContent = `拖曳畫面調整構圖 · X ${Math.round(state.focalX)}% · Y ${Math.round(state.focalY)}%`;
    }
  }

  function renderPreviewMedia() {
    const frame = container.querySelector('#ce-preview-frame');
    if (!frame) return;
    stopPreviewVideo();

    const pos = `${state.focalX}% ${state.focalY}%`;
    let mediaHtml = '';

    if (state.tab === 'upload' && state.uploadPreviewUrl) {
      mediaHtml = `<img id="ce-preview-img" data-private="1" data-src="${state.uploadPreviewUrl}" src="${state.uploadPreviewUrl}" alt="" style="object-position:${pos}">`;
    } else if (state.tab === 'video' && state.selectedVideoId) {
      mediaHtml = `<video id="ce-preview-video" src="/api/media/${encodeURIComponent(state.selectedVideoId)}/file" muted playsinline preload="metadata" style="object-position:${pos}"></video>`;
    } else if (state.tab === 'image' && state.selectedImageId) {
      const url = `/api/media/${encodeURIComponent(state.selectedImageId)}/thumb`;
      mediaHtml = `<img id="ce-preview-img" data-private="1" data-src="${url}" src="${url}" alt="" style="object-position:${pos}">`;
    } else if (tag.cover_url) {
      const url = escapeHtml(tag.cover_url);
      mediaHtml = `<img id="ce-preview-img" data-private="1" data-src="${url}" src="${url}" alt="" style="object-position:${pos}">`;
    } else {
      mediaHtml = `<div class="cat-placeholder" style="font-size:12px">尚未選擇封面</div>`;
    }

    frame.innerHTML = `${mediaHtml}<div id="ce-focal-pin" class="cover-focal-pin" style="left:${state.focalX}%;top:${state.focalY}%"></div>`;

    if (state.tab === 'video' && state.selectedVideoId) {
      const vid = frame.querySelector('#ce-preview-video');
      if (vid) {
        vid.muted = true;
        vid.addEventListener('loadedmetadata', () => {
          maskMediaSession();
          state.videoDuration = Number.isFinite(vid.duration) ? vid.duration : 0;
          const clamped = Math.min(state.videoTimestamp, Math.max(0, state.videoDuration - 0.05));
          state.videoTimestamp = Math.max(0, clamped);
          try {
            vid.currentTime = state.videoTimestamp;
          } catch {
            // 部分編碼需待資料就緒
          }
          syncScrubberUi();
        });
        vid.addEventListener('play', () => {
          maskMediaSession();
          vid.pause();
        });
      }
    }
  }

  function syncScrubberUi() {
    const slider = container.querySelector('#ce-video-range');
    const timeLabel = container.querySelector('#ce-video-time');
    const durLabel = container.querySelector('#ce-video-dur');
    if (slider) {
      slider.max = String(Math.max(0.1, state.videoDuration || 0));
      slider.value = String(state.videoTimestamp);
    }
    if (timeLabel) timeLabel.textContent = formatScrubTime(state.videoTimestamp);
    if (durLabel) durLabel.textContent = formatScrubTime(state.videoDuration);
  }

  function seekPreviewVideo(sec) {
    const maxT = state.videoDuration > 0 ? Math.max(0, state.videoDuration - 0.05) : 0;
    state.videoTimestamp = Math.max(0, Math.min(maxT || sec, Number(sec) || 0));
    const vid = container.querySelector('#ce-preview-video');
    if (vid && Number.isFinite(state.videoTimestamp)) {
      try {
        vid.currentTime = state.videoTimestamp;
      } catch {
        // 忽略尚未載入完成時的 seek 例外
      }
    }
    syncScrubberUi();
  }

  function bindFocalDrag() {
    const frame = container.querySelector('#ce-preview-frame');
    if (!frame) return;
    let dragging = false;
    let lastX = 0;
    let lastY = 0;

    frame.addEventListener('pointerdown', (e) => {
      dragging = true;
      lastX = e.clientX;
      lastY = e.clientY;
      frame.setPointerCapture(e.pointerId);
    });

    frame.addEventListener('pointermove', (e) => {
      if (!dragging) return;
      const rect = frame.getBoundingClientRect();
      if (!rect.width || !rect.height) return;
      const dx = e.clientX - lastX;
      const dy = e.clientY - lastY;
      lastX = e.clientX;
      lastY = e.clientY;
      // 手勢方向與圖片拖曳構圖一致：往左／上拖會露出右／下方內容
      state.focalX = clampFocal(state.focalX - (dx / rect.width) * 100);
      state.focalY = clampFocal(state.focalY - (dy / rect.height) * 100);
      applyFocalToPreview();
    });

    const endDrag = () => { dragging = false; };
    frame.addEventListener('pointerup', endDrag);
    frame.addEventListener('pointercancel', endDrag);
  }

  function queryParamsForTag(type) {
    if (isUntagged) {
      return { untagged: true, sort: 'newest', type };
    }
    if (isCollection) {
      return {
        tagIds: Array.isArray(tag.tag_ids) ? tag.tag_ids : [],
        excludeTags: Array.isArray(tag.exclude_tag_ids) ? tag.exclude_tag_ids : [],
        untagged: false,
        match: tag.match_mode === 'any' ? 'any' : 'all',
        sort: tag.sort_mode || 'hot',
        type,
      };
    }
    return { tagIds: [tag.id], untagged: false, match: 'all', sort: 'newest', type };
  }

  async function ensureTabData(tab) {
    if (tab === 'image' && !state.loadedImages) {
      state.loadedImages = true;
      try {
        const res = await api.queryMedia(queryParamsForTag('image'));
        const list = res.items || [];
        if (initialItem?.kind === 'image' && !list.some((it) => it.id === initialItem.id)) {
          list.unshift(initialItem);
        }
        state.images = list;
      } catch {
        state.images = initialItem?.kind === 'image' ? [initialItem] : [];
      }
      if (!state.destroyed) renderTabPanel();
    } else if (tab === 'video' && !state.loadedVideos) {
      state.loadedVideos = true;
      try {
        const res = await api.queryMedia(queryParamsForTag('video'));
        const list = res.items || [];
        if (initialItem?.kind === 'video' && !list.some((it) => it.id === initialItem.id)) {
          list.unshift(initialItem);
        }
        state.videos = list;
        if (!state.selectedVideoId && state.videos.length > 0) {
          state.selectedVideoId = state.videos[0].id;
          state.videoTimestamp = 0;
          renderPreviewMedia();
        }
      } catch {
        state.videos = initialItem?.kind === 'video' ? [initialItem] : [];
      }
      if (!state.destroyed) renderTabPanel();
    }
  }

  function mountChunkedGrid({ scrollEl, gridEl, items, buildItemHtml, onPick }) {
    disconnectPickerObserver();
    const CHUNK = 120;
    let rendered = 0;

    const sentinel = document.createElement('div');
    sentinel.className = 'cover-picker-sentinel';
    scrollEl.appendChild(sentinel);

    const appendNext = () => {
      if (state.destroyed || rendered >= items.length) {
        sentinel.remove();
        disconnectPickerObserver();
        return;
      }
      const slice = items.slice(rendered, rendered + CHUNK);
      rendered += slice.length;
      const frag = document.createElement('template');
      frag.innerHTML = slice.map(buildItemHtml).join('');
      const nodes = [...frag.content.children];
      gridEl.appendChild(frag.content);
      for (const el of nodes) observeThumbImages(el);
      if (rendered >= items.length) {
        sentinel.remove();
        disconnectPickerObserver();
      }
    };

    gridEl.addEventListener('click', (e) => {
      const btn = e.target.closest('.cover-pick-item');
      if (!btn || !gridEl.contains(btn)) return;
      onPick(btn);
    });

    appendNext();
    if (rendered < items.length) {
      pickerObserver = new IntersectionObserver(
        (entries) => {
          if (entries.some((en) => en.isIntersecting)) appendNext();
        },
        { rootMargin: '360px 0px' },
      );
      pickerObserver.observe(sentinel);
    }
  }

  function renderTabPanel() {
    const panel = container.querySelector('#ce-tab-panel');
    if (!panel) return;
    disconnectPickerObserver();
    const scopeName = isUntagged ? '「未加標籤」' : (isCollection ? '此集合' : '此標籤');

    if (state.tab === 'image') {
      if (!state.loadedImages) {
        panel.innerHTML = `<div class="form-hint" style="text-align:center;padding:18px 0">載入圖片中…</div>`;
        return;
      }
      if (state.images.length === 0) {
        panel.innerHTML = `<div class="form-hint" style="text-align:center;padding:18px 0">${scopeName}目前沒有圖片，可改用影片擷取或上傳專屬封面</div>`;
        return;
      }
      panel.innerHTML = `<div class="cover-picker-scroll"><div class="cover-picker-grid"></div></div>`;
      mountChunkedGrid({
        scrollEl: panel.querySelector('.cover-picker-scroll'),
        gridEl: panel.querySelector('.cover-picker-grid'),
        items: state.images,
        buildItemHtml: (item) => `
          <button type="button" class="cover-pick-item ${state.selectedImageId === item.id ? 'selected' : ''}" data-pick-image="${escapeHtml(item.id)}">
            <img data-private="1" data-src="${escapeHtml(item.thumb_url)}" alt="" decoding="async">
          </button>
        `,
        onPick: (btn) => {
          state.selectedImageId = btn.dataset.pickImage;
          panel.querySelectorAll('.cover-pick-item.selected').forEach((el) => el.classList.remove('selected'));
          btn.classList.add('selected');
          renderPreviewMedia();
        },
      });
      return;
    }

    if (state.tab === 'video') {
      if (!state.loadedVideos) {
        panel.innerHTML = `<div class="form-hint" style="text-align:center;padding:18px 0">載入影片中…</div>`;
        return;
      }
      if (state.videos.length === 0) {
        panel.innerHTML = `<div class="form-hint" style="text-align:center;padding:18px 0">${scopeName}目前沒有影片</div>`;
        return;
      }
      panel.innerHTML = `
        <div class="cover-picker-scroll"><div class="cover-picker-grid"></div></div>
        <div class="scrubber-box">
          <div class="scrubber-row">
            <span>擷取時間點</span>
            <span><strong id="ce-video-time">${formatScrubTime(state.videoTimestamp)}</strong> / <span id="ce-video-dur">${formatScrubTime(state.videoDuration)}</span></span>
          </div>
          <input id="ce-video-range" class="scrubber-range" type="range" min="0" max="${Math.max(0.1, state.videoDuration || 10)}" step="0.1" value="${state.videoTimestamp}">
          <div class="scrubber-steps">
            <button type="button" class="btn btn-secondary btn-sm" data-step="-1">-1s</button>
            <button type="button" class="btn btn-secondary btn-sm" data-step="-0.2">-0.2s</button>
            <button type="button" class="btn btn-secondary btn-sm" data-step="0.2">+0.2s</button>
            <button type="button" class="btn btn-secondary btn-sm" data-step="1">+1s</button>
          </div>
        </div>
      `;
      mountChunkedGrid({
        scrollEl: panel.querySelector('.cover-picker-scroll'),
        gridEl: panel.querySelector('.cover-picker-grid'),
        items: state.videos,
        buildItemHtml: (item) => `
          <button type="button" class="cover-pick-item ${state.selectedVideoId === item.id ? 'selected' : ''}" data-pick-video="${escapeHtml(item.id)}">
            <img data-private="1" data-src="${escapeHtml(item.thumb_url)}" alt="" decoding="async">
            ${item.duration ? `<span class="video-pill" style="font-size:10px;padding:1px 5px">${escapeHtml(formatDuration(item.duration))}</span>` : ''}
          </button>
        `,
        onPick: (btn) => {
          if (state.selectedVideoId === btn.dataset.pickVideo) return;
          state.selectedVideoId = btn.dataset.pickVideo;
          state.videoTimestamp = 0;
          state.videoDuration = 0;
          panel.querySelectorAll('.cover-pick-item.selected').forEach((el) => el.classList.remove('selected'));
          btn.classList.add('selected');
          renderPreviewMedia();
        },
      });
      const slider = panel.querySelector('#ce-video-range');
      if (slider) {
        slider.addEventListener('input', () => {
          seekPreviewVideo(parseFloat(slider.value));
        });
      }
      panel.querySelectorAll('[data-step]').forEach((btn) => {
        btn.addEventListener('click', () => {
          seekPreviewVideo(state.videoTimestamp + parseFloat(btn.dataset.step));
        });
      });
      syncScrubberUi();
      return;
    }

    // 上傳專屬封面
    panel.innerHTML = `
      <label class="upload-zone" id="ce-upload-trigger">
        <input id="ce-upload-input" type="file" accept="image/*" class="hidden">
        <div style="font-weight:600;color:var(--text)">${state.uploadFile ? escapeHtml(state.uploadFile.name) : '點選選擇專屬封面圖片'}</div>
        <div style="font-size:12px">獨立儲存於系統封面區，不會放進媒體庫</div>
      </label>
    `;
    const input = panel.querySelector('#ce-upload-input');
    const trigger = panel.querySelector('#ce-upload-trigger');
    if (trigger && input) {
      trigger.addEventListener('click', () => {
        armFilePickerSuppression(input);
      });
      input.addEventListener('change', () => {
        const file = input.files && input.files[0];
        if (!file) return;
        cleanupObjectUrl();
        state.uploadFile = file;
        state.uploadPreviewUrl = URL.createObjectURL(file);
        renderPreviewMedia();
        renderTabPanel();
      });
    }
  }

  async function handleSave() {
    if (state.saving) return;
    const saveBtn = container.querySelector('#ce-save-btn');
    state.saving = true;
    if (saveBtn) {
      saveBtn.disabled = true;
      saveBtn.textContent = '儲存中…';
    }
    try {
      let updated;
      if (state.tab === 'upload' && state.uploadFile) {
        updated = isCollection
          ? await api.uploadCollectionCover(tag.id, state.uploadFile, state.focalX, state.focalY)
          : await api.uploadTagCover(tag.id, state.uploadFile, state.focalX, state.focalY);
      } else if (state.tab === 'video' && state.selectedVideoId) {
        updated = isCollection
          ? await api.setCollectionCoverFromVideo(tag.id, state.selectedVideoId, state.videoTimestamp, state.focalX, state.focalY)
          : await api.setTagCoverFromVideo(tag.id, state.selectedVideoId, state.videoTimestamp, state.focalX, state.focalY);
      } else if (state.tab === 'image' && state.selectedImageId) {
        updated = isCollection
          ? await api.setCollectionCoverFromMedia(tag.id, state.selectedImageId, state.focalX, state.focalY)
          : await api.setTagCoverFromMedia(tag.id, state.selectedImageId, state.focalX, state.focalY);
      } else {
        updated = isCollection
          ? await api.updateCollectionCoverFocal(tag.id, state.focalX, state.focalY)
          : await api.updateTagCoverFocal(tag.id, state.focalX, state.focalY);
      }
      onToast?.('封面設定已儲存');
      close();
      onSaved?.(updated);
    } catch (err) {
      onToast?.(err.detail || err.message || '儲存封面失敗', true);
    } finally {
      state.saving = false;
      if (saveBtn && !state.destroyed) {
        saveBtn.disabled = false;
        saveBtn.textContent = '儲存封面';
      }
    }
  }

  async function handleReset() {
    if (state.saving) return;
    state.saving = true;
    try {
      const updated = isCollection
        ? await api.resetCollectionCover(tag.id)
        : await api.resetTagCover(tag.id);
      onToast?.('已重設為自動封面');
      close();
      onSaved?.(updated);
    } catch (err) {
      onToast?.(err.detail || err.message || '重設失敗', true);
    } finally {
      state.saving = false;
    }
  }

  container.innerHTML = `
    <div class="sheet cover-sheet">
      <div class="sheet-header">
        <h2 class="sheet-title">自訂封面 · ${escapeHtml(tag.name)}</h2>
        <button type="button" class="icon-btn" id="ce-close-btn" aria-label="關閉">
          <svg viewBox="0 0 24 24"><path d="M18 6 6 18M6 6l12 12"/></svg>
        </button>
      </div>
      <div class="sheet-body cover-sheet-body">
        <div class="cover-stage">
          <div id="ce-preview-frame" class="cover-preview-frame"></div>
          <div id="ce-focal-hint" class="cover-focal-hint"></div>
          <button type="button" class="btn btn-ghost btn-sm" id="ce-center-btn" style="margin-top:2px">置中對齊</button>
        </div>
        <div class="tabs" role="tablist">
          <button type="button" class="tab-btn ${state.tab === 'image' ? 'active' : ''}" data-ce-tab="image">${isUntagged ? '從圖片挑選' : (isCollection ? '從集合圖片選' : '從標籤圖片選')}</button>
          <button type="button" class="tab-btn ${state.tab === 'video' ? 'active' : ''}" data-ce-tab="video">從影片抓畫面</button>
          <button type="button" class="tab-btn ${state.tab === 'upload' ? 'active' : ''}" data-ce-tab="upload">上傳專屬封面</button>
        </div>
        <div id="ce-tab-panel" class="cover-tab-panel"></div>
      </div>
      <div class="sheet-footer">
        <button type="button" class="btn btn-secondary" id="ce-reset-btn">重設自動封面</button>
        <button type="button" class="btn btn-primary" id="ce-save-btn" style="flex:1">儲存封面</button>
      </div>
    </div>
  `;
  container.classList.remove('hidden');

  renderPreviewMedia();
  applyFocalToPreview();
  bindFocalDrag();
  renderTabPanel();
  ensureTabData(state.tab);

  container.onclick = (e) => {
    if (e.target === container) close();
  };
  container.querySelector('#ce-close-btn')?.addEventListener('click', close);
  container.querySelector('#ce-save-btn')?.addEventListener('click', handleSave);
  container.querySelector('#ce-reset-btn')?.addEventListener('click', handleReset);
  container.querySelector('#ce-center-btn')?.addEventListener('click', () => {
    state.focalX = 50;
    state.focalY = 50;
    applyFocalToPreview();
  });

  container.querySelectorAll('[data-ce-tab]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const next = btn.dataset.ceTab;
      if (state.tab === next) return;
      state.tab = next;
      container.querySelectorAll('[data-ce-tab]').forEach((b) => {
        b.classList.toggle('active', b.dataset.ceTab === next);
      });
      renderPreviewMedia();
      renderTabPanel();
      ensureTabData(next);
    });
  });

  return { close };
}
