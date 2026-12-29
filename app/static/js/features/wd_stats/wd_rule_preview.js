// WD 規則資料正規化、規則卡片、命中試算預覽與特徵詞條清單渲染

import { escapeHtml } from '../../api.js';
import { observeThumbImages } from '../../core/thumb_cache.js';
import { icon } from '../../ui/icons.js';

export const SCORE_PRESETS = [0.25, 0.35, 0.5];

export function cloneRule(raw) {
  const src = raw && typeof raw === 'object' ? raw : {};
  return {
    must: Array.isArray(src.must) ? [...src.must] : [],
    any: Array.isArray(src.any) ? [...src.any] : [],
    not: Array.isArray(src.not) ? [...src.not] : [],
    min_score: Number.isFinite(Number(src.min_score)) ? Number(src.min_score) : 0.35,
    enabled: src.enabled !== false,
  };
}

export function isRuleActive(rule) {
  return Boolean(rule && rule.enabled !== false && ((rule.must?.length || 0) > 0 || (rule.any?.length || 0) > 0));
}

export function rulesEqual(a, b) {
  const ra = cloneRule(a);
  const rb = cloneRule(b);
  const eqArr = (x, y) => x.length === y.length && x.every((v, i) => v === y[i]);
  return (
    Math.abs(ra.min_score - rb.min_score) < 0.005
    && ra.enabled === rb.enabled
    && eqArr(ra.must, rb.must)
    && eqArr(ra.any, rb.any)
    && eqArr(ra.not, rb.not)
  );
}

export function formatWdRuleCompact(rule) {
  if (!isRuleActive(rule)) return '';
  const parts = [];
  if (rule.must?.length) parts.push(`${rule.must.length}必`);
  if (rule.any?.length) parts.push(`${rule.any.length}任`);
  if (rule.not?.length) parts.push(`${rule.not.length}排`);
  return parts.join(' ');
}

export function renderFeatLabel(rawTag) {
  const s = String(rawTag || '');
  if (s.startsWith('char:')) {
    return `<span class="wd-prefix is-char">角色</span><span>${escapeHtml(s.slice(5))}</span>`;
  }
  if (s.startsWith('rating:')) {
    return `<span class="wd-prefix is-rating">分級</span><span>${escapeHtml(s.slice(7))}</span>`;
  }
  return `<span>${escapeHtml(s)}</span>`;
}

export function pctText(rate) {
  return `${Math.round(Number(rate || 0) * 100)}%`;
}

export function renderWdRuleCard({
  card,
  curTag,
  rule,
  dirty,
  statsData,
  curStatus,
  onRemoveRole,
  onSetMinScore,
  onClear,
  onSave,
  onApplyOne,
}) {
  if (!card) return;
  const hasAnyTerm = rule.must.length > 0 || rule.any.length > 0 || rule.not.length > 0;
  const active = isRuleActive(rule);
  const coverage = statsData
    ? `已掃 ${statsData.tag_scanned_images}/${statsData.tag_total_images} 張`
    : `共 ${curTag.count || 0} 項`;

  const chipGroup = (items, kind, label) => {
    if (!items.length) return '';
    return `
      <div class="wd-rule-row">
        <span class="wd-rule-lbl is-${kind}">${label}</span>
        <div class="wd-chip-wrap">
          ${items.map((w) => `
            <button type="button" class="wd-rule-chip is-${kind}" data-wd-rm-role="${kind}" data-wd-rm-tag="${escapeHtml(w)}" title="移除">
              ${renderFeatLabel(w)}<span class="wd-chip-x">×</span>
            </button>
          `).join('')}
        </div>
      </div>
    `;
  };

  card.innerHTML = `
    <div class="wd-card-head">
      <div class="wd-card-title-row">
        ${dirty ? '<span class="wd-tag-pill is-dirty">未儲存</span>' : (active ? '<span class="wd-tag-pill is-rule">已生效</span>' : '<span class="wd-tag-pill">未設規則</span>')}
        <span class="wd-card-sub">${coverage}</span>
      </div>
      ${hasAnyTerm ? `<button type="button" class="btn btn-ghost btn-sm" data-wd-clear>清空</button>` : ''}
    </div>

    <div class="wd-rule-chips-box">
      ${hasAnyTerm ? `
        ${chipGroup(rule.must, 'must', '必備')}
        ${chipGroup(rule.any, 'any', '任一')}
        ${chipGroup(rule.not, 'not', '排除')}
      ` : `<div class="wd-rule-empty">從下方勾選必備、任一或排除詞條</div>`}
    </div>

    <div class="wd-rule-foot">
      <div class="wd-thr-group">
        <span class="wd-thr-lbl">門檻</span>
        ${SCORE_PRESETS.map((v) => `
          <button type="button" class="wd-thr-btn ${Math.abs(rule.min_score - v) < 0.01 ? 'active' : ''}" data-wd-thr="${v}">${v.toFixed(2)}</button>
        `).join('')}
      </div>
      <div class="wd-rule-actions">
        <button type="button" class="btn btn-secondary btn-sm" data-wd-apply-one ${active && (curStatus?.scanned_images || 0) > 0 ? '' : 'disabled'}>
          ${icon('bolt')}<span>補標</span>
        </button>
        <button type="button" class="btn btn-primary btn-sm" data-wd-save>
          ${icon('save')}<span>${dirty ? '儲存規則' : '已儲存'}</span>
        </button>
      </div>
    </div>
  `;

  card.querySelectorAll('[data-wd-rm-tag]').forEach((btn) => {
    btn.addEventListener('click', () => onRemoveRole(btn.dataset.wdRmTag, btn.dataset.wdRmRole));
  });
  card.querySelectorAll('[data-wd-thr]').forEach((btn) => {
    btn.addEventListener('click', () => onSetMinScore(Number(btn.dataset.wdThr)));
  });
  card.querySelector('[data-wd-clear]')?.addEventListener('click', onClear);
  card.querySelector('[data-wd-save]')?.addEventListener('click', (e) => onSave(e.currentTarget));
  card.querySelector('[data-wd-apply-one]')?.addEventListener('click', (e) => onApplyOne(e.currentTarget));
}

export function renderWdPreviewBox({
  box,
  rule,
  previewData,
  previewTab,
  onChangeTab,
  onQuickNot,
  onInspectMedia,
}) {
  if (!box) return;
  if (!isRuleActive(rule)) {
    box.innerHTML = `<div class="wd-preview-idle">勾選必備或任一詞條預覽命中</div>`;
    return;
  }
  if (!previewData) {
    box.innerHTML = `<div class="wd-preview-idle">試算中…</div>`;
    return;
  }

  const recallPct = pctText(previewData.in_tag_recall);
  const inM = previewData.in_tag_matched || 0;
  const inT = previewData.in_tag_total || 0;
  const newCnt = previewData.new_match_count || 0;
  const missedCnt = Math.max(0, inT - inM);
  const missedList = previewData.missed_samples || [];
  const newList = previewData.new_match_samples || [];
  const hints = previewData.exclude_hints || [];
  const activeSamples = previewTab === 'new' ? newList : (previewTab === 'missed' ? missedList : []);

  box.innerHTML = `
    <div class="wd-preview-top">
      <div class="wd-metrics">
        <span class="wd-metric-item">
          <span class="wd-metric-lbl">召回</span>
          <strong class="wd-metric-val ${previewData.in_tag_recall >= 0.75 ? 'is-ok' : 'is-warn'}">${inM}/${inT} (${recallPct})</strong>
        </span>
        <span class="wd-metric-item">
          <span class="wd-metric-lbl">新命中</span>
          <strong class="wd-metric-val is-ai">+${newCnt}</strong>
        </span>
      </div>
      <div class="wd-ptabs">
        <button type="button" class="wd-ptab-btn ${previewTab === 'new' ? 'active' : ''}" data-wd-ptab="new">新命中 ${newCnt}</button>
        <button type="button" class="wd-ptab-btn ${previewTab === 'missed' ? 'active' : ''}" data-wd-ptab="missed">漏掉 ${missedCnt}</button>
        <button type="button" class="wd-ptab-btn ${previewTab === 'hide' ? 'active' : ''}" data-wd-ptab="hide">收起</button>
      </div>
    </div>

    ${hints.length > 0 ? `
      <div class="wd-hints-row">
        <span class="wd-hints-lbl">誤判排除</span>
        <div class="wd-hints-strip">
          ${hints.slice(0, 8).map((h) => `
            <button type="button" class="wd-hint-chip" data-wd-quick-not="${escapeHtml(h.tag)}" title="新命中 ${pctText(h.new_rate)} / 本標 ${pctText(h.in_rate)}">
              − ${escapeHtml(h.tag)} ${pctText(h.new_rate)}
            </button>
          `).join('')}
        </div>
      </div>
    ` : ''}

    ${previewTab !== 'hide' ? (
      activeSamples.length === 0
        ? `<div class="wd-preview-empty">${previewTab === 'new' ? '無新命中圖片' : '已全部命中'}</div>`
        : `
          <div class="wd-thumb-strip">
            ${activeSamples.map((s) => `
              <button type="button" class="wd-thumb-card" data-wd-inspect="${escapeHtml(s.media_id)}" data-wd-thumb="${escapeHtml(s.thumb_url)}" title="檢視單圖詞條">
                <img data-private="1" data-src="${escapeHtml(s.thumb_url)}" alt="" decoding="async">
                ${s.confidence ? `<span class="wd-thumb-conf">${Math.round(s.confidence * 100)}%</span>` : ''}
              </button>
            `).join('')}
          </div>
        `
    ) : ''}
  `;

  observeThumbImages(box);

  box.querySelectorAll('[data-wd-ptab]').forEach((btn) => {
    btn.addEventListener('click', () => onChangeTab(btn.dataset.wdPtab));
  });
  box.querySelectorAll('[data-wd-quick-not]').forEach((btn) => {
    btn.addEventListener('click', () => onQuickNot(btn.dataset.wdQuickNot));
  });
  box.querySelectorAll('[data-wd-inspect]').forEach((btn) => {
    btn.addEventListener('click', () => onInspectMedia(btn.dataset.wdInspect, btn.dataset.wdThumb));
  });
}

export function renderWdFeatureList({
  listEl,
  curStatus,
  statsData,
  rule,
  searchQuery,
  sortMode,
  onlySelected,
  onSetRole,
}) {
  if (!listEl) return;
  if (curStatus && Number(curStatus.scanned_images || 0) === 0) {
    listEl.innerHTML = `<div class="wd-empty-box">尚未萃取 WD 詞條</div>`;
    return;
  }
  if (!statsData) {
    listEl.innerHTML = `<div class="wd-empty-box">統計載入中…</div>`;
    return;
  }

  const mustSet = new Set(rule.must);
  const anySet = new Set(rule.any);
  const notSet = new Set(rule.not);
  const roleOf = (t) => (mustSet.has(t) ? 'must' : (anySet.has(t) ? 'any' : (notSet.has(t) ? 'not' : '')));

  const q = searchQuery.trim().toLowerCase();
  const baseFeatures = Array.isArray(statsData.features) ? [...statsData.features] : [];
  const seen = new Set(baseFeatures.map((f) => f.tag));
  for (const extra of [...rule.must, ...rule.any, ...rule.not]) {
    if (!seen.has(extra)) {
      seen.add(extra);
      baseFeatures.push({
        tag: extra,
        in_count: 0,
        in_total: statsData.tag_scanned_images || 0,
        in_rate: 0,
        out_count: 0,
        out_total: statsData.out_scanned_images || 0,
        out_rate: 0,
        diff: 0,
        avg_score: 0,
      });
    }
  }

  const filtered = baseFeatures
    .filter((f) => {
      if (q && !f.tag.toLowerCase().includes(q)) return false;
      if (onlySelected && !roleOf(f.tag)) return false;
      return true;
    })
    .sort((a, b) => {
      if (sortMode === 'in_rate') return (b.in_rate - a.in_rate) || (b.diff - a.diff) || a.tag.localeCompare(b.tag);
      if (sortMode === 'selected') {
        const ra = roleOf(a.tag) ? 0 : 1;
        const rb = roleOf(b.tag) ? 0 : 1;
        return (ra - rb) || (b.diff - a.diff) || a.tag.localeCompare(b.tag);
      }
      return (b.diff - a.diff) || (b.in_rate - a.in_rate) || a.tag.localeCompare(b.tag);
    });

  const manualAddBar = q && !seen.has(q) ? `
    <div class="wd-manual-add">
      <span class="wd-manual-text">加入「<strong>${escapeHtml(q)}</strong>」</span>
      <div class="wd-role-grp">
        <button type="button" class="wd-role-btn" data-wd-fr="must" data-wd-ft="${escapeHtml(q)}">必備</button>
        <button type="button" class="wd-role-btn" data-wd-fr="any" data-wd-ft="${escapeHtml(q)}">任一</button>
        <button type="button" class="wd-role-btn" data-wd-fr="not" data-wd-ft="${escapeHtml(q)}">排除</button>
      </div>
    </div>
  ` : '';

  if (statsData.tag_scanned_images === 0 && filtered.length === 0) {
    listEl.innerHTML = `${manualAddBar}<div class="wd-empty-box">此標籤尚無已萃取圖片</div>`;
  } else if (filtered.length === 0) {
    listEl.innerHTML = `${manualAddBar}<div class="wd-empty-box">無符合詞條</div>`;
  } else {
    listEl.innerHTML = manualAddBar + filtered.map((f) => {
      const role = roleOf(f.tag);
      const inPct = Math.round((f.in_rate || 0) * 100);
      const outPct = Math.round((f.out_rate || 0) * 100);
      const diffPct = Math.round((f.diff || 0) * 100);
      const diffCls = diffPct >= 25 ? 'is-hi' : (diffPct < 0 ? 'is-neg' : '');
      return `
        <div class="wd-feat-row ${role ? `is-role-${role}` : ''}">
          <div class="wd-feat-info">
            <div class="wd-feat-top">
              <span class="wd-feat-name">${renderFeatLabel(f.tag)}</span>
              <span class="wd-feat-diff ${diffCls}">${diffPct >= 0 ? '+' : ''}${diffPct}%</span>
              ${f.avg_score > 0 ? `<span class="wd-feat-score">${Number(f.avg_score).toFixed(2)}</span>` : ''}
            </div>
            <div class="wd-bars">
              <div class="wd-bar-line">
                <span class="wd-bar-lbl">本標</span>
                <div class="wd-bar-track"><div class="wd-bar-fill is-in" style="width:${inPct}%"></div></div>
                <span class="wd-bar-num">${inPct}% <small>${f.in_count}/${f.in_total}</small></span>
              </div>
              <div class="wd-bar-line">
                <span class="wd-bar-lbl">庫外</span>
                <div class="wd-bar-track"><div class="wd-bar-fill is-out" style="width:${outPct}%"></div></div>
                <span class="wd-bar-num">${outPct}%</span>
              </div>
            </div>
          </div>
          <div class="wd-role-grp">
            <button type="button" class="wd-role-btn ${role === 'must' ? 'is-must' : ''}" data-wd-fr="must" data-wd-ft="${escapeHtml(f.tag)}">必備</button>
            <button type="button" class="wd-role-btn ${role === 'any' ? 'is-any' : ''}" data-wd-fr="any" data-wd-ft="${escapeHtml(f.tag)}">任一</button>
            <button type="button" class="wd-role-btn ${role === 'not' ? 'is-not' : ''}" data-wd-fr="not" data-wd-ft="${escapeHtml(f.tag)}">排除</button>
          </div>
        </div>
      `;
    }).join('');
  }

  listEl.querySelectorAll('[data-wd-fr]').forEach((btn) => {
    btn.addEventListener('click', () => onSetRole(btn.dataset.wdFt, btn.dataset.wdFr));
  });
}
