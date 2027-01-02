// 私密暫存回收區次層抽屜

import { api, escapeHtml } from '../api.js';
import { dom } from '../core/dom.js';
import { confirmDanger, openSubmodal } from '../core/modal_manager.js';
import { events } from '../core/store.js';
import { invalidateThumbUrl, observeThumbImages } from '../core/thumb_cache.js';
import { ICONS } from '../ui/icons.js';
import { toast } from '../ui/toast.js';

export async function openTrashSubmodal() {
  async function renderTrash() {
    openSubmodal(`
      <div class="sheet">
        <div class="sheet-header">
          <h2 class="sheet-title">私密回收區</h2>
          <button type="button" class="icon-btn" data-close-submodal aria-label="關閉">${ICONS.close}</button>
        </div>
        <div class="sheet-body" id="tr-body">
          <div class="form-hint" style="text-align:center;padding:28px 0">載入中…</div>
        </div>
        <div class="sheet-footer" id="tr-footer"></div>
      </div>
    `);

    let items = [];
    try {
      const res = await api.listTrash();
      items = res.items || [];
    } catch (err) {
      const errBody = dom.submodalRoot.querySelector('#tr-body');
      if (errBody) errBody.innerHTML = `<div class="form-error">${escapeHtml(err.detail || '載入失敗')}</div>`;
      return;
    }

    const bodyEl = dom.submodalRoot.querySelector('#tr-body');
    const footerEl = dom.submodalRoot.querySelector('#tr-footer');
    if (!bodyEl || !footerEl) return;

    if (items.length === 0) {
      bodyEl.innerHTML = `<div class="form-hint" style="text-align:center;padding:34px 0">回收區目前是空的</div>`;
      footerEl.innerHTML = '';
      footerEl.classList.add('hidden');
      return;
    }

    footerEl.classList.remove('hidden');
    bodyEl.innerHTML = `
      <div class="trash-grid">
        ${items.map((it) => `
          <div class="trash-card">
            <div class="trash-thumb">
              <img data-private="1" data-src="${escapeHtml(it.thumb_url)}" alt="" decoding="async">
            </div>
            <div class="trash-info">
              <div style="color:var(--text);font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis">${escapeHtml(it.original_tags_label || '未加標籤')}</div>
              <div>剩餘 ${it.days_left} 天</div>
            </div>
            <div class="trash-actions">
              <button type="button" class="btn btn-secondary" data-tr-restore="${escapeHtml(it.id)}">復原</button>
              <button type="button" class="btn btn-danger-mini" data-tr-purge="${escapeHtml(it.id)}">刪除</button>
            </div>
          </div>
        `).join('')}
      </div>
    `;

    observeThumbImages(bodyEl);

    footerEl.innerHTML = `
      <button type="button" class="btn btn-secondary" id="tr-restore-all" style="flex:1">全部復原</button>
      <button type="button" class="btn btn-danger-mini" id="tr-purge-all">永久清空</button>
    `;

    bodyEl.querySelectorAll('[data-tr-restore]').forEach((btn) => {
      btn.addEventListener('click', async () => {
        try {
          await api.restoreTrash([btn.dataset.trRestore]);
          toast('已復原項目');
          await renderTrash();
          events.emit('media:changed');
        } catch (err) {
          toast(err.detail || '復原失敗', true);
        }
      });
    });

    bodyEl.querySelectorAll('[data-tr-purge]').forEach((btn) => {
      btn.addEventListener('click', async () => {
        const ok = await confirmDanger({
          title: '確定要永久刪除嗎？',
          message: '永久刪除後將無法復原此檔案。',
          confirmText: '永久刪除',
          severe: true,
        });
        if (!ok) return;
        try {
          const trashId = btn.dataset.trPurge;
          const target = items.find((i) => i.id === trashId);
          await api.purgeTrash({ trash_ids: [trashId] });
          if (target?.thumb_url) invalidateThumbUrl(target.thumb_url);
          toast('已永久刪除');
          await renderTrash();
        } catch (err) {
          toast(err.detail || '刪除失敗', true);
        }
      });
    });

    footerEl.querySelector('#tr-restore-all').addEventListener('click', async () => {
      try {
        await api.restoreTrash(items.map((i) => i.id));
        toast('已復原全部項目');
        await renderTrash();
        events.emit('media:changed');
      } catch (err) {
        toast(err.detail || '全部復原失敗', true);
      }
    });

    footerEl.querySelector('#tr-purge-all').addEventListener('click', async () => {
      const ok = await confirmDanger({
        title: '確定要永久清空回收區嗎？',
        message: `將永久清除全部 ${items.length} 個項目，無法復原。`,
        confirmText: '永久清空',
        severe: true,
      });
      if (!ok) return;
      try {
        await api.purgeTrash({ all: true });
        items.forEach((i) => { if (i.thumb_url) invalidateThumbUrl(i.thumb_url); });
        toast('已永久清空回收區');
        await renderTrash();
      } catch (err) {
        toast(err.detail || '清空失敗', true);
      }
    });
  }

  await renderTrash();
}
