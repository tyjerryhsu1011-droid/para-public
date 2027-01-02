// 互動引擎編輯器 UI：嵌入模型微調彈窗，提供變數黑板 CRUD、快捷佔位符插入、零黑箱格式預覽與寫法教學

import { escapeHtml } from '../../api.js';
import { ICONS } from '../../ui/icons.js';
import {
  buildBlankSkeletonPrompt,
  buildFormatContractPreview,
  buildFullEnginePreview,
  normalizeEngine,
} from './engine_core.js';
import { openEngineGuideModal } from './engine_guide_modal.js';
import { countMissingVarsInPrompt, detectVariablesFromPrompt } from './engine_parser.js';

function insertAtCursor(textarea, text) {
  if (!textarea) return;
  const start = typeof textarea.selectionStart === 'number' ? textarea.selectionStart : textarea.value.length;
  const end = typeof textarea.selectionEnd === 'number' ? textarea.selectionEnd : start;
  const before = textarea.value.slice(0, start);
  const after = textarea.value.slice(end);
  textarea.value = before + text + after;
  const caret = start + text.length;
  textarea.focus();
  if (typeof textarea.setSelectionRange === 'function') {
    textarea.setSelectionRange(caret, caret);
  }
  textarea.dispatchEvent(new Event('input', { bubbles: true }));
}

export function mountEngineEditor({
  hostEl,
  varChipsEl,
  promptEl,
  initialEngine,
  onChange,
  onLoadDemo,
  toast,
}) {
  let draft = normalizeEngine(initialEngine);
  let previewOpen = false;
  let nextVarSeq = 1;

  function emitChange() {
    onChange?.(normalizeEngine(draft));
  }

  function renderVarChips() {
    if (!varChipsEl) return;
    const norm = normalizeEngine(draft);
    if (!norm.enabled || norm.vars.length === 0) {
      varChipsEl.classList.add('hidden');
      varChipsEl.innerHTML = '';
      return;
    }
    varChipsEl.classList.remove('hidden');
    const chipsHtml = norm.vars.map((v) => {
      const tag = `{${v.key}}`;
      const deltaTag = v.type !== 'text' ? `"${v.key}_delta": ` : '';
      return `
        <button type="button" class="ait-var-chip ${v.secret ? 'is-secret' : ''}" data-ins-var="${escapeHtml(tag)}" title="插入即時變數 ${escapeHtml(tag)}（${escapeHtml(v.label)}${v.secret ? '·絕密' : ''}）">
          ${escapeHtml(tag)}
        </button>
        ${deltaTag ? `<button type="button" class="ait-var-chip is-delta" data-ins-var="${escapeHtml(deltaTag)}" title="插入數值增減鍵 ${escapeHtml(v.key)}_delta">${escapeHtml(v.key)}_delta</button>` : ''}
      `;
    }).join('');
    varChipsEl.innerHTML = `<span class="ait-var-chips-lbl">插入變數</span>${chipsHtml}`;
    varChipsEl.querySelectorAll('[data-ins-var]').forEach((btn) => {
      btn.addEventListener('click', () => {
        insertAtCursor(promptEl, btn.dataset.insVar || '');
      });
    });
  }

  function renderPreviewText() {
    const pre = hostEl?.querySelector('#ait-eng-preview-pre');
    if (!pre) return;
    const txt = buildFullEnginePreview(draft);
    pre.textContent = txt || '（目前未啟用思考或變數，管線不會額外附加指令）';
  }

  function getMissingCount() {
    return countMissingVarsInPrompt(promptEl?.value || '', draft);
  }

  function syncDetectBadges() {
    const missing = getMissingCount();
    const scanBtn = hostEl?.querySelector('#ait-eng-scan-vars');
    if (scanBtn) {
      scanBtn.textContent = missing > 0 ? `偵測變數 (+${missing})` : '偵測變數';
      scanBtn.classList.toggle('has-missing', missing > 0);
    }
    const quickBtn = hostEl?.querySelector('#ait-eng-quick-detect');
    if (quickBtn) {
      quickBtn.classList.toggle('hidden', missing === 0);
      if (missing > 0) quickBtn.textContent = `偵測到 ${missing} 個變數·一鍵補齊`;
    }
  }

  function runScanAndMerge({ autoEnable = false } = {}) {
    const raw = promptEl?.value || '';
    const { detectedVars, addedVars, addedEndStatuses, mergedEngine } = detectVariablesFromPrompt(raw, draft);
    if (detectedVars.length === 0) {
      toast?.('提示詞中未偵測到 {變數} 或 _delta 標記', true);
      return;
    }
    if (addedVars.length === 0 && addedEndStatuses.length === 0) {
      if (autoEnable && !draft.enabled) {
        draft = normalizeEngine({ ...draft, enabled: true });
        render();
        emitChange();
        toast?.('已開啟互動引擎（提示詞內變數皆已在黑板中）');
      } else {
        toast?.('提示詞內的變數已全部在黑板中');
      }
      return;
    }
    draft = normalizeEngine({ ...mergedEngine, enabled: autoEnable ? true : draft.enabled });
    render();
    emitChange();
    const names = addedVars.map((v) => v.key).slice(0, 4).join('、');
    const suffix = addedVars.length > 4 ? ` 等 ${addedVars.length} 個` : '';
    if (addedVars.length > 0) {
      toast?.(`已補齊變數：${names}${suffix}（請確認初始值與隨機範圍）`);
    } else {
      toast?.(`已補齊結束狀態詞：${addedEndStatuses.join('、')}`);
    }
  }

  const onPromptInput = () => {
    if (!hostEl?.isConnected) {
      promptEl?.removeEventListener('input', onPromptInput);
      return;
    }
    syncDetectBadges();
  };
  promptEl?.addEventListener('input', onPromptInput);

  function render() {
    if (!hostEl) return;
    const enabled = Boolean(draft.enabled);
    const previewTxt = buildFullEnginePreview(draft);
    const missing = getMissingCount();

    hostEl.innerHTML = `
      <div class="ait-eng-box ${enabled ? 'is-open' : ''}">
        <div class="ait-eng-head">
          <label class="ts-switch ait-eng-toggle">
            <input type="checkbox" id="ait-eng-enabled" ${enabled ? 'checked' : ''}>
            <span>互動引擎（思維小抄／狀態黑板）</span>
          </label>
          <div class="ait-eng-head-acts">
            ${!enabled ? `<button type="button" class="ait-clear-sel-btn ait-eng-scan-btn has-missing${missing > 0 ? '' : ' hidden'}" id="ait-eng-quick-detect">偵測到 ${missing} 個變數·一鍵補齊</button>` : ''}
            <button type="button" class="ait-clear-sel-btn" id="ait-eng-guide-btn">寫法教學</button>
          </div>
        </div>

        ${enabled ? `
          <div class="ait-eng-body">
            <div class="ait-eng-opts-row">
              <label class="ts-switch">
                <input type="checkbox" id="ait-eng-thought" ${draft.enable_thought ? 'checked' : ''}>
                <span>隱式思維小抄</span>
              </label>
              <label class="ts-switch">
                <input type="checkbox" id="ait-eng-autofmt" ${draft.auto_format_prompt ? 'checked' : ''}>
                <span>自動附加格式指令</span>
              </label>
              <button type="button" class="ait-clear-sel-btn" id="ait-eng-copy-fmt" title="把格式規格複製進手寫框，並關閉自動附加改由你全權微調">插入格式到手寫框</button>
            </div>

            <div class="ait-eng-vars-head">
              <span class="field-label" style="margin:0">狀態變數黑板（${draft.vars.length}/16）</span>
              <div class="ait-eng-vars-acts">
                <button type="button" class="btn btn-secondary btn-sm ait-eng-scan-btn${missing > 0 ? ' has-missing' : ''}" id="ait-eng-scan-vars" title="掃描上方手寫提示詞中的 {變數} 與 _delta，自動補齊黑板缺漏項">${missing > 0 ? `偵測變數 (+${missing})` : '偵測變數'}</button>
                <button type="button" class="btn btn-secondary btn-sm" id="ait-eng-add-var">+ 新增變數</button>
              </div>
            </div>

            <div class="ait-eng-vars-list" id="ait-eng-vars-list">
              ${draft.vars.length === 0
                ? '<div class="form-hint">尚無變數（若只需純隱式思維小抄，可直接略過不建變數）</div>'
                : draft.vars.map((v, idx) => {
                    const isNum = v.type !== 'text';
                    return `
                      <div class="ait-var-card" data-var-idx="${idx}">
                        <div class="ait-var-row">
                          <input class="input ait-var-in is-key" data-vf="key" type="text" maxlength="32" value="${escapeHtml(v.key)}" placeholder="鍵名(英文)">
                          <input class="input ait-var-in is-lbl" data-vf="label" type="text" maxlength="24" value="${escapeHtml(v.label)}" placeholder="顯示名">
                          <select class="input ait-var-in is-type" data-vf="type" aria-label="變數型別">
                            <option value="meter"${v.type === 'meter' ? ' selected' : ''}>進度條</option>
                            <option value="number"${v.type === 'number' ? ' selected' : ''}>數值</option>
                            <option value="text"${v.type === 'text' ? ' selected' : ''}>文字</option>
                          </select>
                          <label class="ait-var-sec-chk" title="絕密：僅注入給 AI，對話頂部不公開">
                            <input type="checkbox" data-vf="secret" ${v.secret ? 'checked' : ''}>
                            <span>絕密</span>
                          </label>
                          <button type="button" class="icon-btn ait-var-del" data-del-var="${idx}" aria-label="刪除變數">${ICONS.close}</button>
                        </div>
                        <div class="ait-var-row is-sub">
                          ${isNum ? `
                            <label class="ait-var-mini"><span>初始</span><input class="input ait-var-in" data-vf="initial" type="number" value="${escapeHtml(String(v.initial ?? 0))}"></label>
                            <label class="ait-var-mini"><span>下限</span><input class="input ait-var-in" data-vf="min" type="number" value="${v.min !== undefined ? escapeHtml(String(v.min)) : ''}" placeholder="無"></label>
                            <label class="ait-var-mini"><span>上限</span><input class="input ait-var-in" data-vf="max" type="number" value="${v.max !== undefined ? escapeHtml(String(v.max)) : ''}" placeholder="無"></label>
                            <label class="ait-var-mini"><span>隨機起</span><input class="input ait-var-in" data-vf="random_min" type="number" value="${v.random_min !== undefined ? escapeHtml(String(v.random_min)) : ''}" placeholder="選填"></label>
                            <label class="ait-var-mini"><span>隨機迄</span><input class="input ait-var-in" data-vf="random_max" type="number" value="${v.random_max !== undefined ? escapeHtml(String(v.random_max)) : ''}" placeholder="選填"></label>
                          ` : `
                            <label class="ait-var-mini is-wide"><span>初始值</span><input class="input ait-var-in" data-vf="initial" type="text" maxlength="120" value="${escapeHtml(String(v.initial ?? ''))}" placeholder="例如：NEGOTIATING"></label>
                          `}
                        </div>
                      </div>
                    `;
                  }).join('')
              }
            </div>

            <div class="ait-eng-ends-row">
              <label class="ait-field" style="flex:1">
                <span class="field-label">結束狀態詞（逗號分隔，命中時顯示結算並可揭曉絕密）</span>
                <input id="ait-eng-ends" class="input ait-input" type="text" maxlength="120" value="${escapeHtml((draft.end_statuses || []).join(', '))}" placeholder="DEAL, KICK_OUT, END">
              </label>
            </div>

            <details class="ait-eng-preview" id="ait-eng-preview"${previewOpen ? ' open' : ''}>
              <summary>預覽管線實際附加的狀態與格式指令</summary>
              <pre id="ait-eng-preview-pre" class="ait-eng-preview-pre">${escapeHtml(previewTxt || '（無附加內容）')}</pre>
            </details>
          </div>
        ` : ''}
      </div>
    `;

    bindEvents();
    renderVarChips();
  }

  function bindEvents() {
    hostEl.querySelector('#ait-eng-enabled')?.addEventListener('change', (e) => {
      draft.enabled = Boolean(e.target.checked);
      render();
      emitChange();
    });

    hostEl.querySelector('#ait-eng-quick-detect')?.addEventListener('click', () => {
      runScanAndMerge({ autoEnable: true });
    });

    hostEl.querySelector('#ait-eng-scan-vars')?.addEventListener('click', () => {
      runScanAndMerge({ autoEnable: false });
    });

    hostEl.querySelector('#ait-eng-guide-btn')?.addEventListener('click', () => {
      openEngineGuideModal({
        engine: draft,
        toast,
        onInsertSkeleton: () => {
          const skel = buildBlankSkeletonPrompt(draft);
          if (promptEl) {
            const cur = promptEl.value.trim();
            promptEl.value = cur ? `${cur}\n\n${skel}` : skel;
            promptEl.dispatchEvent(new Event('input', { bubbles: true }));
            promptEl.focus();
          }
          toast?.('已插入空白規則骨架');
        },
        onLoadDemo: (demo) => {
          draft = normalizeEngine(demo.engine);
          render();
          onLoadDemo?.(demo);
          emitChange();
          toast?.('已載入拍賣示範（可直接點「套用此次對話」試玩或另存為你的預設）');
        },
      });
    });

    hostEl.querySelector('#ait-eng-thought')?.addEventListener('change', (e) => {
      draft.enable_thought = Boolean(e.target.checked);
      renderPreviewText();
      emitChange();
    });

    hostEl.querySelector('#ait-eng-autofmt')?.addEventListener('change', (e) => {
      draft.auto_format_prompt = Boolean(e.target.checked);
      renderPreviewText();
      emitChange();
    });

    hostEl.querySelector('#ait-eng-copy-fmt')?.addEventListener('click', () => {
      const block = buildFormatContractPreview(draft);
      if (!block) {
        toast?.('請先啟用思維小抄或新增至少 1 個變數', true);
        return;
      }
      if (promptEl) {
        const cur = promptEl.value.trim();
        promptEl.value = cur ? `${cur}\n\n${block}` : block;
        promptEl.dispatchEvent(new Event('input', { bubbles: true }));
      }
      draft.auto_format_prompt = false;
      render();
      emitChange();
      toast?.('已插入格式指令到手寫框，並關閉自動附加');
    });

    hostEl.querySelector('#ait-eng-add-var')?.addEventListener('click', () => {
      if (draft.vars.length >= 16) {
        toast?.('最多 16 個變數', true);
        return;
      }
      const existing = new Set(draft.vars.map((v) => v.key));
      let cand = `var_${nextVarSeq}`;
      while (existing.has(cand)) {
        nextVarSeq += 1;
        cand = `var_${nextVarSeq}`;
      }
      draft.vars.push({
        key: cand,
        label: `數值${nextVarSeq}`,
        type: 'meter',
        initial: 100,
        min: 0,
        max: 100,
        secret: false,
      });
      nextVarSeq += 1;
      render();
      emitChange();
    });

    hostEl.querySelectorAll('[data-del-var]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const idx = Number(btn.dataset.delVar);
        if (Number.isInteger(idx) && idx >= 0 && idx < draft.vars.length) {
          draft.vars.splice(idx, 1);
          render();
          emitChange();
        }
      });
    });

    hostEl.querySelectorAll('.ait-var-card').forEach((card) => {
      const idx = Number(card.dataset.varIdx);
      card.querySelectorAll('[data-vf]').forEach((inp) => {
        const field = inp.dataset.vf;
        const evName = (inp.tagName === 'SELECT' || inp.type === 'checkbox') ? 'change' : 'input';
        inp.addEventListener(evName, () => {
          const item = draft.vars[idx];
          if (!item) return;
          if (field === 'secret') {
            item.secret = Boolean(inp.checked);
            renderVarChips();
            renderPreviewText();
            emitChange();
          } else if (field === 'type') {
            item.type = inp.value;
            if (item.type === 'text') {
              item.initial = '';
              delete item.min;
              delete item.max;
              delete item.random_min;
              delete item.random_max;
            } else {
              item.initial = item.type === 'meter' ? 100 : 0;
              if (item.type === 'meter') {
                item.min = 0;
                item.max = 100;
              } else {
                delete item.min;
                delete item.max;
              }
            }
            render();
            emitChange();
          } else if (field === 'key' || field === 'label') {
            item[field] = inp.value;
            renderVarChips();
            renderPreviewText();
            syncDetectBadges();
            emitChange();
          } else if (field === 'initial') {
            item.initial = item.type === 'text' ? inp.value : (inp.value === '' ? 0 : Number(inp.value));
            renderPreviewText();
            emitChange();
          } else {
            if (inp.value === '') delete item[field];
            else item[field] = Number(inp.value);
            renderPreviewText();
            emitChange();
          }
        });
      });
    });

    hostEl.querySelector('#ait-eng-ends')?.addEventListener('input', (e) => {
      draft.end_statuses = String(e.target.value || '')
        .split(/[,，\s]+/)
        .map((s) => s.trim())
        .filter(Boolean)
        .slice(0, 8);
      emitChange();
    });

    hostEl.querySelector('#ait-eng-preview')?.addEventListener('toggle', (e) => {
      previewOpen = Boolean(e.currentTarget.open);
    });
  }

  render();

  return {
    getEngine: () => normalizeEngine(draft),
    setEngine: (nextEng) => {
      draft = normalizeEngine(nextEng);
      render();
    },
    syncDetectBadges,
    destroy: () => {
      promptEl?.removeEventListener('input', onPromptInput);
    },
  };
}
