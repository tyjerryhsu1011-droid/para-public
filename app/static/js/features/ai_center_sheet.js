// 獨立 AI 中心抽屜：WD/Camie 純碼分類引擎、邏輯門與本機 AI 引擎狀態

import { api, escapeHtml } from '../api.js';
import { dom } from '../core/dom.js';
import { closeModal, confirmDanger, openModal } from '../core/modal_manager.js';
import { events, state } from '../core/store.js';
import { icon, ICONS } from '../ui/icons.js';
import { toast } from '../ui/toast.js';
import { openAiTuningModal } from './ai_tuning_modal.js';
import { shortModelLabel } from './alchemy_tray.js';
import { openLogicRulesSheet } from './logic_rules_sheet.js';

let _wdPollTimer = null;
let _latestWdStatus = null;

function stopWdPoll() {
  if (_wdPollTimer) {
    clearInterval(_wdPollTimer);
    _wdPollTimer = null;
  }
}

function formatEngineChipLabel(eng) {
  if (!eng) return 'WD';
  const cnt = Number(eng.tag_count || 0);
  const cntTxt = cnt >= 10000 ? `${(cnt / 10000).toFixed(1)}萬詞` : (cnt > 0 ? `${cnt}詞` : '');
  return cntTxt ? `${eng.name} (${cntTxt})` : String(eng.name || 'WD');
}

function renderWdCard(wd) {
  if (!wd) return '<div class="form-hint">—</div>';
  const total = Number(wd.total_images || 0);
  const scanned = Number(wd.scanned_images || 0);
  const pct = total > 0 ? Math.min(100, Math.round((scanned / total) * 100)) : 0;
  const runPct = wd.running && Number(wd.total || 0) > 0
    ? Math.min(100, Math.round((Number(wd.current || 0) / Number(wd.total)) * 100))
    : pct;
  const engLabel = wd.wd_engine?.ready ? formatEngineChipLabel(wd.wd_engine) : '';

  return `
    <div class="aicen-wd-box ${wd.running ? 'is-running' : ''}">
      <div class="aicen-wd-top">
        <span class="aicen-wd-count">已分析特徵 ${scanned} / ${total} 張${engLabel ? ` · ${escapeHtml(engLabel)}` : ''}</span>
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

function updateWdBoxInCenter() {
  if (state.modalType !== 'ai-center') return;
  const box = dom.modalRoot.querySelector('#aicen-wd-live');
  if (!box) return;
  box.innerHTML = renderWdCard(_latestWdStatus);
  box.querySelector('#aicen-wd-cancel')?.addEventListener('click', async (e) => {
    e.currentTarget.disabled = true;
    try {
      await api.cancelWdExtract();
      toast('已停止分析特徵');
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
            if (_latestWdStatus.last_summary) {
              toast(_latestWdStatus.last_summary, Boolean(_latestWdStatus.last_error));
            }
            events.emit('media:changed');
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
  let wdStatus = null;

  try {
    const [s, ai, wd] = await Promise.all([
      api.getSettings(),
      api.getAiStatus(false).catch(() => null),
      api.getWdStatus().catch(() => null),
    ]);
    settings = s;
    if (ai) state.aiStatus = ai;
    wdStatus = wd;
    _latestWdStatus = wd;
  } catch (err) {
    body.innerHTML = `<div class="form-error">${escapeHtml(err?.detail || '載入失敗')}</div>`;
    return;
  }

  const wdEngines = Array.isArray(settings.ai_wd_engines) ? settings.ai_wd_engines : [];
  const activeWdDir = String(settings.ai_wd_model_dir || '');
  const activeProvider = String(settings.ai_provider || 'ollama');
  const isOpenAiCompat = activeProvider === 'openai_compat';
  const activeModel = isOpenAiCompat
    ? String(settings.ai_openai_model || '')
    : String(settings.ai_expand_model || settings.ai_model || '');
  const allModels = Array.isArray(settings.ai_all_installed_models) && settings.ai_all_installed_models.length > 0
    ? settings.ai_all_installed_models
    : (Array.isArray(settings.ai_installed_models) ? settings.ai_installed_models : []);
  const wdReady = Boolean(wdStatus?.wd_ready ?? settings.wd_ready);
  const providerConfigured = isOpenAiCompat
    ? Boolean(settings.ai_openai_base_url && settings.ai_openai_model)
    : Boolean(settings.ollama_ready || allModels.length > 0);
  const showWhiteboardGuide = !wdReady && allModels.length === 0 && !providerConfigured;

  body.innerHTML = `
    ${showWhiteboardGuide ? `
      <section class="section-block aicen-sec">
        <div class="form-hint">
          目前為<strong>純圖庫模式</strong>：未偵測到本機 WD 或已設定的 AI 後端，瀏覽、標籤與下載功能皆可正常使用。若要啟用自動標註或 AI 互動，可依 <code>docs/MODELS.md</code> 使用本機模型，或依 <code>docs/MODEL_ADAPTERS.md</code> 改接任意 OpenAI-compatible 決策模型。
        </div>
      </section>
    ` : ''}

    <section class="section-block aicen-sec">
      <div class="section-head">
        <h3 class="section-title">WD / Camie 依規則分類引擎</h3>
        ${!wdReady ? `<span class="form-hint">待放置模型</span>` : ''}
      </div>
      ${wdEngines.length >= 2 ? `
        <div class="field aicen-field">
          <span class="field-label">標註底模（純 CPU）</span>
          <div class="aicen-pill-row">
            ${wdEngines.map((eng) => `
              <button type="button" class="seg-btn aicen-pill ${eng.active || eng.dir === activeWdDir ? 'active' : ''}" data-aicen-wd-engine="${escapeHtml(eng.dir)}" title="${escapeHtml(eng.dir)} · ${eng.img_size}px">${escapeHtml(formatEngineChipLabel(eng))}</button>
            `).join('')}
          </div>
        </div>
      ` : ''}
      <div id="aicen-wd-live">${renderWdCard(wdStatus)}</div>
      <div class="aicen-grid">
        <button type="button" class="btn btn-primary btn-sm" id="aicen-wd-extract" ${(!wdReady || wdStatus?.running) ? 'disabled' : ''}>${icon('layers', 'is-sm')}<span>分析未掃圖特徵</span></button>
        <button type="button" class="btn btn-secondary btn-sm" id="aicen-wd-analyze" ${!wdReady ? 'disabled' : ''}>${icon('flame', 'is-sm')}<span>分析全庫</span></button>
        <button type="button" class="btn btn-secondary btn-sm aicen-span2" id="aicen-logic-rules">${icon('logicGate', 'is-sm')}<span>規則與邏輯門</span></button>
        ${state.aiPendingReviewCount > 0 ? `
          <button type="button" class="btn btn-danger-outline btn-sm aicen-span2" id="aicen-wipe-ai-links">${icon('broom', 'is-sm')}<span>清除未確認 AI 貼標（${state.aiPendingReviewCount}）</span></button>
        ` : ''}
      </div>
    </section>

    <section class="section-block aicen-sec">
      <div class="section-head">
        <h3 class="section-title">AI 創作與互動引擎</h3>
        ${onOpenAiChat ? `<button type="button" class="btn btn-primary btn-sm" id="aicen-open-chat">${icon('flask', 'is-sm')}<span>開啟 AI</span></button>` : ''}
      </div>
      ${!providerConfigured ? `<div class="form-hint st-hint-mb10">尚未設定 AI 後端或本機模型；可先使用純圖庫模式，或參考 <code>docs/MODEL_ADAPTERS.md</code> 改接 OpenAI-compatible 決策模型／<code>docs/MODELS.md</code> 放置本機模型。</div>` : ''}
      <div class="form-hint" style="margin-bottom:8px">目前後端：${isOpenAiCompat ? 'OpenAI-compatible' : 'Ollama'} · 模型：${escapeHtml(shortModelLabel(activeModel) || '未設定')}${!isOpenAiCompat ? '（可於 AI 視窗頂部即時切換）' : ''}</div>
      <div id="aicen-health-msg" class="form-hint st-hint-mt6 hidden"></div>
      <div class="aicen-grid st-hint-mt8">
        <button type="button" class="btn btn-secondary btn-sm" id="aicen-open-tuning">${icon('sliders', 'is-sm')}<span>提示詞與預設</span></button>
        <button type="button" class="btn btn-ghost btn-sm" id="aicen-ai-health">${icon('checkCircle', 'is-sm')}<span>連線檢查</span></button>
        ${onOpenTagStudio ? `<button type="button" class="btn btn-ghost btn-sm aicen-span2" id="aicen-open-tags">${icon('tag', 'is-sm')}<span>標籤與 WD 統計中心</span></button>` : ''}
      </div>
    </section>
  `;

  updateWdBoxInCenter();
  if (wdStatus?.running) refreshWdStatus();

  body.querySelectorAll('[data-aicen-wd-engine]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const targetDir = btn.dataset.aicenWdEngine || '';
      if (!targetDir || btn.classList.contains('active')) return;
      if (_latestWdStatus?.running) {
        toast('分析特徵中無法切換底模，請先停止', true);
        return;
      }
      btn.disabled = true;
      try {
        await api.patchSettings({ ai_wd_model_dir: targetDir });
        body.querySelectorAll('[data-aicen-wd-engine]').forEach((b) => {
          b.classList.toggle('active', b.dataset.aicenWdEngine === targetDir);
        });
        await refreshWdStatus();
        toast(`已切換底模：${btn.textContent}`);
      } catch (err) {
        toast(err?.detail || '切換底模失敗', true);
      } finally {
        if (btn.isConnected) btn.disabled = false;
      }
    });
  });

  body.querySelector('#aicen-wd-extract')?.addEventListener('click', async (e) => {
    const btn = e.currentTarget;
    btn.disabled = true;
    try {
      await api.startWdExtract({ force: false, auto_apply_rules: false });
      toast('已開始分析特徵');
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
      if (res?.mode === 'async') {
        toast(`背景分析 ${res.unscanned || 0} 張未掃圖特徵並套用規則…`);
        await refreshWdStatus();
      } else {
        const added = Number(res?.result?.added_links || 0);
        const upd = Number(res?.result?.updated_media || 0);
        toast(added > 0 ? `分析完成：更新 ${upd} 張（+${added} 標）` : '分析完成，無新增符合項目');
        events.emit('media:changed');
        await refreshWdStatus();
      }
    } catch (err) {
      toast(err?.detail || '分析失敗', true);
    } finally {
      if (btn.isConnected) btn.disabled = false;
    }
  });

  body.querySelector('#aicen-wipe-ai-links')?.addEventListener('click', async (e) => {
    const ok = await confirmDanger({
      title: '清除全庫未確認 AI 貼標？',
      message: '將移除全庫所有待審核的 AI/WD 貼標，完整保留手動標籤與影片／GIF 格式標，絕不刪圖檔。',
      confirmText: '確認清除',
      severe: true,
    });
    if (!ok) return;
    const btn = e.currentTarget;
    btn.disabled = true;
    try {
      const res = await api.clearAllAiLinks({ reset_scanned: false });
      toast(`已清除 ${res.removed_count} 筆未確認 AI 貼標`);
      btn.remove();
      events.emit('media:changed');
    } catch (err) {
      toast(err?.detail || '清除失敗', true);
      if (btn.isConnected) btn.disabled = false;
    }
  });

  body.querySelector('#aicen-logic-rules')?.addEventListener('click', () => {
    if (typeof onOpenLogicRules === 'function') onOpenLogicRules();
    else openLogicRulesSheet({ useSubmodal: true, onOpenTagStudio });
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
    openAiTuningModal({
      sess: { storySystemPrompt: state.aiStatus?.story_system_prompt || '' },
      onSavedDefault: async (promptText) => {
        await api.updateAiPrompts({ story_alchemy: promptText });
        if (state.aiStatus) state.aiStatus.story_system_prompt = promptText;
        events.emit('ai:poll-now');
      },
    });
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
        const reachable = Boolean(h.reachable ?? h.ollama_reachable);
        const provLabel = h.provider === 'openai_compat' ? 'OpenAI-compatible' : 'Ollama';
        if (reachable && h.model_installed) {
          msgEl.className = 'form-hint st-hint-mt6 st-text-ok';
          msgEl.textContent = `在線 · ${provLabel} · ${shortModelLabel(h.model)}`;
        } else if (reachable) {
          msgEl.className = 'form-hint st-hint-mt6';
          msgEl.textContent = `在線 · ${provLabel} · 未找到 ${shortModelLabel(h.model)}`;
        } else if (h.provider === 'openai_compat') {
          msgEl.className = 'form-hint st-hint-mt6';
          msgEl.textContent = h.endpoint ? 'OpenAI-compatible 端點暫無回應' : '尚未設定 OpenAI-compatible 端點';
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
}
