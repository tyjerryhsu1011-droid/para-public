// Tag Studio 子彈窗集合：快速建立標籤、合併標籤

import { api, escapeHtml } from '../api.js';
import { dom } from '../core/dom.js';
import { closeSubmodal, openSubmodal } from '../core/modal_manager.js';
import { events, state, upsertTagInState } from '../core/store.js';
import { icon, ICONS } from '../ui/icons.js';
import { toast } from '../ui/toast.js';
import { openCollectionEditorModal } from './collections_sheet.js';

export function openQuickCreateSubmodal({ onCreated } = {}) {
  openSubmodal(`
    <div class="sheet">
      <div class="sheet-header">
        <h2 class="sheet-title">新增標籤</h2>
        <button type="button" class="icon-btn" data-close-submodal aria-label="關閉">${ICONS.close}</button>
      </div>
      <div class="sheet-body">
        <form id="ts-new-form">
          <div class="field">
            <label class="field-label" for="ts-new-name">標籤名稱</label>
            <input id="ts-new-name" class="input" type="text" maxlength="60" required placeholder="輸入標籤名稱">
          </div>
          <button type="submit" class="btn btn-primary btn-block">建立並編輯規則</button>
        </form>
        <div class="add-addon-box">
          <span class="field-label" style="margin:0">附加功能</span>
          <button type="button" class="btn btn-secondary btn-block ico-row" id="ts-qc-new-col" style="justify-content:center">
            ${icon('layers', 'is-sm')}<span>新增集合</span>
          </button>
        </div>
      </div>
    </div>
  `);
  const inp = dom.submodalRoot.querySelector('#ts-new-name');
  inp?.focus();
  dom.submodalRoot.querySelector('#ts-new-form')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const name = inp.value.trim();
    if (!name) return;
    try {
      const created = await api.createTag(name);
      upsertTagInState(created);
      closeSubmodal();
      toast(`已建立「${created.name}」`);
      events.emit('tags:changed', { silent: false });
      onCreated?.(created);
    } catch (err) {
      toast(err.detail || '建立失敗', true);
    }
  });
  dom.submodalRoot.querySelector('#ts-qc-new-col')?.addEventListener('click', () => {
    openCollectionEditorModal({
      useSubmodal: true,
      onSaved: () => events.emit('tags:changed', { silent: false }),
    });
  });
}

export function openMergeSubmodal(sourceTag, { onMerged } = {}) {
  const candidates = state.tags.filter((t) => t.id !== sourceTag.id && !t.is_format_tag);
  if (candidates.length === 0) {
    toast('沒有其他可供合併的目標標籤', true);
    return;
  }
  openSubmodal(`
    <div class="sheet">
      <div class="sheet-header">
        <h2 class="sheet-title">合併「${escapeHtml(sourceTag.name)}」到…</h2>
        <button type="button" class="icon-btn" data-close-submodal aria-label="關閉">${ICONS.close}</button>
      </div>
      <div class="sheet-body">
        <p class="form-hint st-hint-mb12">
          將把「${escapeHtml(sourceTag.name)}」底下的 ${sourceTag.count} 筆項目併入所選目標標籤（自動去重且保留人工標記），再移除來源標籤，<strong>絕不刪任何圖檔</strong>。
        </p>
        <label class="ts-switch st-hint-mb12">
          <input type="checkbox" id="ts-merge-append">
          <span>同時把「${escapeHtml(sourceTag.name)}」的詞條描寫附加到目標標籤</span>
        </label>
        <div class="action-list">
          ${candidates.map((t) => `
            <button type="button" class="action-item" data-merge-target="${escapeHtml(t.id)}">
              <span>${escapeHtml(t.name)}</span>
              <span style="font-size:12px;color:var(--text-muted)">${t.count} 項</span>
            </button>
          `).join('')}
        </div>
      </div>
    </div>
  `);
  dom.submodalRoot.querySelectorAll('[data-merge-target]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const targetId = btn.dataset.mergeTarget;
      const append = Boolean(dom.submodalRoot.querySelector('#ts-merge-append')?.checked);
      try {
        const res = await api.mergeTags({
          source_tag_ids: [sourceTag.id],
          target_tag_id: targetId,
          append_prompt: append,
        });
        closeSubmodal();
        toast(`已合併至「${res.target?.name || '目標標籤'}」（轉移 ${res.moved_links} 筆）`);
        await onMerged?.(targetId);
      } catch (err) {
        toast(err.detail || '合併失敗', true);
      }
    });
  });
}
