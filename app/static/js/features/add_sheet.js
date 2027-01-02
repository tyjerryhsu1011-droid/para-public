// 新增內容三合一抽屜（丟連結下載 / 上傳檔案 / 新增標籤；草稿僅留存記憶體，上鎖清零）

import { api, armFilePickerSuppression, escapeHtml, extractFirstUrl } from '../api.js';
import { dom } from '../core/dom.js';
import { closeModal, openModal } from '../core/modal_manager.js';
import { events, findTagById, getDefaultAddTagIds, getUntaggedFallback, state, upsertTagInState } from '../core/store.js';
import { invalidateThumbUrl } from '../core/thumb_cache.js';
import { icon, ICONS } from '../ui/icons.js';
import { mountTagChipPicker } from '../ui/tag_chip_picker.js';
import { toast } from '../ui/toast.js';
import { openCollectionEditorModal } from './collections_sheet.js';
import { renderClipboardBar, syncDownloadStatusQuietly } from './downloads.js';

// 僅保存在記憶體中，避免誤點外部遺失已填網址與標籤；未輸入內容或未主動改標籤時不殘留上下文標籤
let addSheetDraft = {
  url: '',
  tagIds: null,
  tagsDirty: false,
};

export function clearAddSheetDraft() {
  addSheetDraft = { url: '', tagIds: null, tagsDirty: false };
}

export function openAddSheet({ initialTab = 'url', initialUrl = '', initialTagIds = null } = {}) {
  let activeTab = initialTab;
  const hasActiveDraft = Boolean(addSheetDraft.url.trim()) || addSheetDraft.tagsDirty;
  const fallbackTags = Array.isArray(initialTagIds)
    ? initialTagIds
    : (hasActiveDraft && Array.isArray(addSheetDraft.tagIds) ? addSheetDraft.tagIds : getDefaultAddTagIds());
  const selectedTagIds = new Set(fallbackTags);
  let urlDraft = initialUrl ? String(initialUrl) : (addSheetDraft.url || '');
  let tagsDirty = hasActiveDraft ? addSheetDraft.tagsDirty : false;
  let pickedFiles = [];

  const syncDraft = () => {
    if (!urlDraft.trim() && !tagsDirty) {
      addSheetDraft = { url: '', tagIds: null, tagsDirty: false };
      return;
    }
    addSheetDraft = {
      url: urlDraft,
      tagIds: [...selectedTagIds],
      tagsDirty,
    };
  };

  function mountPicker(host, hintEl) {
    const updateHint = (markDirty = false) => {
      if (markDirty) {
        tagsDirty = true;
        syncDraft();
      }
      if (!hintEl) return;
      hintEl.textContent = selectedTagIds.size === 0
        ? '未選標籤，將歸入「未加標籤」'
        : `已選 ${selectedTagIds.size} 個標籤（可複選）`;
    };
    mountTagChipPicker({
      container: host,
      selectedIds: selectedTagIds,
      onChange: () => updateHint(true),
      onTagCreated: () => {
        tagsDirty = true;
        syncDraft();
        events.emit('tags:changed', { silent: true });
      },
    });
    updateHint(false);
  }

  function renderBody() {
    const body = dom.modalRoot.querySelector('#add-sheet-body');
    if (!body) return;

    if (activeTab === 'url') {
      body.innerHTML = `
        <form id="add-url-form">
          <div class="field">
            <label class="field-label" for="dl-url-input">貼上網址（圖片、影片、社群貼文皆可）</label>
            <div class="input-row">
              <input id="dl-url-input" class="input" type="url" required placeholder="https://..." value="${escapeHtml(urlDraft)}">
              <button type="button" class="btn btn-secondary btn-sm" id="dl-paste-btn">貼上</button>
            </div>
          </div>
          <div class="field" style="margin-bottom:6px"><span class="field-label">套用標籤（可選，可複選）</span></div>
          <div id="add-tag-picker"></div>
          <div class="form-hint" id="add-tag-hint" style="margin:6px 0 14px"></div>
          <button type="submit" class="btn btn-primary btn-block" id="dl-submit-btn">背景下載</button>
        </form>
      `;
      const input = body.querySelector('#dl-url-input');
      input.addEventListener('input', () => {
        urlDraft = input.value;
        syncDraft();
      });
      mountPicker(body.querySelector('#add-tag-picker'), body.querySelector('#add-tag-hint'));

      body.querySelector('#dl-paste-btn').addEventListener('click', async () => {
        try {
          const text = await navigator.clipboard.readText();
          const extracted = extractFirstUrl(text) || text.trim();
          if (extracted) {
            urlDraft = extracted;
            input.value = extracted;
            syncDraft();
          } else {
            toast('剪貼簿目前沒有文字');
          }
        } catch {
          toast('瀏覽器未授權讀取剪貼簿，請直接長按貼上', true);
        }
      });

      body.querySelector('#add-url-form').addEventListener('submit', async (e) => {
        e.preventDefault();
        const raw = input.value.trim();
        const url = extractFirstUrl(raw) || raw;
        if (!url) return;
        const btn = body.querySelector('#dl-submit-btn');
        btn.disabled = true;
        btn.textContent = '加入中…';
        try {
          await api.enqueueDownload(url, [...selectedTagIds]);
          clearAddSheetDraft();
          state.dismissedClipUrls.add(url);
          if (state.clipUrl === url) {
            state.clipUrl = '';
            renderClipboardBar();
          }
          closeModal();
          toast('已加入背景下載佇列');
          syncDownloadStatusQuietly(true);
        } catch (err) {
          toast(err.detail || '無法加入下載佇列', true);
          btn.disabled = false;
          btn.textContent = '背景下載';
        }
      });
    } else if (activeTab === 'upload') {
      body.innerHTML = `
        <form id="add-upload-form">
          <div class="field" style="margin-bottom:6px"><span class="field-label">套用標籤（可選，可複選）</span></div>
          <div id="add-tag-picker"></div>
          <div class="form-hint" id="add-tag-hint" style="margin:6px 0 12px"></div>
          <label class="upload-zone" id="up-zone">
            <input id="up-file-input" type="file" multiple accept="image/*,video/*" class="hidden">
            <div style="font-weight:600;color:var(--text)">
              ${pickedFiles.length > 0 ? `已選擇 ${pickedFiles.length} 個檔案` : '點選選擇圖片或影片（可多選）'}
            </div>
            <div style="font-size:12px">支援常見圖片、GIF 與 MP4 / WebM / MOV 影片</div>
          </label>
          <button type="submit" class="btn btn-primary btn-block" id="up-submit-btn" ${pickedFiles.length === 0 ? 'disabled' : ''}>開始上傳</button>
        </form>
      `;
      mountPicker(body.querySelector('#add-tag-picker'), body.querySelector('#add-tag-hint'));
      const input = body.querySelector('#up-file-input');
      body.querySelector('#up-zone').addEventListener('click', () => armFilePickerSuppression(input));
      input.addEventListener('change', () => {
        pickedFiles = input.files ? [...input.files] : [];
        renderBody();
      });
      body.querySelector('#add-upload-form').addEventListener('submit', async (e) => {
        e.preventDefault();
        if (pickedFiles.length === 0) return;
        const btn = body.querySelector('#up-submit-btn');
        btn.disabled = true;
        btn.textContent = `上傳中 (${pickedFiles.length})…`;
        try {
          const tagList = [...selectedTagIds];
          const res = await api.uploadMedia(pickedFiles, tagList);
          clearAddSheetDraft();
          if (tagList.length === 0) {
            const u = getUntaggedFallback();
            if (u?.cover_url) invalidateThumbUrl(u.cover_url);
          } else {
            for (const tid of tagList) {
              const t = findTagById(tid);
              if (t?.cover_url) invalidateThumbUrl(t.cover_url);
            }
          }
          closeModal();
          toast(`已上傳 ${res.count || pickedFiles.length} 個檔案`);
          if (res.errors?.length) toast(`部分檔案略過：${res.errors[0]}`, true);
          events.emit('media:changed');
        } catch (err) {
          toast(err.detail || '上傳失敗', true);
          btn.disabled = false;
          btn.textContent = '開始上傳';
        }
      });
    } else {
      body.innerHTML = `
        <form id="add-tag-form">
          <div class="field">
            <label class="field-label" for="new-tag-name">標籤名稱</label>
            <input id="new-tag-name" class="input" type="text" maxlength="60" required placeholder="輸入標籤名稱">
          </div>
          <button type="submit" class="btn btn-primary btn-block" id="new-tag-submit">建立標籤</button>
        </form>
        <div class="add-addon-box">
          <span class="field-label" style="margin:0">附加功能</span>
          <button type="button" class="btn btn-secondary btn-block ico-row" id="add-new-collection-btn" style="justify-content:center">
            ${icon('layers', 'is-sm')}<span>新增集合</span>
          </button>
        </div>
      `;
      const input = body.querySelector('#new-tag-name');
      input.focus();
      body.querySelector('#add-tag-form').addEventListener('submit', async (e) => {
        e.preventDefault();
        const name = input.value.trim();
        if (!name) return;
        const btn = body.querySelector('#new-tag-submit');
        btn.disabled = true;
        try {
          const created = await api.createTag(name);
          upsertTagInState(created);
          closeModal();
          toast(`已建立標籤「${created.name || name}」`);
          events.emit('tags:changed', { silent: false });
        } catch (err) {
          toast(err.detail || '建立標籤失敗', true);
          btn.disabled = false;
        }
      });
      body.querySelector('#add-new-collection-btn')?.addEventListener('click', () => {
        openCollectionEditorModal({
          onSaved: () => events.emit('tags:changed', { silent: false }),
        });
      });
    }
  }

  openModal('add', `
    <div class="sheet">
      <div class="sheet-header">
        <h2 class="sheet-title">新增內容</h2>
        <button type="button" class="icon-btn" data-close-modal aria-label="關閉">${ICONS.close}</button>
      </div>
      <div class="sheet-body">
        <div class="tabs" role="tablist">
          <button type="button" class="tab-btn ${activeTab === 'url' ? 'active' : ''}" data-add-tab="url">丟連結下載</button>
          <button type="button" class="tab-btn ${activeTab === 'upload' ? 'active' : ''}" data-add-tab="upload">上傳檔案</button>
          <button type="button" class="tab-btn ${activeTab === 'tag' ? 'active' : ''}" data-add-tab="tag">標籤與集合</button>
        </div>
        <div id="add-sheet-body"></div>
      </div>
    </div>
  `);

  dom.modalRoot.querySelectorAll('[data-add-tab]').forEach((btn) => {
    btn.addEventListener('click', () => {
      activeTab = btn.dataset.addTab;
      dom.modalRoot.querySelectorAll('[data-add-tab]').forEach((b) => b.classList.toggle('active', b.dataset.addTab === activeTab));
      renderBody();
    });
  });

  renderBody();
}
