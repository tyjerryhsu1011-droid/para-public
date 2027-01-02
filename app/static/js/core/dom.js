// DOM 容器快取與平台偵測（原生 Android App / Share Target）

import { extractFirstUrl } from '../api.js';

export const IS_NATIVE_APP = /ParaAndroid/i.test(navigator.userAgent || '');

if (IS_NATIVE_APP) {
  document.documentElement.classList.add('is-native-app');
}

export function consumeShareTargetUrl() {
  try {
    const u = new URL(window.location.href);
    const candidate = extractFirstUrl(
      u.searchParams.get('url'),
      u.searchParams.get('text'),
      u.searchParams.get('title'),
    );
    if (u.pathname === '/share' || u.search) {
      window.history.replaceState(null, '', '/');
    }
    return candidate || '';
  } catch {
    return '';
  }
}

export const dom = {
  shield: document.getElementById('privacy-shield'),
  authRoot: document.getElementById('auth-root'),
  appRoot: document.getElementById('app-root'),
  sideRail: document.getElementById('side-rail'),
  topbar: document.getElementById('topbar'),
  content: document.getElementById('content'),
  clipBar: document.getElementById('clip-bar'),
  bottomBar: document.getElementById('bottom-bar'),
  viewerRoot: document.getElementById('viewer-root'),
  modalRoot: document.getElementById('modal-root'),
  submodalRoot: document.getElementById('submodal-root'),
  confirmRoot: document.getElementById('confirm-root'),
  toastRoot: document.getElementById('toast-root'),
};
