// 標籤邏輯門即時縮圖預覽與獨立套用元件（共用：草稿預覽、單條試算套用、全庫檢查套用）

import { escapeHtml } from '../../api.js';
import { observeThumbImages } from '../../core/thumb_cache.js';
import { icon } from '../../ui/icons.js';

export function renderLogicPreviewBox(container, {
  title = '影響預覽',
  idleText = '',
  loading = false,
  error = '',
  data = null,
  activeTab = 'auto', // 'auto' | 'added' | 'removed' | 'collapsed'
  onChangeTab,
  onInspectMedia,
  onApply = null,
  applyLabel = '',
  onClose = null,
  compact = false,
} = {}) {
  if (!container) return;

  if (!loading && !error && !data) {
    if (idleText) {
      container.innerHTML = `<div class="lg-pv-box${compact ? ' is-compact' : ''}"><div class="lg-pv-idle">${escapeHtml(idleText)}</div></div>`;
    } else {
      container.innerHTML = '';
    }
    return;
  }

  if (loading && !data) {
    container.innerHTML = `
      <div class="lg-pv-box${compact ? ' is-compact' : ''}">
        <div class="lg-pv-head">
          <strong class="lg-pv-title">${escapeHtml(title)}</strong>
          <span class="lg-pv-status">試算中…</span>
        </div>
      </div>
    `;
    return;
  }

  if (error) {
    container.innerHTML = `
      <div class="lg-pv-box is-err${compact ? ' is-compact' : ''}">
        <div class="lg-pv-head">
          <strong class="lg-pv-title">${escapeHtml(title)}</strong>
          ${onClose ? `<button type="button" class="btn btn-ghost btn-sm" id="lg-preview-close">關閉</button>` : ''}
        </div>
        <div class="lg-pv-err">${escapeHtml(error)}</div>
      </div>
    `;
    container.querySelector('#lg-preview-close')?.addEventListener('click', () => onClose?.());
    return;
  }

  const affected = Number(data?.affected_media || 0);
  const totalAdded = Number(data?.total_added || 0);
  const totalRemoved = Number(data?.total_removed || 0);
  const addedCnt = Number(data?.added_media_count || 0);
  const removedCnt = Number(data?.removed_media_count || 0);
  const addedSamples = Array.isArray(data?.added_samples) ? data.added_samples : [];
  const removedSamples = Array.isArray(data?.removed_samples) ? data.removed_samples : [];

  let tab = activeTab;
  if (tab === 'auto') {
    if (addedCnt > 0) tab = 'added';
    else if (removedCnt > 0) tab = 'removed';
    else tab = 'collapsed';
  }
  if (tab === 'added' && addedCnt === 0 && removedCnt > 0) tab = 'removed';
  if (tab === 'removed' && removedCnt === 0 && addedCnt > 0) tab = 'added';

  const shownSamples = tab === 'added' ? addedSamples : (tab === 'removed' ? removedSamples : []);
  const shownTotal = tab === 'added' ? addedCnt : (tab === 'removed' ? removedCnt : 0);

  container.innerHTML = `
    <div class="lg-pv-box${compact ? ' is-compact' : ''}${affected === 0 ? ' is-clean' : ''}">
      <div class="lg-pv-head">
        <div class="lg-pv-summary">
          <strong class="lg-pv-title">${escapeHtml(title)}</strong>
          ${loading ? `<span class="lg-pv-status">更新中…</span>` : ''}
          ${affected === 0
            ? `<span class="lg-pv-clean">全庫無變動（皆已符合）</span>`
            : `<span class="lg-pv-counts">影響 <b>${affected}</b> 張（<span class="is-add">+${totalAdded}</span> / <span class="is-rem">−${totalRemoved}</span>）</span>`}
        </div>
        <div class="lg-pv-head-acts">
          ${affected > 0 ? `
            <div class="wd-ptabs">
              ${addedCnt > 0 ? `<button type="button" class="wd-ptab-btn ${tab === 'added' ? 'active' : ''}" data-lg-pv-tab="added">將補標 ${addedCnt}</button>` : ''}
              ${removedCnt > 0 ? `<button type="button" class="wd-ptab-btn ${tab === 'removed' ? 'active' : ''}" data-lg-pv-tab="removed">將移標 ${removedCnt}</button>` : ''}
              <button type="button" class="wd-ptab-btn ${tab === 'collapsed' ? 'active' : ''}" data-lg-pv-tab="collapsed">${tab === 'collapsed' ? '已收起' : '收起'}</button>
            </div>
          ` : ''}
          ${onClose ? `<button type="button" class="btn btn-ghost btn-sm" id="lg-preview-close">關閉</button>` : ''}
        </div>
      </div>

      ${affected > 0 && tab !== 'collapsed' ? `
        <div class="lg-pv-hint">點縮圖檢視該圖 Camie/WD 詞條，防誤判誤殺${shownTotal > shownSamples.length ? `（顯示前 ${shownSamples.length} / ${shownTotal} 張）` : ''}</div>
        <div class="lg-pv-thumbs">
          ${shownSamples.map((s) => {
            const addText = (s.added_names || []).length ? `+${s.added_names.join('、')}` : '';
            const remText = (s.removed_names || []).length ? `−${s.removed_names.join('、')}` : '';
            const badgeText = tab === 'removed' ? (remText || addText) : (addText || remText);
            const badgeCls = tab === 'removed' ? 'is-rem' : 'is-add';
            return `
              <button
                type="button"
                class="lg-pv-thumb-btn"
                data-lg-inspect-mid="${escapeHtml(s.media_id)}"
                data-lg-inspect-url="${escapeHtml(s.thumb_url)}"
                title="${escapeHtml([addText, remText].filter(Boolean).join(' '))}"
              >
                <img class="lg-pv-thumb" data-private="1" data-src="${escapeHtml(s.thumb_url)}" alt="">
                ${badgeText ? `<span class="lg-pv-badge ${badgeCls}">${escapeHtml(badgeText)}</span>` : ''}
              </button>
            `;
          }).join('')}
        </div>
      ` : ''}

      ${affected > 0 && typeof onApply === 'function' ? `
        <div class="lg-pv-apply-row">
          <button type="button" class="btn btn-primary btn-sm btn-block" id="lg-apply-now">
            ${icon('bolt', 'is-sm')}<span>${escapeHtml(applyLabel || `立即套用（${affected} 張）`)}</span>
          </button>
        </div>
      ` : ''}
    </div>
  `;

  observeThumbImages(container);

  container.querySelectorAll('[data-lg-pv-tab]').forEach((btn) => {
    btn.addEventListener('click', () => {
      onChangeTab?.(btn.dataset.lgPvTab);
    });
  });

  container.querySelectorAll('[data-lg-inspect-mid]').forEach((btn) => {
    btn.addEventListener('click', () => {
      onInspectMedia?.(btn.dataset.lgInspectMid, btn.dataset.lgInspectUrl);
    });
  });

  container.querySelector('#lg-preview-close')?.addEventListener('click', () => onClose?.());
  container.querySelector('#lg-apply-now')?.addEventListener('click', () => onApply?.());
}
