// Tag Studio 頂部 WD 進度條、AI 運行橫幅與左側標籤清單渲染

import { api, escapeHtml } from '../../api.js';
import { dom } from '../../core/dom.js';
import { closeModal } from '../../core/modal_manager.js';
import { events, findTagById, state, upsertTagInState } from '../../core/store.js';
import { observeThumbImages } from '../../core/thumb_cache.js';
import { icon, ICONS } from '../../ui/icons.js';
import { toast } from '../../ui/toast.js';
import { formatWdRuleCompact } from '../wd_stats_sheet.js';
import {
  getActiveStudioTask,
  getFilteredTags,
  getStatsCounts,
  getStudioSession,
  stopActiveTagStudioTask,
} from './studio_state.js';

export function renderWdHeaderAndProgress(wdStatus) {
  const root = dom.modalRoot;
  if (!root || state.modalType !== 'tag-studio') return;
  const btn = root.querySelector('#ts-wd-extract-btn');
  const bar = root.querySelector('#ts-wd-progress-bar');

  const total = Number(wdStatus?.total_images || 0);
  const scanned = Number(wdStatus?.scanned_images || 0);
  const unscanned = Number(wdStatus?.unscanned_images || 0);
  const ruledCount = Number(wdStatus?.tags_with_wd_rules || 0);
  const running = Boolean(wdStatus?.running);

  if (btn) {
    btn.classList.toggle('is-running', running);
    if (running) {
      btn.disabled = false;
      btn.innerHTML = `<span class="ai-bg-dot"></span><span>停止萃取</span>`;
    } else if (unscanned > 0) {
      btn.disabled = !wdStatus?.wd_ready;
      btn.innerHTML = `${icon('bolt')}<span>萃取(${unscanned})</span>`;
    } else {
      btn.disabled = !(ruledCount > 0 && scanned > 0);
      btn.innerHTML = `${icon('bolt')}<span>純碼分析</span>`;
    }
  }

  if (!bar) return;
  if (!wdStatus || (!running && (total === 0 || unscanned === 0))) {
    bar.classList.add('hidden');
    bar.innerHTML = '';
    return;
  }

  const pct = running
    ? (wdStatus.total > 0 ? Math.min(100, Math.round((wdStatus.current / wdStatus.total) * 100)) : 12)
    : (total > 0 ? Math.min(100, Math.round((scanned / total) * 100)) : 0);

  bar.classList.remove('hidden');
  bar.innerHTML = `
    <div class="ts-wd-prog-line">
      <span class="ts-wd-prog-text">${running
        ? `萃取中 ${escapeHtml(wdStatus.current_label || `${wdStatus.current || 0}/${wdStatus.total || 0}`)}`
        : `已萃取 ${scanned}/${total}`}</span>
      <span class="ts-wd-prog-pct">${pct}%</span>
    </div>
    <div class="ai-progress-track"><div class="ai-progress-fill is-wd" style="width:${pct}%"></div></div>
  `;
}

export function renderStudioBanner({
  activeTagId,
  mobileView,
  getExternalBusyTask,
  onJumpToTag,
}) {
  const root = dom.modalRoot;
  if (!root || state.modalType !== 'tag-studio') return;
  const guardBadge = root.querySelector('#ts-guard-badge');
  const banner = root.querySelector('#ts-ai-banner');
  const activeTask = getActiveStudioTask();
  if (guardBadge) guardBadge.classList.toggle('hidden', !activeTask);
  if (!banner) return;

  if (activeTask) {
    const actionLbl = activeTask.kind === 'draft' ? '起草中' : '試測中';
    const isViewingTask = activeTagId === activeTask.tagId && (window.innerWidth >= 960 || mobileView === 'detail');
    banner.classList.remove('hidden');
    banner.innerHTML = `
      <span class="ai-bg-dot"></span>
      <span>「${escapeHtml(activeTask.tagName)}」${actionLbl}</span>
      ${!isViewingTask ? '<button type="button" class="btn btn-secondary btn-sm" id="ts-jump-task">前往</button>' : ''}
      <button type="button" class="btn btn-danger-mini" id="ts-stop-task">停止</button>
    `;
    banner.querySelector('#ts-jump-task')?.addEventListener('click', () => {
      onJumpToTag?.(activeTask.tagId);
    });
    banner.querySelector('#ts-stop-task')?.addEventListener('click', () => {
      stopActiveTagStudioTask({ silent: false, notifyBackend: true });
    });
    return;
  }

  const extBusy = typeof getExternalBusyTask === 'function' ? getExternalBusyTask() : null;
  if (extBusy) {
    banner.classList.remove('hidden');
    banner.innerHTML = `
      <span class="ai-bg-dot"></span>
      <span>${escapeHtml(extBusy.label || 'AI 任務')}運行中</span>
      <button type="button" class="btn btn-secondary btn-sm" id="ts-jump-ext">查看</button>
      <button type="button" class="btn btn-danger-mini" id="ts-stop-ext">停止</button>
    `;
    banner.querySelector('#ts-jump-ext')?.addEventListener('click', () => {
      closeModal();
      extBusy.open?.();
    });
    banner.querySelector('#ts-stop-ext')?.addEventListener('click', () => {
      extBusy.stop?.();
      renderStudioBanner({ activeTagId, mobileView, getExternalBusyTask, onJumpToTag });
    });
    return;
  }

  banner.classList.add('hidden');
  banner.innerHTML = '';
}

export function renderStudioList({
  activeTagId,
  keyword,
  filterMode,
  sortMode,
  onSelectTag,
  onPinToggled,
}) {
  const host = dom.modalRoot.querySelector('#ts-list');
  if (!host) return;
  const counts = getStatsCounts();
  const subEl = dom.modalRoot.querySelector('.ts-subtitle');
  if (subEl) {
    subEl.textContent = `共 ${counts.all} 標 · 待審 ${state.aiPendingReviewCount}`;
  }
  const list = getFilteredTags({ keyword, filterMode, sortMode });

  if (list.length === 0) {
    host.innerHTML = `<div class="form-hint" style="text-align:center;padding:28px 12px">無符合標籤</div>`;
    return;
  }

  const activeTask = getActiveStudioTask();

  host.innerHTML = list.map((t) => {
    const isSelected = t.id === activeTagId;
    const wdCompact = formatWdRuleCompact(t.wd_rule);
    const wdBadge = !t.is_format_tag && !t.ai_skip_media && wdCompact
      ? `<span class="ts-badge is-wd">${icon('bolt', 'is-xs')}<span>純碼 ${escapeHtml(wdCompact)}</span></span>`
      : '';
    const fmtBadge = t.is_format_tag ? '<span class="ts-badge is-fmt">系統</span>' : '';
    const skipBadge = !t.is_format_tag && t.ai_skip_media ? '<span class="ts-badge is-skip">免AI</span>' : '';
    const aiBadge = (t.ai_count || 0) > 0
      ? `<span class="ts-badge is-ai">${icon('ai', 'is-xs')}<span>AI ${t.ai_count}</span></span>`
      : '';
    const tagSess = getStudioSession(t.id);
    const isTaskHere = activeTask && activeTask.tagId === t.id;
    const liveBadge = isTaskHere
      ? `<span class="ts-badge is-ai">${activeTask.kind === 'draft' ? '起草中' : '試測中'}</span>`
      : (tagSess?.draft?.dirty ? '<span class="ts-badge is-warn">未存</span>' : '');
    const offBadge = !t.is_format_tag && !t.ai_skip_media && !t.ai_enabled
      ? '<span class="ts-badge is-off">停用</span>'
      : '';

    return `
      <div class="ts-row ${isSelected ? 'active' : ''}" data-ts-row="${escapeHtml(t.id)}">
        <div class="ts-row-thumb">
          ${t.cover_url
            ? `<img data-private="1" data-src="${escapeHtml(t.cover_url)}" alt="" decoding="async">`
            : `<span class="ts-row-thumb-icon">${ICONS.tag}</span>`
          }
        </div>
        <div class="ts-row-main">
          <div class="ts-row-top">
            <span class="ts-row-name">${escapeHtml(t.name)}</span>
            <span class="ts-row-count">${t.count}</span>
          </div>
          <div class="ts-row-badges">
            ${liveBadge}${fmtBadge}${skipBadge}${wdBadge}${aiBadge}${offBadge}
          </div>
        </div>
        <button type="button" class="ts-pin-btn ${t.pinned ? 'is-pinned' : ''}" data-ts-pin="${escapeHtml(t.id)}" title="釘選" aria-label="釘選">
          ${ICONS.star}
        </button>
      </div>
    `;
  }).join('');

  observeThumbImages(host);

  host.querySelectorAll('[data-ts-row]').forEach((row) => {
    row.addEventListener('click', (e) => {
      if (e.target.closest('[data-ts-pin]')) return;
      const nextId = row.dataset.tsRow;
      dom.modalRoot.querySelector('.ts-sheet')?.classList.add('is-mobile-detail');
      host.querySelectorAll('.ts-row').forEach((r) => r.classList.toggle('active', r.dataset.tsRow === nextId));
      onSelectTag?.(nextId);
    });
  });

  host.querySelectorAll('[data-ts-pin]').forEach((btn) => {
    btn.addEventListener('click', async (e) => {
      e.stopPropagation();
      const tid = btn.dataset.tsPin;
      const tag = findTagById(tid);
      if (!tag) return;
      const nextPin = !tag.pinned;
      try {
        const updated = await api.updateTag(tid, { pinned: nextPin });
        upsertTagInState(updated);
        events.emit('tags:changed', { silent: true });
        toast(nextPin ? `已釘選「${tag.name}」` : `已取消釘選`);
        onPinToggled?.(tid);
      } catch (err) {
        toast(err.detail || '切換失敗', true);
      }
    });
  });
}
