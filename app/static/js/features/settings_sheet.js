// 系統與安全設定抽屜（預覽模式、Passkey、配對、Cookie、回收區、自動上鎖、主密碼）

import {
  api,
  armFilePickerSuppression,
  escapeHtml,
  formatTimeShort,
  guessDeviceName,
  registerPasskeyFlow,
} from '../api.js';
import { dom, IS_NATIVE_APP } from '../core/dom.js';
import { closeModal, confirmDanger, openModal } from '../core/modal_manager.js';
import { events, state } from '../core/store.js';
import { refreshAllVisibleThumbsForModeChange } from '../core/thumb_cache.js';
import { icon, ICONS } from '../ui/icons.js';
import { toast } from '../ui/toast.js';
import { openTrashSubmodal } from './trash_sheet.js';

let pairCountdownTimer = null;

// AI 區塊已移出設定抽屜，保留空函式供既有呼叫端向下相容
export function updateAiLiveBoxInSettings() {}

export async function openSettingsSheet({ onOpenTagStudio, onOpenAiChat, onOpenAiCenter } = {}) {
  openModal('settings', `
    <div class="sheet">
      <div class="sheet-header">
        <h2 class="sheet-title">設定</h2>
        <button type="button" class="icon-btn" data-close-modal aria-label="關閉">${ICONS.close}</button>
      </div>
      <div class="sheet-body" id="settings-body">
        <div class="form-hint" style="text-align:center;padding:28px 0">載入中…</div>
      </div>
    </div>
  `, () => {
    if (pairCountdownTimer) {
      clearInterval(pairCountdownTimer);
      pairCountdownTimer = null;
    }
  });

  await refreshSettingsSheet({ onOpenTagStudio, onOpenAiChat, onOpenAiCenter });
}

async function refreshSettingsSheet({ onOpenTagStudio, onOpenAiChat, onOpenAiCenter } = {}) {
  const body = dom.modalRoot.querySelector('#settings-body');
  if (!body) return;

  let settings;
  let passkeys = [];
  let devices = [];
  let authStatus = state.auth;

  try {
    const [s, pk, dev, st] = await Promise.all([
      api.getSettings(),
      IS_NATIVE_APP ? Promise.resolve({ passkeys: [] }) : api.listPasskeys(),
      api.listDevices(),
      api.getAuthStatus(),
    ]);
    settings = s;
    passkeys = pk.passkeys || [];
    devices = dev.devices || [];
    authStatus = st;
    state.auth = st;
    state.thumbPreviewMode = s.thumb_preview_mode || 'blur';
    state.thumbBlurLevel = s.thumb_blur_level || 'medium';
  } catch (err) {
    body.innerHTML = `<div class="form-error">${escapeHtml(err.detail || '無法讀取設定')}</div>`;
    return;
  }

  const idleOptions = [
    { sec: 60, label: '1 分' },
    { sec: 180, label: '3 分' },
    { sec: 300, label: '5 分' },
    { sec: 900, label: '15 分' },
  ];

  body.innerHTML = `
    ${typeof onOpenAiCenter === 'function' ? `
      <section class="section-block st-nav-block">
        <button type="button" class="st-nav-link" id="st-open-ai-center">
          <span class="ico-row">${icon('ai', 'is-sm')}<span>AI 設定與模型</span></span>
          ${icon('chevronRight', 'is-sm')}
        </button>
      </section>
    ` : ''}

    <section class="section-block">
      <div class="section-head">
        <h3 class="section-title">預覽模式</h3>
      </div>
      <div class="seg-group st-seg-full st-hint-mb10">
        <button type="button" class="seg-btn st-seg-btn ${state.thumbPreviewMode === 'blur' ? 'active' : ''}" data-prev-mode="blur">霧化</button>
        <button type="button" class="seg-btn st-seg-btn ${state.thumbPreviewMode === 'clear' ? 'active' : ''}" data-prev-mode="clear">清晰</button>
      </div>
      <div class="field ${state.thumbPreviewMode === 'blur' ? '' : 'hidden'}" id="st-blur-lvl-wrap" style="margin-bottom:0">
        <label class="field-label">霧化強度</label>
        <div class="seg-group st-seg-full">
          <button type="button" class="seg-btn st-seg-btn ${state.thumbBlurLevel === 'light' ? 'active' : ''}" data-blur-lvl="light">輕微</button>
          <button type="button" class="seg-btn st-seg-btn ${state.thumbBlurLevel === 'medium' ? 'active' : ''}" data-blur-lvl="medium">適中</button>
          <button type="button" class="seg-btn st-seg-btn ${state.thumbBlurLevel === 'strong' ? 'active' : ''}" data-blur-lvl="strong">強烈</button>
        </div>
      </div>
    </section>

    ${!IS_NATIVE_APP ? `
      <section class="section-block">
        <div class="section-head">
          <h3 class="section-title">指紋解鎖 (Passkey)</h3>
          <button type="button" class="btn btn-primary btn-sm" id="st-add-passkey" ${authStatus.can_use_passkey ? '' : 'disabled'}>新增</button>
        </div>
        ${!authStatus.can_use_passkey ? `<p class="form-hint" style="margin-bottom:8px">需 localhost 或 HTTPS</p>` : ''}
        ${passkeys.length === 0
          ? `<div class="form-hint">尚未註冊</div>`
          : passkeys.map((pk) => `
              <div class="list-row">
                <div class="list-row-main">
                  <div class="list-row-title">${escapeHtml(pk.name)}</div>
                  <div class="list-row-sub">${escapeHtml(pk.rp_id)} · ${formatTimeShort(pk.created_at)}</div>
                </div>
                <button type="button" class="btn btn-danger-mini" data-del-pk="${escapeHtml(pk.id)}" data-pk-name="${escapeHtml(pk.name)}">刪除</button>
              </div>
            `).join('')
        }
      </section>
    ` : ''}

    ${settings.has_android_apk && !IS_NATIVE_APP ? `
      <section class="section-block">
        <div class="section-head"><h3 class="section-title">Android App</h3></div>
        <a class="btn btn-primary btn-sm apk-download-btn" href="/api/app/android-apk" download="Para.apk">
          ${ICONS.download}<span>下載 Para.apk</span>
        </a>
      </section>
    ` : ''}

    <section class="section-block">
      <div class="section-head">
        <h3 class="section-title">裝置與手機配對</h3>
        ${settings.is_local ? `<button type="button" class="btn btn-secondary btn-sm" id="st-start-pair">配對手機</button>` : ''}
      </div>
      <div id="st-pair-panel" class="hidden"></div>
      ${devices.length === 0
        ? `<div class="form-hint">尚無配對裝置</div>`
        : devices.map((d) => `
            <div class="list-row">
              <div class="list-row-main">
                <div class="list-row-title">${escapeHtml(d.name)}${d.is_current ? '（目前）' : ''}</div>
                <div class="list-row-sub">${escapeHtml(d.ip)} · ${formatTimeShort(d.last_seen_at)}</div>
              </div>
              <button type="button" class="btn btn-danger-mini" data-del-dev="${escapeHtml(d.id)}" data-dev-name="${escapeHtml(d.name)}">撤銷</button>
            </div>
          `).join('')
      }
    </section>

    <section class="section-block">
      <div class="section-head">
        <h3 class="section-title">網站 Cookie</h3>
        ${settings.has_cookies ? `<button type="button" class="btn btn-danger-mini" id="st-del-cookies">清除</button>` : ''}
      </div>
      <div class="form-hint" style="margin-bottom:10px">
        ${settings.has_cookies ? `已匯入 · ${formatTimeShort(settings.cookies_updated_at)}` : '未設定'}
      </div>
      <div style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:10px">
        <label class="btn btn-secondary btn-sm" id="st-cookie-file-lbl">
          <input id="st-cookie-file" type="file" accept=".txt,text/plain" class="hidden">上傳檔案
        </label>
        <button type="button" class="btn btn-ghost btn-sm" id="st-cookie-paste-toggle">貼上文字</button>
      </div>
      <div id="st-cookie-paste-box" class="hidden">
        <textarea id="st-cookie-text" class="textarea" placeholder="# Netscape HTTP Cookie File..."></textarea>
        <button type="button" class="btn btn-primary btn-sm" id="st-cookie-save-text" style="margin-top:8px">儲存</button>
      </div>
    </section>

    <section class="section-block">
      <div class="section-head" style="margin-bottom:0">
        <div>
          <h3 class="section-title">回收區</h3>
          <div class="form-hint">保留 ${settings.trash_retention_days || 7} 天</div>
        </div>
        <button type="button" class="btn btn-secondary btn-sm" id="st-open-trash">開啟</button>
      </div>
    </section>

    <section class="section-block">
      <div class="section-head"><h3 class="section-title">自動上鎖時間</h3></div>
      <div class="seg-group st-seg-full">
        ${idleOptions.map((opt) => `
          <button type="button" class="seg-btn st-seg-btn ${Number(settings.idle_lock_seconds) === opt.sec ? 'active' : ''}" data-idle-sec="${opt.sec}">${opt.label}</button>
        `).join('')}
      </div>
    </section>

    <section class="section-block">
      <div class="section-head"><h3 class="section-title">變更主密碼</h3></div>
      <form id="st-pw-form">
        <div class="field"><input id="st-cur-pw" class="input" type="password" autocomplete="current-password" required placeholder="目前密碼"></div>
        <div class="field"><input id="st-new-pw" class="input" type="password" autocomplete="new-password" minlength="8" required placeholder="新密碼（至少 8 碼）"></div>
        <button type="submit" class="btn btn-secondary btn-block">更新密碼</button>
      </form>
    </section>

    ${settings.is_local ? `
      <section class="section-block">
        <details class="ai-adv-details" id="st-local-net-details">
          <summary>本機路徑與遠端存取</summary>
          <form id="st-local-net-form" class="st-field-compact" style="margin-top:10px">
            <div class="field">
              <label class="field-label" for="st-media-root">媒體庫資料夾（絕對路徑）</label>
              <input id="st-media-root" class="input" type="text" value="${escapeHtml(settings.media_root || '')}" placeholder="C:\\Media\\Para">
            </div>
            <div class="field">
              <label class="field-label" for="st-tailscale-origin">Tailscale HTTPS 網址</label>
              <input id="st-tailscale-origin" class="input" type="url" value="${escapeHtml(settings.tailscale_origin || '')}" placeholder="https://your-pc.tailnet.ts.net:8443">
            </div>
            <div class="field">
              <label class="field-label" for="st-allowed-ips">允許連線 IP 白名單（逗號分隔）</label>
              <input id="st-allowed-ips" class="input" type="text" value="${escapeHtml((settings.allowed_ips || []).join(', '))}" placeholder="127.0.0.1, ::1, 100.x.x.x">
            </div>
            <div class="field">
              <label class="field-label" for="st-local-self-ips">本機電腦 IP（逗號分隔，選填）</label>
              <input id="st-local-self-ips" class="input" type="text" value="${escapeHtml((settings.local_self_ips || []).join(', '))}" placeholder="127.0.0.1, ::1">
            </div>
            <div class="field">
              <label class="field-label" for="st-ollama-bin">Ollama 執行檔（留空自動偵測）</label>
              <input id="st-ollama-bin" class="input" type="text" value="${escapeHtml(settings.ai_ollama_bin || '')}" placeholder="${escapeHtml(settings.ollama_bin_resolved || '自動偵測')}">
            </div>
            <div class="field">
              <label class="field-label" for="st-ollama-models">Ollama 模型資料夾（留空自動偵測）</label>
              <input id="st-ollama-models" class="input" type="text" value="${escapeHtml(settings.ai_ollama_models_dir || '')}" placeholder="${escapeHtml(settings.ollama_models_dir_resolved || '~/.ollama/models')}">
            </div>
            <div class="field">
              <label class="field-label" for="st-wd-dir">WD-Eva02 模型資料夾</label>
              <input id="st-wd-dir" class="input" type="text" value="${escapeHtml(settings.ai_wd_model_dir || '')}" placeholder="${escapeHtml(settings.ai_wd_model_dir_resolved || './models/wd-eva02-large-tagger-v3')}">
            </div>
            <button type="submit" class="btn btn-primary btn-sm btn-block">儲存本機與遠端設定</button>
          </form>
        </details>
      </section>
    ` : ''}

    <div class="form-hint st-text-center">
      ffmpeg：${settings.ffmpeg_ready ? '就緒' : '未偵測'} · WD：${settings.wd_ready ? '就緒' : '純圖庫'} · Ollama：${settings.ollama_ready ? '就緒' : '未偵測'}
    </div>
  `;

  body.querySelector('#st-open-ai-center')?.addEventListener('click', () => {
    closeModal();
    onOpenAiCenter?.();
  });

  body.querySelectorAll('[data-prev-mode]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const m = btn.dataset.prevMode;
      try {
        await api.patchSettings({ thumb_preview_mode: m });
        state.thumbPreviewMode = m;
        body.querySelectorAll('[data-prev-mode]').forEach((b) => b.classList.toggle('active', b.dataset.prevMode === m));
        body.querySelector('#st-blur-lvl-wrap')?.classList.toggle('hidden', m !== 'blur');
        refreshAllVisibleThumbsForModeChange();
        events.emit('preview-mode:changed');
        toast(m === 'blur' ? '已切換為霧化' : '已切換為清晰');
      } catch (err) {
        toast(err.detail || '切換失敗', true);
      }
    });
  });

  body.querySelectorAll('[data-blur-lvl]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const lv = btn.dataset.blurLvl;
      try {
        await api.patchSettings({ thumb_blur_level: lv });
        state.thumbBlurLevel = lv;
        body.querySelectorAll('[data-blur-lvl]').forEach((b) => b.classList.toggle('active', b.dataset.blurLvl === lv));
        refreshAllVisibleThumbsForModeChange();
        toast('已更新霧化強度');
      } catch (err) {
        toast(err.detail || '切換失敗', true);
      }
    });
  });

  body.querySelector('#st-add-passkey')?.addEventListener('click', async (e) => {
    const btn = e.currentTarget;
    btn.disabled = true;
    try {
      await registerPasskeyFlow(guessDeviceName());
      toast('已新增 Passkey');
      await refreshSettingsSheet({ onOpenTagStudio, onOpenAiChat, onOpenAiCenter });
    } catch (err) {
      toast(err.detail || err.message || '新增失敗', true);
      btn.disabled = false;
    }
  });

  body.querySelectorAll('[data-del-pk]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const ok = await confirmDanger({
        title: `移除「${btn.dataset.pkName || '金鑰'}」？`,
        message: '移除後將改用主密碼解鎖。',
        confirmText: '移除',
      });
      if (!ok) return;
      try {
        await api.deletePasskey(btn.dataset.delPk);
        toast('已移除金鑰');
        await refreshSettingsSheet({ onOpenTagStudio, onOpenAiChat, onOpenAiCenter });
      } catch (err) {
        toast(err.detail || '移除失敗', true);
      }
    });
  });

  body.querySelector('#st-start-pair')?.addEventListener('click', async (e) => {
    const btn = e.currentTarget;
    btn.disabled = true;
    try {
      const pair = await api.startPairing();
      const panel = body.querySelector('#st-pair-panel');
      let remain = Number(pair.expires_in) || 180;
      panel.classList.remove('hidden');
      panel.innerHTML = `
        <div class="qr-box">
          <img class="qr-img" src="${pair.qr_data_url}" alt="">
          <div class="pair-code">${escapeHtml(pair.code)}</div>
          <div class="form-hint" style="word-break:break-all">${escapeHtml(pair.url || '')}</div>
          <div class="form-hint" id="st-pair-ttl" style="margin-top:6px;color:var(--text)">倒數 ${remain} 秒</div>
        </div>
      `;
      if (pairCountdownTimer) clearInterval(pairCountdownTimer);
      pairCountdownTimer = setInterval(() => {
        remain -= 1;
        const ttlEl = body.querySelector('#st-pair-ttl');
        if (!ttlEl || remain <= 0) {
          clearInterval(pairCountdownTimer);
          pairCountdownTimer = null;
          if (ttlEl) ttlEl.textContent = '配對碼已過期';
          return;
        }
        ttlEl.textContent = `倒數 ${remain} 秒`;
      }, 1000);
    } catch (err) {
      toast(err.detail || '無法產生配對碼', true);
    } finally {
      btn.disabled = false;
    }
  });

  body.querySelectorAll('[data-del-dev]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const ok = await confirmDanger({
        title: `撤銷「${btn.dataset.devName || '裝置'}」？`,
        message: '撤銷後須重新配對。',
        confirmText: '撤銷',
      });
      if (!ok) return;
      try {
        await api.revokeDevice(btn.dataset.delDev);
        toast('已撤銷裝置');
        await refreshSettingsSheet({ onOpenTagStudio, onOpenAiChat, onOpenAiCenter });
      } catch (err) {
        toast(err.detail || '撤銷失敗', true);
      }
    });
  });

  const cookieInput = body.querySelector('#st-cookie-file');
  body.querySelector('#st-cookie-file-lbl')?.addEventListener('click', () => armFilePickerSuppression(cookieInput));
  cookieInput?.addEventListener('change', async () => {
    const file = cookieInput.files?.[0];
    if (!file) return;
    try {
      await api.saveCookiesFile(file);
      toast('已匯入 Cookie');
      await refreshSettingsSheet({ onOpenTagStudio, onOpenAiChat, onOpenAiCenter });
    } catch (err) {
      toast(err.detail || '匯入失敗', true);
    }
  });
  body.querySelector('#st-cookie-paste-toggle')?.addEventListener('click', () => {
    body.querySelector('#st-cookie-paste-box')?.classList.toggle('hidden');
  });
  body.querySelector('#st-cookie-save-text')?.addEventListener('click', async () => {
    const content = body.querySelector('#st-cookie-text')?.value || '';
    if (!content.trim()) { toast('請貼上內容', true); return; }
    try {
      await api.saveCookiesText(content);
      toast('已儲存 Cookie');
      await refreshSettingsSheet({ onOpenTagStudio, onOpenAiChat, onOpenAiCenter });
    } catch (err) {
      toast(err.detail || '儲存失敗', true);
    }
  });
  body.querySelector('#st-del-cookies')?.addEventListener('click', async () => {
    const ok = await confirmDanger({
      title: '清除 Cookie？',
      message: '清除後須重新匯入。',
      confirmText: '清除',
    });
    if (!ok) return;
    try {
      await api.deleteCookies();
      toast('已清除 Cookie');
      await refreshSettingsSheet({ onOpenTagStudio, onOpenAiChat, onOpenAiCenter });
    } catch (err) {
      toast(err.detail || '清除失敗', true);
    }
  });

  body.querySelector('#st-open-trash')?.addEventListener('click', () => openTrashSubmodal());

  body.querySelectorAll('[data-idle-sec]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const sec = Number(btn.dataset.idleSec);
      try {
        await api.patchSettings({ idle_lock_seconds: sec });
        state.auth.idle_lock_seconds = sec;
        body.querySelectorAll('[data-idle-sec]').forEach((b) => b.classList.toggle('active', Number(b.dataset.idleSec) === sec));
        toast('已更新上鎖時間');
      } catch (err) {
        toast(err.detail || '更新失敗', true);
      }
    });
  });

  body.querySelector('#st-local-net-form')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const parseIps = (raw) => String(raw || '').split(/[\s,;]+/).map((s) => s.trim()).filter(Boolean);
    const payload = {
      media_root: body.querySelector('#st-media-root')?.value.trim() || undefined,
      tailscale_origin: body.querySelector('#st-tailscale-origin')?.value.trim() ?? '',
      allowed_ips: parseIps(body.querySelector('#st-allowed-ips')?.value),
      local_self_ips: parseIps(body.querySelector('#st-local-self-ips')?.value),
      ai_ollama_bin: body.querySelector('#st-ollama-bin')?.value.trim() ?? '',
      ai_ollama_models_dir: body.querySelector('#st-ollama-models')?.value.trim() ?? '',
      ai_wd_model_dir: body.querySelector('#st-wd-dir')?.value.trim() ?? '',
    };
    try {
      await api.patchSettings(payload);
      toast('已儲存本機與遠端設定');
      await refreshSettingsSheet({ onOpenTagStudio, onOpenAiChat, onOpenAiCenter });
    } catch (err) {
      toast(err.detail || '儲存失敗', true);
    }
  });

  body.querySelector('#st-pw-form')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const cur = body.querySelector('#st-cur-pw').value;
    const next = body.querySelector('#st-new-pw').value;
    if (next.length < 8) { toast('新密碼至少 8 碼', true); return; }
    try {
      await api.changePassword(cur, next);
      body.querySelector('#st-cur-pw').value = '';
      body.querySelector('#st-new-pw').value = '';
      toast('密碼已更新');
    } catch (err) {
      toast(err.detail || '更新失敗', true);
    }
  });
}
