// 100% 位元組完全相同檔案之查重、標記與手動確認移除（移入回收區並自動合併標籤）

import { api, escapeHtml, formatTimeShort } from '../api.js';
import { dom } from '../core/dom.js';
import { confirmDanger, openModal, openSubmodal } from '../core/modal_manager.js';
import { events } from '../core/store.js';
import { observeThumbImages } from '../core/thumb_cache.js';
import { icon, ICONS } from '../ui/icons.js';
import { toast } from '../ui/toast.js';

function formatBytes(bytes) {
  const n = Number(bytes || 0);
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  if (n < 1024 * 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(1)} MB`;
  return `${(n / (1024 * 1024 * 1024)).toFixed(2)} GB`;
}

export async function openDuplicatesSubmodal({ useSubmodal = true, onOpenMedia = null } = {}) {
  const hostRoot = useSubmodal ? dom.submodalRoot : dom.modalRoot;
  const closeAttr = useSubmodal ? 'data-close-submodal' : 'data-close-modal';

  let loading = true;
  let error = '';
  let scanData = null;
  let dedupEnabled = true;
  let mergeTags = true;
  let resolving = false;
  // 每組的保留對象與勾選待刪集合（key = group.hash）
  let keepByGroup = new Map();
  let deleteIds = new Set();
  let sheetEl = null;

  function isUnmounted() {
    return !sheetEl || !sheetEl.isConnected;
  }

  function applyRecommendedSelection(onlyNumbered = false) {
    keepByGroup = new Map();
    deleteIds = new Set();
    const groups = scanData?.groups || [];
    for (const g of groups) {
      const keepItem = g.items.find((x) => x.recommended_keep) || g.items[0];
      if (!keepItem) continue;
      keepByGroup.set(g.hash, keepItem.id);
      for (const it of g.items) {
        if (it.id === keepItem.id) continue;
        if (!onlyNumbered || it.is_numbered_copy) {
          deleteIds.add(it.id);
        }
      }
    }
  }

  function getSelectedStats() {
    let count = 0;
    let bytes = 0;
    for (const g of (scanData?.groups || [])) {
      const keepId = keepByGroup.get(g.hash);
      for (const it of g.items) {
        if (it.id !== keepId && deleteIds.has(it.id)) {
          count += 1;
          bytes += Number(it.size || g.size || 0);
        }
      }
    }
    return { count, bytes };
  }

  function buildInitialHtml() {
    return `
      <div class="sheet dup-sheet">
        <div class="sheet-header">
          <div style="min-width:0">
            <h2 class="sheet-title ico-row">${icon('layers', 'is-md')}<span>重複檔案查重</span></h2>
            <div class="ts-subtitle">僅比對內容 100% 完全相同（含 _1、_2 重複下載），刪除皆先進回收區</div>
          </div>
          <div style="display:flex;align-items:center;gap:4px;flex-shrink:0">
            <button type="button" class="btn btn-ghost btn-sm" id="dup-rescan-btn">${icon('refresh', 'is-xs')}<span>重掃</span></button>
            <button type="button" class="icon-btn" ${closeAttr} aria-label="關閉">${ICONS.close}</button>
          </div>
        </div>

        <div class="dup-auto-bar">
          <label class="ts-switch dup-auto-toggle">
            <input type="checkbox" id="dup-auto-skip-chk" ${dedupEnabled ? 'checked' : ''}>
            <span>新下載自動查重略過（不再產生 _1、_2 副本）</span>
          </label>
        </div>

        <div class="sheet-body dup-body" id="dup-body">
          <div class="form-hint" style="text-align:center;padding:30px 0">掃描同大小檔案並比對雜湊中…</div>
        </div>

        <div class="sheet-footer dup-footer hidden" id="dup-footer"></div>
      </div>
    `;
  }

  function renderFooter() {
    if (isUnmounted()) return;
    const footerEl = sheetEl.querySelector('#dup-footer');
    if (!footerEl) return;
    const groups = scanData?.groups || [];
    if (loading || error || groups.length === 0) {
      footerEl.classList.add('hidden');
      footerEl.innerHTML = '';
      return;
    }

    const { count, bytes } = getSelectedStats();
    footerEl.classList.remove('hidden');
    footerEl.innerHTML = `
      <label class="ts-switch dup-merge-chk">
        <input type="checkbox" id="dup-merge-tags-chk" ${mergeTags ? 'checked' : ''}>
        <span>刪除前合併標籤到保留原檔</span>
      </label>
      <button type="button" class="btn btn-primary btn-sm dup-apply-btn" id="dup-delete-selected" ${count === 0 || resolving ? 'disabled' : ''}>
        ${icon('trash', 'is-sm')}<span>${resolving ? '處理中…' : `移入回收區（${count} 項${count > 0 ? ` · ${formatBytes(bytes)}` : ''}）`}</span>
      </button>
    `;

    footerEl.querySelector('#dup-merge-tags-chk')?.addEventListener('change', (e) => {
      mergeTags = Boolean(e.target.checked);
    });
    footerEl.querySelector('#dup-delete-selected')?.addEventListener('click', handleResolveSelected);
  }

  function renderBody() {
    if (isUnmounted()) return;
    const bodyEl = sheetEl.querySelector('#dup-body');
    const rescanBtn = sheetEl.querySelector('#dup-rescan-btn');
    if (rescanBtn) rescanBtn.disabled = loading || resolving;
    if (!bodyEl) return;

    if (loading) {
      bodyEl.innerHTML = `<div class="form-hint" style="text-align:center;padding:30px 0">掃描同大小檔案並比對雜湊中…</div>`;
      renderFooter();
      return;
    }
    if (error) {
      bodyEl.innerHTML = `<div class="form-error" style="padding:14px">${escapeHtml(error)}</div>`;
      renderFooter();
      return;
    }

    const groups = scanData?.groups || [];
    if (groups.length === 0) {
      bodyEl.innerHTML = `
        <div class="dup-empty">
          <div class="dup-empty-title">目前沒有 100% 完全相同的重複檔案</div>
          <div class="form-hint">之後重複下載相同圖影時，開啟上方自動查重即可直接略過。</div>
        </div>
      `;
      renderFooter();
      return;
    }

    const numberedCount = groups.reduce(
      (acc, g) => acc + g.items.filter((it) => it.id !== keepByGroup.get(g.hash) && it.is_numbered_copy).length,
      0,
    );

    bodyEl.innerHTML = `
      <div class="dup-summary-bar">
        <div class="dup-summary-text">
          找到 <b>${scanData.group_count}</b> 組完全相同（多餘 <b>${scanData.redundant_count}</b> 項 · 可省 <b>${formatBytes(scanData.reclaimable_bytes)}</b>）
        </div>
        <div class="dup-summary-acts">
          ${numberedCount > 0 ? `<button type="button" class="btn btn-secondary btn-sm" id="dup-pick-numbered">只選 _1/_2 副本 (${numberedCount})</button>` : ''}
          <button type="button" class="btn btn-ghost btn-sm" id="dup-pick-recommended">全選建議</button>
          <button type="button" class="btn btn-ghost btn-sm" id="dup-clear-sel">取消全選</button>
        </div>
      </div>

      <div class="dup-groups-list">
        ${groups.map((g, gIdx) => {
          const keepId = keepByGroup.get(g.hash) || g.items[0]?.id;
          return `
            <div class="dup-group-card" data-dup-group="${escapeHtml(g.hash)}">
              <div class="dup-group-head">
                <span class="dup-group-title">第 ${gIdx + 1} 組 · ${g.count} 份完全相同</span>
                <span class="dup-group-meta">${formatBytes(g.size)}</span>
              </div>
              <div class="dup-items-grid">
                ${g.items.map((it) => {
                  const isKeep = it.id === keepId;
                  const isDel = !isKeep && deleteIds.has(it.id);
                  const dimText = it.width && it.height ? `${it.width}×${it.height}` : '';
                  const tagNames = Array.isArray(it.tag_names) ? it.tag_names : [];
                  const shownTags = tagNames.slice(0, 3);
                  const extraTags = tagNames.length - shownTags.length;
                  return `
                    <div class="dup-item-card ${isKeep ? 'is-keep' : (isDel ? 'is-del' : '')}" data-dup-item="${escapeHtml(it.id)}">
                      <button
                        type="button"
                        class="dup-thumb-wrap"
                        data-dup-preview="${escapeHtml(it.id)}"
                        title="點此檢視原圖：${escapeHtml(it.filename)}"
                      >
                        <img class="dup-thumb" data-private="1" data-src="${escapeHtml(it.thumb_url)}" alt="" decoding="async">
                        ${it.is_numbered_copy ? `<span class="dup-copy-badge">編號副本</span>` : ''}
                        <span class="dup-state-pill ${isKeep ? 'is-keep' : (isDel ? 'is-del' : 'is-skip')}">
                          ${isKeep ? '保留原檔' : (isDel ? '標記刪除' : '暫不刪')}
                        </span>
                      </button>
                      <div class="dup-item-info">
                        <div class="dup-fname" title="${escapeHtml(it.rel_path)}">${escapeHtml(it.filename)}</div>
                        <div class="dup-meta">${[dimText, formatTimeShort(it.created_at)].filter(Boolean).join(' · ')}</div>
                        <div class="dup-tags-row">
                          ${shownTags.length > 0
                            ? shownTags.map((n) => `<span class="dup-tag-chip">${escapeHtml(n)}</span>`).join('')
                              + (extraTags > 0 ? `<span class="dup-tag-chip is-more">+${extraTags}</span>` : '')
                            : '<span class="dup-tag-none">未加標籤</span>'}
                        </div>
                      </div>
                      <div class="dup-item-acts">
                        ${isKeep ? `
                          <span class="dup-keep-hint">${icon('check', 'is-xs')}<span>保留此檔</span></span>
                        ` : `
                          <button type="button" class="dup-act-btn ${isDel ? 'is-del' : ''}" data-dup-toggle="${escapeHtml(it.id)}" data-dup-g="${escapeHtml(g.hash)}">
                            ${isDel ? '☑ 標記刪除' : '☐ 標記刪除'}
                          </button>
                          <button type="button" class="dup-act-btn is-ghost" data-dup-keep="${escapeHtml(it.id)}" data-dup-g="${escapeHtml(g.hash)}">改留這張</button>
                        `}
                      </div>
                    </div>
                  `;
                }).join('')}
              </div>
            </div>
          `;
        }).join('')}
      </div>
    `;

    observeThumbImages(bodyEl);

    bodyEl.querySelector('#dup-pick-numbered')?.addEventListener('click', () => {
      applyRecommendedSelection(true);
      renderBody();
    });
    bodyEl.querySelector('#dup-pick-recommended')?.addEventListener('click', () => {
      applyRecommendedSelection(false);
      renderBody();
    });
    bodyEl.querySelector('#dup-clear-sel')?.addEventListener('click', () => {
      deleteIds.clear();
      renderBody();
    });

    bodyEl.querySelectorAll('[data-dup-toggle]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const id = btn.dataset.dupToggle;
        if (!id) return;
        if (deleteIds.has(id)) deleteIds.delete(id);
        else deleteIds.add(id);
        renderBody();
      });
    });

    bodyEl.querySelectorAll('[data-dup-keep]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const newKeepId = btn.dataset.dupKeep;
        const hash = btn.dataset.dupG;
        if (!newKeepId || !hash) return;
        const prevKeepId = keepByGroup.get(hash);
        keepByGroup.set(hash, newKeepId);
        deleteIds.delete(newKeepId);
        if (prevKeepId && prevKeepId !== newKeepId) {
          deleteIds.add(prevKeepId);
        }
        renderBody();
      });
    });

    bodyEl.querySelectorAll('[data-dup-preview]').forEach((btn) => {
      btn.addEventListener('click', async () => {
        const mid = btn.dataset.dupPreview;
        if (!mid) return;
        if (typeof onOpenMedia === 'function') {
          try {
            const res = await api.getMediaByIds([mid]);
            if (res.items?.length) onOpenMedia(res.items);
          } catch { /* 略過 */ }
        } else {
          // 未傳入 viewer 時改以切換標記方便手機單手操作
          const groupCard = btn.closest('[data-dup-group]');
          const hash = groupCard?.dataset.dupGroup;
          if (hash && keepByGroup.get(hash) !== mid) {
            if (deleteIds.has(mid)) deleteIds.delete(mid);
            else deleteIds.add(mid);
            renderBody();
          }
        }
      });
    });

    renderFooter();
  }

  async function runScan() {
    loading = true;
    error = '';
    renderBody();
    try {
      const [res, settings] = await Promise.all([
        api.scanDuplicates(),
        api.getSettings().catch(() => null),
      ]);
      if (isUnmounted()) return;
      if (settings && typeof settings.download_dedup_enabled === 'boolean') {
        dedupEnabled = settings.download_dedup_enabled;
        const chk = sheetEl.querySelector('#dup-auto-skip-chk');
        if (chk) chk.checked = dedupEnabled;
      }
      scanData = res;
      applyRecommendedSelection(false);
    } catch (err) {
      if (isUnmounted()) return;
      error = err.detail || '掃描重複檔案失敗';
    } finally {
      if (!isUnmounted()) {
        loading = false;
        renderBody();
      }
    }
  }

  async function handleResolveSelected() {
    if (resolving) return;
    const payloadGroups = [];
    for (const g of (scanData?.groups || [])) {
      const keepId = keepByGroup.get(g.hash);
      if (!keepId) continue;
      const dels = g.items
        .map((it) => it.id)
        .filter((id) => id !== keepId && deleteIds.has(id));
      if (dels.length > 0) {
        payloadGroups.push({ keep_id: keepId, delete_ids: dels });
      }
    }
    const { count, bytes } = getSelectedStats();
    if (count === 0 || payloadGroups.length === 0) return;

    const ok = await confirmDanger({
      title: `將 ${count} 個重複檔案移入回收區？`,
      message: `${mergeTags ? '會先自動把副本標籤合併到保留原檔，再' : '將'}移入私密回收區（可省約 ${formatBytes(bytes)}，保留期內隨時可復原）。`,
      confirmText: `移入回收區 (${count})`,
    });
    if (!ok) return;

    resolving = true;
    renderFooter();
    try {
      const res = await api.resolveDuplicates({ groups: payloadGroups, merge_tags: mergeTags });
      if (isUnmounted()) return;
      const mergedNote = res.merged_tags > 0 ? `，並合併 ${res.merged_tags} 筆標籤` : '';
      toast(`已移入回收區 ${res.deleted} 項${mergedNote}`);
      events.emit('media:changed');
      resolving = false;
      await runScan();
    } catch (err) {
      if (isUnmounted()) return;
      resolving = false;
      toast(err.detail || '清理重複檔案失敗', true);
      renderFooter();
    }
  }

  if (useSubmodal) openSubmodal(buildInitialHtml());
  else openModal('duplicates', buildInitialHtml());

  sheetEl = hostRoot.querySelector('.sheet.dup-sheet');
  if (!sheetEl) return;

  sheetEl.querySelector('#dup-rescan-btn')?.addEventListener('click', () => {
    if (!loading && !resolving) runScan();
  });

  sheetEl.querySelector('#dup-auto-skip-chk')?.addEventListener('change', async (e) => {
    const next = Boolean(e.target.checked);
    try {
      await api.patchSettings({ download_dedup_enabled: next });
      dedupEnabled = next;
      toast(next ? '已開啟新下載自動查重略過' : '已關閉新下載自動查重');
    } catch (err) {
      e.target.checked = dedupEnabled;
      toast(err.detail || '更新設定失敗', true);
    }
  });

  await runScan();
}
