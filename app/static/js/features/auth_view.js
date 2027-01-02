// 認證畫面（初始化 / 手機配對 / 主密碼解鎖）

import { api, escapeHtml, guessDeviceName } from '../api.js';
import { dom } from '../core/dom.js';
import { state } from '../core/store.js';

export function renderAuthScreen({ onAuthenticated, onRetry }) {
  dom.appRoot.classList.add('hidden');
  dom.authRoot.classList.remove('hidden');
  const a = state.auth;

  if (!a.initialized && a.is_local) {
    dom.authRoot.innerHTML = `
      <section class="auth-card">
        <img class="auth-logo" src="/icons/icon-192.png" alt="">
        <h1 class="auth-title">建立 Para 主密碼</h1>
        <p class="auth-sub">首次啟用請設定主密碼（至少 8 個字元）</p>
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
        await onAuthenticated?.();
      } catch (err) {
        errEl.textContent = err.detail || '配對失敗';
        errEl.classList.remove('hidden');
        btn.disabled = false;
      }
    });
    return;
  }

  dom.authRoot.innerHTML = `
    <section class="auth-card">
      <img class="auth-logo" src="/icons/icon-192.png" alt="">
      <h1 class="auth-title">Para</h1>
      <p class="auth-sub">請輸入主密碼解鎖</p>
      <div class="auth-form">
        <div id="auth-err" class="form-error hidden"></div>
        <form id="pw-login-form">
          <div class="field">
            <input id="login-pw" class="input" type="password" autocomplete="current-password" required placeholder="主密碼">
          </div>
          <button type="submit" class="btn btn-primary btn-block" id="pw-login-submit">解鎖</button>
        </form>
      </div>
    </section>
  `;

  const errEl = dom.authRoot.querySelector('#auth-err');
  const showErr = (msg) => { errEl.textContent = msg; errEl.classList.remove('hidden'); };

  dom.authRoot.querySelector('#pw-login-form')?.addEventListener('submit', async (e) => {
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
