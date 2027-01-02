// 統一可搜尋多選標籤膠囊元件（支援即時搜尋、快速新建並勾選、雙態或批次三態加減）

import { api, escapeHtml } from '../api.js';
import { state, upsertTagInState } from '../core/store.js';
import { icon, ICONS } from './icons.js';
import { toast } from './toast.js';

export function mountTagChipPicker({
  container,
  mode = 'select', // 'select' | 'tristate' (none -> add -> remove)
  selectedIds = new Set(),
  addIds = new Set(),
  removeIds = new Set(),
  allowCreate = true,
  showCounts = false,
  placeholder = '搜尋或輸入名稱快速新建標籤…',
  onChange,
  onTagCreated,
}) {
  let keyword = '';

  container.innerHTML = `
    <div class="tcp-wrap">
      <div class="search-input-wrap tcp-search">
        <span class="search-input-icon">${ICONS.search}</span>
        <input class="input tcp-input" type="search" autocomplete="off" placeholder="${escapeHtml(placeholder)}">
        <button type="button" class="search-clear-btn hidden tcp-clear" aria-label="清除搜尋">${ICONS.close}</button>
      </div>
      <div class="tcp-chips"></div>
    </div>
  `;

  const inputEl = container.querySelector('.tcp-input');
  const clearBtn = container.querySelector('.tcp-clear');
  const chipsHost = container.querySelector('.tcp-chips');

  function render() {
    const q = keyword.trim().toLowerCase();
    const filtered = q
      ? state.tags.filter((t) => t.name.toLowerCase().includes(q))
      : state.tags;

    const exactExists = q && state.tags.some((t) => t.name.toLowerCase() === q);

    let html = '';
    if (allowCreate && keyword.trim() && !exactExists) {
      html += `
        <button type="button" class="tcp-quick-create" data-tcp-create="1">
          ${ICONS.plus}
          <span>建立並套用「${escapeHtml(keyword.trim())}」</span>
        </button>
      `;
    }

    if (filtered.length === 0 && !keyword.trim()) {
      html += `<div class="form-hint" style="text-align:center;padding:10px 0">尚未建立任何標籤，直接在上方輸入名稱即可建立</div>`;
    } else if (filtered.length > 0) {
      html += `<div class="tag-chip-grid">`;
      for (const t of filtered) {
        let cls = 'tag-chip';
        let prefix = '';
        if (mode === 'tristate') {
          if (addIds.has(t.id)) {
            cls += ' is-add';
            prefix = '<span class="tcp-badge">+</span>';
          } else if (removeIds.has(t.id)) {
            cls += ' is-remove';
            prefix = '<span class="tcp-badge">−</span>';
          }
        } else if (selectedIds.has(t.id)) {
          cls += ' active';
        }
        const pinMark = t.pinned ? `<span class="tcp-pin">${icon('starFilled', 'is-xs')}</span>` : '';
        const countHtml = showCounts ? `<span class="tag-chip-count">${t.count}</span>` : '';
        html += `
          <button type="button" class="${cls}" data-tcp-tag="${escapeHtml(t.id)}">
            ${prefix}${pinMark}<span>${escapeHtml(t.name)}</span>${countHtml}
          </button>
        `;
      }
      html += `</div>`;
    }

    chipsHost.innerHTML = html;

    chipsHost.querySelector('[data-tcp-create]')?.addEventListener('click', async (e) => {
      const btn = e.currentTarget;
      const newName = keyword.trim();
      if (!newName) return;
      btn.disabled = true;
      try {
        const created = await api.createTag(newName);
        upsertTagInState(created);
        if (mode === 'tristate') {
          removeIds.delete(created.id);
          addIds.add(created.id);
        } else {
          selectedIds.add(created.id);
        }
        keyword = '';
        inputEl.value = '';
        clearBtn.classList.add('hidden');
        toast(`已建立並勾選「${created.name}」`);
        onTagCreated?.(created);
        onChange?.();
        render();
      } catch (err) {
        toast(err.detail || '建立標籤失敗', true);
        btn.disabled = false;
      }
    });

    chipsHost.querySelectorAll('[data-tcp-tag]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const id = btn.dataset.tcpTag;
        if (mode === 'tristate') {
          if (addIds.has(id)) {
            addIds.delete(id);
            removeIds.add(id);
          } else if (removeIds.has(id)) {
            removeIds.delete(id);
          } else {
            addIds.add(id);
          }
          render();
        } else {
          if (selectedIds.has(id)) selectedIds.delete(id);
          else selectedIds.add(id);
          btn.classList.toggle('active', selectedIds.has(id));
        }
        onChange?.();
      });
    });
  }

  let isComposing = false;
  inputEl.addEventListener('compositionstart', () => { isComposing = true; });
  inputEl.addEventListener('compositionend', () => {
    isComposing = false;
    keyword = inputEl.value;
    clearBtn.classList.toggle('hidden', !keyword);
    render();
  });
  inputEl.addEventListener('input', (e) => {
    keyword = inputEl.value;
    clearBtn.classList.toggle('hidden', !keyword);
    if (isComposing || e.isComposing) return;
    render();
  });

  clearBtn.addEventListener('click', () => {
    keyword = '';
    inputEl.value = '';
    clearBtn.classList.add('hidden');
    render();
    inputEl.focus();
  });

  render();
  return { render, focus: () => inputEl.focus() };
}
