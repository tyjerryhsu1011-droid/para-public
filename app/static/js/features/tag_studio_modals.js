// Tag Studio 子彈窗集合：標準樣本挑選器、快速建立標籤、合併標籤、AI 大掃除工具箱

import { api, escapeHtml } from '../api.js';
import { dom } from '../core/dom.js';
import { closeModal, closeSubmodal, confirmDanger, openSubmodal } from '../core/modal_manager.js';
import { events, state, upsertTagInState } from '../core/store.js';
import { observeThumbImages } from '../core/thumb_cache.js';
import { icon, ICONS } from '../ui/icons.js';
import { toast } from '../ui/toast.js';
import { openTaggedRescanSheet } from './ai_rescan_sheet.js';
import { openCollectionEditorModal } from './collections_sheet.js';

export function openSamplesPickerSubmodal(targetTag, { onSaved } = {}) {
  let posIds = [...(Array.isArray(targetTag.ai_sample_pos_ids) ? targetTag.ai_sample_pos_ids : [])];
  let negIds = [...(Array.isArray(targetTag.ai_sample_neg_ids) ? targetTag.ai_sample_neg_ids : [])];
  let pickMode = 'pos';
  let scope = (targetTag.count || 0) > 0 ? 'tag' : 'all';
  let sortBy = 'newest';
  let reqSeq = 0;

  openSubmodal(`
    <div class="sheet ts-sp-sheet">
      <div class="sheet-header">
        <div style="min-width:0;flex:1">
          <h2 class="sheet-title">標準樣本：${escapeHtml(targetTag.name)}</h2>
          <div class="ts-subtitle">點選正樣本（最多 6 張）與可選反例（最多 4 張）</div>
        </div>
        <button type="button" class="icon-btn" data-close-submodal aria-label="關閉">${ICONS.close}</button>
      </div>

      <div class="ts-sp-toolbar">
        <div class="seg-group st-seg-full">
          <button type="button" class="seg-btn active st-seg-btn" data-sp-mode="pos" id="ts-sp-mode-pos">正樣本 (${posIds.length}/6)</button>
          <button type="button" class="seg-btn st-seg-btn" data-sp-mode="neg" id="ts-sp-mode-neg">反例圖 (${negIds.length}/4)</button>
        </div>
        <div class="ts-sp-scope-row">
          <div class="seg-group st-flex1">
            <button type="button" class="seg-btn st-seg-btn ${scope === 'tag' ? 'active' : ''}" data-sp-scope="tag">此標籤內</button>
            <button type="button" class="seg-btn st-seg-btn ${scope === 'all' ? 'active' : ''}" data-sp-scope="all">全部圖庫</button>
            <button type="button" class="seg-btn st-seg-btn ${scope === 'untagged' ? 'active' : ''}" data-sp-scope="untagged">無標籤</button>
          </div>
          <button type="button" class="btn btn-ghost btn-sm" id="ts-sp-sort" style="flex-shrink:0">隨機</button>
        </div>
      </div>

      <div class="sheet-body ts-sp-body" id="ts-sp-grid-host">
        <div class="form-hint" style="text-align:center;padding:28px 0">載入圖庫中…</div>
      </div>

      <div class="sheet-footer ts-sp-footer">
        <button type="button" class="btn btn-ghost btn-sm" id="ts-sp-clear">清空選擇</button>
        <button type="button" class="btn btn-primary btn-sm" id="ts-sp-save">${icon('check')}<span>儲存並提煉指紋</span></button>
      </div>
    </div>
  `);

  const sub = dom.submodalRoot;

  function syncCountersAndTiles() {
    const posBtn = sub.querySelector('#ts-sp-mode-pos');
    const negBtn = sub.querySelector('#ts-sp-mode-neg');
    if (posBtn) posBtn.textContent = `正樣本 (${posIds.length}/6)`;
    if (negBtn) negBtn.textContent = `反例圖 (${negIds.length}/4)`;
    sub.querySelectorAll('[data-sp-mid]').forEach((tile) => {
      const mid = tile.dataset.spMid;
      const pIdx = posIds.indexOf(mid);
      const nIdx = negIds.indexOf(mid);
      tile.classList.toggle('is-pos', pIdx >= 0);
      tile.classList.toggle('is-neg', nIdx >= 0);
      const badge = tile.querySelector('.ts-sp-badge');
      if (badge) {
        if (pIdx >= 0) {
          badge.textContent = `正 ${pIdx + 1}`;
          badge.classList.remove('hidden');
        } else if (nIdx >= 0) {
          badge.textContent = `反 ${nIdx + 1}`;
          badge.classList.remove('hidden');
        } else {
          badge.textContent = '';
          badge.classList.add('hidden');
        }
      }
    });
  }

  async function loadSamplesGrid() {
    const seq = ++reqSeq;
    const host = sub.querySelector('#ts-sp-grid-host');
    if (!host) return;
    host.innerHTML = `<div class="form-hint" style="text-align:center;padding:28px 0">載入圖庫中…</div>`;
    try {
      const res = await api.queryMedia({
        untagged: scope === 'untagged',
        tagIds: scope === 'tag' ? [targetTag.id] : [],
        sort: sortBy,
        type: 'static',
        seed: sortBy === 'random' ? Math.floor(Math.random() * 2147483646) + 1 : null,
      });
      if (seq !== reqSeq) return;
      const items = (res.items || []).slice(0, 96);
      if (items.length === 0) {
        host.innerHTML = `<div class="form-hint" style="text-align:center;padding:28px 12px">此範圍內沒有靜態圖片，可切換上方「全部圖庫」挑選標準樣本或反例圖。</div>`;
        return;
      }
      host.innerHTML = `
        <div class="aic-picker-grid">
          ${items.map((it) => {
            const pIdx = posIds.indexOf(it.id);
            const nIdx = negIds.indexOf(it.id);
            const cls = pIdx >= 0 ? ' is-pos' : (nIdx >= 0 ? ' is-neg' : '');
            const lbl = pIdx >= 0 ? `正 ${pIdx + 1}` : (nIdx >= 0 ? `反 ${nIdx + 1}` : '');
            return `
              <button type="button" class="aic-pick-tile ts-sp-tile${cls}" data-sp-mid="${escapeHtml(it.id)}" title="點選加入或移除標準樣本">
                <img data-private="1" data-src="${escapeHtml(it.thumb_url)}" alt="" loading="lazy">
                <span class="ts-sp-badge${lbl ? '' : ' hidden'}">${escapeHtml(lbl)}</span>
              </button>
            `;
          }).join('')}
        </div>
      `;
      observeThumbImages(host);
      host.querySelectorAll('[data-sp-mid]').forEach((tile) => {
        tile.addEventListener('click', () => {
          const mid = tile.dataset.spMid;
          if (!mid) return;
          if (pickMode === 'pos') {
            const idx = posIds.indexOf(mid);
            if (idx >= 0) posIds.splice(idx, 1);
            else {
              const nIdx = negIds.indexOf(mid);
              if (nIdx >= 0) negIds.splice(nIdx, 1);
              if (posIds.length >= 6) {
                toast('正樣本最多挑選 6 張，請先取消其中一張', true);
                return;
              }
              posIds.push(mid);
            }
          } else {
            const idx = negIds.indexOf(mid);
            if (idx >= 0) negIds.splice(idx, 1);
            else {
              const pIdx = posIds.indexOf(mid);
              if (pIdx >= 0) posIds.splice(pIdx, 1);
              if (negIds.length >= 4) {
                toast('反例圖最多挑選 4 張，請先取消其中一張', true);
                return;
              }
              negIds.push(mid);
            }
          }
          syncCountersAndTiles();
        });
      });
    } catch (err) {
      if (seq !== reqSeq) return;
      host.innerHTML = `<div class="form-error">${escapeHtml(err.detail || '無法讀取圖庫')}</div>`;
    }
  }

  sub.querySelectorAll('[data-sp-mode]').forEach((btn) => {
    btn.addEventListener('click', () => {
      pickMode = btn.dataset.spMode || 'pos';
      sub.querySelectorAll('[data-sp-mode]').forEach((b) => b.classList.toggle('active', b.dataset.spMode === pickMode));
      if (pickMode === 'neg' && scope === 'tag') {
        scope = 'all';
        sub.querySelectorAll('[data-sp-scope]').forEach((b) => b.classList.toggle('active', b.dataset.spScope === scope));
        loadSamplesGrid();
      }
    });
  });

  sub.querySelectorAll('[data-sp-scope]').forEach((btn) => {
    btn.addEventListener('click', () => {
      scope = btn.dataset.spScope || 'all';
      sub.querySelectorAll('[data-sp-scope]').forEach((b) => b.classList.toggle('active', b.dataset.spScope === scope));
      loadSamplesGrid();
    });
  });

  sub.querySelector('#ts-sp-sort')?.addEventListener('click', (e) => {
    sortBy = sortBy === 'newest' ? 'random' : 'newest';
    e.currentTarget.textContent = sortBy === 'newest' ? '隨機' : '最新';
    loadSamplesGrid();
  });

  sub.querySelector('#ts-sp-clear')?.addEventListener('click', () => {
    posIds = [];
    negIds = [];
    syncCountersAndTiles();
  });

  sub.querySelector('#ts-sp-save')?.addEventListener('click', async (e) => {
    const btn = e.currentTarget;
    const origHtml = btn.innerHTML;
    btn.disabled = true;
    btn.textContent = '分析指紋中…';
    try {
      const updated = await api.updateTagAiSamples(targetTag.id, posIds, negIds);
      upsertTagInState(updated);
      events.emit('tags:changed', { silent: true });
      closeSubmodal();
      const coreCnt = updated.ai_wd_anchor?.core_tags?.length || 0;
      if (posIds.length === 0) {
        toast(`已清空「${targetTag.name}」的標準樣本`);
      } else {
        toast(
          coreCnt > 0
            ? `已儲存 ${posIds.length} 張正樣本${negIds.length ? `＋${negIds.length} 反例` : ''}，並提煉 ${coreCnt} 組 WD 特徵指紋`
            : `已儲存 ${posIds.length} 張標準樣本${negIds.length ? `＋${negIds.length} 張反例` : ''}`,
        );
      }
      onSaved?.(updated);
    } catch (err) {
      toast(err.detail || '儲存標準樣本失敗', true);
      if (btn.isConnected) {
        btn.disabled = false;
        btn.innerHTML = origHtml;
      }
    }
  });

  loadSamplesGrid();
}

export function openQuickCreateSubmodal({ onCreated } = {}) {
  openSubmodal(`
    <div class="sheet">
      <div class="sheet-header">
        <h2 class="sheet-title">新增標籤</h2>
        <button type="button" class="icon-btn" data-close-submodal aria-label="關閉">${ICONS.close}</button>
      </div>
      <div class="sheet-body">
        <form id="ts-new-form">
          <div class="field">
            <label class="field-label" for="ts-new-name">標籤名稱</label>
            <input id="ts-new-name" class="input" type="text" maxlength="60" required placeholder="輸入標籤名稱">
          </div>
          <button type="submit" class="btn btn-primary btn-block">建立並編輯規則</button>
        </form>
        <div class="add-addon-box">
          <span class="field-label" style="margin:0">附加功能</span>
          <button type="button" class="btn btn-secondary btn-block ico-row" id="ts-qc-new-col" style="justify-content:center">
            ${icon('layers', 'is-sm')}<span>新增集合</span>
          </button>
        </div>
      </div>
    </div>
  `);
  const inp = dom.submodalRoot.querySelector('#ts-new-name');
  inp?.focus();
  dom.submodalRoot.querySelector('#ts-new-form')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const name = inp.value.trim();
    if (!name) return;
    try {
      const created = await api.createTag(name);
      upsertTagInState(created);
      closeSubmodal();
      toast(`已建立「${created.name}」`);
      events.emit('tags:changed', { silent: false });
      onCreated?.(created);
    } catch (err) {
      toast(err.detail || '建立失敗', true);
    }
  });
  dom.submodalRoot.querySelector('#ts-qc-new-col')?.addEventListener('click', () => {
    openCollectionEditorModal({
      useSubmodal: true,
      onSaved: () => events.emit('tags:changed', { silent: false }),
    });
  });
}

export function openMergeSubmodal(sourceTag, { onMerged } = {}) {
  const candidates = state.tags.filter((t) => t.id !== sourceTag.id && !t.is_format_tag);
  if (candidates.length === 0) {
    toast('沒有其他可供合併的目標標籤', true);
    return;
  }
  openSubmodal(`
    <div class="sheet">
      <div class="sheet-header">
        <h2 class="sheet-title">合併「${escapeHtml(sourceTag.name)}」到…</h2>
        <button type="button" class="icon-btn" data-close-submodal aria-label="關閉">${ICONS.close}</button>
      </div>
      <div class="sheet-body">
        <p class="form-hint st-hint-mb12">
          將把「${escapeHtml(sourceTag.name)}」底下的 ${sourceTag.count} 筆項目併入所選目標標籤（自動去重且保留人工標記），再移除來源標籤，<strong>絕不刪任何圖檔</strong>。
        </p>
        <label class="ts-switch st-hint-mb12">
          <input type="checkbox" id="ts-merge-append">
          <span>同時把「${escapeHtml(sourceTag.name)}」的規則附加到目標標籤</span>
        </label>
        <div class="action-list">
          ${candidates.map((t) => `
            <button type="button" class="action-item" data-merge-target="${escapeHtml(t.id)}">
              <span>${escapeHtml(t.name)}</span>
              <span style="font-size:12px;color:var(--text-muted)">${t.count} 項</span>
            </button>
          `).join('')}
        </div>
      </div>
    </div>
  `);
  dom.submodalRoot.querySelectorAll('[data-merge-target]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const targetId = btn.dataset.mergeTarget;
      const append = Boolean(dom.submodalRoot.querySelector('#ts-merge-append')?.checked);
      try {
        const res = await api.mergeTags({
          source_tag_ids: [sourceTag.id],
          target_tag_id: targetId,
          append_prompt: append,
        });
        closeSubmodal();
        toast(`已合併至「${res.target?.name || '目標標籤'}」（轉移 ${res.moved_links} 筆）`);
        await onMerged?.(targetId);
      } catch (err) {
        toast(err.detail || '合併失敗', true);
      }
    });
  });
}

export function openCleanupSubmodal({ onReload } = {}) {
  openSubmodal(`
    <div class="sheet">
      <div class="sheet-header">
        <h2 class="sheet-title ico-row">${icon('broom', 'is-md')}<span>標籤與 AI 大掃除工具箱</span></h2>
        <button type="button" class="icon-btn" data-close-submodal aria-label="關閉">${ICONS.close}</button>
      </div>
      <div class="sheet-body">
        <div class="ts-cleanup-card">
          <h4>1. 已標籤項目 AI 補標／重辨識（單特徵補齊）</h4>
          <p class="form-hint">針對你之前手動只貼單一特徵的圖庫項目重新辨識補齊其他標籤，完整保留手動標並自動略過「AI免辨識」。</p>
          <button type="button" class="btn btn-primary btn-sm btn-block" id="tsc-open-rescan">選擇標籤並補標辨識</button>
        </div>

        <div class="ts-cleanup-card">
          <h4>2. 改完規則後高速重算分類</h4>
          <p class="form-hint">復用已看過圖的視覺觀察卡直接用新規則重算未鎖定項目（速度比看圖快 5–8 倍）。</p>
          <button type="button" class="btn btn-secondary btn-sm btn-block" id="tsc-run-reclassify">用觀察卡高速重算</button>
        </div>

        <div class="ts-cleanup-card is-danger">
          <h4>3. 清除全庫未確認的 AI 貼標（打掉重練）</h4>
          <p class="form-hint">一鍵拔除全圖庫目前所有 <strong>${icon('ai', 'is-xs')} AI 貼的標籤</strong>（${state.aiPendingReviewCount} 筆媒體），完整保留你手動貼的與影片／GIF 標籤。</p>
          <button type="button" class="btn btn-danger-outline btn-sm btn-block" id="tsc-run-wipe-ai">一鍵清除全部 AI 錯標</button>
        </div>
      </div>
    </div>
  `);

  dom.submodalRoot.querySelector('#tsc-open-rescan')?.addEventListener('click', () => {
    openTaggedRescanSheet({ useSubmodal: true });
  });

  dom.submodalRoot.querySelector('#tsc-run-reclassify')?.addEventListener('click', async () => {
    try {
      await api.runAiJob({ mode: 'reclassify_cached' });
      closeSubmodal();
      closeModal();
      toast('已啟動高速重分類作業，完成後自動更新');
      events.emit('ai:poll-now');
    } catch (err) {
      toast(err.detail || '啟動失敗', true);
    }
  });

  dom.submodalRoot.querySelector('#tsc-run-wipe-ai')?.addEventListener('click', async () => {
    const ok = await confirmDanger({
      title: '清除全庫全部未確認 AI 貼標？',
      message: '將移除全圖庫中所有由 AI 貼上的標籤並重置 AI 掃描狀態；你親手貼的標籤與「影片／GIF」標籤將完整保留，絕不刪圖檔。',
      confirmText: '確認清除全部 AI 標籤',
      severe: true,
    });
    if (!ok) return;
    try {
      const res = await api.clearAllAiLinks({ reset_scanned: true });
      closeSubmodal();
      toast(`已清除全庫 ${res.removed_count} 筆 AI 貼標關聯`);
      await onReload?.();
      events.emit('media:changed');
    } catch (err) {
      toast(err.detail || '清除失敗', true);
    }
  });
}
