// 互動引擎編輯器元件（變數黑板 CRUD、一鍵插入 {鍵名} / _delta 膠囊、即時格式預覽）

import { escapeHtml } from '../../api.js';
import {
  buildFormatContractText,
  MAX_ENGINE_VARS,
  normalizeEngineConfig,
  sanitizeVarKey,
} from './engine_core.js';
import { scanVariablesFromPrompt } from './engine_import.js';

function insertAtCursor(textarea, snippet) {
  if (!textarea) return;
  const start = textarea.selectionStart ?? textarea.value.length;
  const end = textarea.selectionEnd ?? textarea.value.length;
  textarea.value = `${textarea.value.slice(0, start)}${snippet}${textarea.value.slice(end)}`;
  textarea.selectionStart = textarea.selectionEnd = start + snippet.length;
  textarea.focus();
  textarea.dispatchEvent(new Event('input', { bubbles: true }));
}

export function createEngineEditor({
  containerEl,
  pillsContainerEl,
  promptTextareaEl,
  initialEngine,
  icons,
  onChange,
  onOpenGuide,
  toast,
}) {
  let cfg = normalizeEngineConfig(initialEngine);

  function emitChange() {
    renderPills();
    renderPreview();
    onChange?.(getValue());
  }

  function getValue() {
    return normalizeEngineConfig(cfg);
  }

  function setValue(next) {
    cfg = normalizeEngineConfig(next);
    render();
    onChange?.(getValue());
  }

  function renderPills() {
    if (!pillsContainerEl) return;
    if (!cfg.enabled || cfg.vars.length === 0) {
      pillsContainerEl.innerHTML = '';
      pillsContainerEl.classList.add('hidden');
      return;
    }
    pillsContainerEl.classList.remove('hidden');
    pillsContainerEl.innerHTML = `
      <span class="aie-pill-label">插入變數：</span>
      ${cfg.vars.map((v) => `
        <button type="button" class="aie-var-pill" data-ins-var="{${escapeHtml(v.key)}}" title="插入「${escapeHtml(v.label)}」目前數值">{${escapeHtml(v.key)}}</button>
        ${v.type !== 'text' ? `<button type="button" class="aie-var-pill is-delta" data-ins-var="${escapeHtml(v.key)}_delta" title="插入變化量鍵名">${escapeHtml(v.key)}_delta</button>` : ''}
      `).join('')}
    `;
    pillsContainerEl.querySelectorAll('[data-ins-var]').forEach((btn) => {
      btn.addEventListener('click', () => insertAtCursor(promptTextareaEl, btn.dataset.insVar || ''));
    });
  }

  function renderPreview() {
    const pre = containerEl?.querySelector('#aie-format-preview');
    if (!pre) return;
    pre.textContent = buildFormatContractText(cfg);
  }

  function render() {
    if (!containerEl) return;
    containerEl.innerHTML = `
      <div class="aie-head">
        <label class="ts-switch">
          <input type="checkbox" id="aie-enabled" ${cfg.enabled ? 'checked' : ''}>
          <span>啟用互動引擎（狀態黑板）</span>
        </label>
        <button type="button" class="btn btn-ghost btn-sm" id="aie-open-guide">寫法教學</button>
      </div>
      <div class="aie-body ${cfg.enabled ? '' : 'hidden'}" id="aie-body">
        <div class="aie-toggles">
          <label class="ts-switch">
            <input type="checkbox" id="aie-append-fmt" ${cfg.append_format ? 'checked' : ''}>
            <span>自動附加格式契約</span>
          </label>
          <label class="ts-switch">
            <input type="checkbox" id="aie-inc-thought" ${cfg.include_thought ? 'checked' : ''}>
            <span>啟用隱藏思考 &lt;thought&gt;</span>
          </label>
        </div>

        <div class="aie-vars-head">
          <span class="field-label">變數黑板（${cfg.vars.length} / ${MAX_ENGINE_VARS}）</span>
          <div class="aie-vars-actions">
            <button type="button" class="btn btn-ghost btn-sm" id="aie-scan-vars" title="只補齊黑板缺少的變數，不覆蓋已調好的設定">掃描 {變數} 補齊</button>
            <button type="button" class="btn btn-secondary btn-sm" id="aie-add-var" ${cfg.vars.length >= MAX_ENGINE_VARS ? 'disabled' : ''}>＋ 新增變數</button>
          </div>
        </div>

        <div class="aie-vars-list" id="aie-vars-list">
          ${cfg.vars.length === 0
            ? '<div class="form-hint">尚無變數，可按「新增變數」或點右上角「寫法教學」載入骨架／示範。</div>'
            : cfg.vars.map((v, idx) => `
              <div class="aie-var-row" data-var-idx="${idx}">
                <input class="input aie-inp-key" type="text" maxlength="32" value="${escapeHtml(v.key)}" placeholder="key" aria-label="鍵名" data-field="key">
                <input class="input aie-inp-label" type="text" maxlength="24" value="${escapeHtml(v.label)}" placeholder="顯示名" aria-label="顯示名稱" data-field="label">
                <select class="input aie-inp-type" data-field="type" aria-label="類型">
                  <option value="meter" ${v.type === 'meter' ? 'selected' : ''}>進度條</option>
                  <option value="number" ${v.type === 'number' ? 'selected' : ''}>數值</option>
                  <option value="text" ${v.type === 'text' ? 'selected' : ''}>文字</option>
                </select>
                <input class="input aie-inp-init" type="text" value="${escapeHtml(v.initial ?? '')}" placeholder="初始值" aria-label="初始值" data-field="initial">
                ${v.type !== 'text' ? `
                  <input class="input aie-inp-num" type="number" step="any" value="${escapeHtml(v.min ?? '')}" placeholder="下限" aria-label="下限" data-field="min">
                  <input class="input aie-inp-num" type="number" step="any" value="${escapeHtml(v.max ?? '')}" placeholder="上限" aria-label="上限" data-field="max">
                  <input class="input aie-inp-num" type="number" step="any" value="${escapeHtml(v.random_min ?? '')}" placeholder="隨低" aria-label="隨機下限" data-field="random_min">
                  <input class="input aie-inp-num" type="number" step="any" value="${escapeHtml(v.random_max ?? '')}" placeholder="隨高" aria-label="隨機上限" data-field="random_max">
                ` : '<span class="aie-text-spacer"></span>'}
                <label class="aie-secret-chk" title="對玩家隱藏（結算或按揭曉絕密才顯示）">
                  <input type="checkbox" data-field="secret" ${v.secret ? 'checked' : ''}>
                  <span>絕密</span>
                </label>
                <button type="button" class="icon-btn aie-del-var" data-del-var="${idx}" aria-label="刪除變數">${icons?.close || '×'}</button>
              </div>
            `).join('')
          }
        </div>

        <label class="ait-field" style="margin-top:8px">
          <span class="field-label">結束狀態詞（逗號分隔，如：成交, 流標, 結束）</span>
          <input id="aie-end-statuses" class="input ait-input" type="text" value="${escapeHtml(cfg.end_statuses.join(', '))}" placeholder="成交, 流標, 結束">
        </label>

        <details class="ai-adv-details aie-preview-details">
          <summary>即時格式契約預覽</summary>
          <pre id="aie-format-preview" class="aie-format-preview"></pre>
          <button type="button" class="btn btn-secondary btn-sm" id="aie-insert-fmt-btn">插入格式到手寫框並關閉自動附加</button>
        </details>
      </div>
    `;

    containerEl.querySelector('#aie-enabled')?.addEventListener('change', (e) => {
      cfg.enabled = Boolean(e.currentTarget.checked);
      containerEl.querySelector('#aie-body')?.classList.toggle('hidden', !cfg.enabled);
      emitChange();
    });

    containerEl.querySelector('#aie-open-guide')?.addEventListener('click', () => onOpenGuide?.());

    containerEl.querySelector('#aie-append-fmt')?.addEventListener('change', (e) => {
      cfg.append_format = Boolean(e.currentTarget.checked);
      emitChange();
    });

    containerEl.querySelector('#aie-inc-thought')?.addEventListener('change', (e) => {
      cfg.include_thought = Boolean(e.currentTarget.checked);
      emitChange();
    });

    containerEl.querySelector('#aie-end-statuses')?.addEventListener('input', (e) => {
      cfg.end_statuses = String(e.currentTarget.value || '')
        .split(/[,，;\n]+/)
        .map((s) => s.trim().slice(0, 32))
        .filter(Boolean);
      emitChange();
    });

    containerEl.querySelector('#aie-scan-vars')?.addEventListener('click', () => {
      const text = promptTextareaEl?.value || '';
      const added = scanVariablesFromPrompt(text, cfg.vars);
      if (added.length === 0) {
        toast?.(text.trim() ? '黑板已包含所有掃描到的變數' : '手寫框目前為空');
        return;
      }
      cfg.enabled = true;
      cfg.vars.push(...added);
      render();
      onChange?.(getValue());
      toast?.(`已補入 ${added.length} 個變數，請確認初始值與範圍`);
    });

    containerEl.querySelector('#aie-add-var')?.addEventListener('click', () => {
      if (cfg.vars.length >= MAX_ENGINE_VARS) return;
      let idx = cfg.vars.length + 1;
      const existing = new Set(cfg.vars.map((x) => x.key));
      while (existing.has(`var_${idx}`)) idx += 1;
      cfg.vars.push({ key: `var_${idx}`, label: `變數${idx}`, type: 'meter', initial: 50, min: 0, max: 100, secret: false });
      render();
      onChange?.(getValue());
    });

    containerEl.querySelectorAll('[data-del-var]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const idx = Number(btn.dataset.delVar);
        cfg.vars.splice(idx, 1);
        render();
        onChange?.(getValue());
      });
    });

    containerEl.querySelectorAll('.aie-var-row').forEach((row) => {
      const idx = Number(row.dataset.varIdx);
      const item = cfg.vars[idx];
      if (!item) return;
      row.querySelectorAll('[data-field]').forEach((inp) => {
        const field = inp.dataset.field;
        const handler = () => {
          if (field === 'key') {
            item.key = sanitizeVarKey(inp.value);
          } else if (field === 'label') {
            item.label = String(inp.value || '').trim().slice(0, 24);
          } else if (field === 'type') {
            const nextType = inp.value;
            item.type = nextType;
            if (nextType === 'text') {
              item.initial = String(item.initial ?? '進行中');
              delete item.min;
              delete item.max;
              delete item.random_min;
              delete item.random_max;
            } else {
              item.min = item.min ?? (nextType === 'meter' ? 0 : null);
              item.max = item.max ?? (nextType === 'meter' ? 100 : null);
              item.initial = Number.isFinite(Number(item.initial)) ? Number(item.initial) : (item.min ?? 0);
            }
            render();
            onChange?.(getValue());
            return;
          } else if (field === 'initial') {
            item.initial = item.type === 'text' ? String(inp.value || '') : Number(inp.value || 0);
          } else if (field === 'secret') {
            item.secret = Boolean(inp.checked);
          } else if (['min', 'max', 'random_min', 'random_max'].includes(field)) {
            const raw = String(inp.value || '').trim();
            if (raw === '') delete item[field];
            else item[field] = Number(raw);
          }
          emitChange();
        };
        inp.addEventListener(field === 'type' || field === 'secret' ? 'change' : 'input', handler);
      });
    });

    containerEl.querySelector('#aie-insert-fmt-btn')?.addEventListener('click', () => {
      const fmt = buildFormatContractText(cfg);
      if (promptTextareaEl) {
        const cur = promptTextareaEl.value.trim();
        promptTextareaEl.value = cur ? `${cur}\n\n${fmt}` : fmt;
        promptTextareaEl.dispatchEvent(new Event('input', { bubbles: true }));
      }
      cfg.append_format = false;
      render();
      onChange?.(getValue());
      toast?.('已插入格式並關閉自動附加');
    });

    renderPills();
    renderPreview();
  }

  render();
  return { getValue, setValue, render };
}
