// 已標籤項目 AI 補標／重辨識視窗（特別針對手動單特徵分類圖補齊其他標籤，自動保護手動標與排除「AI免辨識」）

import { api, escapeHtml } from '../api.js';
import { dom } from '../core/dom.js';
import { closeModal, closeSubmodal, openModal, openSubmodal } from '../core/modal_manager.js';
import { events, state } from '../core/store.js';
import { icon, ICONS } from '../ui/icons.js';
import { toast } from '../ui/toast.js';

export function openTaggedRescanSheet({
  useSubmodal = true,
  presetTagIds = [],
  defaultMaxTags = 0, // 0=全部有標, 1=僅單特徵(1標), 2=最多2標
} = {}) {
  const selectableTags = state.tags.filter((t) => !t.is_format_tag && !t.ai_skip_media && (t.count || 0) > 0);
  const selectedIds = new Set(
    (Array.isArray(presetTagIds) ? presetTagIds : []).filter((id) => selectableTags.some((t) => t.id === id)),
  );
  let scopeMode = selectedIds.size > 0 ? 'selected' : 'all'; // 'all' | 'selected'
  let maxExistingTags = Number(defaultMaxTags) || 0;
  let includeReviewed = true;
  let refreshCaption = false;
  let previewSeq = 0;
  let lastEligible = 0;

  const closeAttr = useSubmodal ? 'data-close-submodal' : 'data-close-modal';
  const html = `
    <div class="sheet rs-sheet">
      <div class="sheet-header">
        <div style="min-width:0">
          <h2 class="sheet-title">已標籤項目 AI 補標辨識</h2>
          <div class="ts-subtitle">保留既有手動標籤，補齊其他特徵 · 自動排除「AI免辨識」與影片／GIF</div>
        </div>
        <button type="button" class="icon-btn" ${closeAttr} aria-label="關閉">${ICONS.close}</button>
      </div>

      <div class="sheet-body rs-body">
        <div class="field">
          <label class="field-label">1. 選擇要重新辨識的範圍</label>
          <div class="seg-group" style="width:100%">
            <button type="button" class="seg-btn ${scopeMode === 'all' ? 'active' : ''}" data-rs-scope="all" style="flex:1">全部已有標籤圖</button>
            <button type="button" class="seg-btn ${scopeMode === 'selected' ? 'active' : ''}" data-rs-scope="selected" style="flex:1">指定標籤</button>
          </div>
        </div>

        <div id="rs-tags-wrap" class="field ${scopeMode === 'selected' ? '' : 'hidden'}">
          <label class="field-label">點選要補辨識的標籤（可多選，例：先前手動單特徵分類的標籤）</label>
          ${selectableTags.length === 0
            ? `<div class="form-hint">目前沒有包含圖片的普通標籤</div>`
            : `
              <div class="tag-chip-grid rs-tag-grid" id="rs-tag-grid">
                ${selectableTags.map((t) => `
                  <button type="button" class="tag-chip ${selectedIds.has(t.id) ? 'active' : ''}" data-rs-tid="${escapeHtml(t.id)}">
                    <span>${escapeHtml(t.name)}</span>
                    <span class="tag-chip-count">${t.count}</span>
                  </button>
                `).join('')}
              </div>
            `
          }
        </div>

        <div class="field">
          <label class="field-label">2. 篩選既有特徵標籤數量</label>
          <div class="seg-group" style="width:100%">
            <button type="button" class="seg-btn ${maxExistingTags === 0 ? 'active' : ''}" data-rs-max="0" style="flex:1">不限數量</button>
            <button type="button" class="seg-btn ${maxExistingTags === 1 ? 'active' : ''}" data-rs-max="1" style="flex:1">僅單特徵（1 標）</button>
            <button type="button" class="seg-btn ${maxExistingTags === 2 ? 'active' : ''}" data-rs-max="2" style="flex:1">最多 2 標</button>
          </div>
        </div>

        <div class="rs-checks">
          <label class="ts-switch">
            <input type="checkbox" id="rs-inc-reviewed" ${includeReviewed ? 'checked' : ''}>
            <span>包含已人工整理／審核過的圖（絕不刪除你手動貼的標籤）</span>
          </label>
          <label class="ts-switch">
            <input type="checkbox" id="rs-refresh-cap" ${refreshCaption ? 'checked' : ''}>
            <span>強制重看原圖（不勾則優先沿用已有觀察卡，速度快數倍）</span>
          </label>
        </div>

        <div id="rs-preview-box" class="rs-preview-box">計算符合件數中…</div>
      </div>

      <div class="sheet-footer rs-footer">
        <button type="button" class="btn btn-ghost btn-sm" ${closeAttr}>取消</button>
        <button type="button" class="btn btn-primary btn-sm" id="rs-start-btn" disabled>${icon('sparkle')}<span>開始補標辨識</span></button>
      </div>
    </div>
  `;

  if (useSubmodal) openSubmodal(html);
  else openModal('ai-rescan', html);

  const root = useSubmodal ? dom.submodalRoot : dom.modalRoot;
  const previewBox = root.querySelector('#rs-preview-box');
  const startBtn = root.querySelector('#rs-start-btn');

  async function refreshPreview() {
    const seq = ++previewSeq;
    if (scopeMode === 'selected' && selectedIds.size === 0) {
      lastEligible = 0;
      if (previewBox) previewBox.textContent = '請先在上方至少點選 1 個標籤。';
      if (startBtn) startBtn.disabled = true;
      return;
    }
    if (previewBox) previewBox.textContent = '計算符合件數中…';
    try {
      const res = await api.previewTaggedRescan({
        tag_ids: scopeMode === 'selected' ? [...selectedIds] : [],
        max_existing_tags: maxExistingTags,
        include_reviewed: includeReviewed,
      });
      if (seq !== previewSeq || !previewBox?.isConnected) return;
      lastEligible = Number(res.eligible_count || 0);
      const skipCnt = Number(res.excluded_skip_count || 0);
      if (lastEligible > 0) {
        previewBox.innerHTML = `將補標辨識 <strong>${lastEligible}</strong> 張靜態圖${skipCnt > 0 ? `（已自動略過 <strong>${skipCnt}</strong> 張「AI免辨識」）` : ''}；既有手動標籤與否決紀錄都會完整保留。`;
      } else {
        previewBox.innerHTML = `目前條件下沒有可補標辨識的靜態圖${skipCnt > 0 ? `（其中 ${skipCnt} 張因掛「AI免辨識」已略過）` : ''}。`;
      }
      if (startBtn) startBtn.disabled = lastEligible <= 0 || Boolean(state.aiStatus?.running);
    } catch (err) {
      if (seq !== previewSeq) return;
      if (previewBox) previewBox.textContent = err.detail || '無法計算符合件數';
      if (startBtn) startBtn.disabled = true;
    }
  }

  root.querySelectorAll('[data-rs-scope]').forEach((btn) => {
    btn.addEventListener('click', () => {
      scopeMode = btn.dataset.rsScope || 'all';
      root.querySelectorAll('[data-rs-scope]').forEach((b) => b.classList.toggle('active', b.dataset.rsScope === scopeMode));
      root.querySelector('#rs-tags-wrap')?.classList.toggle('hidden', scopeMode !== 'selected');
      refreshPreview();
    });
  });

  root.querySelectorAll('[data-rs-tid]').forEach((chip) => {
    chip.addEventListener('click', () => {
      const tid = chip.dataset.rsTid;
      if (!tid) return;
      if (selectedIds.has(tid)) selectedIds.delete(tid);
      else selectedIds.add(tid);
      chip.classList.toggle('active', selectedIds.has(tid));
      refreshPreview();
    });
  });

  root.querySelectorAll('[data-rs-max]').forEach((btn) => {
    btn.addEventListener('click', () => {
      maxExistingTags = Number(btn.dataset.rsMax || 0);
      root.querySelectorAll('[data-rs-max]').forEach((b) => b.classList.toggle('active', Number(b.dataset.rsMax || 0) === maxExistingTags));
      refreshPreview();
    });
  });

  root.querySelector('#rs-inc-reviewed')?.addEventListener('change', (e) => {
    includeReviewed = Boolean(e.target.checked);
    refreshPreview();
  });

  root.querySelector('#rs-refresh-cap')?.addEventListener('change', (e) => {
    refreshCaption = Boolean(e.target.checked);
  });

  startBtn?.addEventListener('click', async () => {
    if (lastEligible <= 0) return;
    startBtn.disabled = true;
    try {
      await api.runAiJob({
        mode: 'tagged',
        tag_ids: scopeMode === 'selected' ? [...selectedIds] : [],
        max_existing_tags: maxExistingTags,
        include_reviewed: includeReviewed,
        refresh_caption: refreshCaption,
      });
      if (useSubmodal) closeSubmodal();
      else closeModal();
      toast(`已啟動已標籤項目 AI 補標辨識（共 ${lastEligible} 張，既有手動標籤會完整保留）`);
      events.emit('ai:poll-now');
    } catch (err) {
      toast(err.detail || '無法啟動補標辨識', true);
      if (startBtn.isConnected) startBtn.disabled = false;
    }
  });

  refreshPreview();
}
