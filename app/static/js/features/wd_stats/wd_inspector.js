// 單圖 WD 詞條檢視浮層：顯示單張圖片的所有提取詞條並直接加減規則

import { api, escapeHtml } from '../../api.js';
import { observeThumbImages } from '../../core/thumb_cache.js';
import { ICONS } from '../../ui/icons.js';
import { renderFeatLabel } from './wd_rule_preview.js';

export function createWdInspector({
  inspEl,
  getRule,
  onSetFeatureRole,
  isUnmounted,
}) {
  let inspected = null; // { mediaId, thumbUrl, loading, data, error }

  function render() {
    if (!inspEl) return;
    if (!inspected) {
      inspEl.classList.add('hidden');
      inspEl.innerHTML = '';
      return;
    }
    const rule = getRule();
    const mustSet = new Set(rule.must);
    const anySet = new Set(rule.any);
    const notSet = new Set(rule.not);

    inspEl.classList.remove('hidden');
    inspEl.innerHTML = `
      <div class="wd-insp-card">
        <div class="wd-insp-head">
          <div class="wd-insp-title-row">
            <img class="wd-insp-thumb" data-private="1" data-src="${escapeHtml(inspected.thumbUrl)}" alt="">
            <div>
              <strong>單圖詞條</strong>
              <div class="wd-card-sub">點選調整規則</div>
            </div>
          </div>
          <button type="button" class="icon-btn" data-wd-insp-close aria-label="關閉">${ICONS.close}</button>
        </div>
        <div class="wd-insp-body">
          ${inspected.loading ? '<div class="wd-empty-box">讀取中…</div>'
            : inspected.error ? `<div class="form-error">${escapeHtml(inspected.error)}</div>`
              : (inspected.data?.tags || []).length === 0 ? '<div class="wd-empty-box">尚未萃取詞條</div>'
                : (inspected.data.tags || []).map((item) => {
                    const t = item.tag;
                    const role = mustSet.has(t) ? 'must' : (anySet.has(t) ? 'any' : (notSet.has(t) ? 'not' : ''));
                    return `
                      <div class="wd-insp-row">
                        <div class="wd-insp-tag">${renderFeatLabel(t)} <span class="wd-feat-score">${Number(item.score || 0).toFixed(2)}</span></div>
                        <div class="wd-role-grp">
                          <button type="button" class="wd-role-btn ${role === 'must' ? 'is-must' : ''}" data-wd-ir="must" data-wd-it="${escapeHtml(t)}">必備</button>
                          <button type="button" class="wd-role-btn ${role === 'any' ? 'is-any' : ''}" data-wd-ir="any" data-wd-it="${escapeHtml(t)}">任一</button>
                          <button type="button" class="wd-role-btn ${role === 'not' ? 'is-not' : ''}" data-wd-ir="not" data-wd-it="${escapeHtml(t)}">排除</button>
                        </div>
                      </div>
                    `;
                  }).join('')}
        </div>
      </div>
    `;
    observeThumbImages(inspEl);
    inspEl.onclick = (e) => {
      if (e.target === inspEl) close();
    };
    inspEl.querySelector('[data-wd-insp-close]')?.addEventListener('click', close);
    inspEl.querySelectorAll('[data-wd-ir]').forEach((btn) => {
      btn.addEventListener('click', () => onSetFeatureRole(btn.dataset.wdIt, btn.dataset.wdIr));
    });
  }

  async function open(mediaId, thumbUrl) {
    inspected = { mediaId, thumbUrl, loading: true, data: null, error: null };
    render();
    try {
      const data = await api.getMediaWdTags(mediaId);
      if (isUnmounted?.() || !inspected || inspected.mediaId !== mediaId) return;
      inspected = { mediaId, thumbUrl, loading: false, data, error: null };
      render();
    } catch (err) {
      if (isUnmounted?.() || !inspected || inspected.mediaId !== mediaId) return;
      inspected = { mediaId, thumbUrl, loading: false, data: null, error: err.detail || '讀取失敗' };
      render();
    }
  }

  function close() {
    if (!inspected) return;
    inspected = null;
    if (inspEl) {
      inspEl.classList.add('hidden');
      inspEl.innerHTML = '';
    }
  }

  return {
    open,
    close,
    renderIfOpen() {
      if (inspected) render();
    },
  };
}
