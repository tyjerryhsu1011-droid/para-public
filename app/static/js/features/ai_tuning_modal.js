// 前置提示詞預設與互動引擎編輯視窗（預設組原地編輯覆寫／另存、結構化合成、互動變數黑板）

import { api, escapeHtml } from '../api.js';
import { dom } from '../core/dom.js';
import { closeSubmodal as defaultCloseSubmodal, confirmDanger, openSubmodal } from '../core/modal_manager.js';
import { ICONS } from '../ui/icons.js';
import { toast as defaultToast } from '../ui/toast.js';
import { enginesEqual, normalizeEngine } from './ai_engine/engine_core.js';
import { mountEngineEditor } from './ai_engine/engine_editor.js';
import { closeEngineGuideModal } from './ai_engine/engine_guide_modal.js';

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
  importedConfig = null,
  importedSetup = null,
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

  let presets = [];
  let activePresetId = null;
  const cfg = importedConfig || importedSetup || null;
  const hasImport = Boolean(cfg && typeof cfg === 'object');
  let curEngine = hasImport
    ? normalizeEngine({ ...(cfg.engine || {}), enabled: true })
    : normalizeEngine(sess?.engine);

  const initPrompt = hasImport && normalizeText(cfg.prompt)
    ? normalizeText(cfg.prompt)
    : normalizeText(sess?.storySystemPrompt ?? '');
  const initRole = hasImport ? normalizeText(cfg.role) : '';
  const initFocus = hasImport ? normalizeText(cfg.focus) : '';
  const initPresetName = hasImport ? normalizeText(cfg.name) : '';
  const importSrcMap = {
    json: '結構化設定',
    table: '變數設定表',
    scan: '變數自動掃描',
  };
  const importBannerHtml = hasImport
    ? `<div class="ait-import-banner" id="ait-import-banner">已匯入 ${curEngine.vars.length} 個變數${cfg.prompt ? '與手寫提示詞' : ''}（${importSrcMap[cfg.source] || '自動解析'}），確認後可「套用此次對話」或「存為新預設」</div>`
    : '';

  openOv(`
    <div class="sheet aic-tune-sheet">
      <div class="sheet-header aic-tune-header">
        <h2 class="sheet-title">提示詞與互動引擎</h2>
        <button type="button" class="icon-btn" id="ait-close" aria-label="關閉">${ico.close}</button>
      </div>
      <div class="sheet-body aic-tune-body">
        <section class="ait-sec">
          <div class="ait-sec-head">
            <span class="ait-sec-title">前置提示詞預設</span>
            <div class="ait-edit-meta" id="ait-edit-meta"></div>
          </div>
          <div class="ait-preset-row" id="ait-presets">
            <span class="form-hint">載入中…</span>
          </div>
          ${importBannerHtml}
          <div class="ait-struct-grid">
            <label class="ait-field">
              <span class="field-label">角色／職業</span>
              <input id="ait-role" class="input ait-input" type="text" maxlength="120" value="${escapeHtml(initRole)}" placeholder="角色定位（選填）">
            </label>
            <label class="ait-field">
              <span class="field-label">描寫聚焦</span>
              <input id="ait-focus" class="input ait-input" type="text" maxlength="200" value="${escapeHtml(initFocus)}" placeholder="聚焦重點（選填）">
            </label>
          </div>
          <div id="ait-var-chips" class="ait-var-chips hidden"></div>
          <textarea id="ait-prompt-ta" class="textarea ait-prompt-ta" rows="8" maxlength="4500" placeholder="系統前置提示詞">${escapeHtml(initPrompt)}</textarea>
          <div id="ait-engine-host"></div>
          <div class="ait-save-preset-row">
            <input id="ait-preset-name" class="input ait-input ait-preset-name" type="text" maxlength="40" value="${escapeHtml(initPresetName)}" placeholder="預設名稱">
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
  const varChipsEl = q('#ait-var-chips');
  const engineHostEl = q('#ait-engine-host');

  let lastSynthesized = synthesizePrompt(roleEl?.value, focusEl?.value);
  let savingPreset = false;
  let engineEditor = null;

  function getSelectedPreset() {
    if (!activePresetId) return null;
    return presets.find((p) => String(p.id ?? '') === String(activePresetId)) || null;
  }

  function getActivePreset() {
    const hit = getSelectedPreset();
    return (hit && !isBuiltinPreset(hit)) ? hit : null;
  }

  function isActivePresetDirty() {
    const cur = getActivePreset();
    if (!cur) return false;
    return (
      normalizeText(presetNameEl?.value) !== normalizeText(cur.name)
      || normalizeText(roleEl?.value) !== normalizeText(cur.role)
      || normalizeText(focusEl?.value) !== normalizeText(cur.focus)
      || normalizeText(promptEl?.value) !== normalizeText(cur.prompt)
      || !enginesEqual(curEngine, cur.engine)
    );
  }

  function syncEditStateUI() {
    const selected = getSelectedPreset();
    const cur = getActivePreset();
    const dirty = isActivePresetDirty();

    if (editMetaEl) {
      if (cur) {
        editMetaEl.innerHTML = `
          <span class="ait-status-pill ${dirty ? 'is-dirty' : 'is-saved'}" id="ait-status-pill">${dirty ? '未儲存' : '已儲存'}</span>
          <button type="button" class="ait-clear-sel-btn" id="ait-clear-sel">取消選取</button>
        `;
      } else if (selected && isBuiltinPreset(selected)) {
        editMetaEl.innerHTML = `
          <span class="ait-status-pill is-saved" id="ait-status-pill">內建工具</span>
          <button type="button" class="ait-clear-sel-btn" id="ait-clear-sel">取消選取</button>
        `;
      } else {
        editMetaEl.innerHTML = '';
      }
      editMetaEl.querySelector('#ait-clear-sel')?.addEventListener('click', () => {
        activePresetId = null;
        if (presetNameEl) presetNameEl.value = '';
        renderPresets();
        syncEditStateUI();
      });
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
      const isAct = Boolean(selected && chip.dataset.presetChip === String(selected.id));
      chip.classList.toggle('active', isAct);
      chip.classList.toggle('is-dirty', Boolean(cur && isAct && dirty));
    });
  }

  function loadPresetIntoEditor(hit) {
    if (!hit) return;
    q('#ait-import-banner')?.remove();
    const pid = String(hit.id ?? '');
    const r = String(hit.role || hit.persona || '');
    const f = String(hit.focus || hit.topic || '');
    const rawPrompt = String(hit.prompt || hit.system_prompt || hit.content || synthesizePrompt(r, f));
    activePresetId = pid || null;
    if (roleEl) roleEl.value = r;
    if (focusEl) focusEl.value = f;
    if (promptEl) promptEl.value = rawPrompt;
    if (presetNameEl) presetNameEl.value = isBuiltinPreset(hit) ? '' : String(hit.name || hit.label || '');
    curEngine = normalizeEngine(hit.engine);
    engineEditor?.setEngine(curEngine);
    // 僅在提示詞確實以結構化前綴開頭時同步基準，避免編輯角色／聚焦時重複拼接
    const syn = synthesizePrompt(r, f);
    lastSynthesized = (syn && rawPrompt.startsWith(syn)) ? syn : '';
    renderPresets();
    syncEditStateUI();
  }

  engineEditor = mountEngineEditor({
    hostEl: engineHostEl,
    varChipsEl,
    promptEl,
    initialEngine: curEngine,
    toast: notify,
    onChange: (nextEng) => {
      curEngine = normalizeEngine(nextEng);
      syncEditStateUI();
    },
    onLoadDemo: (demo) => {
      q('#ait-import-banner')?.remove();
      activePresetId = null;
      if (roleEl) roleEl.value = demo.role || '';
      if (focusEl) focusEl.value = demo.focus || '';
      if (promptEl) promptEl.value = demo.prompt || '';
      if (presetNameEl) presetNameEl.value = demo.name || '';
      curEngine = normalizeEngine(demo.engine);
      lastSynthesized = '';
      renderPresets();
      syncEditStateUI();
      engineEditor?.syncDetectBadges?.();
    },
  });

  q('#ait-close')?.addEventListener('click', () => {
    engineEditor?.destroy?.();
    closeEngineGuideModal();
    closeOv();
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
      const activeEng = engineEditor ? engineEditor.getEngine() : normalizeEngine(curEngine);
      curEngine = activeEng;
      const payload = { name, role, focus, prompt, engine: activeEng };
      if (overwrite && cur?.id) payload.id = cur.id;
      const res = await api.saveAiPreset(payload);
      const saved = res?.preset || {
        id: payload.id || `local_${Date.now()}`,
        name,
        role,
        focus,
        prompt,
        engine: activeEng,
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
        onApplyPrompt(matched.prompt, normalizeEngine(matched.engine));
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
      e.preventDefault();
      if (getActivePreset()) savePreset({ overwrite: true });
      else if (normalizeText(presetNameEl?.value)) savePreset({ overwrite: false });
    }
  });

  q('#ait-apply-session')?.addEventListener('click', () => {
    const val = normalizeText(promptEl?.value);
    const activeEng = engineEditor ? engineEditor.getEngine() : normalizeEngine(curEngine);
    engineEditor?.destroy?.();
    onApplyPrompt?.(val, activeEng);
    notify(hasImport ? '已套用互動設定（建議點頂端重開圖示開新局）' : '已套用至對話');
    closeOv();
  });

  q('#ait-save-default')?.addEventListener('click', async (e) => {
    const btn = e.currentTarget;
    const val = normalizeText(promptEl?.value);
    const activeEng = engineEditor ? engineEditor.getEngine() : normalizeEngine(curEngine);
    btn.disabled = true;
    try {
      if (typeof onSavedDefault === 'function') {
        await onSavedDefault(val, activeEng);
      } else {
        await api.updateAiPrompts({ story_alchemy: val });
      }
      onApplyPrompt?.(val, activeEng);
      notify('已設為全域預設');
    } catch (err) {
      notify(err?.detail || '儲存失敗', true);
    } finally {
      if (btn.isConnected) btn.disabled = false;
    }
  });

  api.listAiPresets().then((res) => {
    if (!rootEl.querySelector('.aic-tune-sheet')) return;
    presets = normalizePresets(res);
    const curNow = normalizeText(promptEl?.value);
    const autoHit = (!hasImport && curNow)
      ? presets.find((p) => normalizeText(p.prompt) === curNow)
      : null;
    if (autoHit) {
      loadPresetIntoEditor(autoHit);
    } else {
      renderPresets();
      syncEditStateUI();
    }
  }).catch(() => {
    if (presetsWrap) presetsWrap.innerHTML = '<span class="form-hint">預設載入失敗</span>';
  });
}
