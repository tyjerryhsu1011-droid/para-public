// 單圖 WD 詞條檢視浮層：顯示單張圖片的所有提取詞條並直接加減規則

import { api, escapeHtml } from '../../api.js';
import { observeThumbImages } from '../../core/thumb_cache.js';
import { ICONS } from '../../ui/icons.js';
import { formatFeatTitle, renderFeatLabel } from './wd_rule_preview.js';

export function createWdInspector({
  inspEl,
  getRule,
  onSetFeatureRole,
  onRemoveFromTag = null,
  onIgnoreTag = null,
  isUnmounted,
}) {
  let inspected = null; // { mediaId, thumbUrl, loading, data, error, canRemoveTag, tagName, showIgnored }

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

    const allTags = Array.isArray(inspected.data?.tags) ? inspected.data.tags : [];
    const hiddenCount = allTags.filter((item) => item.ignored && !mustSet.has(item.tag) && !anySet.has(item.tag) && !notSet.has(item.tag)).length;
    const visibleTags = inspected.showIgnored
      ? allTags
      : allTags.filter((item) => !item.ignored || mustSet.has(item.tag) || anySet.has(item.tag) || notSet.has(item.tag));
    const canIgnore = typeof onIgnoreTag === 'function';

    inspEl.classList.remove('hidden');
    inspEl.innerHTML = `
      <div class="wd-insp-card">
        <div class="wd-insp-head">
          <div class="wd-insp-title-row">
            <img class="wd-insp-thumb" data-private="1" data-src="${escapeHtml(inspected.thumbUrl)}" alt="">
            <div>
              <strong>單圖詞條</strong>
              <div class="wd-card-sub">點選調整規則${inspected.data?.engine ? ` · ${inspected.data.engine === 'camie_v2' ? 'Camie v2' : 'WD-Eva02 v3'}` : ''}${hiddenCount > 0 ? ` · 已濾 ${hiddenCount} 噪` : ''}</div>
            </div>
          </div>
          <div class="wd-insp-head-acts">
            ${hiddenCount > 0 ? `<button type="button" class="wd-ptab-btn ${inspected.showIgnored ? 'active' : ''}" data-wd-insp-toggle-ig>${inspected.showIgnored ? '隱藏噪音' : `顯示全部 (${hiddenCount})`}</button>` : ''}
            ${inspected.canRemoveTag && typeof onRemoveFromTag === 'function' ? `
              <button type="button" class="btn btn-danger-mini" data-wd-insp-remove title="從這張圖移除此標籤（不刪原圖）">移出「${escapeHtml(inspected.tagName || '此標')}」</button>
            ` : ''}
            <button type="button" class="icon-btn" data-wd-insp-close aria-label="關閉">${ICONS.close}</button>
          </div>
        </div>
        <div class="wd-insp-body">
          ${inspected.loading ? '<div class="wd-empty-box">讀取中…</div>'
            : inspected.error ? `<div class="form-error">${escapeHtml(inspected.error)}</div>`
              : visibleTags.length === 0 ? '<div class="wd-empty-box">無可顯示詞條（可點右上「顯示全部」）</div>'
                : visibleTags.map((item) => {
                    const t = item.tag;
                    const role = mustSet.has(t) ? 'must' : (anySet.has(t) ? 'any' : (notSet.has(t) ? 'not' : ''));
                    return `
                      <div class="wd-insp-row${item.ignored ? ' is-ignored' : ''}">
                        <div class="wd-insp-tag">${renderFeatLabel(t, { showEn: true })} <span class="wd-feat-score">${Number(item.score || 0).toFixed(2)}</span></div>
                        <div class="wd-role-grp">
                          <button type="button" class="wd-role-btn ${role === 'must' ? 'is-must' : ''}" data-wd-ir="must" data-wd-it="${escapeHtml(t)}">必備</button>
                          <button type="button" class="wd-role-btn ${role === 'any' ? 'is-any' : ''}" data-wd-ir="any" data-wd-it="${escapeHtml(t)}">任一</button>
                          <button type="button" class="wd-role-btn ${role === 'not' ? 'is-not' : ''}" data-wd-ir="not" data-wd-it="${escapeHtml(t)}">排除</button>
                          ${canIgnore && !role && !item.ignored ? `<button type="button" class="wd-ignore-btn" data-wd-insp-ig="${escapeHtml(t)}" aria-label="全域屏蔽" title="全域屏蔽「${escapeHtml(formatFeatTitle(t))}」">⊘</button>` : ''}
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
    inspEl.querySelector('[data-wd-insp-toggle-ig]')?.addEventListener('click', () => {
      if (!inspected) return;
      inspected.showIgnored = !inspected.showIgnored;
      render();
    });
    inspEl.querySelector('[data-wd-insp-remove]')?.addEventListener('click', async (e) => {
      const btn = e.currentTarget;
      const mid = inspected?.mediaId;
      if (!mid || typeof onRemoveFromTag !== 'function') return;
      btn.disabled = true;
      const removed = await onRemoveFromTag(mid, btn);
      if (removed) close();
      else if (btn.isConnected) btn.disabled = false;
    });
    inspEl.querySelectorAll('[data-wd-ir]').forEach((btn) => {
      btn.addEventListener('click', () => onSetFeatureRole(btn.dataset.wdIt, btn.dataset.wdIr));
    });
    inspEl.querySelectorAll('[data-wd-insp-ig]').forEach((btn) => {
      btn.addEventListener('click', async (e) => {
        e.stopPropagation();
        const tag = btn.dataset.wdInspIg;
        if (!tag || typeof onIgnoreTag !== 'function') return;
        btn.disabled = true;
        const ok = await onIgnoreTag(tag);
        if (ok && inspected?.data?.tags) {
          const hit = inspected.data.tags.find((x) => x.tag === tag);
          if (hit) hit.ignored = true;
          render();
        } else if (btn.isConnected) {
          btn.disabled = false;
        }
      });
    });
  }

  async function open(mediaId, thumbUrl, { canRemoveTag = false, tagName = '' } = {}) {
    inspected = { mediaId, thumbUrl, loading: true, data: null, error: null, canRemoveTag, tagName, showIgnored: false };
    render();
    try {
      const data = await api.getMediaWdTags(mediaId);
      if (isUnmounted?.() || !inspected || inspected.mediaId !== mediaId) return;
      inspected = { mediaId, thumbUrl, loading: false, data, error: null, canRemoveTag, tagName, showIgnored: false };
      render();
    } catch (err) {
      if (isUnmounted?.() || !inspected || inspected.mediaId !== mediaId) return;
      inspected = { mediaId, thumbUrl, loading: false, data: null, error: err.detail || '讀取失敗', canRemoveTag, tagName, showIgnored: false };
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
