// 共用 AI SSE 串流讀取與背景續跑接回核心（收斂 ai_chat / expand_sheet 重複實作，支援關螢幕斷線後自動無縫接回）

/**
 * 消費任意 Para SSE 串流端點（支援 POST 啟動新任務與 GET 接回既有 job_id）。
 * @param {string} url
 * @param {object} opts
 * @param {'POST'|'GET'} [opts.method='POST']
 * @param {object|null} [opts.body=null]
 * @param {AbortSignal|null} [opts.signal=null]
 * @param {(ev: object) => void} [opts.onEvent]
 * @param {() => void} [opts.onUnauthorized]
 * @returns {Promise<{ jobId: string | null, unauthorized: boolean, completed: boolean }>}
 */
export async function consumeAiSseStream(
  url,
  {
    method = 'POST',
    body = null,
    signal = null,
    onEvent = null,
    onUnauthorized = null,
  } = {},
) {
  const fetchOpts = {
    method,
    credentials: 'same-origin',
    cache: 'no-store',
    signal: signal || undefined,
  };
  if (method !== 'GET' && body !== null && body !== undefined) {
    fetchOpts.headers = { 'Content-Type': 'application/json' };
    fetchOpts.body = JSON.stringify(body);
  }

  const res = await fetch(url, fetchOpts);
  if (!res.ok) {
    let detail = `請求失敗 (${res.status})`;
    try {
      const j = await res.json();
      if (j?.detail) detail = j.detail;
    } catch { /* 忽略非 JSON 回應 */ }
    if (res.status === 401) {
      onUnauthorized?.();
      return { jobId: null, unauthorized: true, completed: false };
    }
    throw new Error(detail);
  }
  if (!res.body) throw new Error('瀏覽器不支援串流讀取');

  const reader = res.body.getReader();
  const decoder = new TextDecoder('utf-8');
  let buffer = '';
  let jobId = null;
  let completed = false;

  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    const frames = buffer.split('\n\n');
    buffer = frames.pop() || '';
    for (const frame of frames) {
      const line = frame.split('\n').find((l) => l.startsWith('data:'));
      if (!line) continue;
      let ev;
      try {
        ev = JSON.parse(line.slice(5).trim());
      } catch {
        continue;
      }
      if (ev.type === 'job' && ev.job_id) {
        jobId = String(ev.job_id);
      }
      if (ev.type === 'done') {
        completed = true;
      }
      onEvent?.(ev);
      if (ev.type === 'error') {
        throw new Error(ev.detail || 'AI 執行失敗');
      }
    }
  }
  return { jobId, unauthorized: false, completed };
}

/**
 * 取消後端指定串流任務（立即中止 PC 端 Ollama GPU 推論）。
 */
export async function cancelServerStreamJob(jobId) {
  if (!jobId) return;
  try {
    await fetch(`/api/ai/stream-jobs/${encodeURIComponent(jobId)}/cancel`, {
      method: 'POST',
      credentials: 'same-origin',
      cache: 'no-store',
    });
  } catch { /* 靜默 */ }
}

/**
 * 查詢 PC 端目前仍在執行或剛完成的純記憶體串流任務清單，供解鎖／切回頁面後自動接回。
 */
export async function fetchServerStreamJobs(scopeKey = '') {
  try {
    const qs = scopeKey ? `?scope_key=${encodeURIComponent(scopeKey)}` : '';
    const res = await fetch(`/api/ai/stream-jobs${qs}`, {
      credentials: 'same-origin',
      cache: 'no-store',
    });
    if (!res.ok) return [];
    const data = await res.json();
    return Array.isArray(data?.jobs) ? data.jobs : [];
  } catch {
    return [];
  }
}

export async function clearServerStreamJobs({ scopeKey = '', kinds = [] } = {}) {
  try {
    const params = new URLSearchParams();
    if (scopeKey) params.set('scope_key', scopeKey);
    if (Array.isArray(kinds) && kinds.length > 0) params.set('kind', kinds.join(','));
    const qs = params.toString() ? `?${params.toString()}` : '';
    await fetch(`/api/ai/stream-jobs${qs}`, {
      method: 'DELETE',
      credentials: 'same-origin',
      cache: 'no-store',
      keepalive: true,
    });
  } catch { /* 靜默 */ }
}
