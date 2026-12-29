// 大版面模型與前置提示詞微調視窗（模型快切、預設組原地編輯覆寫／另存、結構化合成、文風範本）

import { api, escapeHtml } from '../api.js';
import { dom } from '../core/dom.js';
import { closeSubmodal as defaultCloseSubmodal, confirmDanger, openSubmodal } from '../core/modal_manager.js';
import { ICONS } from '../ui/icons.js';
import { toast as defaultToast } from '../ui/toast.js';
import { shortModelLabel } from './alchemy_tray.js';
import { createEmptyEngineConfig, normalizeEngineConfig } from './ai_engine/engine_core.js';
import { createEngineEditor } from './ai_engine/engine_editor.js';
import { openEngineGuideModal } from './ai_engine/engine_guide_modal.js';

const FEW_SHOT_KEY = 'writing_few_shot';

function normalizePresets(res) {
  if (Array.isArray(res)) return res;
  if (Array.isArray(res?.presets)) return res.presets;
  if (Array.isArray(res?.items)) return res.items;
  return [];
}

function synthesizePrompt(role, focus) {
  const r = String(role || '').trim();
  const f = String(focus || '').trim();
  const lines = [];
  if (r) lines.push(`角色定位：${r}`);
  if (f) lines.push(`描寫聚焦：${f}`);
  return lines.join('\n');
}

function normalizeText(val) {
  return String(val || '').replace(/\r\n/g, '\n').trim();
}

function isBuiltinPreset(p) {
  return Boolean(p?.builtin || p?.is_builtin || p?.readonly || p?.locked);
}

export async function openAiTuningModal({
  sess = null,
  availableModels = [],
  activeModel = '',
  importedSetup = null,
  onModelChange = null,
  onApplyPrompt = null,
  onSavedDefault = null,
  openSubmodalOverlay = null,
  closeSubmodal = null,
  submodalRoot = null,
  icons = null,
  toast = null,
} = {}) {
  const rootEl = submodalRoot || dom.submodalRoot;
  const openOv = typeof openSubmodalOverlay === 'function' ? openSubmodalOverlay : openSubmodal;
  const closeOv = typeof closeSubmodal === 'function' ? closeSubmodal : defaultCloseSubmodal;
  const ico = icons || ICONS;
  const notify = typeof toast === 'function' ? toast : defaultToast;

  const models = Array.isArray(availableModels) ? availableModels.filter(Boolean) : [];
  let curModel = activeModel || models[0] || '';
  let presets = [];
  let activePresetId = null;
  let fewShotRaw = '';

  const initPrompt = normalizeText(importedSetup?.prompt ?? sess?.storySystemPrompt ?? '');
  let curEngine = normalizeEngineConfig(importedSetup?.engine || sess?.engineConfig || createEmptyEngineConfig());
  let engineEditor = null;

  openOv(`
    <div class="sheet aic-tune-sheet">
      <div class="sheet-header aic-tune-header">
        <h2 class="sheet-title">模型與指令</h2>
        <button type="button" class="icon-btn" id="ait-close" aria-label="關閉">${ico.close}</button>
      </div>
      <div class="sheet-body aic-tune-body">
        <section class="ait-sec">
          <div class="ait-sec-title">模型</div>
          <div class="ait-pill-wrap" id="ait-models">
            ${models.length === 0
              ? '<span class="form-hint">未偵測到模型</span>'
              : models.map((m) => `
                  <button type="button" class="seg-btn ait-model-pill ${curModel === m ? 'active' : ''}" data-ait-model="${escapeHtml(m)}" title="${escapeHtml(m)}">${escapeHtml(shortModelLabel(m))}</button>
                `).join('')
            }
          </div>
        </section>

        <section class="ait-sec">
          <div class="ait-sec-head">
            <span class="ait-sec-title">前置提示詞預設</span>
            <div class="ait-edit-meta" id="ait-edit-meta"></div>
          </div>
          <div class="ait-preset-row" id="ait-presets">
            <span class="form-hint">載入中…</span>
          </div>
          <div class="ait-struct-grid">
            <label class="ait-field">
              <span class="field-label">角色／職業</span>
              <input id="ait-role" class="input ait-input" type="text" maxlength="120" placeholder="角色定位（選填）">
            </label>
            <label class="ait-field">
              <span class="field-label">描寫聚焦</span>
              <input id="ait-focus" class="input ait-input" type="text" maxlength="200" placeholder="聚焦重點（選填）">
            </label>
          </div>
          <div id="aie-var-pills" class="aie-var-pills hidden"></div>
          <textarea id="ait-prompt-ta" class="textarea ait-prompt-ta" rows="8" maxlength="4500" placeholder="系統前置提示詞">${escapeHtml(initPrompt)}</textarea>
          <div id="aie-editor-mount" class="aie-editor-mount"></div>
          <div class="ait-save-preset-row">
            <input id="ait-preset-name" class="input ait-input ait-preset-name" type="text" maxlength="40" placeholder="預設名稱">
            <div class="ait-save-preset-btns">
              <button type="button" class="btn btn-primary btn-sm hidden" id="ait-update-preset">儲存更新</button>
              <button type="button" class="btn btn-secondary btn-sm" id="ait-save-preset">存為新預設</button>
            </div>
          </div>
          <div class="ait-action-row">
            <button type="button" class="btn btn-primary btn-sm" id="ait-apply-session">套用此次對話</button>
            <button type="button" class="btn btn-secondary btn-sm" id="ait-save-default">設為全域預設</button>
          </div>
        </section>

        <section class="ait-sec">
          <div class="ait-sec-head">
            <span class="ait-sec-title">文風範本</span>
            <button type="button" class="btn btn-primary btn-sm" id="ait-save-fs">儲存範本</button>
          </div>
          <textarea id="ait-fewshot-ta" class="textarea ait-fs-ta" rows="6" maxlength="6000" placeholder="以 --- 分隔多段範本"></textarea>
        </section>
      </div>
    </div>
  `);

  const q = (sel) => rootEl.querySelector(sel);
  const sheetEl = q('.aic-tune-sheet');
  const roleEl = q('#ait-role');
  const focusEl = q('#ait-focus');
  const promptEl = q('#ait-prompt-ta');
  const presetNameEl = q('#ait-preset-name');
  const presetsWrap = q('#ait-presets');
  const editMetaEl = q('#ait-edit-meta');
  const updatePresetBtn = q('#ait-update-preset');
  const savePresetBtn = q('#ait-save-preset');
  const fewShotEl = q('#ait-fewshot-ta');

  let lastSynthesized = synthesizePrompt(roleEl?.value, focusEl?.value);
  let savingPreset = false;

  function getActivePreset() {
    if (!activePresetId) return null;
    const hit = presets.find((p) => String(p.id ?? '') === String(activePresetId));
    return (hit && !isBuiltinPreset(hit)) ? hit : null;
  }

  function isActivePresetDirty() {
    const cur = getActivePreset();
    if (!cur) return false;
    const savedEng = JSON.stringify(normalizeEngineConfig(cur.engine || createEmptyEngineConfig()));
    const nowEng = JSON.stringify(normalizeEngineConfig(curEngine));
    return (
      normalizeText(presetNameEl?.value) !== normalizeText(cur.name)
      || normalizeText(roleEl?.value) !== normalizeText(cur.role)
      || normalizeText(focusEl?.value) !== normalizeText(cur.focus)
      || normalizeText(promptEl?.value) !== normalizeText(cur.prompt)
      || nowEng !== savedEng
    );
  }

  function syncEditStateUI() {
    const cur = getActivePreset();
    const dirty = isActivePresetDirty();

    if (editMetaEl) {
      if (cur) {
        editMetaEl.innerHTML = `
          <span class="ait-status-pill ${dirty ? 'is-dirty' : 'is-saved'}" id="ait-status-pill">${dirty ? '未儲存' : '已儲存'}</span>
          <button type="button" class="ait-clear-sel-btn" id="ait-clear-sel">取消選取</button>
        `;
        editMetaEl.querySelector('#ait-clear-sel')?.addEventListener('click', () => {
          activePresetId = null;
          if (presetNameEl) presetNameEl.value = '';
          renderPresets();
          syncEditStateUI();
        });
      } else {
        editMetaEl.innerHTML = '';
      }
    }

    if (updatePresetBtn) {
      updatePresetBtn.classList.toggle('hidden', !cur);
      updatePresetBtn.classList.toggle('btn-primary', Boolean(cur && dirty));
      updatePresetBtn.classList.toggle('btn-secondary', Boolean(cur && !dirty));
      updatePresetBtn.disabled = savingPreset;
    }

    if (savePresetBtn) {
      savePresetBtn.textContent = cur ? '另存新預設' : '存為新預設';
      savePresetBtn.classList.toggle('btn-ghost', Boolean(cur));
      savePresetBtn.classList.toggle('btn-secondary', !cur);
      savePresetBtn.disabled = savingPreset;
    }

    presetsWrap?.querySelectorAll('[data-preset-chip]').forEach((chip) => {
      const isAct = Boolean(cur && chip.dataset.presetChip === String(cur.id));
      chip.classList.toggle('active', isAct);
      chip.classList.toggle('is-dirty', isAct && dirty);
    });
  }

  function loadPresetIntoEditor(hit) {
    if (!hit) return;
    const pid = String(hit.id ?? '');
    const r = String(hit.role || hit.persona || '');
    const f = String(hit.focus || hit.topic || '');
    const rawPrompt = String(hit.prompt || hit.system_prompt || hit.content || synthesizePrompt(r, f));
    activePresetId = isBuiltinPreset(hit) ? null : (pid || null);
    if (roleEl) roleEl.value = r;
    if (focusEl) focusEl.value = f;
    if (promptEl) promptEl.value = rawPrompt;
    if (presetNameEl) presetNameEl.value = isBuiltinPreset(hit) ? '' : String(hit.name || hit.label || '');
    curEngine = normalizeEngineConfig(hit.engine || createEmptyEngineConfig());
    engineEditor?.setValue(curEngine);
    // 僅在提示詞確實以結構化前綴開頭時同步基準，避免編輯角色／聚焦時重複拼接
    const syn = synthesizePrompt(r, f);
    lastSynthesized = (syn && rawPrompt.startsWith(syn)) ? syn : '';
    renderPresets();
    syncEditStateUI();
  }

  engineEditor = createEngineEditor({
    containerEl: q('#aie-editor-mount'),
    pillsContainerEl: q('#aie-var-pills'),
    promptTextareaEl: promptEl,
    initialEngine: curEngine,
    icons: ico,
    toast: notify,
    onChange: (nextEng) => {
      curEngine = nextEng;
      syncEditStateUI();
    },
    onOpenGuide: () => openEngineGuideModal({
      engineCfg: curEngine,
      icons: ico,
      toast: notify,
      onInsertSkeleton: (tpl) => {
        if (promptEl) promptEl.value = tpl.prompt;
        curEngine = normalizeEngineConfig(tpl.engine);
        engineEditor?.setValue(curEngine);
        syncEditStateUI();
      },
      onLoadDemo: (tpl) => {
        if (promptEl) promptEl.value = tpl.prompt;
        curEngine = normalizeEngineConfig(tpl.engine);
        engineEditor?.setValue(curEngine);
        syncEditStateUI();
      },
    }),
  });

  q('#ait-close')?.addEventListener('click', () => closeOv());

  q('#ait-models')?.querySelectorAll('[data-ait-model]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const target = btn.dataset.aitModel || '';
      if (!target || target === curModel) return;
      curModel = target;
      q('#ait-models')?.querySelectorAll('[data-ait-model]').forEach((b) => {
        b.classList.toggle('active', b.dataset.aitModel === curModel);
      });
      try {
        await onModelChange?.(curModel);
      } catch (err) {
        notify(err?.detail || err?.message || '切換失敗', true);
      }
    });
  });

  function renderPresets() {
    if (!presetsWrap) return;
    if (presets.length === 0) {
      presetsWrap.innerHTML = '<span class="form-hint">尚無自訂預設</span>';
      return;
    }
    const dirty = isActivePresetDirty();
    presetsWrap.innerHTML = presets.map((p, idx) => {
      const pid = String(p.id ?? p.key ?? idx);
      const label = String(p.name || p.label || p.title || `預設 ${idx + 1}`);
      const custom = !isBuiltinPreset(p) && Boolean(p.id);
      const isAct = activePresetId === pid;
      return `
        <span class="ait-preset-chip ${isAct ? 'active' : ''}${isAct && dirty ? ' is-dirty' : ''}" data-preset-chip="${escapeHtml(pid)}">
          <button type="button" class="ait-preset-btn" data-use-preset="${escapeHtml(pid)}" title="點選載入並編輯「${escapeHtml(label)}」">${escapeHtml(label)}</button>
          ${custom ? `<button type="button" class="ait-preset-del" data-del-preset="${escapeHtml(p.id)}" aria-label="刪除預設">${ico.close}</button>` : ''}
        </span>
      `;
    }).join('');

    presetsWrap.querySelectorAll('[data-use-preset]').forEach((btn) => {
      btn.addEventListener('click', async () => {
        const pid = btn.dataset.usePreset;
        const hit = presets.find((p, i) => String(p.id ?? p.key ?? i) === pid);
        if (!hit) return;
        if (activePresetId && String(activePresetId) === String(pid)) {
          promptEl?.focus();
          return;
        }
        const cur = getActivePreset();
        if (cur && isActivePresetDirty()) {
          const ok = await confirmDanger({
            title: '放棄尚未儲存的修改？',
            message: `「${cur.name}」有未儲存的修改，切換至「${hit.name}」後將遺失。`,
            confirmText: '放棄並切換',
          });
          if (!ok) return;
        }
        loadPresetIntoEditor(hit);
      });
    });

    presetsWrap.querySelectorAll('[data-del-preset]').forEach((btn) => {
      btn.addEventListener('click', async (e) => {
        e.stopPropagation();
        const delId = btn.dataset.delPreset;
        if (!delId) return;
        const target = presets.find((p) => String(p.id) === String(delId));
        const ok = await confirmDanger({
          title: `刪除預設「${target?.name || '此預設'}」？`,
          message: '將永久移除此自訂預設組，不影響已輸入的編輯框內容。',
          confirmText: '刪除',
        });
        if (!ok) return;
        btn.disabled = true;
        try {
          const res = await api.deleteAiPreset(delId);
          presets = res?.presets ? normalizePresets(res) : presets.filter((p) => String(p.id) !== String(delId));
          if (activePresetId === String(delId)) {
            activePresetId = null;
            if (presetNameEl) presetNameEl.value = '';
          }
          renderPresets();
          syncEditStateUI();
          notify(`已刪除預設「${target?.name || ''}」`);
        } catch (err) {
          notify(err?.detail || '刪除失敗', true);
          if (btn.isConnected) btn.disabled = false;
        }
      });
    });
  }

  // 結構化欄位異動時即時同步至下方提示詞編輯框
  function syncFromStruct() {
    if (!promptEl) return;
    const next = synthesizePrompt(roleEl?.value, focusEl?.value);
    const cur = promptEl.value || '';
    if (!cur.trim() || cur.trim() === lastSynthesized.trim()) {
      promptEl.value = next;
    } else if (lastSynthesized && cur.startsWith(lastSynthesized)) {
      const tail = cur.slice(lastSynthesized.length).replace(/^\n+/, '');
      promptEl.value = next ? (tail ? `${next}\n\n${tail}` : next) : tail;
    } else {
      promptEl.value = next ? `${next}\n\n${cur}` : cur;
    }
    lastSynthesized = next;
    syncEditStateUI();
  }

  roleEl?.addEventListener('input', syncFromStruct);
  focusEl?.addEventListener('input', syncFromStruct);
  promptEl?.addEventListener('input', syncEditStateUI);
  presetNameEl?.addEventListener('input', syncEditStateUI);

  async function savePreset({ overwrite = false } = {}) {
    if (savingPreset) return;
    const cur = overwrite ? getActivePreset() : null;
    if (overwrite && !cur) return;

    const name = normalizeText(presetNameEl?.value);
    const role = normalizeText(roleEl?.value);
    const focus = normalizeText(focusEl?.value);
    const prompt = normalizeText(promptEl?.value) || synthesizePrompt(role, focus);
    if (!name) {
      notify('請輸入預設名稱', true);
      presetNameEl?.focus();
      return;
    }
    if (!prompt) {
      notify('提示詞為空', true);
      promptEl?.focus();
      return;
    }

    const prevPrompt = cur ? normalizeText(cur.prompt) : '';
    const wasSessionSynced = Boolean(
      overwrite
      && typeof onApplyPrompt === 'function'
      && prevPrompt
      && normalizeText(sess?.storySystemPrompt) === prevPrompt,
    );

    savingPreset = true;
    syncEditStateUI();
    try {
      const payload = { name, role, focus, prompt, engine: normalizeEngineConfig(curEngine) };
      if (overwrite && cur?.id) payload.id = cur.id;
      const res = await api.saveAiPreset(payload);
      const saved = res?.preset || {
        id: payload.id || `local_${Date.now()}`,
        name,
        role,
        focus,
        prompt,
        engine: payload.engine,
        builtin: false,
      };
      if (Array.isArray(res?.presets)) {
        presets = normalizePresets(res);
      } else {
        const fresh = await api.listAiPresets().catch(() => null);
        presets = fresh ? normalizePresets(fresh) : [...presets.filter((p) => String(p.id) !== String(saved.id)), saved];
      }
      const matched = presets.find((p) => String(p.id) === String(saved.id)) || saved;
      loadPresetIntoEditor(matched);
      if (wasSessionSynced) {
        onApplyPrompt(matched.prompt, normalizeEngineConfig(matched.engine || curEngine));
        notify(`已更新「${matched.name}」（已同步此次對話）`);
      } else {
        notify(overwrite ? `已更新預設「${matched.name}」` : `已儲存預設「${matched.name}」`);
      }
    } catch (err) {
      notify(err?.detail || '儲存失敗', true);
    } finally {
      savingPreset = false;
      if (rootEl.querySelector('.aic-tune-sheet')) syncEditStateUI();
    }
  }

  updatePresetBtn?.addEventListener('click', () => savePreset({ overwrite: true }));
  savePresetBtn?.addEventListener('click', () => savePreset({ overwrite: false }));

  sheetEl?.addEventListener('keydown', (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 's') {
      if (e.target === fewShotEl) return;
      e.preventDefault();
      if (getActivePreset()) savePreset({ overwrite: true });
      else if (normalizeText(presetNameEl?.value)) savePreset({ overwrite: false });
    }
  });

  q('#ait-apply-session')?.addEventListener('click', () => {
    const val = normalizeText(promptEl?.value);
    onApplyPrompt?.(val, normalizeEngineConfig(curEngine));
    notify('已套用至對話');
    closeOv();
  });

  q('#ait-save-default')?.addEventListener('click', async (e) => {
    const btn = e.currentTarget;
    const val = normalizeText(promptEl?.value);
    btn.disabled = true;
    try {
      if (typeof onSavedDefault === 'function') {
        await onSavedDefault(val);
      } else {
        await api.updateAiPrompts({ story_alchemy: val });
      }
      onApplyPrompt?.(val);
      notify('已設為全域預設');
    } catch (err) {
      notify(err?.detail || '儲存失敗', true);
    } finally {
      if (btn.isConnected) btn.disabled = false;
    }
  });

  q('#ait-save-fs')?.addEventListener('click', async (e) => {
    const btn = e.currentTarget;
    const val = normalizeText(fewShotEl?.value);
    btn.disabled = true;
    try {
      await api.updateAiPrompts({ [FEW_SHOT_KEY]: val });
      fewShotRaw = val;
      notify('已儲存範本');
    } catch (err) {
      notify(err?.detail || '儲存失敗', true);
    } finally {
      if (btn.isConnected) btn.disabled = false;
    }
  });

  // 並行載入預設組與文風範本；若為外部匯入設定則保留匯入內容並對焦預設名稱方便直接另存
  Promise.allSettled([api.listAiPresets(), api.getAiPrompts()]).then(([pRes, pmRes]) => {
    if (!rootEl.querySelector('.aic-tune-sheet')) return;
    if (pRes.status === 'fulfilled') {
      presets = normalizePresets(pRes.value);
      if (importedSetup) {
        renderPresets();
        syncEditStateUI();
        presetNameEl?.focus();
      } else {
        const curNow = normalizeText(promptEl?.value);
        const autoHit = curNow
          ? presets.find((p) => !isBuiltinPreset(p) && normalizeText(p.prompt) === curNow)
          : null;
        if (autoHit) {
          loadPresetIntoEditor(autoHit);
        } else {
          renderPresets();
          syncEditStateUI();
        }
      }
    } else if (presetsWrap) {
      presetsWrap.innerHTML = '<span class="form-hint">預設載入失敗</span>';
    }
    if (pmRes.status === 'fulfilled') {
      const list = pmRes.value?.prompts || [];
      const fsItem = list.find((x) => x.key === FEW_SHOT_KEY);
      fewShotRaw = String(fsItem?.value ?? '');
      if (fewShotEl && document.activeElement !== fewShotEl) {
        fewShotEl.value = fewShotRaw;
      }
    }
  });
}
