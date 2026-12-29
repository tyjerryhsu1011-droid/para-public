// 獨立 AI 中心抽屜：WD 純碼引擎、模型快切與折疊式舊版大模型分類工具

import { api, escapeHtml } from '../api.js';
import { dom } from '../core/dom.js';
import { closeModal, openModal } from '../core/modal_manager.js';
import { events, state } from '../core/store.js';
import { icon, ICONS } from '../ui/icons.js';
import { toast } from '../ui/toast.js';
import { openAiPromptsSheet } from './ai_prompts_sheet.js';
import { openTaggedRescanSheet } from './ai_rescan_sheet.js';
import { openAiTuningModal } from './ai_tuning_modal.js';
import { shortModelLabel } from './alchemy_tray.js';
import { openLogicRulesSheet } from './logic_rules_sheet.js';
import { openWdStatsSheet } from './wd_stats_sheet.js';

let _wdPollTimer = null;
let _latestWdStatus = null;

function stopWdPoll() {
  if (_wdPollTimer) {
    clearInterval(_wdPollTimer);
    _wdPollTimer = null;
  }
}

function renderAiLiveCardCompact(st) {
  if (!st) return '<div class="form-hint">—</div>';
  const pct = st.total > 0 ? Math.min(100, Math.round((st.current / st.total) * 100)) : 0;
  if (st.running) {
    return `
      <div class="ai-progress-box is-running">
        <div class="ai-progress-top">
          <span class="ai-pulse-dot" aria-hidden="true"></span>
          <span class="ai-progress-text">${st.current || 0}/${st.total || '…'}</span>
          <button type="button" class="btn btn-danger-mini" id="aicen-ai-cancel">停止</button>
        </div>
        <div class="ai-progress-track"><div class="ai-progress-fill" style="width:${st.total > 0 ? pct : 15}%"></div></div>
      </div>
    `;
  }
  return `
    <div class="ai-progress-box">
      <div class="ai-stat-grid">
        <div class="ai-stat-cell">
          <span class="ai-stat-label">待整理</span>
          <strong class="ai-stat-val">${Number(st.pending_untagged || 0)}</strong>
        </div>
        <div class="ai-stat-cell">
          <span class="ai-stat-label">規則 / 觀察卡</span>
          <strong class="ai-stat-val">${st.tags_with_rules || 0} / ${st.cached_captions || 0}</strong>
        </div>
      </div>
    </div>
  `;
}

function renderWdCard(wd) {
  if (!wd) return '<div class="form-hint">—</div>';
  const total = Number(wd.total_images || 0);
  const scanned = Number(wd.scanned_images || 0);
  const pct = total > 0 ? Math.min(100, Math.round((scanned / total) * 100)) : 0;
  const runPct = wd.running && Number(wd.total || 0) > 0
    ? Math.min(100, Math.round((Number(wd.current || 0) / Number(wd.total)) * 100))
    : pct;

  return `
    <div class="aicen-wd-box ${wd.running ? 'is-running' : ''}">
      <div class="aicen-wd-top">
        <span class="aicen-wd-count">已萃取 ${scanned} / ${total} 張</span>
        ${wd.running
          ? `<span class="ai-pulse-dot" aria-hidden="true"></span><button type="button" class="btn btn-danger-mini" id="aicen-wd-cancel">停止</button>`
          : `<span class="aicen-wd-pct">${pct}%</span>`
        }
      </div>
      <div class="ai-progress-track">
        <div class="ai-progress-fill" style="width:${runPct}%"></div>
      </div>
    </div>
  `;
}

export function updateAiLiveBoxInCenter() {
  if (state.modalType !== 'ai-center') return;
  const box = dom.modalRoot.querySelector('#aicen-ai-live');
  if (!box) return;
  box.innerHTML = renderAiLiveCardCompact(state.aiStatus);
  box.querySelector('#aicen-ai-cancel')?.addEventListener('click', async (e) => {
    e.currentTarget.disabled = true;
    try {
      await api.cancelAiJob();
      toast('已送出停止');
      events.emit('ai:poll-now');
    } catch (err) {
      toast(err?.detail || '停止失敗', true);
    }
  });
  const busy = Boolean(state.aiStatus?.running);
  ['#aicen-ai-run-untagged', '#aicen-ai-rescan-tagged', '#aicen-ai-reclassify'].forEach((sel) => {
    const el = dom.modalRoot.querySelector(sel);
    if (el) el.disabled = busy;
  });
}

function updateWdBoxInCenter() {
  if (state.modalType !== 'ai-center') return;
  const box = dom.modalRoot.querySelector('#aicen-wd-live');
  if (!box) return;
  box.innerHTML = renderWdCard(_latestWdStatus);
  box.querySelector('#aicen-wd-cancel')?.addEventListener('click', async (e) => {
    e.currentTarget.disabled = true;
    try {
      await api.cancelWdExtract();
      toast('已停止萃取');
      await refreshWdStatus();
    } catch (err) {
      toast(err?.detail || '停止失敗', true);
    }
  });
  const extractBtn = dom.modalRoot.querySelector('#aicen-wd-extract');
  if (extractBtn) extractBtn.disabled = Boolean(_latestWdStatus?.running);
}

async function refreshWdStatus() {
  try {
    _latestWdStatus = await api.getWdStatus();
    updateWdBoxInCenter();
    if (_latestWdStatus?.running && !_wdPollTimer) {
      _wdPollTimer = setInterval(async () => {
        if (state.modalType !== 'ai-center') {
          stopWdPoll();
          return;
        }
        try {
          _latestWdStatus = await api.getWdStatus();
          updateWdBoxInCenter();
          if (!_latestWdStatus?.running) {
            stopWdPoll();
            events.emit('ai:poll-now');
          }
        } catch { /* 靜默 */ }
      }, 1500);
    } else if (!_latestWdStatus?.running && _wdPollTimer) {
      stopWdPoll();
    }
  } catch { /* 靜默 */ }
}

export async function openAiCenterSheet({
  onOpenTagStudio,
  onOpenLogicRules,
  onOpenAiChat,
  onOpenTuning,
} = {}) {
  stopWdPoll();
  openModal('ai-center', `
    <div class="sheet aic-center-sheet">
      <div class="sheet-header">
        <h2 class="sheet-title">AI 中心</h2>
        <button type="button" class="icon-btn" data-close-modal aria-label="關閉">${ICONS.close}</button>
      </div>
      <div class="sheet-body aicen-body" id="aicen-body">
        <div class="form-hint st-text-center" style="padding:28px 0">載入中…</div>
      </div>
    </div>
  `, () => {
    stopWdPoll();
  });

  const body = dom.modalRoot.querySelector('#aicen-body');
  if (!body) return;

  let settings;
  let aiStatus = state.aiStatus;
  let wdStatus = null;

  try {
    const [s, ai, wd] = await Promise.all([
      api.getSettings(),
      api.getAiStatus(false).catch(() => null),
      api.getWdStatus().catch(() => null),
    ]);
    settings = s;
    if (ai) {
      aiStatus = ai;
      state.aiStatus = ai;
    }
    wdStatus = wd;
    _latestWdStatus = wd;
  } catch (err) {
    body.innerHTML = `<div class="form-error">${escapeHtml(err?.detail || '載入失敗')}</div>`;
    return;
  }

  const visionModels = Array.isArray(settings.ai_installed_models) ? settings.ai_installed_models : [];
  const allModels = Array.isArray(settings.ai_all_installed_models) && settings.ai_all_installed_models.length > 0
    ? settings.ai_all_installed_models
    : visionModels;
  const activeVision = String(settings.ai_model || '');
  const activeWriter = String(settings.ai_expand_model || '');
  const thresholdOpts = [
    { val: 0, label: '關' },
    { val: 20, label: '20' },
    { val: 30, label: '30' },
    { val: 40, label: '40' },
    { val: 50, label: '50' },
  ];
  const activeThreshold = settings.ai_enabled ? Number(settings.ai_auto_threshold || 0) : 0;

  const wdReady = Boolean(wdStatus?.wd_ready ?? settings.wd_ready);
  const ollamaReady = Boolean(settings.ollama_ready || allModels.length > 0);
  const showWhiteboardGuide = !wdReady && allModels.length === 0;

  body.innerHTML = `
    ${showWhiteboardGuide ? `
      <section class="section-block aicen-sec">
        <div class="form-hint">
          目前為<strong>純圖庫模式</strong>：未偵測到本機 WD 或 Ollama 模型，瀏覽、標籤與下載功能皆可正常使用。若要啟用自動標註或 AI 創作，請依 <code>docs/MODELS.md</code> 放置模型並在「設定 → 本機路徑與遠端存取」指定資料夾。
        </div>
      </section>
    ` : ''}

    <section class="section-block aicen-sec">
      <div class="section-head">
        <h3 class="section-title">WD 引擎</h3>
        ${!wdReady ? `<span class="form-hint">待放置模型</span>` : ''}
      </div>
      <div id="aicen-wd-live">${renderWdCard(wdStatus)}</div>
      <div class="aicen-grid">
        <button type="button" class="btn btn-primary btn-sm" id="aicen-wd-extract" ${(!wdReady || wdStatus?.running) ? 'disabled' : ''}>${icon('layers', 'is-sm')}<span>萃取未掃圖</span></button>
        <button type="button" class="btn btn-secondary btn-sm" id="aicen-wd-analyze" ${!wdReady ? 'disabled' : ''}>${icon('flame', 'is-sm')}<span>分析全庫</span></button>
        <button type="button" class="btn btn-secondary btn-sm" id="aicen-wd-studio">${icon('barChart', 'is-sm')}<span>WD 與標籤中心</span></button>
        <button type="button" class="btn btn-secondary btn-sm" id="aicen-logic-rules">${icon('logicGate', 'is-sm')}<span>邏輯門</span></button>
      </div>
    </section>

    <section class="section-block aicen-sec">
      <div class="section-head">
        <h3 class="section-title">模型切換</h3>
        ${onOpenAiChat ? `<button type="button" class="btn btn-ghost btn-sm" id="aicen-open-chat">${icon('flask', 'is-sm')}<span>創作</span></button>` : ''}
      </div>
      ${!ollamaReady ? `<div class="form-hint st-hint-mb10">尚未偵測到 Ollama 或已安裝模型；可先使用純圖庫模式，或參考 <code>docs/MODELS.md</code> 選擇符合顯卡 VRAM 的模型。</div>` : ''}

      ${visionModels.length > 0 ? `
        <div class="field aicen-field">
          <span class="field-label">看圖模型</span>
          <div class="aicen-pill-row">
            ${visionModels.map((m) => `
              <button type="button" class="seg-btn aicen-pill ${activeVision === m ? 'active' : ''}" data-aicen-vision="${escapeHtml(m)}" title="${escapeHtml(m)}">${escapeHtml(shortModelLabel(m))}</button>
            `).join('')}
          </div>
        </div>
      ` : ''}

      ${allModels.length > 0 ? `
        <div class="field aicen-field">
          <span class="field-label">寫手模型</span>
          <div class="aicen-pill-row">
            <button type="button" class="seg-btn aicen-pill ${!activeWriter ? 'active' : ''}" data-aicen-writer="">同看圖</button>
            ${allModels.filter((m) => m !== activeVision).map((m) => `
              <button type="button" class="seg-btn aicen-pill ${activeWriter === m ? 'active' : ''}" data-aicen-writer="${escapeHtml(m)}" title="${escapeHtml(m)}">${escapeHtml(shortModelLabel(m))}</button>
            `).join('')}
          </div>
        </div>
      ` : ''}

      <div class="aicen-grid">
        <button type="button" class="btn btn-secondary btn-sm aicen-span2" id="aicen-open-tuning">${icon('sliders', 'is-sm')}<span>模型與前置提示詞微調</span></button>
        ${onOpenTagStudio ? `<button type="button" class="btn btn-ghost btn-sm aicen-span2" id="aicen-open-tags">${icon('tag', 'is-sm')}<span>標籤中心</span></button>` : ''}
      </div>
    </section>

    <details class="ai-adv-details aicen-adv">
      <summary>進階：大模型視覺分類</summary>
      <div class="aicen-adv-inner">
        <div id="aicen-ai-live">${renderAiLiveCardCompact(aiStatus)}</div>
        <div id="aicen-health-msg" class="form-hint st-hint-mt6 hidden"></div>

        <div class="aicen-grid st-hint-mt8">
          <button type="button" class="btn btn-primary btn-sm" id="aicen-ai-run-untagged" ${aiStatus?.running ? 'disabled' : ''}>分類待整理</button>
          <button type="button" class="btn btn-secondary btn-sm" id="aicen-ai-rescan-tagged" ${aiStatus?.running ? 'disabled' : ''}>已標籤補標</button>
          <button type="button" class="btn btn-secondary btn-sm" id="aicen-ai-reclassify" ${aiStatus?.running ? 'disabled' : ''}>觀察卡重算</button>
          <button type="button" class="btn btn-ghost btn-sm" id="aicen-ai-health">模型檢查</button>
        </div>

        <div class="field st-field-mt12">
          <span class="field-label">自動門檻</span>
          <div class="seg-group st-seg-full">
            ${thresholdOpts.map((opt) => `
              <button type="button" class="seg-btn st-seg-btn ${activeThreshold === opt.val ? 'active' : ''}" data-aicen-threshold="${opt.val}">${opt.label}</button>
            `).join('')}
          </div>
        </div>

        <form id="aicen-adv-form" class="st-field-compact">
          <div class="ts-toggles-row st-hint-mb10">
            <label class="ts-switch">
              <input type="checkbox" id="aicen-two-stage" ${settings.ai_two_stage !== false ? 'checked' : ''}>
              <span>兩階段</span>
            </label>
            <label class="ts-switch">
              <input type="checkbox" id="aicen-only-ruled" ${settings.ai_only_ruled_tags ? 'checked' : ''}>
              <span>僅有規則</span>
            </label>
          </div>
          <div class="field">
            <label class="field-label" for="aicen-model-inp">模型名稱</label>
            <input id="aicen-model-inp" class="input" type="text" value="${escapeHtml(activeVision)}">
          </div>
          <div class="st-row-gap8">
            <div class="field st-flex1">
              <label class="field-label" for="aicen-conf">把握度</label>
              <input id="aicen-conf" class="input" type="number" step="0.05" min="0.2" max="0.95" value="${Number(settings.ai_confidence_min ?? 0.75)}">
            </div>
            <div class="field st-flex1">
              <label class="field-label" for="aicen-maxtags">單張上限</label>
              <input id="aicen-maxtags" class="input" type="number" step="1" min="1" max="15" value="${Number(settings.ai_max_tags_per_item ?? 3)}">
            </div>
          </div>
          <div class="aicen-grid">
            <button type="button" class="btn btn-ghost btn-sm" id="aicen-all-prompts">提示詞總表</button>
            <button type="submit" class="btn btn-secondary btn-sm">儲存參數</button>
          </div>
        </form>
      </div>
    </details>
  `;

  updateAiLiveBoxInCenter();
  updateWdBoxInCenter();
  if (wdStatus?.running) refreshWdStatus();

  body.querySelector('#aicen-wd-extract')?.addEventListener('click', async (e) => {
    const btn = e.currentTarget;
    btn.disabled = true;
    try {
      await api.startWdExtract({ force: false, auto_apply_rules: false });
      toast('已開始萃取');
      await refreshWdStatus();
    } catch (err) {
      toast(err?.detail || '啟動失敗', true);
      if (btn.isConnected) btn.disabled = false;
    }
  });

  body.querySelector('#aicen-wd-analyze')?.addEventListener('click', async (e) => {
    const btn = e.currentTarget;
    btn.disabled = true;
    try {
      const res = await api.analyzeWdMedia({ only_untagged: false });
      const count = res?.applied ?? res?.tagged ?? res?.tagged_count ?? res?.matched ?? 0;
      toast(`分析完成（${count}）`);
      events.emit('ai:poll-now');
      await refreshWdStatus();
    } catch (err) {
      toast(err?.detail || '分析失敗', true);
    } finally {
      if (btn.isConnected) btn.disabled = false;
    }
  });

  body.querySelector('#aicen-wd-studio')?.addEventListener('click', () => {
    openWdStatsSheet({ useSubmodal: true });
  });

  body.querySelector('#aicen-logic-rules')?.addEventListener('click', () => {
    if (typeof onOpenLogicRules === 'function') onOpenLogicRules();
    else openLogicRulesSheet({ useSubmodal: true });
  });

  body.querySelector('#aicen-open-tags')?.addEventListener('click', () => {
    closeModal();
    onOpenTagStudio?.();
  });

  body.querySelector('#aicen-open-chat')?.addEventListener('click', () => {
    closeModal();
    onOpenAiChat?.();
  });

  body.querySelector('#aicen-open-tuning')?.addEventListener('click', () => {
    if (typeof onOpenTuning === 'function') {
      onOpenTuning();
      return;
    }
    const curWriter = settings.ai_expand_model || settings.ai_model || allModels[0] || '';
    openAiTuningModal({
      sess: { storySystemPrompt: state.aiStatus?.story_system_prompt || '' },
      availableModels: allModels,
      activeModel: curWriter,
      onModelChange: async (target) => {
        const val = target === settings.ai_model ? '' : target;
        await api.patchSettings({ ai_expand_model: val });
        settings.ai_expand_model = val;
        if (state.aiStatus) state.aiStatus.expand_model = val;
        body.querySelectorAll('[data-aicen-writer]').forEach((b) => {
          b.classList.toggle('active', (b.dataset.aicenWriter || '') === val);
        });
        toast(`寫手：${shortModelLabel(target)}`);
      },
      onSavedDefault: async (promptText) => {
        await api.updateAiPrompts({ story_alchemy: promptText });
        if (state.aiStatus) state.aiStatus.story_system_prompt = promptText;
        events.emit('ai:poll-now');
      },
    });
  });

  body.querySelectorAll('[data-aicen-vision]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const target = btn.dataset.aicenVision || '';
      if (!target) return;
      try {
        await api.patchSettings({ ai_model: target });
        settings.ai_model = target;
        if (state.aiStatus) state.aiStatus.model = target;
        body.querySelectorAll('[data-aicen-vision]').forEach((b) => {
          b.classList.toggle('active', b.dataset.aicenVision === target);
        });
        const inp = body.querySelector('#aicen-model-inp');
        if (inp) inp.value = target;
        toast(`看圖：${shortModelLabel(target)}`);
        events.emit('ai:poll-now');
      } catch (err) {
        toast(err?.detail || '切換失敗', true);
      }
    });
  });

  body.querySelectorAll('[data-aicen-writer]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const target = btn.dataset.aicenWriter || '';
      try {
        await api.patchSettings({ ai_expand_model: target });
        settings.ai_expand_model = target;
        if (state.aiStatus) state.aiStatus.expand_model = target;
        body.querySelectorAll('[data-aicen-writer]').forEach((b) => {
          b.classList.toggle('active', (b.dataset.aicenWriter || '') === target);
        });
        toast(target ? `寫手：${shortModelLabel(target)}` : '寫手同看圖');
        events.emit('ai:poll-now');
      } catch (err) {
        toast(err?.detail || '切換失敗', true);
      }
    });
  });

  body.querySelectorAll('[data-aicen-threshold]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const val = Number(btn.dataset.aicenThreshold);
      try {
        await api.patchSettings(val <= 0 ? { ai_enabled: false, ai_auto_threshold: 0 } : { ai_enabled: true, ai_auto_threshold: val });
        body.querySelectorAll('[data-aicen-threshold]').forEach((b) => {
          b.classList.toggle('active', Number(b.dataset.aicenThreshold) === val);
        });
        toast(val <= 0 ? '自動門檻已關' : `門檻：${val}`);
        events.emit('ai:poll-now');
      } catch (err) {
        toast(err?.detail || '更新失敗', true);
      }
    });
  });

  body.querySelector('#aicen-ai-run-untagged')?.addEventListener('click', async (e) => {
    e.currentTarget.disabled = true;
    try {
      await api.runAiJob({ mode: 'untagged', include_scanned: false });
      toast('已啟動分類');
      events.emit('ai:poll-now');
    } catch (err) {
      toast(err?.detail || '啟動失敗', true);
      e.currentTarget.disabled = false;
    }
  });

  body.querySelector('#aicen-ai-rescan-tagged')?.addEventListener('click', () => {
    openTaggedRescanSheet({ useSubmodal: true });
  });

  body.querySelector('#aicen-ai-reclassify')?.addEventListener('click', async (e) => {
    e.currentTarget.disabled = true;
    try {
      await api.runAiJob({ mode: 'reclassify_cached' });
      toast('已啟動重算');
      events.emit('ai:poll-now');
    } catch (err) {
      toast(err?.detail || '啟動失敗', true);
      e.currentTarget.disabled = false;
    }
  });

  body.querySelector('#aicen-ai-health')?.addEventListener('click', async (e) => {
    const btn = e.currentTarget;
    const msgEl = body.querySelector('#aicen-health-msg');
    btn.disabled = true;
    try {
      const st = await api.getAiStatus(true);
      const h = st.health || {};
      if (msgEl) {
        msgEl.classList.remove('hidden');
        if (h.ollama_reachable && h.model_installed) {
          msgEl.className = 'form-hint st-hint-mt6 st-text-ok';
          msgEl.textContent = `在線 · v${h.ollama_version || '?'} · ${shortModelLabel(h.model)}`;
        } else if (h.ollama_reachable) {
          msgEl.className = 'form-hint st-hint-mt6';
          msgEl.textContent = `在線 · 缺少 ${shortModelLabel(h.model)}`;
        } else if (h.bin_exists) {
          msgEl.className = 'form-hint st-hint-mt6';
          msgEl.textContent = 'Ollama 待命';
        } else {
          msgEl.className = 'form-hint st-hint-mt6';
          msgEl.textContent = '尚未偵測到 Ollama（純圖庫模式）';
        }
      }
    } catch (err) {
      toast(err?.detail || '檢查失敗', true);
    } finally {
      if (btn.isConnected) btn.disabled = false;
    }
  });

  body.querySelector('#aicen-all-prompts')?.addEventListener('click', () => {
    openAiPromptsSheet({ useSubmodal: true, focusKey: 'observe' });
  });

  body.querySelector('#aicen-adv-form')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    try {
      await api.patchSettings({
        ai_two_stage: Boolean(body.querySelector('#aicen-two-stage')?.checked),
        ai_only_ruled_tags: Boolean(body.querySelector('#aicen-only-ruled')?.checked),
        ai_model: body.querySelector('#aicen-model-inp')?.value.trim(),
        ai_confidence_min: Number(body.querySelector('#aicen-conf')?.value),
        ai_max_tags_per_item: Number(body.querySelector('#aicen-maxtags')?.value),
      });
      toast('已儲存');
      events.emit('ai:poll-now');
    } catch (err) {
      toast(err?.detail || '儲存失敗', true);
    }
  });
}
