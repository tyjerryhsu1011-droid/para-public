// 快捷標籤集合建立／編輯／刪除彈窗

import { api, escapeHtml } from '../api.js';
import { dom } from '../core/dom.js';
import { closeModal, closeSubmodal, confirmDanger, openModal, openSubmodal } from '../core/modal_manager.js';
import { ICONS } from '../ui/icons.js';
import { mountTagChipPicker } from '../ui/tag_chip_picker.js';
import { toast } from '../ui/toast.js';

const SORT_OPTIONS = [
  { value: 'newest', label: '最新加入' },
  { value: 'hot', label: '熱度' },
  { value: 'random', label: '隨機' },
];

const TYPE_OPTIONS = [
  { value: 'all', label: '全部' },
  { value: 'static', label: '圖片' },
  { value: 'gif', label: 'GIF' },
  { value: 'video', label: '影片' },
];

export function openCollectionEditorModal({
  collection = null,
  initialQuery = null,
  useSubmodal = false,
  onSaved,
} = {}) {
  const isEdit = Boolean(collection && collection.id);
  const root = useSubmodal ? dom.submodalRoot : dom.modalRoot;
  const closeFn = useSubmodal ? closeSubmodal : closeModal;
  const closeAttr = useSubmodal ? 'data-close-submodal' : 'data-close-modal';

  const initTags = isEdit
    ? (collection.tag_ids || [])
    : (initialQuery?.tag_ids || initialQuery?.tagIds || []);
  const initExclude = isEdit
    ? (collection.exclude_tag_ids || [])
    : (initialQuery?.exclude_tag_ids || initialQuery?.excludeTags || []);

  const selectedIds = new Set(initTags);
  let matchMode = (isEdit ? collection.match_mode : (initialQuery?.match_mode || initialQuery?.match)) === 'any' ? 'any' : 'all';
  const rawSort = isEdit ? collection.sort_mode : (initialQuery?.sort_mode || initialQuery?.sort);
  let sortMode = SORT_OPTIONS.some((o) => o.value === rawSort) ? rawSort : 'hot';
  const rawType = isEdit ? collection.type_filter : (initialQuery?.type_filter || initialQuery?.typeFilter);
  let typeFilter = TYPE_OPTIONS.some((o) => o.value === rawType) ? rawType : 'all';

  const html = `
    <div class="sheet">
      <div class="sheet-header">
        <h2 class="sheet-title">${isEdit ? '編輯集合' : '新增集合'}</h2>
        <button type="button" class="icon-btn" ${closeAttr} aria-label="關閉">${ICONS.close}</button>
      </div>
      <div class="sheet-body">
        <div class="field">
          <label class="field-label" for="col-name-input">名稱</label>
          <input id="col-name-input" class="input" type="text" maxlength="40" placeholder="集合名稱" value="${escapeHtml(isEdit ? collection.name : '')}">
        </div>

        <div class="ts-filter-seg-block">
          <div class="ts-filter-row">
            <span class="ts-filter-label">比對</span>
            <div class="seg-group ts-seg-group">
              <button type="button" class="seg-btn ${matchMode === 'all' ? 'active' : ''}" data-col-match="all">同時符合</button>
              <button type="button" class="seg-btn ${matchMode === 'any' ? 'active' : ''}" data-col-match="any">任一</button>
            </div>
          </div>
          <div class="ts-filter-row">
            <span class="ts-filter-label">排序</span>
            <div class="seg-group ts-seg-group">
              ${SORT_OPTIONS.map((o) => `<button type="button" class="seg-btn ${sortMode === o.value ? 'active' : ''}" data-col-sort="${o.value}">${o.label}</button>`).join('')}
            </div>
          </div>
          <div class="ts-filter-row">
            <span class="ts-filter-label">類型</span>
            <div class="seg-group ts-seg-group">
              ${TYPE_OPTIONS.map((o) => `<button type="button" class="seg-btn ${typeFilter === o.value ? 'active' : ''}" data-col-type="${o.value}">${o.label}</button>`).join('')}
            </div>
          </div>
        </div>

        <div class="sheet-section-label">標籤（已選 <span id="col-tag-count">${selectedIds.size}</span>）</div>
        <div id="col-picker-host"></div>
      </div>
      <div class="sheet-footer col-sheet-footer">
        ${isEdit ? `<button type="button" class="btn btn-danger-outline btn-sm col-del-btn" id="col-delete-btn">刪除集合</button>` : ''}
        <button type="button" class="btn btn-secondary" ${closeAttr}>取消</button>
        <button type="button" class="btn btn-primary col-save-btn" id="col-save-btn">${isEdit ? '儲存' : '建立'}</button>
      </div>
    </div>
  `;

  if (useSubmodal) openSubmodal(html);
  else openModal('collection-editor', html);

  const nameInput = root.querySelector('#col-name-input');
  const countEl = root.querySelector('#col-tag-count');
  const saveBtn = root.querySelector('#col-save-btn');

  mountTagChipPicker({
    container: root.querySelector('#col-picker-host'),
    selectedIds,
    allowCreate: false,
    showCounts: true,
    placeholder: '搜尋標籤…',
    onChange: () => {
      if (countEl) countEl.textContent = String(selectedIds.size);
    },
  });

  if (!isEdit) nameInput?.focus();

  const bindSeg = (attr, setter) => {
    root.querySelectorAll(`[${attr}]`).forEach((btn) => {
      btn.addEventListener('click', () => {
        const val = btn.getAttribute(attr);
        setter(val);
        root.querySelectorAll(`[${attr}]`).forEach((b) => b.classList.toggle('active', b.getAttribute(attr) === val));
      });
    });
  };
  bindSeg('data-col-match', (v) => { matchMode = v; });
  bindSeg('data-col-sort', (v) => { sortMode = v; });
  bindSeg('data-col-type', (v) => { typeFilter = v; });

  root.querySelector('#col-delete-btn')?.addEventListener('click', async () => {
    const ok = await confirmDanger({
      title: `刪除集合「${collection.name}」？`,
      message: '僅移除快捷集合。',
      confirmText: '刪除',
    });
    if (!ok) return;
    try {
      await api.deleteCollection(collection.id);
      closeFn();
      toast('已刪除集合');
      onSaved?.(null);
    } catch (err) {
      toast(err.detail || '刪除失敗', true);
    }
  });

  saveBtn?.addEventListener('click', async () => {
    const name = (nameInput?.value || '').trim();
    if (!name) {
      toast('請輸入集合名稱', true);
      nameInput?.focus();
      return;
    }
    if (selectedIds.size === 0) {
      toast('請至少選擇 1 個標籤', true);
      return;
    }
    const payload = {
      name,
      tag_ids: [...selectedIds],
      exclude_tag_ids: [...initExclude],
      match_mode: matchMode,
      sort_mode: sortMode,
      type_filter: typeFilter,
    };
    saveBtn.disabled = true;
    try {
      const saved = isEdit
        ? await api.updateCollection(collection.id, payload)
        : await api.createCollection(payload);
      closeFn();
      toast(isEdit ? '已更新集合' : '已建立集合');
      onSaved?.(saved);
    } catch (err) {
      toast(err.detail || '儲存失敗', true);
      saveBtn.disabled = false;
    }
  });
}
