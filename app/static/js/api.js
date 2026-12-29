// Para API 客戶端、WebAuthn 工具與隱私輔助函式

export const UNTAGGED_ID = '__untagged__';

let _unauthorizedHandler = null;
let _suppressTimer = null;

window.__paraSuppressAutoLock = false;

export function setUnauthorizedHandler(fn) {
  _unauthorizedHandler = fn;
}

export function beginSuppressAutoLock(timeoutMs = 90000) {
  window.__paraSuppressAutoLock = true;
  if (_suppressTimer) clearTimeout(_suppressTimer);
  _suppressTimer = setTimeout(() => {
    window.__paraSuppressAutoLock = false;
    _suppressTimer = null;
  }, timeoutMs);
}

export function endSuppressAutoLock(delayMs = 800) {
  if (_suppressTimer) {
    clearTimeout(_suppressTimer);
    _suppressTimer = null;
  }
  if (delayMs > 0) {
    _suppressTimer = setTimeout(() => {
      window.__paraSuppressAutoLock = false;
      _suppressTimer = null;
    }, delayMs);
  } else {
    window.__paraSuppressAutoLock = false;
  }
}

export async function withAutoLockSuppressed(fn, timeoutMs = 90000) {
  beginSuppressAutoLock(timeoutMs);
  try {
    return await fn();
  } finally {
    endSuppressAutoLock(600);
  }
}

export function armFilePickerSuppression(inputEl) {
  beginSuppressAutoLock(120000);
  const release = () => {
    window.removeEventListener('focus', release);
    document.removeEventListener('visibilitychange', onVis);
    if (inputEl) {
      inputEl.removeEventListener('change', release);
      inputEl.removeEventListener('cancel', release);
    }
    endSuppressAutoLock(800);
  };
  const onVis = () => {
    if (document.visibilityState === 'visible') release();
  };
  window.addEventListener('focus', release, { once: true });
  document.addEventListener('visibilitychange', onVis);
  if (inputEl) {
    inputEl.addEventListener('change', release, { once: true });
    inputEl.addEventListener('cancel', release, { once: true });
  }
}

export class ApiError extends Error {
  constructor(status, detail) {
    super(detail || `請求失敗 (${status})`);
    this.name = 'ApiError';
    this.status = status;
    this.detail = detail || `請求失敗 (${status})`;
  }
}

export async function apiFetch(path, options = {}) {
  const { json, body, headers = {}, method = 'GET', skipAuthHook = false, signal } = options;
  const fetchHeaders = { ...headers };
  let fetchBody = body;

  if (json !== undefined) {
    fetchHeaders['Content-Type'] = 'application/json';
    fetchBody = JSON.stringify(json);
  }

  let res;
  try {
    res = await fetch(path, {
      method,
      headers: fetchHeaders,
      body: fetchBody,
      credentials: 'same-origin',
      cache: 'no-store',
      signal,
    });
  } catch (err) {
    if (err && err.name === 'AbortError') throw err;
    throw new ApiError(0, '無法連線至伺服器，請檢查網路或 Tailscale 連線');
  }

  let data = null;
  const ctype = res.headers.get('content-type') || '';
  if (ctype.includes('application/json')) {
    try {
      data = await res.json();
    } catch {
      data = null;
    }
  }

  if (!res.ok) {
    const detail = (data && (data.detail || data.message)) || `請求失敗 (${res.status})`;
    if (res.status === 401 && !skipAuthHook && _unauthorizedHandler) {
      _unauthorizedHandler();
    }
    throw new ApiError(res.status, detail);
  }
  return data;
}

// ── WebAuthn Base64URL <-> ArrayBuffer ─────────────────────────────

export function base64urlToBuffer(b64u) {
  const norm = String(b64u).replace(/-/g, '+').replace(/_/g, '/');
  const pad = norm.length % 4 === 0 ? '' : '='.repeat(4 - (norm.length % 4));
  const binary = atob(norm + pad);
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i += 1) {
    bytes[i] = binary.charCodeAt(i);
  }
  return bytes.buffer;
}

export function bufferToBase64url(input) {
  let bytes;
  if (input instanceof ArrayBuffer) {
    bytes = new Uint8Array(input);
  } else if (ArrayBuffer.isView(input)) {
    bytes = new Uint8Array(input.buffer, input.byteOffset, input.byteLength);
  } else {
    throw new TypeError('不支援的二進位型別');
  }
  let binary = '';
  const chunk = 0x8000;
  for (let i = 0; i < bytes.length; i += chunk) {
    binary += String.fromCharCode(...bytes.subarray(i, i + chunk));
  }
  return btoa(binary).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
}

function prepareCreationOptions(opts) {
  const pub = {
    ...opts,
    challenge: base64urlToBuffer(opts.challenge),
    user: { ...opts.user, id: base64urlToBuffer(opts.user.id) },
  };
  if (Array.isArray(opts.excludeCredentials)) {
    pub.excludeCredentials = opts.excludeCredentials.map((c) => ({ ...c, id: base64urlToBuffer(c.id) }));
  }
  return pub;
}

function prepareRequestOptions(opts) {
  const pub = { ...opts, challenge: base64urlToBuffer(opts.challenge) };
  if (Array.isArray(opts.allowCredentials)) {
    pub.allowCredentials = opts.allowCredentials.map((c) => ({ ...c, id: base64urlToBuffer(c.id) }));
  }
  return pub;
}

function serializeRegistrationCredential(cred) {
  const resp = cred.response;
  const out = {
    id: cred.id,
    rawId: bufferToBase64url(cred.rawId),
    type: cred.type,
    clientExtensionResults: typeof cred.getClientExtensionResults === 'function' ? cred.getClientExtensionResults() : {},
    response: {
      attestationObject: bufferToBase64url(resp.attestationObject),
      clientDataJSON: bufferToBase64url(resp.clientDataJSON),
    },
  };
  if (cred.authenticatorAttachment) out.authenticatorAttachment = cred.authenticatorAttachment;
  if (typeof resp.getTransports === 'function') {
    const transports = resp.getTransports();
    if (Array.isArray(transports) && transports.length > 0) out.response.transports = transports;
  }
  return out;
}

function serializeAuthenticationCredential(cred) {
  const resp = cred.response;
  const out = {
    id: cred.id,
    rawId: bufferToBase64url(cred.rawId),
    type: cred.type,
    clientExtensionResults: typeof cred.getClientExtensionResults === 'function' ? cred.getClientExtensionResults() : {},
    response: {
      authenticatorData: bufferToBase64url(resp.authenticatorData),
      clientDataJSON: bufferToBase64url(resp.clientDataJSON),
      signature: bufferToBase64url(resp.signature),
      userHandle: resp.userHandle ? bufferToBase64url(resp.userHandle) : null,
    },
  };
  if (cred.authenticatorAttachment) out.authenticatorAttachment = cred.authenticatorAttachment;
  return out;
}

export async function registerPasskeyFlow(name) {
  if (!window.PublicKeyCredential || !navigator.credentials) {
    throw new Error('此瀏覽器不支援 Passkey 生物辨識');
  }
  const { challenge_key, options } = await apiFetch('/api/auth/passkey/register/options', { method: 'POST' });
  const publicKey = prepareCreationOptions(options);

  let cred;
  try {
    cred = await withAutoLockSuppressed(() => navigator.credentials.create({ publicKey }));
  } catch (err) {
    if (err && err.name === 'NotAllowedError') throw new Error('已取消指紋／生物辨識註冊');
    if (err && err.name === 'InvalidStateError') throw new Error('此裝置已註冊過相同的 Passkey');
    throw new Error(err?.message || '無法建立 Passkey');
  }
  if (!cred) throw new Error('未取得 Passkey 憑證');

  const payload = serializeRegistrationCredential(cred);
  return apiFetch('/api/auth/passkey/register/verify', {
    method: 'POST',
    json: { challenge_key, credential: payload, name: name || guessDeviceName() },
  });
}

export async function loginPasskeyFlow() {
  if (!window.PublicKeyCredential || !navigator.credentials) {
    throw new Error('此瀏覽器不支援 Passkey 生物辨識');
  }
  const { challenge_key, options } = await apiFetch('/api/auth/passkey/login/options', {
    method: 'POST',
    skipAuthHook: true,
  });
  const publicKey = prepareRequestOptions(options);

  let cred;
  try {
    cred = await withAutoLockSuppressed(() => navigator.credentials.get({ publicKey }));
  } catch (err) {
    if (err && err.name === 'NotAllowedError') throw new Error('已取消生物辨識解鎖');
    throw new Error(err?.message || '生物辨識解鎖失敗');
  }
  if (!cred) throw new Error('未取得解鎖憑證');

  const payload = serializeAuthenticationCredential(cred);
  return apiFetch('/api/auth/passkey/login/verify', {
    method: 'POST',
    json: { challenge_key, credential: payload },
    skipAuthHook: true,
  });
}

// ── Para REST API ──────────────────────────────────────────────────

export const api = {
  getAuthStatus: () => apiFetch('/api/auth/status', { skipAuthHook: true }),
  setupPassword: (password) => apiFetch('/api/auth/setup', { method: 'POST', json: { password }, skipAuthHook: true }),
  loginPassword: (password) => apiFetch('/api/auth/login', { method: 'POST', json: { password }, skipAuthHook: true }),
  lockSession: () => apiFetch('/api/auth/lock', { method: 'POST', skipAuthHook: true }),
  changePassword: (current_password, new_password) =>
    apiFetch('/api/auth/change-password', { method: 'POST', json: { current_password, new_password } }),

  startPairing: () => apiFetch('/api/auth/pair/start', { method: 'POST' }),
  completePairing: (code, password, device_name) =>
    apiFetch('/api/auth/pair/complete', {
      method: 'POST',
      json: { code, password, device_name },
      skipAuthHook: true,
    }),
  listDevices: () => apiFetch('/api/auth/devices'),
  revokeDevice: (id) => apiFetch(`/api/auth/devices/${encodeURIComponent(id)}`, { method: 'DELETE' }),

  listPasskeys: () => apiFetch('/api/auth/passkeys'),
  deletePasskey: (id) => apiFetch(`/api/auth/passkeys/${encodeURIComponent(id)}`, { method: 'DELETE' }),

  // Tags & Tag Studio & Covers
  listTags: (refresh = false) => apiFetch(`/api/tags${refresh ? '?refresh=1' : ''}`),
  createTag: (name) => apiFetch('/api/tags', { method: 'POST', json: { name } }),
  renameTag: (id, name) => apiFetch(`/api/tags/${encodeURIComponent(id)}`, { method: 'PATCH', json: { name } }),
  updateTag: (id, patch) => apiFetch(`/api/tags/${encodeURIComponent(id)}`, { method: 'PATCH', json: patch }),
  reorderTags: (orders) => apiFetch('/api/tags/reorder', { method: 'PUT', json: { orders } }),
  mergeTags: ({ source_tag_ids, target_tag_id, append_prompt = false }) =>
    apiFetch('/api/tags/merge', { method: 'POST', json: { source_tag_ids, target_tag_id, append_prompt } }),
  clearTagAiLinks: (id) => apiFetch(`/api/tags/${encodeURIComponent(id)}/ai-tags/clear`, { method: 'POST' }),
  confirmTagAiLinks: (id) => apiFetch(`/api/tags/${encodeURIComponent(id)}/ai-tags/confirm`, { method: 'POST' }),
  clearPromptsBatch: ({ tag_ids = [], all = false, clear_profiles = true } = {}) =>
    apiFetch('/api/tags/ai-prompts/clear-batch', { method: 'POST', json: { tag_ids, all, clear_profiles } }),
  clearAllAiLinks: ({ reset_scanned = true } = {}) =>
    apiFetch('/api/ai/tags/clear-all', { method: 'POST', json: { reset_scanned } }),
  deleteTag: (id) => apiFetch(`/api/tags/${encodeURIComponent(id)}`, { method: 'DELETE' }),

  // Tag Logic Gates（有 A 就有 B / 有 B 則無 C / A 與 B 互斥）
  listLogicRules: () => apiFetch('/api/tags/logic-rules'),
  createLogicRule: (payload) => apiFetch('/api/tags/logic-rules', { method: 'POST', json: payload }),
  updateLogicRule: (id, patch) => apiFetch(`/api/tags/logic-rules/${encodeURIComponent(id)}`, { method: 'PATCH', json: patch }),
  deleteLogicRule: (id) => apiFetch(`/api/tags/logic-rules/${encodeURIComponent(id)}`, { method: 'DELETE' }),
  applyLogicRules: (dry_run = false) => apiFetch('/api/tags/logic-rules/apply', { method: 'POST', json: { dry_run } }),

  // 主頁快捷標籤集合（Saved Tag Collections）
  listCollections: () => apiFetch('/api/tags/collections'),
  createCollection: (payload) => apiFetch('/api/tags/collections', { method: 'POST', json: payload }),
  updateCollection: (id, patch) => apiFetch(`/api/tags/collections/${encodeURIComponent(id)}`, { method: 'PATCH', json: patch }),
  deleteCollection: (id) => apiFetch(`/api/tags/collections/${encodeURIComponent(id)}`, { method: 'DELETE' }),
  setCollectionCoverFromMedia: (colId, media_id, focal_x, focal_y) =>
    apiFetch(`/api/tags/collections/${encodeURIComponent(colId)}/cover/media`, {
      method: 'PUT',
      json: { media_id, focal_x, focal_y },
    }),
  setCollectionCoverFromVideo: (colId, media_id, timestamp_sec, focal_x, focal_y) =>
    apiFetch(`/api/tags/collections/${encodeURIComponent(colId)}/cover/from-video`, {
      method: 'POST',
      json: { media_id, timestamp_sec, focal_x, focal_y },
    }),
  uploadCollectionCover: (colId, file, focal_x, focal_y) => {
    const fd = new FormData();
    fd.append('file', file);
    fd.append('focal_x', String(focal_x));
    fd.append('focal_y', String(focal_y));
    return apiFetch(`/api/tags/collections/${encodeURIComponent(colId)}/cover/upload`, { method: 'POST', body: fd });
  },
  updateCollectionCoverFocal: (colId, focal_x, focal_y) =>
    apiFetch(`/api/tags/collections/${encodeURIComponent(colId)}/cover/focal`, {
      method: 'PATCH',
      json: { focal_x, focal_y },
    }),
  resetCollectionCover: (colId) => apiFetch(`/api/tags/collections/${encodeURIComponent(colId)}/cover`, { method: 'DELETE' }),

  setTagCoverFromMedia: (tagId, media_id, focal_x, focal_y) =>
    apiFetch(`/api/tags/${encodeURIComponent(tagId)}/cover/media`, {
      method: 'PUT',
      json: { media_id, focal_x, focal_y },
    }),
  setTagCoverFromVideo: (tagId, media_id, timestamp_sec, focal_x, focal_y) =>
    apiFetch(`/api/tags/${encodeURIComponent(tagId)}/cover/from-video`, {
      method: 'POST',
      json: { media_id, timestamp_sec, focal_x, focal_y },
    }),
  uploadTagCover: (tagId, file, focal_x, focal_y) => {
    const fd = new FormData();
    fd.append('file', file);
    fd.append('focal_x', String(focal_x));
    fd.append('focal_y', String(focal_y));
    return apiFetch(`/api/tags/${encodeURIComponent(tagId)}/cover/upload`, { method: 'POST', body: fd });
  },
  updateTagCoverFocal: (tagId, focal_x, focal_y) =>
    apiFetch(`/api/tags/${encodeURIComponent(tagId)}/cover/focal`, {
      method: 'PATCH',
      json: { focal_x, focal_y },
    }),
  resetTagCover: (tagId) => apiFetch(`/api/tags/${encodeURIComponent(tagId)}/cover`, { method: 'DELETE' }),

  // Media Query, Triage & Batch Tagging
  queryMedia: ({
    tagIds = [],
    untagged = false,
    match = 'all',
    sort = 'newest',
    type = 'all',
    aiFilter = 'all',
    excludeTags = [],
    seed = null,
    refresh = false,
  } = {}) => {
    const params = new URLSearchParams({
      untagged: untagged ? '1' : '0',
      match: match === 'any' ? 'any' : 'all',
      sort,
      type,
    });
    if (aiFilter && aiFilter !== 'all') params.set('ai_filter', aiFilter);
    if (!untagged && Array.isArray(tagIds) && tagIds.length > 0) params.set('tags', tagIds.join(','));
    if (Array.isArray(excludeTags) && excludeTags.length > 0) params.set('exclude_tags', excludeTags.join(','));
    if (sort === 'random' && seed !== null && seed !== undefined) params.set('seed', String(seed));
    if (refresh) params.set('refresh', '1');
    return apiFetch(`/api/media?${params.toString()}`);
  },
  setMediaTags: (media_id, tag_ids, extra = {}) =>
    apiFetch(`/api/media/${encodeURIComponent(media_id)}/tags`, { method: 'PUT', json: { tag_ids, ...extra } }),
  patchMediaTags: (media_id, patch) =>
    apiFetch(`/api/media/${encodeURIComponent(media_id)}/tags`, { method: 'PATCH', json: patch }),
  batchUpdateMediaTags: (payload) =>
    apiFetch('/api/media/tags/batch', { method: 'POST', json: payload }),
  uploadMedia: (files, tag_ids = []) => {
    const fd = new FormData();
    for (const f of files) fd.append('files', f);
    fd.append('tag_ids', JSON.stringify(tag_ids || []));
    return apiFetch('/api/media/upload', { method: 'POST', body: fd });
  },
  deleteMedia: (media_ids) => apiFetch('/api/media/delete', { method: 'POST', json: { media_ids } }),
  recordMediaView: (media_id) => apiFetch(`/api/media/${encodeURIComponent(media_id)}/view`, { method: 'POST' }),
  getMediaByIds: (media_ids) => {
    const clean = (Array.isArray(media_ids) ? media_ids : []).filter(Boolean).slice(0, 100);
    if (clean.length === 0) return Promise.resolve({ items: [] });
    return apiFetch(`/api/media/by-ids?ids=${encodeURIComponent(clean.join(','))}`);
  },

  // Downloads
  enqueueDownload: (url, tag_ids = []) =>
    apiFetch('/api/downloads', { method: 'POST', json: { url, tag_ids } }),
  listDownloads: ({ q = '', status = 'all', limit = 40, offset = 0 } = {}) => {
    const params = new URLSearchParams();
    if (q) params.set('q', q);
    if (status && status !== 'all') params.set('status', status);
    if (limit) params.set('limit', String(limit));
    if (offset) params.set('offset', String(offset));
    const qs = params.toString();
    return apiFetch(`/api/downloads${qs ? `?${qs}` : ''}`);
  },
  updateDownloadTags: (jobId, tag_ids = []) =>
    apiFetch(`/api/downloads/${encodeURIComponent(jobId)}/tags`, { method: 'PATCH', json: { tag_ids } }),
  retryDownload: (id) => apiFetch(`/api/downloads/${encodeURIComponent(id)}/retry`, { method: 'POST' }),
  clearDownloads: () => apiFetch('/api/downloads', { method: 'DELETE' }),

  // Trash
  listTrash: () => apiFetch('/api/trash'),
  restoreTrash: (trash_ids) => apiFetch('/api/trash/restore', { method: 'POST', json: { trash_ids } }),
  purgeTrash: ({ trash_ids = [], all = false } = {}) =>
    apiFetch('/api/trash/purge', { method: 'POST', json: { trash_ids, all } }),

  // AI Auto-Tagger, Rule Helpers & Text Expansion
  getAiStatus: (health = false) => apiFetch(`/api/ai/status?health=${health ? '1' : '0'}`),
  getAiPrompts: () => apiFetch('/api/ai/prompts'),
  updateAiPrompts: (prompts) => apiFetch('/api/ai/prompts', { method: 'PUT', json: { prompts } }),
  appendWritingFewShot: (sample_text) =>
    apiFetch('/api/ai/prompts/few-shot/append', { method: 'POST', json: { sample_text } }),
  clearAiCaptions: () => apiFetch('/api/ai/captions/clear', { method: 'POST' }),
  previewTaggedRescan: (payload) => apiFetch('/api/ai/tagged/preview', { method: 'POST', json: payload }),
  runAiJob: (payload) => apiFetch('/api/ai/run', { method: 'POST', json: payload }),
  cancelAiJob: () => apiFetch('/api/ai/cancel', { method: 'POST' }),
  aiTagSingleMedia: (mediaId, refreshCaption = false) =>
    apiFetch(`/api/ai/media/${encodeURIComponent(mediaId)}${refreshCaption ? '?refresh_caption=1' : ''}`, { method: 'POST' }),
  updateTagAiPrompt: (tagId, prompt) =>
    apiFetch(`/api/tags/${encodeURIComponent(tagId)}/ai-prompt`, { method: 'PUT', json: { prompt } }),
  updateTagAiProfile: (tagId, profile) =>
    apiFetch(`/api/tags/${encodeURIComponent(tagId)}/ai-profile`, { method: 'PUT', json: { profile } }),
  learnTagAiProfile: (tagId) =>
    apiFetch(`/api/tags/${encodeURIComponent(tagId)}/ai-profile/learn`, { method: 'POST' }),
  updateTagAiSamples: (tagId, pos_media_ids = [], neg_media_ids = []) =>
    apiFetch(`/api/tags/${encodeURIComponent(tagId)}/ai-samples`, {
      method: 'PUT',
      json: { pos_media_ids, neg_media_ids },
    }),
  draftTagRule: (tagId, media_ids = [], neg_media_ids = [], { signal } = {}) =>
    apiFetch(`/api/ai/tags/${encodeURIComponent(tagId)}/draft-rule`, {
      method: 'POST',
      json: { media_ids, neg_media_ids },
      signal,
    }),
  dryRunTagRule: (tagId, payload, { signal } = {}) =>
    apiFetch(`/api/ai/tags/${encodeURIComponent(tagId)}/dry-run`, { method: 'POST', json: payload, signal }),
  unloadAiModel: () => apiFetch('/api/ai/unload', { method: 'POST' }),
  listExpansions: (mediaId) => apiFetch(`/api/media/${encodeURIComponent(mediaId)}/expansions`),
  saveExpansion: (mediaId, { mode, raw_text, keywords = '' }) =>
    apiFetch(`/api/media/${encodeURIComponent(mediaId)}/expansions`, { method: 'PUT', json: { mode, raw_text, keywords } }),
  deleteExpansion: (mediaId, mode) =>
    apiFetch(`/api/media/${encodeURIComponent(mediaId)}/expansions/${encodeURIComponent(mode)}`, { method: 'DELETE' }),

  // WD-Eva02 全庫特徵萃取、統計與純程式碼秒級分類
  getWdStatus: () => apiFetch('/api/ai/wd/status'),
  startWdExtract: ({ force = false, media_ids = [], auto_apply_rules = false } = {}) =>
    apiFetch('/api/ai/wd/extract', { method: 'POST', json: { force, media_ids, auto_apply_rules } }),
  cancelWdExtract: () => apiFetch('/api/ai/wd/extract/cancel', { method: 'POST' }),
  getMediaWdTags: (mediaId) => apiFetch(`/api/ai/wd/media/${encodeURIComponent(mediaId)}`),
  getTagWdStats: (tagId, { min_score = null, limit = 160 } = {}) => {
    const params = new URLSearchParams();
    if (min_score !== null && min_score !== undefined) params.set('min_score', String(min_score));
    if (limit) params.set('limit', String(limit));
    const qs = params.toString();
    return apiFetch(`/api/ai/wd/tags/${encodeURIComponent(tagId)}/stats${qs ? `?${qs}` : ''}`);
  },
  saveTagWdRule: (tagId, rule) =>
    apiFetch(`/api/ai/wd/tags/${encodeURIComponent(tagId)}/rule`, {
      method: 'PUT',
      json: {
        must: rule.must || [],
        any: rule.any || [],
        not_tags: rule.not || rule.not_tags || [],
        min_score: Number(rule.min_score ?? 0.35),
        enabled: rule.enabled !== false,
      },
    }),
  previewTagWdRule: (tagId, rule, preview_limit = 24) =>
    apiFetch(`/api/ai/wd/tags/${encodeURIComponent(tagId)}/preview`, {
      method: 'POST',
      json: {
        must: rule.must || [],
        any: rule.any || [],
        not_tags: rule.not || rule.not_tags || [],
        min_score: Number(rule.min_score ?? 0.35),
        enabled: rule.enabled !== false,
        preview_limit,
      },
    }),
  runWdClassify: ({ tag_ids = [], media_ids = [], only_untagged = false, dry_run = false } = {}) =>
    apiFetch('/api/ai/wd/classify', {
      method: 'POST',
      json: { tag_ids, media_ids, only_untagged, dry_run },
    }),
  analyzeWdMedia: ({ media_ids = [], only_untagged = false, tag_ids = [] } = {}) =>
    apiFetch('/api/ai/wd/analyze', {
      method: 'POST',
      json: { media_ids, only_untagged, tag_ids },
    }),

  // 模型前置提示詞預設組（職業／角色＋描寫聚焦）
  listAiPresets: () => apiFetch('/api/ai/presets'),
  saveAiPreset: (payload) => apiFetch('/api/ai/presets', { method: 'POST', json: payload }),
  deleteAiPreset: (presetId) => apiFetch(`/api/ai/presets/${encodeURIComponent(presetId)}`, { method: 'DELETE' }),

  // Settings & Cookies
  getSettings: () => apiFetch('/api/settings'),
  patchSettings: (patch) => apiFetch('/api/settings', { method: 'PATCH', json: patch }),
  saveCookiesFile: (file) => {
    const fd = new FormData();
    fd.append('file', file);
    return apiFetch('/api/settings/cookies', { method: 'POST', body: fd });
  },
  saveCookiesText: (content) => apiFetch('/api/settings/cookies', { method: 'POST', json: { content } }),
  deleteCookies: () => apiFetch('/api/settings/cookies', { method: 'DELETE' }),
};

// ── 通用輔助函式 ───────────────────────────────────────────────────

export function escapeHtml(str) {
  return String(str ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

export function formatDuration(seconds) {
  const n = Number(seconds);
  if (!Number.isFinite(n) || n < 0) return '';
  const total = Math.floor(n);
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  if (h > 0) return `${h}:${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`;
  return `${m}:${String(s).padStart(2, '0')}`;
}

export function formatScrubTime(seconds) {
  const n = Number(seconds);
  if (!Number.isFinite(n) || n < 0) return '0:00.0';
  const m = Math.floor(n / 60);
  const rem = (n % 60).toFixed(1).padStart(4, '0');
  return `${m}:${rem}`;
}

export function formatTimeShort(tsSeconds) {
  if (!tsSeconds) return '—';
  const d = new Date(Number(tsSeconds) * 1000);
  if (Number.isNaN(d.getTime())) return '—';
  const mm = String(d.getMonth() + 1).padStart(2, '0');
  const dd = String(d.getDate()).padStart(2, '0');
  const hh = String(d.getHours()).padStart(2, '0');
  const mi = String(d.getMinutes()).padStart(2, '0');
  return `${mm}/${dd} ${hh}:${mi}`;
}

export function extractFirstUrl(...inputs) {
  for (const raw of inputs) {
    if (!raw) continue;
    const match = String(raw).match(/https?:\/\/[^\s<>"'`]+/i);
    if (match) return match[0].replace(/[),.;!?]+$/, '');
  }
  return '';
}

export function guessDeviceName() {
  const ua = navigator.userAgent || '';
  if (/Pixel\s+\d+[a-z\s]*/i.test(ua)) return ua.match(/Pixel\s+\d+(?:\s*(?:Pro|a|XL))?/i)[0].trim();
  if (/Android/i.test(ua)) return 'Android 手機';
  if (/iPhone/i.test(ua)) return 'iPhone';
  if (/iPad/i.test(ua)) return 'iPad';
  if (/Windows/i.test(ua)) return 'Windows 電腦';
  if (/Macintosh/i.test(ua)) return 'Mac 電腦';
  return '我的裝置';
}

export function maskMediaSession() {
  if (!('mediaSession' in navigator) || typeof window.MediaMetadata === 'undefined') return;
  try {
    navigator.mediaSession.metadata = new MediaMetadata({
      title: 'Para',
      artist: '',
      album: '',
      artwork: [
        { src: '/icons/icon-192.png', sizes: '192x192', type: 'image/png' },
        { src: '/icons/icon-512.png', sizes: '512x512', type: 'image/png' },
      ],
    });
  } catch {
    // 忽略不支援的環境
  }
}
