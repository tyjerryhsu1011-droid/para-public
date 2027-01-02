// 標籤邏輯門雙模可搜尋選取器（Para 標籤 ＋ Camie/WD 50,000+ 繁中詞條）

import { escapeHtml } from '../../api.js';
import { icon } from '../../ui/icons.js';
import {
  ensureWdDictLoaded,
  hasNonAscii,
  isWdDictLoaded,
  lookupWdZh,
  searchWdDictCandidates,
} from '../wd_stats/wd_i18n.js';

export function formatWdChipText(term) {
  const raw = String(term || '').trim();
  const zh = lookupWdZh(raw);
  return zh ? zh : raw;
}

export function formatWdChipTitle(term) {
  const raw = String(term || '').trim();
  const zh = lookupWdZh(raw);
  return zh ? `${zh}（${raw}）` : raw;
}

export function createLogicPicker({
  rootEl,
  getDraft,
  getAllTags,
  onToggleParaRole,
  onToggleWdRole,
}) {
  let mode = 'para'; // 'para' | 'wd'
  let query = '';
  let dictReady = isWdDictLoaded();
  let disposed = false;

  if (!dictReady) {
    ensureWdDictLoaded().then(() => {
      dictReady = true;
      if (!disposed) renderResults();
    });
  }

  function renderShell() {
    if (!rootEl) return;
    const draft = getDraft();
    const isMutex = draft.ruleType === 'mutex';
    if (isMutex && mode === 'wd') mode = 'para';

    rootEl.innerHTML = `
      <div class="lg-picker">
        <div class="lg-picker-bar">
          ${isMutex ? `
            <span class="lg-picker-badge">選擇互斥成員（Para 標籤）</span>
          ` : `
            <div class="lg-picker-tabs" role="tablist">
              <button type="button" class="lg-ptab ${mode === 'para' ? 'active' : ''}" data-lg-pmode="para">Para 標籤</button>
              <button type="button" class="lg-ptab ${mode === 'wd' ? 'active' : ''}" data-lg-pmode="wd">
                ${icon('bolt', 'is-xs')}<span>Camie/WD 詞條</span>
              </button>
            </div>
          `}
          <div class="lg-picker-search">
            ${icon('search', 'is-xs')}
            <input
              type="text"
              id="lg-picker-input"
              class="lg-picker-input"
              value="${escapeHtml(query)}"
              placeholder="${mode === 'wd' ? '搜中／英文詞條（如：夜景、藍眼、night）' : '搜尋 Para 標籤…'}"
              autocomplete="off"
              spellcheck="false"
            >
            <button type="button" class="lg-picker-clear ${query ? '' : 'hidden'}" id="lg-picker-clear" aria-label="清除搜尋">${icon('close', 'is-xs')}</button>
          </div>
        </div>
        <div class="lg-picker-list" id="lg-picker-list"></div>
      </div>
    `;

    rootEl.querySelectorAll('[data-lg-pmode]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const next = btn.dataset.lgPmode;
        if (next === mode) return;
        mode = next;
        renderShell();
        rootEl.querySelector('#lg-picker-input')?.focus();
      });
    });

    const inputEl = rootEl.querySelector('#lg-picker-input');
    const clearBtn = rootEl.querySelector('#lg-picker-clear');
    inputEl?.addEventListener('input', () => {
      query = inputEl.value;
      clearBtn?.classList.toggle('hidden', !query);
      renderResults();
    });
    clearBtn?.addEventListener('click', () => {
      query = '';
      if (inputEl) {
        inputEl.value = '';
        inputEl.focus();
      }
      clearBtn.classList.add('hidden');
      renderResults();
    });

    renderResults();
  }

  function renderParaList(listEl, draft) {
    const isMutex = draft.ruleType === 'mutex';
    const allTags = getAllTags();
    const q = query.trim().toLowerCase();

    const mustSet = new Set(draft.mustTagIds);
    const anySet = new Set(draft.anyTagIds);
    const notSet = new Set(draft.notTagIds);
    const tgtSet = new Set(draft.targetTagIds);
    const mutexSet = new Set(draft.mutexTagIds);

    const pool = isMutex ? allTags.filter((t) => !t.is_format_tag) : allTags;
    const filtered = pool
      .filter((t) => !q || String(t.name || '').toLowerCase().includes(q))
      .sort((a, b) => {
        if (q) {
          const an = String(a.name || '').toLowerCase();
          const bn = String(b.name || '').toLowerCase();
          const aRank = an === q ? 3 : (an.startsWith(q) ? 2 : 1);
          const bRank = bn === q ? 3 : (bn.startsWith(q) ? 2 : 1);
          if (aRank !== bRank) return bRank - aRank;
        }
        return (Number(b.count || 0) - Number(a.count || 0)) || String(a.name || '').localeCompare(String(b.name || ''));
      });

    const limit = q ? 20 : 14;
    const items = filtered.slice(0, limit);
    if (items.length === 0) {
      listEl.innerHTML = `<div class="lg-picker-empty">${q ? '找不到符合的 Para 標籤' : '尚無可選標籤'}</div>`;
      return;
    }

    const moreHint = filtered.length > limit
      ? `<div class="lg-picker-more">還有 ${filtered.length - limit} 個標籤，輸入關鍵字快速縮小範圍</div>`
      : '';

    listEl.innerHTML = items.map((t) => {
      const cnt = Number(t.count || 0);
      const tid = t.id;
      if (isMutex) {
        const active = mutexSet.has(tid);
        return `
          <div class="lg-pick-row">
            <div class="lg-pick-name">
              <span class="lg-pick-title">${escapeHtml(t.name)}</span>
              <span class="lg-pick-cnt">${cnt}</span>
            </div>
            <div class="lg-pick-acts">
              <button type="button" class="wd-role-btn ${active ? 'is-any' : ''}" data-lg-p-act="mutex" data-lg-p-id="${escapeHtml(tid)}">${active ? '已加入' : '加入互斥'}</button>
            </div>
          </div>
        `;
      }
      const isMust = mustSet.has(tid);
      const isAny = anySet.has(tid);
      const isNot = notSet.has(tid);
      const isTgt = tgtSet.has(tid);
      return `
        <div class="lg-pick-row">
          <div class="lg-pick-name">
            <span class="lg-pick-title">${escapeHtml(t.name)}</span>
            <span class="lg-pick-cnt">${cnt}</span>
          </div>
          <div class="lg-pick-acts">
            <button type="button" class="wd-role-btn ${isMust ? 'is-must' : ''}" data-lg-p-act="must" data-lg-p-id="${escapeHtml(tid)}">必備</button>
            <button type="button" class="wd-role-btn ${isAny ? 'is-any' : ''}" data-lg-p-act="any" data-lg-p-id="${escapeHtml(tid)}">任一</button>
            <button type="button" class="wd-role-btn ${isNot ? 'is-not' : ''}" data-lg-p-act="not" data-lg-p-id="${escapeHtml(tid)}">排除</button>
            ${t.is_format_tag ? '' : `<button type="button" class="wd-role-btn lg-role-tgt ${isTgt ? 'is-target' : ''}" data-lg-p-act="target" data-lg-p-id="${escapeHtml(tid)}">目標</button>`}
          </div>
        </div>
      `;
    }).join('') + moreHint;

    listEl.querySelectorAll('[data-lg-p-act]').forEach((btn) => {
      btn.addEventListener('click', () => {
        onToggleParaRole(btn.dataset.lgPId, btn.dataset.lgPAct);
      });
    });
  }

  function renderWdList(listEl, draft) {
    const q = query.trim();
    if (!q) {
      listEl.innerHTML = `<div class="lg-picker-empty">輸入中／英文關鍵字搜尋 50,000+ Camie / WD 特徵詞條（例：夜景、藍眼、night、blue eyes）</div>`;
      return;
    }
    if (!dictReady) {
      listEl.innerHTML = `<div class="lg-picker-empty">正在載入離線繁中詞表…</div>`;
      return;
    }

    const mustSet = new Set(draft.wdMust);
    const anySet = new Set(draft.wdAny);
    const notSet = new Set(draft.wdNot);

    const candidates = searchWdDictCandidates(q, { limit: 16 });
    const qNorm = q.toLowerCase();
    const hasExactRaw = candidates.some((c) => c.tag === qNorm);
    const showCustomRaw = !hasNonAscii(q) && qNorm.length >= 2 && !hasExactRaw;

    if (candidates.length === 0 && !showCustomRaw) {
      listEl.innerHTML = `<div class="lg-picker-empty">詞表找不到「${escapeHtml(q)}」，可改用英文關鍵字再試</div>`;
      return;
    }

    const rowsHtml = candidates.map(({ tag, zh }) => {
      const isMust = mustSet.has(tag);
      const isAny = anySet.has(tag);
      const isNot = notSet.has(tag);
      return `
        <div class="lg-pick-row">
          <div class="lg-pick-name">
            <span class="lg-pick-title">${escapeHtml(zh || tag)}</span>
            <span class="lg-pick-en">${escapeHtml(tag)}</span>
          </div>
          <div class="lg-pick-acts">
            <button type="button" class="wd-role-btn ${isMust ? 'is-must' : ''}" data-lg-w-act="must" data-lg-w-tag="${escapeHtml(tag)}">必備</button>
            <button type="button" class="wd-role-btn ${isAny ? 'is-any' : ''}" data-lg-w-act="any" data-lg-w-tag="${escapeHtml(tag)}">任一</button>
            <button type="button" class="wd-role-btn ${isNot ? 'is-not' : ''}" data-lg-w-act="not" data-lg-w-tag="${escapeHtml(tag)}">排除</button>
          </div>
        </div>
      `;
    });

    if (showCustomRaw) {
      const isMust = mustSet.has(qNorm);
      const isAny = anySet.has(qNorm);
      const isNot = notSet.has(qNorm);
      rowsHtml.push(`
        <div class="lg-pick-row is-custom">
          <div class="lg-pick-name">
            <span class="lg-pick-title">自訂英文詞條「${escapeHtml(qNorm)}」</span>
          </div>
          <div class="lg-pick-acts">
            <button type="button" class="wd-role-btn ${isMust ? 'is-must' : ''}" data-lg-w-act="must" data-lg-w-tag="${escapeHtml(qNorm)}">必備</button>
            <button type="button" class="wd-role-btn ${isAny ? 'is-any' : ''}" data-lg-w-act="any" data-lg-w-tag="${escapeHtml(qNorm)}">任一</button>
            <button type="button" class="wd-role-btn ${isNot ? 'is-not' : ''}" data-lg-w-act="not" data-lg-w-tag="${escapeHtml(qNorm)}">排除</button>
          </div>
        </div>
      `);
    }

    listEl.innerHTML = rowsHtml.join('');
    listEl.querySelectorAll('[data-lg-w-act]').forEach((btn) => {
      btn.addEventListener('click', () => {
        onToggleWdRole(btn.dataset.lgWTag, btn.dataset.lgWAct);
      });
    });
  }

  function renderResults() {
    if (!rootEl) return;
    const listEl = rootEl.querySelector('#lg-picker-list');
    if (!listEl) return;
    const draft = getDraft();
    if (mode === 'wd' && draft.ruleType !== 'mutex') {
      renderWdList(listEl, draft);
    } else {
      renderParaList(listEl, draft);
    }
  }

  function syncRuleType() {
    renderShell();
  }

  function destroy() {
    disposed = true;
  }

  renderShell();

  return {
    renderResults,
    syncRuleType,
    destroy,
  };
}
