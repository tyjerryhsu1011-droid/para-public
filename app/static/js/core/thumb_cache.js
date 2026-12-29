// 純記憶體縮圖快取管線：1,500 張 RAM LRU + 視口優先 LIFO + 單 RTT 批次二進位打包 + 霧化／清晰即時切換

import { state } from './store.js';

const MAX_THUMB_CACHE = 1500;
const MAX_SINGLE_CONCURRENCY = window.location.protocol === 'https:' ? 8 : 6;
const BATCH_MAX_SIZE = 20;
const BATCH_DEBOUNCE_MS = 22;

const thumbBlobCache = new Map(); // resolvedUrl -> objectUrl
const thumbInFlight = new Map(); // resolvedUrl -> Promise<string|null>
const activeFetches = new Set(); // AbortController
const singleQueue = []; // { img, url, gen } (LIFO pop!)
const batchPending = new Map(); // mediaId -> { url, imgs: Set<HTMLImageElement>, gen }

let activeSingleCount = 0;
let batchTimer = null;
let thumbImgObserver = null;
let renderGen = 0;
let onUnauthorizedCb = null;

export function setThumbUnauthorizedHandler(fn) {
  onUnauthorizedCb = fn;
}

export function getRenderGen() {
  return renderGen;
}

export function bumpRenderGen() {
  renderGen += 1;
  return renderGen;
}

export function resolvePreviewUrl(rawUrl) {
  if (!rawUrl) return '';
  if (rawUrl.startsWith('blob:') || rawUrl.startsWith('data:')) return rawUrl;
  const isMediaThumb = /^\/api\/media\/[^/]+\/thumb/.test(rawUrl);
  const isTagCover = /^\/api\/tags\/(?:collections\/)?[^/]+\/cover/.test(rawUrl);
  if (!isMediaThumb && !isTagCover) return rawUrl;

  const mode = state.thumbPreviewMode === 'clear' ? 'clear' : 'blur';
  const level = state.thumbBlurLevel || 'medium';
  const sep = rawUrl.includes('?') ? '&' : '?';
  if (mode === 'blur') {
    return `${rawUrl}${sep}mode=blur&blur_level=${encodeURIComponent(level)}`;
  }
  return `${rawUrl}${sep}mode=clear`;
}

function extractMediaIdFromThumbUrl(rawUrl) {
  const m = String(rawUrl || '').match(/^\/api\/media\/([^/?]+)\/thumb/);
  return m ? decodeURIComponent(m[1]) : null;
}

export function getCachedThumbUrl(rawUrl) {
  const key = resolvePreviewUrl(rawUrl);
  const hit = thumbBlobCache.get(key);
  if (!hit) return null;
  thumbBlobCache.delete(key);
  thumbBlobCache.set(key, hit);
  return hit;
}

function storeThumbBlob(resolvedUrl, blob) {
  const old = thumbBlobCache.get(resolvedUrl);
  if (old) {
    thumbBlobCache.delete(resolvedUrl);
    thumbBlobCache.set(resolvedUrl, old);
    return old;
  }
  const objUrl = URL.createObjectURL(blob);
  thumbBlobCache.set(resolvedUrl, objUrl);
  while (thumbBlobCache.size > MAX_THUMB_CACHE) {
    const oldestKey = thumbBlobCache.keys().next().value;
    const oldestVal = thumbBlobCache.get(oldestKey);
    thumbBlobCache.delete(oldestKey);
    if (oldestVal) {
      try { URL.revokeObjectURL(oldestVal); } catch { /* 忽略 */ }
    }
    // 若被淘汰的圖仍在畫面上，清除標記並重新納入觀察防回捲空白
    document.querySelectorAll('img[data-private="1"]').forEach((img) => {
      if (img.dataset.loadedResolved === oldestKey) {
        delete img.dataset.loadedSrc;
        delete img.dataset.loadedResolved;
        if (thumbImgObserver && img.isConnected) thumbImgObserver.observe(img);
      }
    });
  }
  return objUrl;
}

export function invalidateThumbUrl(rawUrl) {
  if (!rawUrl) return;
  for (const key of [...thumbBlobCache.keys()]) {
    if (key === rawUrl || key.startsWith(`${rawUrl}?`) || key.startsWith(`${rawUrl}&`)) {
      const val = thumbBlobCache.get(key);
      thumbBlobCache.delete(key);
      if (val) {
        try { URL.revokeObjectURL(val); } catch { /* 忽略 */ }
      }
    }
  }
}

export function invalidateMediaThumbs(mediaIds) {
  for (const id of mediaIds || []) {
    invalidateThumbUrl(`/api/media/${encodeURIComponent(id)}/thumb`);
  }
}

export function abortPendingThumbRequests() {
  singleQueue.length = 0;
  batchPending.clear();
  if (batchTimer) {
    clearTimeout(batchTimer);
    batchTimer = null;
  }
  for (const ctrl of activeFetches) {
    try { ctrl.abort(); } catch { /* 忽略 */ }
  }
  activeFetches.clear();
  thumbInFlight.clear();
}

export function purgeThumbBlobCache() {
  abortPendingThumbRequests();
  for (const objUrl of thumbBlobCache.values()) {
    try { URL.revokeObjectURL(objUrl); } catch { /* 忽略 */ }
  }
  thumbBlobCache.clear();
}

export function resetViewMediaPipeline() {
  renderGen += 1;
  abortPendingThumbRequests();
  if (thumbImgObserver) {
    thumbImgObserver.disconnect();
    thumbImgObserver = null;
  }
  return renderGen;
}

function applyThumbToImg(img, rawUrl, resolvedUrl, objUrl, gen) {
  if (!img || !img.isConnected) return;
  if (gen !== undefined && gen !== renderGen) return;
  img.src = objUrl;
  img.dataset.loadedSrc = rawUrl;
  img.dataset.loadedResolved = resolvedUrl;
}

export async function fetchPrivateThumb(rawUrl, { forceClear = false } = {}) {
  if (!rawUrl) return null;
  if (rawUrl.startsWith('blob:') || rawUrl.startsWith('data:')) return rawUrl;
  const resolvedUrl = forceClear
    ? `${rawUrl}${rawUrl.includes('?') ? '&' : '?'}mode=clear`
    : resolvePreviewUrl(rawUrl);

  const hit = thumbBlobCache.get(resolvedUrl);
  if (hit) {
    thumbBlobCache.delete(resolvedUrl);
    thumbBlobCache.set(resolvedUrl, hit);
    return hit;
  }
  if (thumbInFlight.has(resolvedUrl)) return thumbInFlight.get(resolvedUrl);

  const ctrl = new AbortController();
  activeFetches.add(ctrl);
  const p = (async () => {
    try {
      const res = await fetch(resolvedUrl, {
        credentials: 'same-origin',
        cache: 'no-store',
        signal: ctrl.signal,
      });
      if (res.status === 401) {
        onUnauthorizedCb?.();
        return null;
      }
      if (!res.ok) return null;
      const blob = await res.blob();
      if (!blob || blob.size === 0) return null;
      return storeThumbBlob(resolvedUrl, blob);
    } catch {
      return null;
    } finally {
      activeFetches.delete(ctrl);
      thumbInFlight.delete(resolvedUrl);
    }
  })();

  thumbInFlight.set(resolvedUrl, p);
  return p;
}

// ── 單 RTT 批次二進位縮圖解包（專供 /api/media/{id}/thumb 瀑布流秒載）──
function scheduleBatchFlush() {
  if (batchTimer) return;
  batchTimer = setTimeout(flushBatchQueue, BATCH_DEBOUNCE_MS);
}

async function flushBatchQueue() {
  batchTimer = null;
  if (batchPending.size === 0) return;

  // 採視口優先（後進先出：從最新的項目抓，最多 20 張一包）
  const entries = [...batchPending.entries()];
  const take = entries.slice(-BATCH_MAX_SIZE).reverse();
  const batchIds = [];
  const batchMap = new Map();
  const batchGen = renderGen;

  for (const [mid, rec] of take) {
    batchPending.delete(mid);
    const liveImgs = [...rec.imgs].filter((im) => im.isConnected);
    if (liveImgs.length === 0) continue;
    batchIds.push(mid);
    batchMap.set(mid, { rawUrl: rec.rawUrl, resolvedUrl: rec.resolvedUrl, imgs: liveImgs });
  }

  if (batchPending.size > 0) scheduleBatchFlush();
  if (batchIds.length === 0) return;

  const ctrl = new AbortController();
  activeFetches.add(ctrl);
  const mode = state.thumbPreviewMode === 'clear' ? 'clear' : 'blur';
  const blurLevel = state.thumbBlurLevel || 'medium';

  try {
    const res = await fetch('/api/media/thumbs/batch', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ media_ids: batchIds, mode, blur_level: blurLevel }),
      credentials: 'same-origin',
      cache: 'no-store',
      signal: ctrl.signal,
    });
    if (res.status === 401) {
      onUnauthorizedCb?.();
      return;
    }
    if (!res.ok) return;
    const ab = await res.arrayBuffer();
    const view = new DataView(ab);
    const u8 = new Uint8Array(ab);
    const dec = new TextDecoder('utf-8');
    let off = 0;

    while (off + 8 <= u8.byteLength) {
      const idLen = view.getUint32(off, false);
      off += 4;
      if (off + idLen + 4 > u8.byteLength) break;
      const mid = dec.decode(u8.subarray(off, off + idLen));
      off += idLen;
      const imgLen = view.getUint32(off, false);
      off += 4;
      if (off + imgLen > u8.byteLength) break;
      const slice = u8.slice(off, off + imgLen);
      off += imgLen;

      const rec = batchMap.get(mid);
      if (!rec) continue;
      const blob = new Blob([slice], { type: 'image/webp' });
      const objUrl = storeThumbBlob(rec.resolvedUrl, blob);
      for (const img of rec.imgs) {
        applyThumbToImg(img, rec.rawUrl, rec.resolvedUrl, objUrl, batchGen);
      }
    }
  } catch {
    // 靜默忽略中止或暫時斷線
  } finally {
    activeFetches.delete(ctrl);
  }
}

// ── 單檔 LIFO 隊列（封面與回收區使用）──
function pumpSingleQueue() {
  while (activeSingleCount < MAX_SINGLE_CONCURRENCY && singleQueue.length > 0) {
    const job = singleQueue.pop(); // LIFO：最新進入視口優先！
    if (!job || job.gen !== renderGen || !job.img.isConnected) continue;
    const resolved = resolvePreviewUrl(job.rawUrl);
    if (job.img.dataset.loadedResolved === resolved) continue;

    const cached = thumbBlobCache.get(resolved);
    if (cached) {
      applyThumbToImg(job.img, job.rawUrl, resolved, cached, job.gen);
      continue;
    }

    activeSingleCount += 1;
    fetchPrivateThumb(job.rawUrl)
      .then((objUrl) => {
        if (objUrl) applyThumbToImg(job.img, job.rawUrl, resolved, objUrl, job.gen);
      })
      .finally(() => {
        activeSingleCount -= 1;
        pumpSingleQueue();
      });
  }
}

function enqueueThumbImg(img, gen) {
  const rawUrl = img.dataset.src;
  if (!rawUrl || !img.isConnected) return;
  const resolvedUrl = resolvePreviewUrl(rawUrl);
  if (img.dataset.loadedResolved === resolvedUrl) return;

  const cached = thumbBlobCache.get(resolvedUrl);
  if (cached) {
    applyThumbToImg(img, rawUrl, resolvedUrl, cached, gen);
    return;
  }

  const mediaId = extractMediaIdFromThumbUrl(rawUrl);
  if (mediaId) {
    let rec = batchPending.get(mediaId);
    if (!rec) {
      rec = { rawUrl, resolvedUrl, imgs: new Set() };
      batchPending.set(mediaId, rec);
    }
    rec.imgs.add(img);
    scheduleBatchFlush();
    return;
  }

  if (img.dataset.queuedGen === `${gen}:${resolvedUrl}`) return;
  img.dataset.queuedGen = `${gen}:${resolvedUrl}`;
  singleQueue.push({ img, rawUrl, gen });
  pumpSingleQueue();
}

export function ensureThumbPipeline() {
  if (thumbImgObserver) return;
  thumbImgObserver = new IntersectionObserver(
    (entries) => {
      for (const entry of entries) {
        if (!entry.isIntersecting) continue;
        const img = entry.target;
        thumbImgObserver?.unobserve(img);
        enqueueThumbImg(img, renderGen);
      }
    },
    { rootMargin: '280px 0px', threshold: 0.01 },
  );
}

export function observeThumbImages(rootEl, gen = renderGen) {
  if (!rootEl) return;
  ensureThumbPipeline();
  rootEl.querySelectorAll('img[data-private="1"][data-src]').forEach((img) => {
    const rawUrl = img.dataset.src;
    if (!rawUrl) return;
    const resolvedUrl = resolvePreviewUrl(rawUrl);
    if (img.dataset.loadedResolved === resolvedUrl) return;
    const cached = thumbBlobCache.get(resolvedUrl);
    if (cached) {
      applyThumbToImg(img, rawUrl, resolvedUrl, cached, gen);
    } else {
      thumbImgObserver.observe(img);
    }
  });
}

export function refreshAllVisibleThumbsForModeChange() {
  abortPendingThumbRequests();
  renderGen += 1;
  if (thumbImgObserver) {
    thumbImgObserver.disconnect();
    thumbImgObserver = null;
  }
  document.querySelectorAll('img[data-private="1"][data-src]').forEach((img) => {
    delete img.dataset.loadedSrc;
    delete img.dataset.loadedResolved;
    delete img.dataset.queuedGen;
  });
  observeThumbImages(document, renderGen);
}
