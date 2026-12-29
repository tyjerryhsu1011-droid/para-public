// 認證畫面（初始化 / 手機配對 / 生物辨識與主密碼解鎖 / Passkey 推廣）

import { api, escapeHtml, guessDeviceName, loginPasskeyFlow, registerPasskeyFlow } from '../api.js';
import { dom, IS_NATIVE_APP } from '../core/dom.js';
import { closeModal, openModal } from '../core/modal_manager.js';
import { state } from '../core/store.js';
import { ICONS } from '../ui/icons.js';
import { toast } from '../ui/toast.js';

export function renderAuthScreen({ onAuthenticated, onRetry }) {
  dom.appRoot.classList.add('hidden');
  dom.authRoot.classList.remove('hidden');
  const a = state.auth;

  if (!a.initialized && a.is_local) {
    dom.authRoot.innerHTML = `
      <section class="auth-card">
        <img class="auth-logo" src="/icons/icon-192.png" alt="">
        <h1 class="auth-title">建立 Para 主密碼</h1>
        <p class="auth-sub">首次啟用請設定主密碼（至少 8 個字元），之後可隨時啟用指紋快速解鎖</p>
        <form id="setup-form" class="auth-form">
          <div id="auth-err" class="form-error hidden"></div>
          <div class="field">
            <label class="field-label" for="setup-pw">主密碼</label>
            <input id="setup-pw" class="input" type="password" autocomplete="new-password" minlength="8" required placeholder="至少 8 個字元">
          </div>
          <div class="field">
            <label class="field-label" for="setup-pw2">確認主密碼</label>
            <input id="setup-pw2" class="input" type="password" autocomplete="new-password" minlength="8" required placeholder="再次輸入主密碼">
          </div>
          <button type="submit" class="btn btn-primary btn-block" id="setup-submit">完成設定並進入</button>
        </form>
      </section>
    `;
    const errEl = dom.authRoot.querySelector('#auth-err');
    dom.authRoot.querySelector('#setup-form').addEventListener('submit', async (e) => {
      e.preventDefault();
      errEl.classList.add('hidden');
      const pw = dom.authRoot.querySelector('#setup-pw').value;
      const pw2 = dom.authRoot.querySelector('#setup-pw2').value;
      if (pw.length < 8) { errEl.textContent = '主密碼至少需要 8 個字元'; errEl.classList.remove('hidden'); return; }
      if (pw !== pw2) { errEl.textContent = '兩次輸入的密碼不一致'; errEl.classList.remove('hidden'); return; }
      const btn = dom.authRoot.querySelector('#setup-submit');
      btn.disabled = true;
      try {
        await api.setupPassword(pw);
        await onAuthenticated?.();
      } catch (err) {
        errEl.textContent = err.detail || '設定失敗';
        errEl.classList.remove('hidden');
        btn.disabled = false;
      }
    });
    return;
  }

  if (!a.initialized && !a.is_local) {
    dom.authRoot.innerHTML = `
      <section class="auth-card">
        <img class="auth-logo" src="/icons/icon-192.png" alt="">
        <h1 class="auth-title">尚未初始化</h1>
        <p class="auth-sub">請先在電腦本機開啟 Para 設定主密碼後，再回來進行手機配對。</p>
        <button type="button" class="btn btn-secondary" id="auth-retry-btn">重新檢查</button>
      </section>
    `;
    dom.authRoot.querySelector('#auth-retry-btn').addEventListener('click', () => onRetry?.());
    return;
  }

  if (!a.is_local && !a.device_paired) {
    const defaultName = guessDeviceName();
    dom.authRoot.innerHTML = `
      <section class="auth-card">
        <img class="auth-logo" src="/icons/icon-192.png" alt="">
        <h1 class="auth-title">配對此裝置</h1>
        <p class="auth-sub">請在電腦端 Para「設定 → 配對手機」取得 6 位數配對碼</p>
        <form id="pair-form" class="auth-form">
          <div id="auth-err" class="form-error hidden"></div>
          <div class="field">
            <label class="field-label" for="pair-code">6 位數配對碼</label>
            <input id="pair-code" class="input code-input" type="text" inputmode="numeric" pattern="[0-9]{6}" maxlength="6" autocomplete="one-time-code" required placeholder="000000">
          </div>
          <div class="field">
            <label class="field-label" for="pair-pw">主密碼</label>
            <input id="pair-pw" class="input" type="password" autocomplete="current-password" required placeholder="輸入主密碼">
          </div>
          <div class="field">
            <label class="field-label" for="pair-name">裝置名稱</label>
            <input id="pair-name" class="input" type="text" maxlength="48" value="${escapeHtml(defaultName)}" required>
          </div>
          <button type="submit" class="btn btn-primary btn-block" id="pair-submit">完成配對並解鎖</button>
        </form>
      </section>
    `;
    const errEl = dom.authRoot.querySelector('#auth-err');
    dom.authRoot.querySelector('#pair-form').addEventListener('submit', async (e) => {
      e.preventDefault();
      errEl.classList.add('hidden');
      const code = dom.authRoot.querySelector('#pair-code').value.trim();
      const pw = dom.authRoot.querySelector('#pair-pw').value;
      const name = dom.authRoot.querySelector('#pair-name').value.trim() || defaultName;
      const btn = dom.authRoot.querySelector('#pair-submit');
      btn.disabled = true;
      try {
        await api.completePairing(code, pw, name);
        await onAuthenticated?.({ promptPasskeySetup: !IS_NATIVE_APP });
      } catch (err) {
        errEl.textContent = err.detail || '配對失敗';
        errEl.classList.remove('hidden');
        btn.disabled = false;
      }
    });
    return;
  }

  const canPasskeyLogin = Boolean(!IS_NATIVE_APP && a.has_passkey && a.can_use_passkey);
  dom.authRoot.innerHTML = `
    <section class="auth-card">
      <img class="auth-logo" src="/icons/icon-192.png" alt="">
      <h1 class="auth-title">Para</h1>
      <p class="auth-sub">${canPasskeyLogin ? '使用指紋或生物辨識解鎖' : '請輸入主密碼解鎖'}</p>
      <div class="auth-form">
        <div id="auth-err" class="form-error hidden"></div>
        ${canPasskeyLogin ? `
          <button type="button" class="btn btn-primary passkey-hero-btn" id="passkey-login-btn">
            ${ICONS.fingerprint}<span>指紋解鎖</span>
          </button>
        ` : ''}
        <form id="pw-login-form" class="${canPasskeyLogin ? 'hidden' : ''}">
          <div class="field">
            <input id="login-pw" class="input" type="password" autocomplete="current-password" required placeholder="主密碼">
          </div>
          <button type="submit" class="btn btn-primary btn-block" id="pw-login-submit">解鎖</button>
        </form>
        ${canPasskeyLogin ? `
          <div style="text-align:center">
            <button type="button" class="btn btn-ghost btn-sm auth-divider-btn" id="toggle-pw-btn">改用主密碼備援</button>
          </div>
        ` : ''}
      </div>
    </section>
  `;

  const errEl = dom.authRoot.querySelector('#auth-err');
  const showErr = (msg) => { errEl.textContent = msg; errEl.classList.remove('hidden'); };

  dom.authRoot.querySelector('#passkey-login-btn')?.addEventListener('click', async (e) => {
    const btn = e.currentTarget;
    errEl.classList.add('hidden');
    btn.disabled = true;
    try {
      await loginPasskeyFlow();
      await onAuthenticated?.();
    } catch (err) {
      showErr(err.detail || err.message || '生物辨識解鎖失敗');
      btn.disabled = false;
    }
  });

  const pwForm = dom.authRoot.querySelector('#pw-login-form');
  dom.authRoot.querySelector('#toggle-pw-btn')?.addEventListener('click', (e) => {
    const showing = !pwForm.classList.contains('hidden');
    pwForm.classList.toggle('hidden', showing);
    e.currentTarget.textContent = showing ? '改用主密碼備援' : '隱藏密碼欄位';
    if (!showing) dom.authRoot.querySelector('#login-pw')?.focus();
  });

  pwForm?.addEventListener('submit', async (e) => {
    e.preventDefault();
    errEl.classList.add('hidden');
    const pw = dom.authRoot.querySelector('#login-pw').value;
    const btn = dom.authRoot.querySelector('#pw-login-submit');
    btn.disabled = true;
    try {
      await api.loginPassword(pw);
      await onAuthenticated?.();
    } catch (err) {
      showErr(err.detail || '主密碼不正確');
      btn.disabled = false;
    }
  });
}

export function openPasskeyPromoSheet() {
  openModal('passkey-promo', `
    <div class="sheet">
      <div class="sheet-header">
        <h2 class="sheet-title">配對成功</h2>
        <button type="button" class="icon-btn" data-close-modal aria-label="關閉">${ICONS.close}</button>
      </div>
      <div class="sheet-body" style="text-align:center">
        <p style="margin:6px 0 20px;color:var(--text-muted);font-size:14px">
          立即為此裝置啟用指紋快速解鎖 (Passkey)，之後回訪只需 1 秒一按解鎖，不需輸入主密碼。
        </p>
        <button type="button" class="btn btn-primary btn-block" id="promo-passkey-btn">
          ${ICONS.fingerprint}<span>啟用指紋快速解鎖 (Passkey)</span>
        </button>
        <button type="button" class="btn btn-ghost btn-block" data-close-modal style="margin-top:8px">稍後再設定</button>
      </div>
    </div>
  `);
  dom.modalRoot.querySelector('#promo-passkey-btn')?.addEventListener('click', async (e) => {
    const btn = e.currentTarget;
    btn.disabled = true;
    try {
      await registerPasskeyFlow(guessDeviceName());
      state.auth = await api.getAuthStatus();
      closeModal();
      toast('已啟用指紋快速解鎖');
    } catch (err) {
      toast(err.detail || err.message || '啟用失敗', true);
      btn.disabled = false;
    }
  });
}
