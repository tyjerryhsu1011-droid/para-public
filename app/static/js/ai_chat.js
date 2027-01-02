// 本機 AI 創作視窗（極簡沉浸背景、即時切換模型、手動編修範本）
// 透過共用 core/sse_stream.js 支援退出保護、關螢幕背景續跑與解鎖自動接回

import { api, escapeHtml } from './api.js';
import {
  cancelServerStreamJob,
  clearServerStreamJobs,
  consumeAiSseStream,
  fetchServerStreamJobs,
} from './core/sse_stream.js';
import { openLibraryMediaPickerModal } from './features/ai_media_picker.js';
import { openAiTuningModal } from './features/ai_tuning_modal.js';
import {
  createDefaultEngine,
  normalizeEngine,
  rollInitialState,
} from './features/ai_engine/engine_core.js';
import { parseEngineImportFromMessage } from './features/ai_engine/engine_parser.js';
import {
  getSelectedAlchemyTagObjects,
  renderAlchemyTrayView,
  shortModelLabel,
} from './features/alchemy_tray.js';
import { bindMarkdownCopyButtons, renderMarkdown } from './ui/markdown.js';

const MAX_RENDERED_TURNS = 30;
const PULSE_HTML = '<span class="ai-typing-pulse" aria-hidden="true"><span></span><span></span><span></span></span>';

function readFileAsDataUrl(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result || ''));
    reader.onerror = () => reject(new Error('讀取圖片失敗'));
    reader.readAsDataURL(file);
  });
}

export function createAiChatController({
  openModal,
  closeModal,
  submodalRoot,
  openSubmodalOverlay,
  closeSubmodal,
  getTags,
  getModelName,
  getAiStatus,
  onSaveSystemPrompt,
  onSwitchExpandModel,
  onRefreshAiStatus,
  fetchPrivateThumb,
  observeThumbImages,
  onUnauthorized,
  bumpActivity,
  onStateChange,
  getExternalBusyTask,
  toast,
  icons,
}) {
  const sessions = new Map();
  let mountedKey = null;
  let hostEl = null;
  let nextMsgId = 1;
  let openToken = 0;
  let defaultStoryPromptCache = '';
  let presetsCache = [];
  const ephemeralUrls = new Set();

  function normPromptText(v) {
    return String(v || '').replace(/\r\n/g, '\n').trim();
  }

  function resolvePresetLabel(promptText) {
    const cur = normPromptText(promptText);
    if (!cur) return '無模板';
    const hit = presetsCache.find((p) => normPromptText(p.prompt || p.system_prompt || p.content) === cur);
    if (hit) return String(hit.name || hit.label || '模板');
    if (defaultStoryPromptCache && cur === normPromptText(defaultStoryPromptCache)) return '系統預設';
    return '自訂指令';
  }

  function syncPresetBadge(sess) {
    if (!hostEl || !sess || mountedKey !== sess.key) return;
    const btn = hostEl.querySelector('#aic-preset-badge');
    if (!btn) return;
    const lbl = resolvePresetLabel(sess.storySystemPrompt);
    btn.textContent = lbl;
    btn.title = `目前提示詞模板：${lbl}（點擊快速切換）`;
  }

  function syncMediaNoteBar(sess) {
    if (!hostEl || !sess || mountedKey !== sess.key) return;
    const bar = hostEl.querySelector('#aic-media-note-bar');
    if (!bar) return;
    const mid = sess.mediaItem?.id;
    if (!mid) {
      bar.classList.add('hidden');
      bar.innerHTML = '';
      return;
    }
    bar.classList.remove('hidden');
    const curNote = String(sess.mediaItem?.user_note || '');
    bar.innerHTML = `
      <input type="text" id="aic-media-note-inp" class="aic-media-note-inp" maxlength="500" value="${escapeHtml(curNote)}" placeholder="寫幾句此圖的看點／形容詞（自動帶入 AI）…">
    `;
    const inp = bar.querySelector('#aic-media-note-inp');
    inp?.addEventListener('change', async () => {
      const nextNote = String(inp.value || '').trim();
      if (nextNote === String(sess.mediaItem?.user_note || '')) return;
      try {
        const res = await api.updateMediaNote(mid, nextNote);
        if (sess.mediaItem) sess.mediaItem.user_note = res.user_note;
        toast('已更新圖片看點備註');
      } catch (err) {
        toast(err?.detail || '備註儲存失敗', true);
      }
    });
  }

  function openQuickPresetPicker(sess) {
    openSubmodalOverlay(`
      <div class="sheet aic-preset-pick-sheet">
        <div class="sheet-header">
          <h2 class="sheet-title">切換提示詞模板</h2>
          <button type="button" class="icon-btn" id="aic-pp-close" aria-label="關閉">${icons.close}</button>
        </div>
        <div class="sheet-body aic-pp-body">
          ${presetsCache.length === 0
            ? '<div class="form-hint">尚無自訂模板，可點「模型與指令」新增</div>'
            : presetsCache.map((p, idx) => {
                const isCur = normPromptText(p.prompt) === normPromptText(sess.storySystemPrompt);
                return `
                  <button type="button" class="action-item aic-pp-item ${isCur ? 'is-active' : ''}" data-pp-idx="${idx}">
                    <span>${escapeHtml(p.name || p.label || `模板 ${idx + 1}`)}</span>
                    ${isCur ? `<span class="ico is-sm" aria-hidden="true">${icons.check}</span>` : ''}
                  </button>
                `;
              }).join('')
          }
          <button type="button" class="btn btn-secondary btn-sm btn-block" id="aic-pp-open-tune" style="margin-top:10px">編輯／新增模板</button>
        </div>
      </div>
    `);
    submodalRoot.querySelector('#aic-pp-close')?.addEventListener('click', closeSubmodal);
    submodalRoot.querySelector('#aic-pp-open-tune')?.addEventListener('click', () => {
      closeSubmodal();
      openTuning(sess);
    });
    submodalRoot.querySelectorAll('[data-pp-idx]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const hit = presetsCache[Number(btn.dataset.ppIdx)];
        if (!hit) return;
        sess.storySystemPrompt = String(hit.prompt || hit.system_prompt || hit.content || '');
        sess.storyPromptDirty = true;
        applySessionEngine(sess, hit.engine);
        syncPresetBadge(sess);
        closeSubmodal();
        toast(`已套用模板：${hit.name || ''}`);
      });
    });
  }

  function getDefaultPrompt() {
    const st = typeof getAiStatus === 'function' ? getAiStatus() : null;
    if (st?.story_default_system_prompt) defaultStoryPromptCache = st.story_default_system_prompt;
    return defaultStoryPromptCache;
  }

  function getSavedPrompt() {
    const st = typeof getAiStatus === 'function' ? getAiStatus() : null;
    const saved = String(st?.story_system_prompt || '').trim();
    return saved || getDefaultPrompt();
  }

  function getAvailableModels() {
    const st = typeof getAiStatus === 'function' ? getAiStatus() : null;
    const all = Array.isArray(st?.all_installed_models) ? st.all_installed_models : [];
    const cur = String(st?.model || (typeof getModelName === 'function' ? getModelName() : '') || '').trim();
    const exp = String(st?.expand_model || '').trim();
    const out = [];
    for (const m of [exp, ...all, cur]) {
      if (m && !out.includes(m)) out.push(m);
    }
    return out;
  }

  function getActiveWriterModel() {
    const st = typeof getAiStatus === 'function' ? getAiStatus() : null;
    const exp = String(st?.expand_model || '').trim();
    const all = getAvailableModels();
    if (exp && all.includes(exp)) return exp;
    return String(st?.model || (typeof getModelName === 'function' ? getModelName() : '') || all[0] || '');
  }

  function notifyState() { onStateChange?.(); }

  function trackObjectUrl(url) {
    if (url && url.startsWith('blob:')) ephemeralUrls.add(url);
    return url;
  }

  function revokeAllEphemeralUrls() {
    for (const u of ephemeralUrls) {
      try { URL.revokeObjectURL(u); } catch { /* 忽略 */ }
    }
    ephemeralUrls.clear();
  }

  function getSessionKey(mediaItem) {
    return mediaItem?.id ? `media:${mediaItem.id}` : 'general';
  }

  function getOrCreateSession(key, mediaItem = null) {
    let sess = sessions.get(key);
    if (!sess) {
      sess = {
        key,
        mode: 'alchemy',
        mediaItem: mediaItem || null,
        bgPreviewUrl: '',
        history: [],
        pendingAttachment: null,
        draftText: '',
        selectedTagIds: [],
        tagPoolOpen: false,
        tagQuery: '',
        onlyRuledTags: false,
        alchemyLength: 'medium',
        alchemyWordLimit: 0,
        includeWdHints: true,
        carryHistory: true,
        storySystemPrompt: getSavedPrompt(),
        storyPromptDirty: false,
        engine: createDefaultEngine(),
        engineState: {},
        engineChanges: {},
        engineEnded: false,
        revealSecrets: false,
        streaming: false,
        activeAbort: null,
        activeJobId: null,
        detachedJobId: null,
        detachedMsgId: null,
        userAborted: false,
        keepAliveTimer: null,
      };
      sessions.set(key, sess);
    } else if (mediaItem) {
      sess.mediaItem = mediaItem;
    }
    return sess;
  }

  function getOtherStreamingSession(excludeKey) {
    for (const s of sessions.values()) {
      if ((s.streaming || s.detachedJobId) && s.key !== excludeKey) return s;
    }
    return null;
  }

  function stopSessionStream(sess, { cancelServer = true } = {}) {
    if (!sess) return;
    sess.userAborted = true;
    const jid = sess.activeJobId || sess.detachedJobId;
    sess.activeJobId = null;
    sess.detachedJobId = null;
    sess.detachedMsgId = null;
    if (sess.activeAbort) {
      try { sess.activeAbort.abort(); } catch { /* 忽略 */ }
      sess.activeAbort = null;
    }
    if (sess.keepAliveTimer) {
      clearInterval(sess.keepAliveTimer);
      sess.keepAliveTimer = null;
    }
    sess.streaming = false;
    if (cancelServer && jid) cancelServerStreamJob(jid);
    notifyState();
  }

  function getSessionBadgeState(mediaItem = null) {
    const key = getSessionKey(mediaItem);
    const sess = sessions.get(key);
    if (!sess) return { streaming: false, hasContent: false };
    const hasContent = sess.history.length > 0
      || Boolean((sess.draftText || '').trim())
      || (sess.selectedTagIds && sess.selectedTagIds.length > 0);
    return { streaming: Boolean(sess.streaming || sess.detachedJobId), hasContent };
  }

  function getStreamingSessionInfo() {
    for (const s of sessions.values()) {
      if (s.streaming || s.detachedJobId) {
        return {
          label: 'AI 創作',
          open: () => open({ mediaItem: s.mediaItem || null }),
          stop: () => {
            stopSessionStream(s);
            renderMessages(s, false);
          },
        };
      }
    }
    return null;
  }

  async function switchWriterModel(targetModel) {
    const st = typeof getAiStatus === 'function' ? getAiStatus() : null;
    const visionMain = String(st?.model || '');
    const saveVal = targetModel === visionMain ? '' : targetModel;
    if (typeof onSwitchExpandModel === 'function') await onSwitchExpandModel(saveVal);
    else await api.patchSettings({ ai_expand_model: saveVal });
    syncModelSelect();
    toast(shortModelLabel(targetModel));
  }

  function syncModelSelect() {
    if (!hostEl) return;
    const sel = hostEl.querySelector('#aic-model-select');
    if (!sel) return;
    const models = getAvailableModels();
    const active = getActiveWriterModel();
    sel.innerHTML = models.length === 0
      ? '<option value="">預設模型</option>'
      : models.map((m) => `<option value="${escapeHtml(m)}"${m === active ? ' selected' : ''}>${escapeHtml(shortModelLabel(m))}</option>`).join('');
  }

  function syncBackgroundLayer(sess) {
    if (!hostEl || mountedKey !== sess.key) return;
    const sheet = hostEl.querySelector('.ai-chat-sheet');
    const bgWrap = hostEl.querySelector('#aic-bg-media');
    const bgImg = hostEl.querySelector('#aic-bg-img');
    const url = sess.bgPreviewUrl || sess.pendingAttachment?.previewUrl || '';
    const hasBg = Boolean(url);
    sheet?.classList.toggle('has-bg-media', hasBg);
    bgWrap?.classList.toggle('hidden', !hasBg);
    if (bgImg) {
      bgImg.style.backgroundImage = hasBg ? `url("${url.replace(/"/g, '\\"')}")` : '';
    }
  }

  function renderAlchemyTray(sess) {
    if (!hostEl || mountedKey !== sess.key) return;
    const tray = hostEl.querySelector('#aic-alchemy-tray');
    renderAlchemyTrayView({
      tray,
      hostEl,
      sess,
      rawTags: typeof getTags === 'function' ? getTags() : [],
      icons,
      toast,
      onTrayChanged: () => {
        renderAlchemyTray(sess);
        syncComposerControls(sess);
      },
    });
  }

  function renderEngineBar(sess) {
    if (!hostEl || mountedKey !== sess.key) return;
    const restartBtn = hostEl.querySelector('#aic-restart-game-btn');
    const bar = hostEl.querySelector('#aic-engine-bar');
    const eng = normalizeEngine(sess.engine);
    if (restartBtn) {
      restartBtn.classList.toggle('hidden', !eng.enabled);
      restartBtn.disabled = Boolean(sess.streaming);
    }
    if (!bar) return;
    if (!eng.enabled) {
      bar.classList.add('hidden');
      bar.innerHTML = '';
      return;
    }
    bar.classList.remove('hidden');
    const publicVars = eng.vars.filter((v) => !v.secret);
    const secretVars = eng.vars.filter((v) => v.secret);
    const st = sess.engineState || {};
    const chgs = sess.engineChanges || {};

    const renderVarPill = (v, isSecret = false) => {
      const val = st[v.key] ?? v.initial ?? '';
      const chg = chgs[v.key];
      const deltaNum = chg && typeof chg.delta === 'number' && chg.delta !== 0 ? chg.delta : 0;
      const deltaHtml = deltaNum
        ? `<em class="aic-eng-delta ${deltaNum > 0 ? 'is-pos' : 'is-neg'}">${deltaNum > 0 ? '+' : ''}${deltaNum}</em>`
        : '';
      if (v.type === 'meter') {
        const min = Number(v.min ?? 0);
        const max = Number(v.max ?? 100);
        const span = Math.max(1, max - min);
        const pct = Math.max(0, Math.min(100, Math.round(((Number(val) - min) / span) * 100)));
        return `
          <div class="aic-eng-pill is-meter${isSecret ? ' is-secret' : ''}">
            <div class="aic-eng-pill-top">
              <span class="aic-eng-lbl">${isSecret ? '絕密·' : ''}${escapeHtml(v.label)}</span>
              <span class="aic-eng-val">${escapeHtml(String(val))}/${escapeHtml(String(max))}${deltaHtml}</span>
            </div>
            <div class="aic-eng-track"><div class="aic-eng-fill" style="width:${pct}%"></div></div>
          </div>
        `;
      }
      return `
        <div class="aic-eng-pill${isSecret ? ' is-secret' : ''}">
          <span class="aic-eng-lbl">${isSecret ? '絕密·' : ''}${escapeHtml(v.label)}</span>
          <span class="aic-eng-val">${escapeHtml(String(val))}${deltaHtml}</span>
        </div>
      `;
    };

    const pills = publicVars.map((v) => renderVarPill(v, false));
    if (sess.revealSecrets) {
      for (const sv of secretVars) pills.push(renderVarPill(sv, true));
    }
    if (pills.length === 0) {
      pills.push('<div class="aic-eng-pill"><span class="aic-eng-lbl">互動引擎</span><span class="aic-eng-val">思維小抄已啟用</span></div>');
    }

    bar.innerHTML = `
      <div class="aic-eng-pills">
        ${pills.join('')}
        ${sess.engineEnded ? '<span class="aic-eng-ended-pill">已結算</span>' : ''}
        ${secretVars.length > 0 ? `
          <button type="button" class="aic-eng-secret-btn ${sess.revealSecrets ? 'is-open' : ''}" id="aic-toggle-secrets" title="${sess.revealSecrets ? '隱藏絕密數值' : '揭曉絕密數值'}">
            ${sess.revealSecrets ? icons.eyeOff : icons.eye}
            <span>${sess.revealSecrets ? '隱藏絕密' : '揭曉絕密'}</span>
          </button>
        ` : ''}
      </div>
    `;

    bar.querySelector('#aic-toggle-secrets')?.addEventListener('click', () => {
      sess.revealSecrets = !sess.revealSecrets;
      renderEngineBar(sess);
    });
  }

  function applySessionEngine(sess, nextEngine) {
    const prev = normalizeEngine(sess.engine);
    const next = normalizeEngine(nextEngine);
    const prevKeys = prev.vars.map((v) => `${v.key}:${v.type}:${v.initial}:${v.random_min ?? ''}:${v.random_max ?? ''}`).join('|');
    const nextKeys = next.vars.map((v) => `${v.key}:${v.type}:${v.initial}:${v.random_min ?? ''}:${v.random_max ?? ''}`).join('|');
    sess.engine = next;
    if (next.enabled && (!prev.enabled || prevKeys !== nextKeys || Object.keys(sess.engineState || {}).length === 0)) {
      sess.engineState = rollInitialState(next);
      sess.engineChanges = {};
      sess.engineEnded = false;
      sess.revealSecrets = false;
    } else if (!next.enabled) {
      sess.engineState = {};
      sess.engineChanges = {};
      sess.engineEnded = false;
      sess.revealSecrets = false;
    }
    renderEngineBar(sess);
  }

  function getMsgParsedImport(msg) {
    if (!msg || msg.role !== 'assistant' || msg.streaming || msg.error || !msg.content) return null;
    if (msg._importCacheText === msg.content) return msg._importCacheVal;
    msg._importCacheText = msg.content;
    msg._importCacheVal = parseEngineImportFromMessage(msg.content);
    return msg._importCacheVal;
  }

  function openTuning(sess, { importedConfig = null } = {}) {
    openAiTuningModal({
      sess,
      importedConfig,
      onApplyPrompt: (val, nextEngine) => {
        sess.storySystemPrompt = val;
        sess.storyPromptDirty = true;
        if (nextEngine !== undefined) applySessionEngine(sess, nextEngine);
        syncPresetBadge(sess);
      },
      onSavedDefault: async (val, nextEngine) => {
        if (typeof onSaveSystemPrompt === 'function') {
          await onSaveSystemPrompt(val, 'story_alchemy');
        } else {
          await api.updateAiPrompts({ story_alchemy: val });
        }
        sess.storySystemPrompt = val;
        sess.storyPromptDirty = true;
        if (nextEngine !== undefined) applySessionEngine(sess, nextEngine);
        await onRefreshAiStatus?.();
        api.listAiPresets().then((r) => {
          presetsCache = Array.isArray(r?.presets) ? r.presets : (Array.isArray(r) ? r : []);
          syncPresetBadge(sess);
        }).catch(() => {});
      },
      openSubmodalOverlay,
      closeSubmodal,
      submodalRoot,
      icons,
      toast,
    });
  }

  let lastRenderedCodeBlocks = [];

  function buildMessagesHtml(sess) {
    lastRenderedCodeBlocks = [];
    if (sess.history.length === 0) return '';

    const renderMdWithGlobalIdx = (raw) => {
      const offset = lastRenderedCodeBlocks.length;
      const { html, codeBlocks } = renderMarkdown(raw, { copyableBlocks: true });
      if (codeBlocks.length > 0) {
        lastRenderedCodeBlocks.push(...codeBlocks);
        return html.replace(/data-md-copy="(\d+)"/g, (_m, n) => `data-md-copy="${offset + Number(n)}"`);
      }
      return html;
    };

    return sess.history.slice(-MAX_RENDERED_TURNS).map((msg) => {
      const isUser = msg.role === 'user';
      const imgHtml = msg.previewUrl
        ? `<div class="ai-msg-img-wrap"><img class="ai-msg-img" src="${escapeHtml(msg.previewUrl)}" alt=""></div>`
        : '';
      const tagChipsHtml = Array.isArray(msg.tagNames) && msg.tagNames.length > 0
        ? `<div class="aic-msg-tags">${msg.tagNames.map((n) => `<span class="aic-msg-tag-pill">${escapeHtml(n)}</span>`).join('')}</div>`
        : '';

      if (isUser) {
        return `
          <div class="ai-msg is-user" data-msg-id="${msg.id}">
            <div class="ai-bubble is-user">
              ${imgHtml}
              ${tagChipsHtml}
              <div class="ai-msg-text">${escapeHtml(msg.content).replace(/\n/g, '<br>')}</div>
            </div>
          </div>
        `;
      }

      const phaseLabel = msg.enginePhase === 'updating'
        ? '更新狀態…'
        : (msg.enginePhase === 'thinking' ? '推演中…' : '');
      const bodyHtml = msg.content
        ? renderMdWithGlobalIdx(msg.content)
        : (msg.streaming
          ? (phaseLabel ? `<div class="aic-phase-hint">${PULSE_HTML}<span>${phaseLabel}</span></div>` : PULSE_HTML)
          : '');

      const hasThought = Boolean(msg.thought && msg.thought.trim());
      const thoughtBoxHtml = (hasThought && msg.thoughtOpen)
        ? `<div class="aic-thought-box md-content">${renderMdWithGlobalIdx(msg.thought)}</div>`
        : '';

      const showActions = Boolean(msg.content && !msg.streaming && !msg.error);
      const parsedImport = showActions ? getMsgParsedImport(msg) : null;
      return `
        <div class="ai-msg is-ai${msg.error ? ' is-error' : ''}" data-msg-id="${msg.id}">
          <div class="ai-bubble is-ai">
            ${thoughtBoxHtml}
            <div class="ai-msg-body md-content">${bodyHtml}${msg.streaming && msg.content ? '<span class="ai-cursor" aria-hidden="true"></span>' : ''}</div>
            ${showActions ? `
              <div class="ai-msg-actions">
                ${hasThought ? `<button type="button" class="ai-msg-act-btn aic-thought-btn${msg.thoughtOpen ? ' is-open' : ''}" data-toggle-thought="${msg.id}">小抄</button>` : ''}
                ${parsedImport ? `<button type="button" class="ai-msg-act-btn aic-import-eng-btn" data-import-engine="${msg.id}">匯入互動設定</button>` : ''}
                <button type="button" class="ai-msg-act-btn" data-copy-msg="${msg.id}">複製</button>
                <button type="button" class="ai-msg-act-btn" data-continue-msg="${msg.id}">續寫</button>
              </div>
            ` : ''}
          </div>
        </div>
      `;
    }).join('');
  }

  function renderBgBanner(sess) {
    if (!hostEl || mountedKey !== sess.key) return;
    const banner = hostEl.querySelector('#aic-bg-banner');
    const pulseDot = hostEl.querySelector('#aic-pulse-dot');
    if (pulseDot) pulseDot.classList.toggle('hidden', !sess.streaming);
    if (!banner) return;

    const other = getOtherStreamingSession(sess.key);
    const extBusy = !other && typeof getExternalBusyTask === 'function' ? getExternalBusyTask() : null;
    if (!other && !extBusy) {
      banner.classList.add('hidden');
      banner.innerHTML = '';
      return;
    }
    banner.classList.remove('hidden');
    banner.innerHTML = `
      <span class="ai-pulse-dot" aria-hidden="true"></span>
      <span>${escapeHtml(other ? '其他對話' : (extBusy?.label || '其他任務'))}</span>
      <button type="button" class="btn btn-secondary btn-sm" id="aic-jump-other">切換</button>
      <button type="button" class="btn btn-danger-mini" id="aic-stop-other">停止</button>
    `;
    banner.querySelector('#aic-jump-other')?.addEventListener('click', () => {
      if (other) open({ mediaItem: other.mediaItem || null });
      else extBusy?.open?.();
    });
    banner.querySelector('#aic-stop-other')?.addEventListener('click', () => {
      if (other) stopSessionStream(other);
      else extBusy?.stop?.();
      renderBgBanner(sess);
      syncComposerControls(sess);
    });
  }

  function renderAttachmentBar(sess) {
    if (!hostEl || mountedKey !== sess.key) return;
    const slot = hostEl.querySelector('#aic-attach-slot');
    if (!slot) return;
    if (!sess.pendingAttachment) {
      slot.innerHTML = '';
      slot.classList.add('hidden');
      syncBackgroundLayer(sess);
      return;
    }
    const att = sess.pendingAttachment;
    const fallbackUrl = att?.fallbackUrl || sess.bgPreviewUrl || '';
    const imgSrc = att?.previewUrl || fallbackUrl;
    if (!att || !imgSrc) {
      sess.pendingAttachment = null;
      slot.innerHTML = '';
      slot.classList.add('hidden');
      syncBackgroundLayer(sess);
      return;
    }
    slot.classList.remove('hidden');
    slot.innerHTML = `
      <div class="ai-attach-chip is-mini">
        <img class="ai-attach-thumb is-mini" src="${escapeHtml(imgSrc)}" alt="">
        <button type="button" class="icon-btn ai-attach-rm is-mini" id="aic-attach-remove" aria-label="移除">${icons.close}</button>
      </div>
    `;
    const thumbImg = slot.querySelector('.ai-attach-thumb');
    if (thumbImg && fallbackUrl) {
      thumbImg.addEventListener('error', () => {
        if (thumbImg.dataset.fbApplied) return;
        thumbImg.dataset.fbApplied = '1';
        thumbImg.src = fallbackUrl;
      }, { once: true });
    }
    slot.querySelector('#aic-attach-remove')?.addEventListener('click', () => {
      sess.pendingAttachment = null;
      sess.bgPreviewUrl = '';
      if (sess.history.length === 0) sess.mediaItem = null;
      syncMediaNoteBar(sess);
      renderAttachmentBar(sess);
      syncComposerControls(sess);
    });
    syncBackgroundLayer(sess);
  }

  function syncComposerControls(sess) {
    if (!hostEl || mountedKey !== sess.key) return;
    const sendBtn = hostEl.querySelector('#aic-send-btn');
    const clearBtn = hostEl.querySelector('#aic-clear-btn');
    const inputEl = hostEl.querySelector('#aic-input');
    const turnCount = sess.history.filter((m) => m.role === 'user' && !m.error).length;
    const hasDraft = Boolean((inputEl?.value || '').trim());
    const canSend = sess.selectedTagIds.length > 0 || hasDraft || Boolean(sess.pendingAttachment) || turnCount > 0;

    if (sendBtn) {
      sendBtn.classList.toggle('is-stop', sess.streaming);
      sendBtn.innerHTML = sess.streaming ? icons.stop : icons.arrowUp;
      sendBtn.setAttribute('aria-label', sess.streaming ? '停止' : '送出');
      sendBtn.disabled = !sess.streaming && !canSend;
    }
    if (clearBtn) {
      const hasAnything = sess.streaming || sess.history.length > 0 || Boolean((sess.draftText || '').trim());
      clearBtn.disabled = !hasAnything;
      clearBtn.classList.toggle('is-dirty', hasAnything);
    }
    const modelSel = hostEl.querySelector('#aic-model-select');
    if (modelSel) modelSel.disabled = sess.streaming;
    const restartBtn = hostEl.querySelector('#aic-restart-game-btn');
    if (restartBtn) restartBtn.disabled = sess.streaming;
    renderBgBanner(sess);
  }

  function renderMessages(sess, forceScrollBottom = false) {
    if (!hostEl || mountedKey !== sess.key) return;
    const listEl = hostEl.querySelector('#aic-messages');
    if (!listEl) return;
    const nearBottom = forceScrollBottom || (listEl.scrollHeight - listEl.scrollTop - listEl.clientHeight < 96);
    listEl.innerHTML = buildMessagesHtml(sess);
    bindMarkdownCopyButtons(listEl, lastRenderedCodeBlocks, { toast });
    bindMessageButtons(sess, listEl);
    if (nearBottom) listEl.scrollTop = listEl.scrollHeight;
    syncComposerControls(sess);
  }

  function bindMessageButtons(sess, listEl) {
    listEl.querySelectorAll('[data-copy-msg]').forEach((btn) => {
      btn.addEventListener('click', async () => {
        const msg = sess.history.find((m) => String(m.id) === btn.dataset.copyMsg);
        if (!msg?.content) return;
        try {
          await navigator.clipboard.writeText(msg.content);
          toast('已複製');
        } catch {
          toast('複製失敗', true);
        }
      });
    });

    listEl.querySelectorAll('[data-continue-msg]').forEach((btn) => {
      btn.addEventListener('click', () => {
        if (!sess.streaming) sendMessage(sess, '');
      });
    });

    listEl.querySelectorAll('[data-toggle-thought]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const msg = sess.history.find((m) => String(m.id) === btn.dataset.toggleThought);
        if (!msg) return;
        msg.thoughtOpen = !msg.thoughtOpen;
        renderMessages(sess, false);
      });
    });

    listEl.querySelectorAll('[data-import-engine]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const msg = sess.history.find((m) => String(m.id) === btn.dataset.importEngine);
        const parsed = getMsgParsedImport(msg);
        if (!parsed) {
          toast('無法解析互動設定', true);
          return;
        }
        openTuning(sess, { importedConfig: parsed });
      });
    });
  }

  async function attachLocalFile(sess, file) {
    if (!file || !file.type.startsWith('image/')) {
      toast('僅支援圖片檔案', true);
      return;
    }
    if (file.size > 15 * 1024 * 1024) {
      toast('檔案過大', true);
      return;
    }
    try {
      const dataUrl = await readFileAsDataUrl(file);
      sess.pendingAttachment = {
        kind: 'upload',
        dataUrl,
        previewUrl: dataUrl,
      };
      sess.bgPreviewUrl = dataUrl;
      renderAttachmentBar(sess);
      syncComposerControls(sess);
    } catch (err) {
      toast(err.message || '讀取失敗', true);
    }
  }

  async function runStreamIntoMessage(sess, aiMsg, endpoint, payload, { method = 'POST' } = {}) {
    let finishedCleanly = false;
    sess.userAborted = false;
    sess.detachedJobId = null;
    sess.detachedMsgId = null;

    try {
      const res = await consumeAiSseStream(endpoint, {
        method,
        body: payload,
        signal: sess.activeAbort.signal,
        onUnauthorized,
        onEvent: (ev) => {
          if (ev.type === 'job' && ev.job_id) {
            sess.activeJobId = String(ev.job_id);
          } else if (ev.type === 'status') {
            bumpActivity?.();
          } else if (ev.type === 'engine_phase') {
            aiMsg.enginePhase = ev.phase || '';
            renderMessages(sess, false);
            bumpActivity?.();
          } else if (ev.type === 'thought') {
            aiMsg.thought = String(ev.text || '');
            renderMessages(sess, false);
            bumpActivity?.();
          } else if (ev.type === 'state') {
            if (ev.state && typeof ev.state === 'object') {
              sess.engineState = { ...(sess.engineState || {}), ...ev.state };
              sess.engineChanges = ev.changes && typeof ev.changes === 'object' ? ev.changes : {};
              if (ev.ended) {
                sess.engineEnded = true;
                sess.revealSecrets = true;
              }
              renderEngineBar(sess);
            }
            bumpActivity?.();
          } else if (ev.type === 'delta') {
            aiMsg.enginePhase = '';
            aiMsg.content += ev.text || '';
            renderMessages(sess, false);
            bumpActivity?.();
          } else if (ev.type === 'replace') {
            aiMsg.enginePhase = '';
            aiMsg.content = ev.text || '';
            if (ev.notice) toast(ev.notice);
            renderMessages(sess, false);
            bumpActivity?.();
          }
        },
      });
      if (res.unauthorized) {
        if (sess.activeJobId) {
          sess.detachedJobId = sess.activeJobId;
          sess.detachedMsgId = aiMsg.id;
        }
        return;
      }
      sess.activeJobId = null;
      finishedCleanly = true;
    } catch (err) {
      if (err && err.name === 'AbortError') {
        // 使用者主動停止
      } else if (!sess.userAborted && sess.activeJobId) {
        // 斷線時保留 jobId 供背景自動接回，畫面維持純脈衝點
        sess.detachedJobId = sess.activeJobId;
        sess.detachedMsgId = aiMsg.id;
      } else {
        aiMsg.error = true;
        aiMsg.content = err?.message || '生成失敗';
      }
    } finally {
      if (sess.keepAliveTimer) {
        clearInterval(sess.keepAliveTimer);
        sess.keepAliveTimer = null;
      }
      aiMsg.streaming = Boolean(sess.detachedJobId);
      sess.streaming = false;
      sess.activeAbort = null;
      notifyState();
      if (hostEl && mountedKey === sess.key) {
        renderMessages(sess, false);
      } else if (finishedCleanly) {
        toast('生成完成', {
          undoLabel: '查看',
          durationMs: 6000,
          onUndo: () => open({ mediaItem: sess.mediaItem || null }),
        });
      }
    }
  }

  async function resumeBackgroundJobs() {
    for (const sess of sessions.values()) {
      if (sess.streaming || !sess.detachedJobId) continue;
      const jobId = sess.detachedJobId;
      const targetMsg = sess.history.find((m) => m.id === sess.detachedMsgId) || sess.history[sess.history.length - 1];
      if (!targetMsg) {
        sess.detachedJobId = null;
        sess.detachedMsgId = null;
        continue;
      }
      sess.detachedJobId = null;
      sess.detachedMsgId = null;
      sess.activeJobId = jobId;
      sess.streaming = true;
      targetMsg.streaming = true;
      targetMsg.error = false;
      sess.activeAbort = new AbortController();
      if (sess.keepAliveTimer) clearInterval(sess.keepAliveTimer);
      sess.keepAliveTimer = setInterval(() => bumpActivity?.(), 15000);
      renderMessages(sess, false);
      notifyState();
      runStreamIntoMessage(sess, targetMsg, `/api/ai/stream-jobs/${encodeURIComponent(jobId)}/attach`, null, {
        method: 'GET',
      });
    }

    if (sessions.size === 0) {
      const jobs = await fetchServerStreamJobs();
      const recent = jobs.find((j) => (j.kind === 'story_alchemy' || j.kind === 'chat') && (j.status === 'running' || j.text));
      if (!recent) return;
      const sess = getOrCreateSession('general', null);
      if (sess.history.length === 0) {
        const aiMsg = {
          id: nextMsgId++,
          role: 'assistant',
          content: recent.text || '',
          thought: recent.thought || '',
          thoughtOpen: false,
          enginePhase: '',
          streaming: recent.status === 'running',
          error: recent.status === 'error',
        };
        if (recent.engine_state && typeof recent.engine_state === 'object' && sess.engine?.enabled) {
          sess.engineState = { ...sess.engineState, ...recent.engine_state };
        }
        sess.history.push(aiMsg);
        if (recent.status === 'running') {
          sess.detachedJobId = recent.job_id;
          sess.detachedMsgId = aiMsg.id;
          resumeBackgroundJobs();
        }
        notifyState();
      }
    }
  }

  async function sendMessage(sess, overrideText = null) {
    if (sess.streaming) {
      stopSessionStream(sess);
      renderMessages(sess, false);
      return;
    }
    const other = getOtherStreamingSession(sess.key);
    const extBusy = !other && typeof getExternalBusyTask === 'function' ? getExternalBusyTask() : null;
    if (other || extBusy) {
      toast('尚有任務執行中', true);
      renderBgBanner(sess);
      return;
    }

    const inputEl = hostEl && mountedKey === sess.key ? hostEl.querySelector('#aic-input') : null;
    const text = (overrideText !== null ? String(overrideText) : (inputEl?.value || '')).trim();
    const att = sess.pendingAttachment;
    const turnCount = sess.history.filter((m) => m.role === 'user' && !m.error).length;

    if (!text && !att && sess.selectedTagIds.length === 0 && turnCount === 0) {
      return;
    }
    if (sess.tagPoolOpen) {
      sess.tagPoolOpen = false;
      renderAlchemyTray(sess);
    }

    const selectedObjs = getSelectedAlchemyTagObjects(typeof getTags === 'function' ? getTags() : [], sess.selectedTagIds);
    const displayUserText = text || (turnCount === 0 ? '開始創作' : '續寫');

    if (overrideText === null && inputEl) {
      inputEl.value = '';
      inputEl.style.height = 'auto';
      sess.draftText = '';
    }

    const apiMessages = sess.carryHistory
      ? sess.history
          .filter((m) => !m.error && (m.role === 'user' || m.role === 'assistant'))
          .map((m) => ({ role: m.role, content: m.rawPrompt ?? m.content }))
      : [];
    apiMessages.push({ role: 'user', content: text });

    const userMsg = {
      id: nextMsgId++,
      role: 'user',
      content: displayUserText,
      rawPrompt: text,
      tagNames: turnCount === 0 ? selectedObjs.map((t) => t.name) : [],
      previewUrl: att?.previewUrl || null,
    };
    const aiMsg = {
      id: nextMsgId++,
      role: 'assistant',
      content: '',
      thought: '',
      thoughtOpen: false,
      enginePhase: '',
      streaming: true,
      error: false,
    };

    sess.history.push(userMsg, aiMsg);
    // 發送後仍保留參考圖霧化背景供沉浸閱讀，僅清除待送出附圖標記
    sess.pendingAttachment = null;
    sess.streaming = true;
    sess.activeAbort = new AbortController();
    if (sess.keepAliveTimer) clearInterval(sess.keepAliveTimer);
    sess.keepAliveTimer = setInterval(() => bumpActivity?.(), 15000);
    renderAttachmentBar(sess);
    renderMessages(sess, true);
    notifyState();
    bumpActivity?.();

    const reqPayload = {
      messages: apiMessages,
      tag_ids: sess.selectedTagIds,
      length: sess.alchemyLength,
      word_limit: Number(sess.alchemyWordLimit) > 0 ? Number(sess.alchemyWordLimit) : null,
      include_wd_hints: sess.includeWdHints,
      system_prompt: sess.storySystemPrompt,
      media_id: sess.mediaItem?.id || (att?.kind === 'media' ? att.mediaId : null),
      image_base64: att?.kind === 'upload' ? att.dataUrl : null,
    };
    if (sess.engine?.enabled) {
      reqPayload.engine = sess.engine;
      reqPayload.engine_state = sess.engineState || {};
    }
    await runStreamIntoMessage(sess, aiMsg, '/api/ai/story/stream', reqPayload);
  }

  async function attachMediaItemThumb(sess, mediaItem) {
    if (!mediaItem?.id) return;
    // 背景採用清晰原圖／清晰封面，避免在全域霧化預覽模式下出現模糊背景
    const clearThumbUrl = mediaItem.thumb_url
      ? `${mediaItem.thumb_url}${mediaItem.thumb_url.includes('?') ? '&' : '?'}mode=clear`
      : '';
    const bgSrc = (mediaItem.kind === 'image' && mediaItem.stream_url)
      ? mediaItem.stream_url
      : clearThumbUrl;
    let thumbSrc = bgSrc || clearThumbUrl;
    if (mediaItem.thumb_url && typeof fetchPrivateThumb === 'function') {
      try {
        // fetchPrivateThumb 回傳全域快取 blob URL，不可納入 ephemeralUrls 避免被 AI reset 誤釋放導致破圖
        const blobUrl = await fetchPrivateThumb(mediaItem.thumb_url, { forceClear: true });
        if (blobUrl) thumbSrc = blobUrl;
      } catch { /* 回退清晰原圖或清晰縮圖 */ }
    }
    sess.pendingAttachment = {
      kind: 'media',
      mediaId: mediaItem.id,
      previewUrl: thumbSrc,
      fallbackUrl: bgSrc,
    };
    sess.bgPreviewUrl = bgSrc || thumbSrc;
  }

  // 相容 open({ mediaItem, initialDraft }) 與 open(mediaItem, initialPrompt) 兩種簽名
  async function open(arg1 = {}, arg2 = '') {
    let mediaItem = null;
    let initialDraft = '';
    if (arg1 && typeof arg1 === 'object' && arg1.id) {
      mediaItem = arg1;
      initialDraft = typeof arg2 === 'string' ? arg2 : '';
    } else if (arg1 && typeof arg1 === 'object') {
      mediaItem = arg1.mediaItem && arg1.mediaItem.id ? arg1.mediaItem : null;
      initialDraft = arg1.initialDraft || '';
    } else if (typeof arg2 === 'string') {
      initialDraft = arg2;
    }

    const myToken = ++openToken;
    const key = getSessionKey(mediaItem);
    const sess = getOrCreateSession(key, mediaItem);

    if (!getDefaultPrompt()) {
      try {
        const st = await api.getAiStatus(false);
        if (st?.story_default_system_prompt) defaultStoryPromptCache = st.story_default_system_prompt;
        if (!sess.storyPromptDirty) sess.storySystemPrompt = String(st?.story_system_prompt || '').trim() || defaultStoryPromptCache;
        await onRefreshAiStatus?.();
      } catch { /* 靜默 */ }
      if (myToken !== openToken) return;
    } else if (!sess.storyPromptDirty && !sess.storySystemPrompt) {
      sess.storySystemPrompt = getSavedPrompt();
    }

    if (mediaItem?.id && sess.history.length === 0 && !sess.pendingAttachment) {
      await attachMediaItemThumb(sess, mediaItem);
      if (myToken !== openToken) return;
    }
    if (myToken !== openToken) return;
    if (initialDraft) sess.draftText = initialDraft;

    const initialBgUrl = sess.bgPreviewUrl || sess.pendingAttachment?.previewUrl || '';

    openModal(
      'ai-chat',
      `
        <div class="sheet ai-chat-sheet${initialBgUrl ? ' has-bg-media' : ''}">
          <div class="aic-bg-media${initialBgUrl ? '' : ' hidden'}" id="aic-bg-media" aria-hidden="true">
            <div class="aic-bg-img" id="aic-bg-img"${initialBgUrl ? ` style="background-image:url('${escapeHtml(initialBgUrl)}')"` : ''}></div>
            <div class="aic-bg-scrim"></div>
          </div>

          <div class="sheet-header ai-chat-header">
            <div class="ai-chat-title-row">
              <select id="aic-model-select" class="aic-model-select" aria-label="切換模型"></select>
              <button type="button" class="aic-preset-badge" id="aic-preset-badge" title="目前提示詞模板（點擊快速切換）">${escapeHtml(resolvePresetLabel(sess.storySystemPrompt))}</button>
              <button type="button" class="icon-btn ai-clear-ctx-btn" id="aic-clear-btn" aria-label="開新對話（清空上下文）" title="開新對話">${icons.newChat}</button>
              <span id="aic-pulse-dot" class="ai-pulse-dot${sess.streaming ? '' : ' hidden'}" aria-hidden="true"></span>
            </div>
            <div class="ai-chat-head-actions">
              <button type="button" class="icon-btn aic-restart-btn${sess.engine?.enabled ? '' : ' hidden'}" id="aic-restart-game-btn" aria-label="重開一局" title="重開一局（清空對話並重骰數值）">${icons.refresh}</button>
              <button type="button" class="icon-btn" id="aic-tuning-btn" aria-label="模型與指令" title="模型與指令">${icons.more}</button>
              <button type="button" class="icon-btn" data-close-modal aria-label="關閉">${icons.close}</button>
            </div>
          </div>

          <div id="aic-alchemy-tray" class="aic-alchemy-tray"></div>
          <div id="aic-media-note-bar" class="aic-media-note-bar hidden"></div>
          <div id="aic-engine-bar" class="aic-engine-bar hidden"></div>
          <div id="aic-bg-banner" class="ai-bg-banner hidden" style="margin:8px 14px 0"></div>
          <div class="ai-chat-messages" id="aic-messages"></div>

          <div class="ai-chat-composer">
            <div id="aic-attach-slot" class="ai-attach-slot hidden"></div>
            <div class="ai-composer-row">
              <button type="button" class="icon-btn ai-attach-btn" id="aic-pick-media-btn" aria-label="選擇圖片">
                ${icons.image}
              </button>
              <input id="aic-file-input" type="file" accept="image/*" class="hidden">
              <textarea id="aic-input" class="ai-chat-textarea" rows="1" maxlength="2000" placeholder="點擊輸入"></textarea>
              <button type="button" class="btn btn-primary ai-send-btn is-circle" id="aic-send-btn" aria-label="送出">${icons.arrowUp}</button>
            </div>
          </div>
        </div>
      `,
      () => {
        if (mountedKey === key) {
          mountedKey = null;
          hostEl = null;
        }
        notifyState();
      },
      {
        preventBackdropClose: () => sess.streaming,
        onBackdropBlocked: () => {},
      },
    );

    mountedKey = key;
    hostEl = document.getElementById('modal-root');

    const inputEl = hostEl.querySelector('#aic-input');
    const fileInput = hostEl.querySelector('#aic-file-input');

    syncModelSelect();
    syncPresetBadge(sess);
    renderAlchemyTray(sess);
    syncMediaNoteBar(sess);
    renderEngineBar(sess);
    renderAttachmentBar(sess);
    renderMessages(sess, true);
    if (sess.detachedJobId) resumeBackgroundJobs();
    api.listAiPresets().then((res) => {
      presetsCache = Array.isArray(res?.presets) ? res.presets : (Array.isArray(res) ? res : []);
      syncPresetBadge(sess);
    }).catch(() => {});

    hostEl.querySelector('#aic-preset-badge')?.addEventListener('click', () => {
      openQuickPresetPicker(sess);
    });

    hostEl.querySelector('#aic-model-select')?.addEventListener('change', async (e) => {
      if (sess.streaming) {
        toast('生成中無法切換', true);
        syncModelSelect();
        return;
      }
      const target = e.currentTarget.value;
      if (!target) return;
      try {
        await switchWriterModel(target);
      } catch (err) {
        toast(err?.detail || '切換失敗', true);
        syncModelSelect();
      }
    });

    hostEl.querySelector('#aic-tuning-btn')?.addEventListener('click', () => {
      openTuning(sess);
    });

    hostEl.querySelector('#aic-pick-media-btn')?.addEventListener('click', () => {
      openLibraryMediaPickerModal({
        tags: typeof getTags === 'function' ? getTags() : [],
        fileInputEl: fileInput,
        submodalRoot,
        openSubmodalOverlay,
        closeSubmodal,
        observeThumbImages,
        fetchPrivateThumb,
        icons,
        onPickMedia: async (picked) => {
          sess.mediaItem = picked;
          await attachMediaItemThumb(sess, picked);
          syncMediaNoteBar(sess);
          renderAttachmentBar(sess);
          syncComposerControls(sess);
        },
      });
    });

    fileInput?.addEventListener('change', () => {
      const f = fileInput.files && fileInput.files[0];
      fileInput.value = '';
      if (f) attachLocalFile(sess, f);
    });

    hostEl.querySelector('#aic-restart-game-btn')?.addEventListener('click', () => {
      if (sess.streaming || sess.detachedJobId) stopSessionStream(sess);
      sess.history = [];
      sess.draftText = '';
      // 重開一局保留目前圖片與看點備註，僅重骰互動數值，與「清空上下文」做出區別
      sess.engineState = rollInitialState(sess.engine);
      sess.engineChanges = {};
      sess.engineEnded = false;
      sess.revealSecrets = false;
      clearServerStreamJobs({ kinds: ['story_alchemy'] });
      if (inputEl) {
        inputEl.value = '';
        inputEl.style.height = 'auto';
      }
      renderEngineBar(sess);
      syncMediaNoteBar(sess);
      renderAttachmentBar(sess);
      renderMessages(sess, true);
      notifyState();
      toast('已重開一局（保留圖片・數值已重骰）');
    });

    hostEl.querySelector('#aic-clear-btn')?.addEventListener('click', () => {
      if (sess.streaming || sess.detachedJobId) stopSessionStream(sess);
      sess.history = [];
      sess.draftText = '';
      sess.pendingAttachment = null;
      sess.bgPreviewUrl = '';
      sess.mediaItem = null;
      clearServerStreamJobs({ kinds: ['story_alchemy'] });
      if (inputEl) {
        inputEl.value = '';
        inputEl.style.height = 'auto';
      }
      syncMediaNoteBar(sess);
      renderAttachmentBar(sess);
      renderMessages(sess, true);
      notifyState();
    });

    hostEl.querySelector('#aic-send-btn')?.addEventListener('click', () => {
      if (sess.streaming) {
        stopSessionStream(sess);
        renderMessages(sess, false);
      } else {
        sendMessage(sess);
      }
    });

    inputEl?.addEventListener('input', () => {
      sess.draftText = inputEl.value || '';
      inputEl.style.height = 'auto';
      inputEl.style.height = `${Math.min(120, inputEl.scrollHeight)}px`;
      syncComposerControls(sess);
    });

    inputEl?.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) {
        e.preventDefault();
        if (!sess.streaming) sendMessage(sess);
      }
    });

    inputEl?.addEventListener('paste', (e) => {
      const items = e.clipboardData?.items;
      if (!items) return;
      for (const it of items) {
        if (it.type && it.type.startsWith('image/')) {
          const f = it.getAsFile();
          if (f) {
            e.preventDefault();
            attachLocalFile(sess, f);
            break;
          }
        }
      }
    });

    requestAnimationFrame(() => {
      if (sess.draftText && inputEl) {
        inputEl.value = sess.draftText;
        inputEl.style.height = `${Math.min(120, inputEl.scrollHeight)}px`;
        syncComposerControls(sess);
      }
    });
  }

  return {
    open,
    resumeBackgroundJobs,
    isAnyStreaming: () => [...sessions.values()].some((s) => s.streaming || Boolean(s.detachedJobId)),
    getSessionBadgeState,
    getStreamingSessionInfo,
  };
}
