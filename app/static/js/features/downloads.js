// 下載佇列輪詢、抽屜、任務補標籤與剪貼簿快速投放浮動條

import { api, escapeHtml, extractFirstUrl, formatTimeShort } from '../api.js';
import { dom } from '../core/dom.js';
import { closeSubmodal, confirmDanger, openModal, openSubmodal } from '../core/modal_manager.js';
import { events, state } from '../core/store.js';
import { icon, ICONS } from '../ui/icons.js';
import { mountTagChipPicker } from '../ui/tag_chip_picker.js';
import { toast } from '../ui/toast.js';
import { openDuplicatesSubmodal } from './duplicates_sheet.js';

let downloadPollTimer = null;
let lastCompletedJobsKey = '';

// 下載抽屜專屬查詢與展開狀態（支援關鍵字篩選與分頁載入更多）
const dlView = {
  q: '',
  status: 'all',
  limit: 40,
  items: [],
  total: 0,
  hasMore: false,
  loading: false,
  expandedIds: new Set(),
  onOpenMedia: null,
  reqSeq: 0,
};

function safeExternalHref(rawUrl) {
  try {
    const u = new URL(String(rawUrl || ''));
    if (u.protocol === 'http:' || u.protocol === 'https:') return u.href;
  } catch { /* 忽略 */ }
  return '';
}

async function copyText(text, okMsg = '已複製連結') {
  try {
    await navigator.clipboard.writeText(text);
    toast(okMsg);
  } catch {
    toast('瀏覽器不支援自動複製，請直接長按選取網址', true);
  }
}

export function stopDownloadPolling() {
  if (downloadPollTimer) {
    clearInterval(downloadPollTimer);
    downloadPollTimer = null;
  }
}

export function getDownloadBadgeHtml() {
  const activeCount = state.jobs.filter((j) => j.status === 'queued' || j.status === 'downloading').length;
  const errorCount = state.jobs.filter((j) => j.status === 'error').length;
  if (activeCount > 0) return `<span class="queue-badge pulse">${activeCount}</span>`;
  if (errorCount > 0) return `<span class="queue-badge has-error">!</span>`;
  return '';
}

export function updateDownloadBadges() {
  const html = getDownloadBadgeHtml();
  for (const root of [dom.sideRail, dom.topbar, dom.bottomBar]) {
    root?.querySelectorAll('[data-dl-badge-slot]').forEach((slot) => {
      slot.innerHTML = html;
    });
  }
}

export async function syncDownloadStatusQuietly(forcePoll = false) {
  if (!state.auth.authenticated) return;
  try {
    const res = await api.listDownloads();
    state.jobs = res.jobs || [];
  } catch {
    return;
  }

  const doneKey = state.jobs
    .filter((j) => j.status === 'done')
    .map((j) => `${j.id}:${j.saved_count}`)
    .join(',');
  const hadNewDone = Boolean(lastCompletedJobsKey && doneKey !== lastCompletedJobsKey);
  lastCompletedJobsKey = doneKey;

  updateDownloadBadges();
  if (state.downloadsOpen && !dlView.q && dlView.status === 'all' && dlView.items.length <= dlView.limit) {
    dlView.items = [...state.jobs];
    dlView.total = Number(res.total ?? state.jobs.length);
    dlView.hasMore = Boolean(res.has_more);
    renderDownloadsList();
  }
  if (hadNewDone) events.emit('media:changed');

  const hasActive = state.jobs.some((j) => j.status === 'queued' || j.status === 'downloading');
  if ((hasActive || state.downloadsOpen || forcePoll) && !downloadPollTimer) {
    downloadPollTimer = setInterval(() => syncDownloadStatusQuietly(false), 2500);
  } else if (!hasActive && !state.downloadsOpen && downloadPollTimer) {
    stopDownloadPolling();
  }
}

async function loadDownloadsPage({ append = false } = {}) {
  const seq = ++dlView.reqSeq;
  dlView.loading = true;
  if (!append) renderDownloadsList();
  try {
    const offset = append ? dlView.items.length : 0;
    const res = await api.listDownloads({
      q: dlView.q,
      status: dlView.status,
      limit: dlView.limit,
      offset,
    });
    if (seq !== dlView.reqSeq || !state.downloadsOpen) return;
    const nextJobs = res.jobs || [];
    dlView.items = append ? [...dlView.items, ...nextJobs] : nextJobs;
    dlView.total = Number(res.total ?? dlView.items.length);
    dlView.hasMore = Boolean(res.has_more);
    if (!dlView.q && dlView.status === 'all' && !append) {
      state.jobs = nextJobs;
      updateDownloadBadges();
    }
  } catch (err) {
    if (seq !== dlView.reqSeq) return;
    toast(err.detail || '無法載入下載紀錄', true);
  } finally {
    if (seq === dlView.reqSeq) {
      dlView.loading = false;
      if (state.downloadsOpen) renderDownloadsList();
    }
  }
}

export function openDownloadsSheet({ onOpenMedia = null } = {}) {
  state.downloadsOpen = true;
  dlView.q = '';
  dlView.status = 'all';
  dlView.items = [...state.jobs];
  dlView.total = state.jobs.length;
  dlView.hasMore = false;
  dlView.expandedIds.clear();
  dlView.onOpenMedia = onOpenMedia;

  openModal('downloads', `
    <div class="sheet dl-sheet">
      <div class="sheet-header">
        <div style="min-width:0">
          <h2 class="sheet-title">下載紀錄</h2>
          <div class="ts-subtitle" id="dl-count-sub">點項目可展開完整連結、複製或直接看圖</div>
        </div>
        <div style="display:flex;align-items:center;gap:4px;flex-shrink:0">
          <button type="button" class="btn btn-secondary btn-sm" id="dl-open-dedup-btn">查重</button>
          <button type="button" class="btn btn-ghost btn-sm" id="dl-clear-btn">清除紀錄</button>
          <button type="button" class="icon-btn" data-close-modal aria-label="關閉">${ICONS.close}</button>
        </div>
      </div>

      <div class="dl-toolbar">
        <div class="dl-search-row">
          <input id="dl-search-input" class="input dl-search-input" type="search" maxlength="160" placeholder="搜尋網址、網域、作品 ID 或標籤…">
          <button type="button" class="btn btn-ghost btn-sm hidden" id="dl-search-clear">清除</button>
        </div>
        <div class="seg-group dl-status-tabs" role="tablist" aria-label="下載狀態篩選">
          <button type="button" class="seg-btn active" data-dl-status="all">全部</button>
          <button type="button" class="seg-btn" data-dl-status="active">進行中</button>
          <button type="button" class="seg-btn" data-dl-status="done">已完成</button>
          <button type="button" class="seg-btn" data-dl-status="error">失敗</button>
        </div>
      </div>

      <div class="sheet-body dl-list-body" id="dl-list-body">
        <div class="form-hint" style="text-align:center;padding:24px 0">載入中…</div>
      </div>
    </div>
  `, () => {
    state.downloadsOpen = false;
    dlView.onOpenMedia = null;
    const hasActive = state.jobs.some((j) => j.status === 'queued' || j.status === 'downloading');
    if (!hasActive) stopDownloadPolling();
  });

  const searchInput = dom.modalRoot.querySelector('#dl-search-input');
  const clearSearchBtn = dom.modalRoot.querySelector('#dl-search-clear');
  let searchTimer = null;

  const triggerSearch = () => {
    dlView.q = (searchInput?.value || '').trim();
    clearSearchBtn?.classList.toggle('hidden', !dlView.q);
    loadDownloadsPage({ append: false });
  };

  searchInput?.addEventListener('input', () => {
    clearSearchBtn?.classList.toggle('hidden', !(searchInput.value || '').trim());
    if (searchTimer) clearTimeout(searchTimer);
    searchTimer = setTimeout(triggerSearch, 220);
  });

  clearSearchBtn?.addEventListener('click', () => {
    if (searchInput) searchInput.value = '';
    if (searchTimer) clearTimeout(searchTimer);
    triggerSearch();
  });

  dom.modalRoot.querySelectorAll('[data-dl-status]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const next = btn.dataset.dlStatus || 'all';
      if (dlView.status === next) return;
      dlView.status = next;
      dom.modalRoot.querySelectorAll('[data-dl-status]').forEach((b) => {
        b.classList.toggle('active', b.dataset.dlStatus === dlView.status);
      });
      loadDownloadsPage({ append: false });
    });
  });

  dom.modalRoot.querySelector('#dl-open-dedup-btn')?.addEventListener('click', () => {
    openDuplicatesSubmodal({ useSubmodal: true, onOpenMedia: dlView.onOpenMedia });
  });

  dom.modalRoot.querySelector('#dl-clear-btn').addEventListener('click', async () => {
    const ok = await confirmDanger({
      title: '清除已完成與失敗的下載紀錄？',
      message: '僅清除下載清單歷史；已入庫的圖片與圖片上保存的「來源網址」都會完整保留。',
      confirmText: '確認清除',
    });
    if (!ok) return;
    try {
      await api.clearDownloads();
      dlView.expandedIds.clear();
      await loadDownloadsPage({ append: false });
      toast('已清除已完成與失敗紀錄');
    } catch (err) {
      toast(err.detail || '清除失敗', true);
    }
  });

  loadDownloadsPage({ append: false });
  syncDownloadStatusQuietly(true);
}

function openJobTagsSubmodal(job) {
  const selectedIds = new Set(job.target_tag_ids || []);
  openSubmodal(`
    <div class="sheet">
      <div class="sheet-header">
        <h2 class="sheet-title">設定下載目標標籤</h2>
        <button type="button" class="icon-btn" data-close-submodal aria-label="關閉">${ICONS.close}</button>
      </div>
      <div class="sheet-body">
        <div class="form-hint" style="margin:0 0 12px;word-break:break-all">${escapeHtml(job.url_host || job.url)}</div>
        <div id="jt-picker-host"></div>
        <div id="jt-hint" class="form-hint" style="margin-top:8px"></div>
      </div>
      <div class="sheet-footer">
        <button type="button" class="btn btn-secondary" data-close-submodal>取消</button>
        <button type="button" class="btn btn-primary" id="jt-save-btn" style="flex:1">儲存標籤</button>
      </div>
    </div>
  `);

  const hintEl = dom.submodalRoot.querySelector('#jt-hint');
  const updateHint = () => {
    hintEl.textContent = selectedIds.size === 0 ? '未勾選標籤將歸入「未加標籤」' : `已勾選 ${selectedIds.size} 個標籤`;
  };
  mountTagChipPicker({
    container: dom.submodalRoot.querySelector('#jt-picker-host'),
    selectedIds,
    onChange: updateHint,
  });
  updateHint();

  const saveBtn = dom.submodalRoot.querySelector('#jt-save-btn');
  saveBtn.addEventListener('click', async () => {
    saveBtn.disabled = true;
    saveBtn.textContent = '儲存中…';
    try {
      await api.updateDownloadTags(job.id, [...selectedIds]);
      closeSubmodal();
      toast('已更新下載目標標籤');
      loadDownloadsPage({ append: false });
      syncDownloadStatusQuietly(false);
    } catch (err) {
      toast(err.detail || '更新標籤失敗', true);
      saveBtn.disabled = false;
      saveBtn.textContent = '儲存標籤';
    }
  });
}

function renderDownloadsList() {
  const host = dom.modalRoot.querySelector('#dl-list-body');
  if (!host) return;
  const subEl = dom.modalRoot.querySelector('#dl-count-sub');
  if (subEl) {
    subEl.textContent = dlView.total > 0
      ? `共 ${dlView.total} 筆紀錄（顯示 ${dlView.items.length} 筆）· 點項目展開完整連結`
      : '點項目可展開完整連結、複製或直接看圖';
  }

  if (dlView.loading && dlView.items.length === 0) {
    host.innerHTML = `<div class="form-hint" style="text-align:center;padding:28px 0">載入中…</div>`;
    return;
  }

  if (dlView.items.length === 0) {
    const emptyMsg = dlView.q || dlView.status !== 'all'
      ? '找不到符合篩選條件的下載紀錄'
      : '目前沒有下載紀錄';
    host.innerHTML = `<div class="form-hint" style="text-align:center;padding:28px 0">${escapeHtml(emptyMsg)}</div>`;
    return;
  }

  const statusMeta = (job) => {
    if (job.status === 'queued') return { cls: 'status-queued', label: '排隊中' };
    if (job.status === 'downloading') return { cls: 'status-running', label: '下載中' };
    if (job.status === 'done') {
      const saved = Number(job.saved_count || 0);
      const dup = Number(job.skipped_duplicates || 0);
      if (saved === 0 && dup > 0) return { cls: 'status-done', label: `重複略過 ${dup} 項` };
      if (dup > 0) return { cls: 'status-done', label: `完成 ${saved} · 略過重複 ${dup}` };
      return { cls: 'status-done', label: `完成 ${saved} 項` };
    }
    return { cls: 'status-failed', label: '失敗' };
  };

  const rowsHtml = dlView.items.map((job) => {
    const st = statusMeta(job);
    const targetLabel = job.target_label
      || (Array.isArray(job.target_tag_names) && job.target_tag_names.length > 0 ? job.target_tag_names.join(' · ') : '未加標籤');
    const canEditTags = job.status === 'queued' || job.status === 'downloading' || job.status === 'error';
    const mediaIds = Array.isArray(job.saved_media_ids) ? job.saved_media_ids : [];
    const hasMedia = job.status === 'done' && mediaIds.length > 0 && typeof dlView.onOpenMedia === 'function';
    const isExpanded = dlView.expandedIds.has(job.id);
    const href = safeExternalHref(job.url);

    return `
      <div class="dl-job-card${isExpanded ? ' is-expanded' : ''}" data-job-card="${escapeHtml(job.id)}">
        <div class="dl-job-head">
          <div class="list-row-main dl-job-toggle" data-toggle-url="${escapeHtml(job.id)}" role="button" tabindex="0" title="點此展開或收合完整下載網址">
            <div class="dl-job-meta">
              <span class="status-pill ${st.cls}">${escapeHtml(st.label)}</span>
              <span class="dl-job-target">→ ${escapeHtml(targetLabel)}</span>
              ${job.engine ? `<span class="dl-job-engine">${escapeHtml(job.engine)}</span>` : ''}
            </div>
            <div class="list-row-title">${escapeHtml(job.url_host || job.url)}</div>
            ${job.error ? `<div class="list-row-sub" style="color:#ff827a">${escapeHtml(job.error)}</div>` : ''}
            <div class="list-row-sub">${formatTimeShort(job.created_at)}</div>
          </div>
          <div class="dl-job-actions">
            <button type="button" class="btn btn-ghost btn-sm" data-toggle-url="${escapeHtml(job.id)}" aria-expanded="${isExpanded ? 'true' : 'false'}">${isExpanded ? '收合' : '連結'}</button>
            ${hasMedia ? `<button type="button" class="btn btn-secondary btn-sm" data-view-job-media="${escapeHtml(job.id)}">看圖</button>` : ''}
            ${canEditTags ? `<button type="button" class="btn btn-ghost btn-sm" data-edit-job-tags="${escapeHtml(job.id)}">標籤</button>` : ''}
            ${job.status === 'error' ? `<button type="button" class="btn btn-secondary btn-sm" data-retry-job="${escapeHtml(job.id)}">重試</button>` : ''}
          </div>
        </div>
        ${isExpanded ? `
          <div class="dl-url-box">
            <div class="dl-url-raw">${escapeHtml(job.url || '')}</div>
            <div class="dl-url-acts">
              <button type="button" class="btn btn-secondary btn-sm" data-copy-job-url="${escapeHtml(job.id)}">${icon('copy', 'is-sm')}<span>複製連結</span></button>
              ${href ? `<a class="btn btn-ghost btn-sm" href="${escapeHtml(href)}" target="_blank" rel="noopener noreferrer">${icon('externalLink', 'is-sm')}<span>開原網頁</span></a>` : ''}
              ${hasMedia ? `<button type="button" class="btn btn-primary btn-sm" data-view-job-media="${escapeHtml(job.id)}">${icon('image', 'is-sm')}<span>檢視 ${mediaIds.length} 項</span></button>` : ''}
            </div>
          </div>
        ` : ''}
      </div>
    `;
  }).join('');

  const loadMoreHtml = dlView.hasMore
    ? `<div class="dl-load-more"><button type="button" class="btn btn-secondary btn-sm" id="dl-load-more-btn" ${dlView.loading ? 'disabled' : ''}>${dlView.loading ? '載入中…' : `載入更多（剩餘 ${Math.max(0, dlView.total - dlView.items.length)} 筆）`}</button></div>`
    : '';

  host.innerHTML = rowsHtml + loadMoreHtml;

  host.querySelectorAll('[data-toggle-url]').forEach((el) => {
    const toggle = () => {
      const id = el.dataset.toggleUrl;
      if (!id) return;
      if (dlView.expandedIds.has(id)) dlView.expandedIds.delete(id);
      else dlView.expandedIds.add(id);
      renderDownloadsList();
    };
    el.addEventListener('click', toggle);
    if (el.getAttribute('role') === 'button') {
      el.addEventListener('keydown', (e) => {
        if (e.key === 'Enter' || e.key === ' ') {
          e.preventDefault();
          toggle();
        }
      });
    }
  });

  host.querySelectorAll('[data-copy-job-url]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const job = dlView.items.find((j) => j.id === btn.dataset.copyJobUrl);
      if (job?.url) copyText(job.url, '已複製原始下載連結');
    });
  });

  host.querySelectorAll('[data-view-job-media]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const job = dlView.items.find((j) => j.id === btn.dataset.viewJobMedia);
      const ids = Array.isArray(job?.saved_media_ids) ? job.saved_media_ids : [];
      if (ids.length === 0 || typeof dlView.onOpenMedia !== 'function') return;
      btn.disabled = true;
      try {
        const res = await api.getMediaByIds(ids);
        const found = res.items || [];
        if (found.length === 0) {
          toast('這筆下載對應的檔案已經移入回收區或刪除', true);
          btn.disabled = false;
          return;
        }
        dlView.onOpenMedia(found);
      } catch (err) {
        toast(err.detail || '無法載入對應圖影', true);
        btn.disabled = false;
      }
    });
  });

  host.querySelectorAll('[data-edit-job-tags]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const job = dlView.items.find((j) => j.id === btn.dataset.editJobTags);
      if (job) openJobTagsSubmodal(job);
    });
  });

  host.querySelectorAll('[data-retry-job]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      btn.disabled = true;
      try {
        await api.retryDownload(btn.dataset.retryJob);
        toast('已重新排入下載');
        loadDownloadsPage({ append: false });
        syncDownloadStatusQuietly(true);
      } catch (err) {
        toast(err.detail || '重試失敗', true);
        btn.disabled = false;
      }
    });
  });

  host.querySelector('#dl-load-more-btn')?.addEventListener('click', () => {
    if (!dlView.loading && dlView.hasMore) loadDownloadsPage({ append: true });
  });
}

// ── 剪貼簿快速投放浮動列 ──
export function extractValidExternalUrl(text) {
  const candidate = extractFirstUrl(text);
  if (!candidate) return '';
  try {
    const parsed = new URL(candidate);
    if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return '';
    if (parsed.origin === window.location.origin) return '';
    if (state.auth.tailscale_origin) {
      try { if (parsed.origin === new URL(state.auth.tailscale_origin).origin) return ''; } catch { /* 忽略 */ }
    }
    return candidate;
  } catch {
    return '';
  }
}

function formatClipPreview(rawUrl) {
  try {
    const u = new URL(rawUrl);
    const host = u.hostname.replace(/^www\./i, '');
    const hasPath = (u.pathname && u.pathname !== '/') || Boolean(u.search);
    if (!hasPath) return host;
    return `${host}${u.pathname === '/' ? '/…' : u.pathname}`;
  } catch {
    return rawUrl;
  }
}

export function renderClipboardBar({ onPickTags } = {}) {
  if (!dom.clipBar) return;
  const url = state.clipUrl;
  dom.appRoot.classList.toggle('has-clip-bar', Boolean(state.auth.authenticated && state.view === 'home' && url));
  if (!state.auth.authenticated || state.view !== 'home' || !url) {
    if (dom.clipBar.dataset.renderedUrl || !dom.clipBar.classList.contains('hidden')) {
      dom.clipBar.dataset.renderedUrl = '';
      dom.clipBar.classList.add('hidden');
      dom.clipBar.innerHTML = '';
    }
    return;
  }
  if (dom.clipBar.dataset.renderedUrl === url && !dom.clipBar.classList.contains('hidden')) return;

  dom.clipBar.dataset.renderedUrl = url;
  dom.clipBar.classList.remove('hidden');
  dom.clipBar.innerHTML = `
    <div class="clip-pill">
      <div class="clip-preview" title="${escapeHtml(url)}">
        <span class="clip-label">剪貼簿：</span><span class="clip-url">${escapeHtml(formatClipPreview(url))}</span>
      </div>
      <div class="clip-actions">
        <button type="button" class="clip-action-btn clip-action-primary" id="clip-quick-dl">未加標籤下載</button>
        <button type="button" class="clip-action-btn" id="clip-pick-tags">加標籤下載</button>
        <button type="button" class="clip-dismiss-btn" id="clip-dismiss" aria-label="關閉">${ICONS.close}</button>
      </div>
    </div>
  `;

  dom.clipBar.querySelector('#clip-quick-dl')?.addEventListener('click', async (e) => {
    const btn = e.currentTarget;
    btn.disabled = true;
    btn.textContent = '加入中…';
    try {
      await api.enqueueDownload(url, []);
      state.dismissedClipUrls.add(url);
      state.clipUrl = '';
      renderClipboardBar({ onPickTags });
      toast('已加入未加標籤下載佇列');
      syncDownloadStatusQuietly(true);
    } catch (err) {
      toast(err.detail || '無法加入下載佇列', true);
      btn.disabled = false;
      btn.textContent = '未加標籤下載';
    }
  });
  dom.clipBar.querySelector('#clip-pick-tags')?.addEventListener('click', () => onPickTags?.(url));
  dom.clipBar.querySelector('#clip-dismiss')?.addEventListener('click', () => {
    state.dismissedClipUrls.add(url);
    state.clipUrl = '';
    renderClipboardBar({ onPickTags });
  });
}

export async function checkClipboardQuietly({ onPickTags } = {}) {
  if (!state.auth.authenticated || state.view !== 'home') return;
  if (!navigator.clipboard?.readText || !navigator.permissions?.query) return;
  try {
    const perm = await navigator.permissions.query({ name: 'clipboard-read' });
    if (perm.state !== 'granted') return;
    const text = await navigator.clipboard.readText();
    const url = extractValidExternalUrl(text);
    if (url && !state.dismissedClipUrls.has(url)) {
      if (state.clipUrl !== url) {
        state.clipUrl = url;
        renderClipboardBar({ onPickTags });
      }
    } else if (state.clipUrl && url !== state.clipUrl) {
      state.clipUrl = '';
      renderClipboardBar({ onPickTags });
    }
  } catch { /* 靜默略過 */ }
}
