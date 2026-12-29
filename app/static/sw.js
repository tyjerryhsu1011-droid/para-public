// 零快取 Service Worker：僅支援 PWA 安裝與 Android Share Target，嚴禁快取任何媒體或 API 回應

self.addEventListener('install', () => {
  self.skipWaiting();
});

self.addEventListener('activate', (event) => {
  event.waitUntil((async () => {
    // 主動清掉任何殘留快取，避免私密縮圖或 API 內容落盤
    const keys = await caches.keys();
    await Promise.all(keys.map((k) => caches.delete(k)));
    await self.clients.claim();
  })());
});

self.addEventListener('fetch', (event) => {
  // 僅攔截頁面導覽以滿足 PWA 安裝與 Share Target 規範；API 與影片 Range 串流完全交由瀏覽器原生直通
  if (event.request.mode === 'navigate') {
    event.respondWith(fetch(event.request));
  }
});
