// 全站 AI 系統提示詞管理中心（完整透明檢視與修改：看圖指引、分圖規則、擴寫文風、問 AI 語氣）

import { api, escapeHtml } from '../api.js';
import { dom } from '../core/dom.js';
import { closeModal, closeSubmodal, confirmDanger, openModal, openSubmodal } from '../core/modal_manager.js';
import { events } from '../core/store.js';
import { icon, ICONS } from '../ui/icons.js';
import { toast } from '../ui/toast.js';

export async function openAiPromptsSheet({ useSubmodal = true, focusKey = 'observe', onSaved = null } = {}) {
  const rootEl = useSubmodal ? dom.submodalRoot : dom.modalRoot;
  const closeAttr = useSubmodal ? 'data-close-submodal' : 'data-close-modal';
  const closeFn = useSubmodal ? closeSubmodal : closeModal;

  const shellHtml = `
    <div class="sheet pm-sheet">
      <div class="sheet-header">
        <div style="min-width:0">
          <h2 class="sheet-title">AI 提示詞中心</h2>
          <div class="ts-subtitle">檢視與修改所有底層系統指引，儲存立即生效</div>
        </div>
        <button type="button" class="icon-btn" ${closeAttr} aria-label="關閉">${ICONS.close}</button>
      </div>
      <div class="sheet-body pm-body" id="pm-body">
        <div class="form-hint" style="text-align:center;padding:28px 0">載入提示詞中…</div>
      </div>
      <div class="sheet-footer pm-footer">
        <button type="button" class="btn btn-ghost btn-sm" id="pm-clear-captions" title="清空舊的看圖觀察卡快取，讓舊圖改用新的看圖指引重看（不影響已貼標籤）">清除舊觀察卡</button>
        <button type="button" class="btn btn-primary btn-sm" id="pm-save-all">${icon('save', 'is-sm')}<span>儲存全部變更</span></button>
      </div>
    </div>
  `;

  if (useSubmodal) openSubmodal(shellHtml);
  else openModal('ai-prompts', shellHtml);

  let items = [];
  try {
    const res = await api.getAiPrompts();
    items = res.prompts || [];
  } catch (err) {
    const b = rootEl.querySelector('#pm-body');
    if (b) b.innerHTML = `<div class="form-error">${escapeHtml(err.detail || '無法載入提示詞')}</div>`;
    return;
  }

  const draftValues = new Map(items.map((it) => [it.key, it.value]));
  const bodyEl = rootEl.querySelector('#pm-body');
  if (!bodyEl) return;

  function render() {
    const groups = [];
    const seen = new Set();
    for (const it of items) {
      if (!seen.has(it.group)) {
        seen.add(it.group);
        groups.push(it.group);
      }
    }

    bodyEl.innerHTML = groups.map((g) => {
      const groupItems = items.filter((x) => x.group === g);
      return `
        <div class="pm-group">
          <div class="pm-group-title">${escapeHtml(g)}</div>
          ${groupItems.map((it) => {
            const curVal = draftValues.get(it.key) ?? it.value;
            const isCustom = curVal.trim() !== it.default.trim();
            const openAttr = (it.key === focusKey || isCustom) ? ' open' : '';
            const presets = Array.isArray(it.presets) ? it.presets : [];
            return `
              <details class="pm-card" data-pm-card="${escapeHtml(it.key)}"${openAttr}>
                <summary class="pm-card-summary">
                  <span class="pm-card-title">${escapeHtml(it.title)}</span>
                  <span class="pm-badge ${isCustom ? 'is-custom' : ''}">${isCustom ? '已自訂' : '預設'}</span>
                </summary>
                <div class="pm-card-inner">
                  <p class="form-hint pm-desc">${escapeHtml(it.desc)}</p>
                  ${presets.length > 0 ? `
                    <div class="pm-presets">
                      ${presets.map((p, pIdx) => `
                        <button type="button" class="btn btn-secondary btn-sm" data-pm-preset="${escapeHtml(it.key)}" data-preset-idx="${pIdx}">${escapeHtml(p.label)}</button>
                      `).join('')}
                    </div>
                  ` : ''}
                  <textarea class="textarea pm-textarea" rows="5" maxlength="4000" data-pm-input="${escapeHtml(it.key)}">${escapeHtml(curVal)}</textarea>
                  <div class="pm-card-acts">
                    <button type="button" class="btn btn-ghost btn-sm" data-pm-reset="${escapeHtml(it.key)}">恢復原廠預設</button>
                  </div>
                </div>
              </details>
            `;
          }).join('')}
        </div>
      `;
    }).join('');

    bodyEl.querySelectorAll('[data-pm-input]').forEach((ta) => {
      ta.addEventListener('input', () => {
        const k = ta.dataset.pmInput;
        draftValues.set(k, ta.value || '');
        const it = items.find((x) => x.key === k);
        const badge = ta.closest('.pm-card')?.querySelector('.pm-badge');
        if (it && badge) {
          const custom = (ta.value || '').trim() !== it.default.trim();
          badge.classList.toggle('is-custom', custom);
          badge.textContent = custom ? '已自訂' : '預設';
        }
      });
    });

    bodyEl.querySelectorAll('[data-pm-preset]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const k = btn.dataset.pmPreset;
        const idx = Number(btn.dataset.presetIdx);
        const it = items.find((x) => x.key === k);
        const preset = it?.presets?.[idx];
        if (!preset) return;
        draftValues.set(k, preset.text);
        const ta = bodyEl.querySelector(`[data-pm-input="${CSS.escape(k)}"]`);
        if (ta) {
          ta.value = preset.text;
          ta.dispatchEvent(new Event('input', { bubbles: true }));
          ta.focus();
        }
        toast('已套用範本，可繼續微調後點「儲存全部變更」');
      });
    });

    bodyEl.querySelectorAll('[data-pm-reset]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const k = btn.dataset.pmReset;
        const it = items.find((x) => x.key === k);
        if (!it) return;
        draftValues.set(k, it.default);
        const ta = bodyEl.querySelector(`[data-pm-input="${CSS.escape(k)}"]`);
        if (ta) {
          ta.value = it.default;
          ta.dispatchEvent(new Event('input', { bubbles: true }));
        }
        toast(`已還原「${it.title}」為預設值（請點儲存生效）`);
      });
    });
  }

  render();

  rootEl.querySelector('#pm-clear-captions')?.addEventListener('click', async (e) => {
    const ok = await confirmDanger({
      title: '清除全部舊視覺觀察卡快取？',
      message: '這會清掉之前 AI 看過圖產生的描述快取，讓下次分圖或擴寫改用你剛修改的新看圖指引重看；圖庫裡已貼好的所有標籤完全不受影響。',
      confirmText: '確認清除',
    });
    if (!ok) return;
    const btn = e.currentTarget;
    btn.disabled = true;
    try {
      const res = await api.clearAiCaptions();
      toast(`已清除 ${res.cleared || 0} 張舊觀察卡，下次將套用新指引重看`);
      events.emit('ai:poll-now');
    } catch (err) {
      toast(err.detail || '清除失敗', true);
    } finally {
      if (btn.isConnected) btn.disabled = false;
    }
  });

  rootEl.querySelector('#pm-save-all')?.addEventListener('click', async (e) => {
    const btn = e.currentTarget;
    btn.disabled = true;
    const patch = {};
    for (const it of items) {
      const val = (draftValues.get(it.key) ?? '').trim();
      patch[it.key] = val === it.default.trim() ? '' : val;
    }
    try {
      const res = await api.updateAiPrompts(patch);
      items = res.prompts || items;
      events.emit('ai:poll-now');
      await onSaved?.(items);
      toast('已儲存全部 AI 提示詞，立即生效');
      closeFn();
    } catch (err) {
      toast(err.detail || '儲存失敗', true);
      if (btn.isConnected) btn.disabled = false;
    }
  });
}
