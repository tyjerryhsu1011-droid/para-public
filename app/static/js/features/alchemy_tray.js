// 詞條控制列：單列詞條開關、隨機3、清空、篇幅循環與詞條池

import { escapeHtml } from '../api.js';

export const ALCHEMY_LENGTHS = [
  { key: 'short', label: '精簡' },
  { key: 'medium', label: '標準' },
  { key: 'long', label: '詳細' },
];

export function nextAlchemyLength(curKey) {
  const idx = ALCHEMY_LENGTHS.findIndex((x) => x.key === curKey);
  return ALCHEMY_LENGTHS[(idx + 1 + ALCHEMY_LENGTHS.length) % ALCHEMY_LENGTHS.length];
}

export function shortModelLabel(name) {
  const clean = String(name || '').split('/').pop() || '';
  if (!clean) return '未設定';
  const parts = clean.split(':');
  return parts.length > 1 ? parts[parts.length - 1] : clean;
}

export function isSelectableAlchemyTag(tag) {
  if (!tag || !tag.id || tag.id === '__untagged__') return false;
  if (tag.is_format_tag || tag.ai_skip_media) return false;
  return true;
}

export function hasTagRuleText(tag) {
  return Boolean(
    String(tag?.ai_rule_include || '').trim()
    || String(tag?.ai_prompt || '').trim()
    || String(tag?.ai_rule_notes || '').trim(),
  );
}

export function getSortedAlchemyTags(rawTags) {
  return (Array.isArray(rawTags) ? rawTags : [])
    .filter(isSelectableAlchemyTag)
    .sort((a, b) => {
      const ra = hasTagRuleText(a) ? 0 : 1;
      const rb = hasTagRuleText(b) ? 0 : 1;
      if (ra !== rb) return ra - rb;
      if (Boolean(a.pinned) !== Boolean(b.pinned)) return a.pinned ? -1 : 1;
      return (a.sort_order ?? 9999) - (b.sort_order ?? 9999);
    });
}

export function getSelectedAlchemyTagObjects(rawTags, selectedIds) {
  const all = getSortedAlchemyTags(rawTags);
  const byId = new Map(all.map((t) => [t.id, t]));
  return (selectedIds || []).map((id) => byId.get(id)).filter(Boolean);
}

export function renderAlchemyTrayView({
  tray,
  hostEl,
  sess,
  rawTags,
  icons,
  toast,
  onTrayChanged,
}) {
  if (!tray) return;
  tray.classList.remove('hidden');

  const allTags = getSortedAlchemyTags(rawTags);
  const selectedObjs = getSelectedAlchemyTagObjects(rawTags, sess.selectedTagIds);
  const selSet = new Set(sess.selectedTagIds);
  const q = (sess.tagQuery || '').trim().toLowerCase();
  const filtered = allTags.filter((t) => {
    if (sess.onlyRuledTags && !hasTagRuleText(t)) return false;
    if (!q) return true;
    const hay = `${t.name || ''} ${t.ai_rule_include || ''} ${t.ai_rule_notes || ''}`.toLowerCase();
    return hay.includes(q);
  });
  const curLen = ALCHEMY_LENGTHS.find((x) => x.key === sess.alchemyLength) || ALCHEMY_LENGTHS[1];

  tray.innerHTML = `
    <div class="aic-alchemy-bar">
      <div class="aic-alchemy-bar-left">
        <button type="button" class="aic-tray-toggle-btn ${sess.tagPoolOpen ? 'is-open' : ''}" id="aic-toggle-pool">
          ${icons.tag}
          <span>詞條(${selectedObjs.length})</span>
          ${sess.tagPoolOpen ? icons.chevronUp : icons.chevronDown}
        </button>
        <button type="button" class="aic-mini-pill-btn" id="aic-random-tags">隨機3</button>
        ${selectedObjs.length > 0 ? `<button type="button" class="aic-mini-pill-btn is-muted" id="aic-clear-tags">清空</button>` : ''}
      </div>
      <button type="button" class="aic-mini-pill-btn ${curLen.key !== 'medium' ? 'is-accent' : ''}" id="aic-cycle-len">${escapeHtml(curLen.label)}</button>
    </div>

    ${selectedObjs.length > 0 ? `
      <div class="aic-selected-strip" id="aic-selected-strip">
        ${selectedObjs.map((t) => `
          <button type="button" class="aic-sel-chip" data-rm-tag="${escapeHtml(t.id)}">
            <span>${escapeHtml(t.name)}</span>
            <span class="aic-sel-x" aria-hidden="true">${icons.close}</span>
          </button>
        `).join('')}
      </div>
    ` : ''}

    ${sess.tagPoolOpen ? `
      <div class="aic-tag-pool-wrap">
        <div class="aic-tag-pool-tools">
          <input id="aic-tag-search" class="input aic-tag-search" type="search" value="${escapeHtml(sess.tagQuery)}" placeholder="搜尋詞條">
          <label class="ai-ctx-toggle" style="flex-shrink:0">
            <input type="checkbox" id="aic-only-ruled" ${sess.onlyRuledTags ? 'checked' : ''}>
            <span>有規則</span>
          </label>
        </div>
        <div class="aic-tag-pool" id="aic-tag-pool">
          ${filtered.length === 0
            ? '<div class="form-hint" style="padding:6px 4px">無符合詞條</div>'
            : filtered.map((t) => {
                const picked = selSet.has(t.id);
                const ruled = hasTagRuleText(t);
                return `
                  <button type="button" class="aic-pool-chip ${picked ? 'is-picked' : ''} ${ruled ? 'has-rule' : ''}" data-toggle-tag="${escapeHtml(t.id)}">
                    ${ruled ? '<span class="aic-rule-dot" aria-hidden="true"></span>' : ''}
                    <span>${escapeHtml(t.name)}</span>
                  </button>
                `;
              }).join('')
          }
        </div>
      </div>
    ` : ''}
  `;

  tray.querySelector('#aic-toggle-pool')?.addEventListener('click', () => {
    sess.tagPoolOpen = !sess.tagPoolOpen;
    onTrayChanged?.();
  });

  tray.querySelector('#aic-random-tags')?.addEventListener('click', () => {
    const pool = allTags.filter(hasTagRuleText);
    const src = pool.length >= 3 ? pool : allTags;
    if (src.length === 0) {
      toast('尚無可用詞條', true);
      return;
    }
    const copy = [...src];
    for (let i = copy.length - 1; i > 0; i -= 1) {
      const j = Math.floor(Math.random() * (i + 1));
      [copy[i], copy[j]] = [copy[j], copy[i]];
    }
    sess.selectedTagIds = copy.slice(0, Math.min(3, copy.length)).map((t) => t.id);
    onTrayChanged?.();
  });

  tray.querySelector('#aic-clear-tags')?.addEventListener('click', () => {
    sess.selectedTagIds = [];
    onTrayChanged?.();
  });

  tray.querySelector('#aic-cycle-len')?.addEventListener('click', () => {
    const next = nextAlchemyLength(sess.alchemyLength);
    sess.alchemyLength = next.key;
    onTrayChanged?.();
  });

  tray.querySelectorAll('[data-rm-tag]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const id = btn.dataset.rmTag;
      sess.selectedTagIds = sess.selectedTagIds.filter((x) => x !== id);
      onTrayChanged?.();
    });
  });

  tray.querySelectorAll('[data-toggle-tag]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const id = btn.dataset.toggleTag;
      if (sess.selectedTagIds.includes(id)) {
        sess.selectedTagIds = sess.selectedTagIds.filter((x) => x !== id);
      } else {
        if (sess.selectedTagIds.length >= 10) {
          toast('最多 10 個詞條', true);
          return;
        }
        sess.selectedTagIds = [...sess.selectedTagIds, id];
      }
      onTrayChanged?.();
    });
  });

  const searchEl = tray.querySelector('#aic-tag-search');
  searchEl?.addEventListener('input', () => {
    const caret = searchEl.selectionStart;
    sess.tagQuery = searchEl.value || '';
    onTrayChanged?.();
    const nextSearch = hostEl?.querySelector('#aic-tag-search');
    if (nextSearch) {
      nextSearch.focus();
      if (typeof caret === 'number') nextSearch.setSelectionRange(caret, caret);
    }
  });

  tray.querySelector('#aic-only-ruled')?.addEventListener('change', (e) => {
    sess.onlyRuledTags = Boolean(e.target.checked);
    onTrayChanged?.();
  });
}
