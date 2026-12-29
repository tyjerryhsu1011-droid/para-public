// AI 視窗共用子彈窗：完整版圖庫挑圖器（全標籤、搜尋、多選且/或、熱度/最新/隨機）

import { api, armFilePickerSuppression, escapeHtml, UNTAGGED_ID } from '../api.js';

export function openPickTagForPromptModal({
  replyText,
  tags,
  submodalRoot,
  openSubmodalOverlay,
  closeSubmodal,
  openTagPromptWithDraft,
  toast,
  icons,
}) {
  const list = Array.isArray(tags) ? tags : [];
  if (list.length === 0) {
    toast('尚無標籤', true);
    return;
  }
  const cleanDraft = String(replyText || '').replace(/\*\*/g, '').replace(/`/g, '').trim().slice(0, 800);
  openSubmodalOverlay(`
    <div class="sheet">
      <div class="sheet-header">
        <h2 class="sheet-title">選擇標籤</h2>
        <button type="button" class="icon-btn" id="aic-pick-close" aria-label="關閉">${icons.close}</button>
      </div>
      <div class="sheet-body">
        <div class="tag-chip-grid">
          ${list.map((t) => `
            <button type="button" class="tag-chip" data-pick-tag="${escapeHtml(t.id)}">
              <span>${escapeHtml(t.name)}</span>
              ${t.has_prompt || t.ai_prompt ? '<span class="cat-ai-badge">AI</span>' : ''}
            </button>
          `).join('')}
        </div>
      </div>
    </div>
  `);
  submodalRoot.querySelector('#aic-pick-close')?.addEventListener('click', closeSubmodal);
  submodalRoot.querySelectorAll('[data-pick-tag]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const tag = list.find((t) => t.id === btn.dataset.pickTag);
      if (tag) openTagPromptWithDraft(tag, cleanDraft);
    });
  });
}

export function openLibraryMediaPickerModal({
  tags,
  fileInputEl,
  submodalRoot,
  openSubmodalOverlay,
  closeSubmodal,
  observeThumbImages,
  fetchPrivateThumb,
  onPickMedia,
  icons,
}) {
  const tagList = (Array.isArray(tags) ? tags : []).filter((t) => t && t.id && t.id !== UNTAGGED_ID);
  const selectedTagIds = new Set();
  let filterUntagged = false;
  let matchMode = 'all'; // 'all' | 'any'
  let activeSort = 'hot'; // 'hot' | 'newest' | 'random'
  let tagQuery = '';
  let loadedItems = [];
  let reqSeq = 0;

  openSubmodalOverlay(`
    <div class="sheet aic-picker-sheet">
      <div class="sheet-header">
        <h2 class="sheet-title">選擇圖片</h2>
        <div class="aic-pick-head-acts">
          <button type="button" class="btn btn-ghost btn-sm" id="aic-pick-upload">上傳</button>
          <button type="button" class="icon-btn" id="aic-pick-lib-close" aria-label="關閉">${icons.close}</button>
        </div>
      </div>
      <div class="aic-picker-bar">
        <div class="aic-picker-tools">
          <input id="aic-pick-tag-q" class="input aic-pick-tag-q" type="search" placeholder="搜尋標籤">
          <button type="button" class="seg-btn aic-pick-match hidden" id="aic-pick-match">且</button>
          <div class="seg-group aic-pick-sort-group" id="aic-pick-sort-group">
            <button type="button" class="seg-btn active" data-pick-sort="hot">熱度</button>
            <button type="button" class="seg-btn" data-pick-sort="newest">最新</button>
            <button type="button" class="seg-btn" data-pick-sort="random">隨機</button>
          </div>
        </div>
        <div class="aic-picker-tags" id="aic-picker-tags"></div>
      </div>
      <div class="sheet-body aic-picker-body" id="aic-picker-grid-host">
        <div class="form-hint st-text-center" style="padding:28px 0">載入中…</div>
      </div>
    </div>
  `);

  const tagsHost = submodalRoot.querySelector('#aic-picker-tags');
  const matchBtn = submodalRoot.querySelector('#aic-pick-match');
  const tagQEl = submodalRoot.querySelector('#aic-pick-tag-q');

  submodalRoot.querySelector('#aic-pick-lib-close')?.addEventListener('click', closeSubmodal);
  submodalRoot.querySelector('#aic-pick-upload')?.addEventListener('click', () => {
    closeSubmodal();
    if (fileInputEl) {
      armFilePickerSuppression(fileInputEl);
      fileInputEl.click();
    }
  });

  function renderTagChips() {
    if (!tagsHost) return;
    const q = tagQuery.trim().toLowerCase();
    const isAll = !filterUntagged && selectedTagIds.size === 0;
    const visible = q
      ? tagList.filter((t) => String(t.name || '').toLowerCase().includes(q) || selectedTagIds.has(t.id))
      : tagList;

    if (matchBtn) {
      matchBtn.classList.toggle('hidden', selectedTagIds.size < 2);
      matchBtn.textContent = matchMode === 'all' ? '且' : '或';
      matchBtn.classList.toggle('active', matchMode === 'any');
    }

    tagsHost.innerHTML = `
      <button type="button" class="seg-btn ${isAll ? 'active' : ''}" data-lib-tag="__all__">全部</button>
      <button type="button" class="seg-btn ${filterUntagged ? 'active' : ''}" data-lib-tag="__untagged__">無標籤</button>
      ${visible.map((t) => `
        <button type="button" class="seg-btn ${selectedTagIds.has(t.id) ? 'active' : ''}" data-lib-tag="${escapeHtml(t.id)}">${escapeHtml(t.name)}</button>
      `).join('')}
    `;

    tagsHost.querySelectorAll('[data-lib-tag]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const id = btn.dataset.libTag;
        if (id === '__all__') {
          filterUntagged = false;
          selectedTagIds.clear();
        } else if (id === '__untagged__') {
          filterUntagged = !filterUntagged;
          if (filterUntagged) selectedTagIds.clear();
        } else {
          filterUntagged = false;
          if (selectedTagIds.has(id)) selectedTagIds.delete(id);
          else selectedTagIds.add(id);
        }
        renderTagChips();
        loadGrid();
      });
    });
  }

  const loadGrid = async () => {
    const seq = ++reqSeq;
    const host = submodalRoot.querySelector('#aic-picker-grid-host');
    if (!host) return;
    host.innerHTML = '<div class="form-hint st-text-center" style="padding:28px 0">載入中…</div>';
    try {
      const res = await api.queryMedia({
        untagged: filterUntagged,
        tagIds: filterUntagged ? [] : [...selectedTagIds],
        match: matchMode,
        sort: activeSort,
        seed: activeSort === 'random' ? Math.floor(Math.random() * 2147483646) + 1 : null,
      });
      if (seq !== reqSeq) return;
      loadedItems = (res.items || []).slice(0, 96);
      if (loadedItems.length === 0) {
        host.innerHTML = '<div class="form-hint st-text-center" style="padding:28px 0">無符合項目</div>';
        return;
      }
      host.innerHTML = `
        <div class="aic-picker-grid">
          ${loadedItems.map((it) => `
            <button type="button" class="aic-pick-tile" data-pick-media-id="${escapeHtml(it.id)}" aria-label="選擇">
              <img data-private="1" data-src="${escapeHtml(it.thumb_url)}" alt="" loading="lazy">
              ${it.kind === 'video' ? '<span class="aic-pick-badge">片</span>' : ''}
            </button>
          `).join('')}
        </div>
      `;
      if (typeof observeThumbImages === 'function') {
        observeThumbImages(host);
      } else if (typeof fetchPrivateThumb === 'function') {
        host.querySelectorAll('img[data-src]').forEach(async (img) => {
          try {
            const u = await fetchPrivateThumb(img.dataset.src);
            if (u && img.isConnected) img.src = u;
          } catch { /* 忽略 */ }
        });
      }
      host.querySelectorAll('[data-pick-media-id]').forEach((tile) => {
        tile.addEventListener('click', async () => {
          const picked = loadedItems.find((x) => x.id === tile.dataset.pickMediaId);
          if (!picked) return;
          closeSubmodal();
          await onPickMedia?.(picked);
        });
      });
    } catch (err) {
      if (seq !== reqSeq) return;
      host.innerHTML = `<div class="form-error">${escapeHtml(err.detail || '讀取失敗')}</div>`;
    }
  };

  tagQEl?.addEventListener('input', () => {
    tagQuery = tagQEl.value || '';
    renderTagChips();
  });

  matchBtn?.addEventListener('click', () => {
    matchMode = matchMode === 'all' ? 'any' : 'all';
    renderTagChips();
    loadGrid();
  });

  submodalRoot.querySelectorAll('[data-pick-sort]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const next = btn.dataset.pickSort || 'hot';
      activeSort = next;
      submodalRoot.querySelectorAll('[data-pick-sort]').forEach((b) => {
        b.classList.toggle('active', b.dataset.pickSort === activeSort);
      });
      loadGrid();
    });
  });

  renderTagChips();
  loadGrid();
}
