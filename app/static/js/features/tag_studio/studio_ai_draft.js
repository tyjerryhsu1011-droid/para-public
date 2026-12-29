// Tag Studio AI 規則起草、5 張試測乾跑與結果卡片渲染

import { api, escapeHtml } from '../../api.js';
import { findTagById } from '../../core/store.js';
import { observeThumbImages } from '../../core/thumb_cache.js';
import { icon } from '../../ui/icons.js';
import { toast } from '../../ui/toast.js';
import {
  getActiveStudioTask,
  getMountedStudio,
  getOrCreateTagSession,
  getStudioSession,
  notifyStudioState,
  setActiveStudioTask,
  stopActiveTagStudioTask,
} from './studio_state.js';

export function renderDryRunResults(slot, data, { tagId = null, getActiveTagId } = {}) {
  if (!slot || !data) return;
  slot.classList.remove('hidden');
  const items = data.results || [];
  slot.innerHTML = `
    <div class="ts-dryrun-head">
      <strong>${icon('flask', 'is-sm')}<span>試測結果（${Math.round((data.threshold || 0.75) * 100)}%）</span></strong>
      <button type="button" class="btn btn-ghost btn-sm" id="tsd-dryrun-close">收起</button>
    </div>
    <div class="ts-dryrun-grid">
      ${items.map((r) => `
        <div class="ts-dryrun-card ${r.matched ? 'is-hit' : 'is-miss'}">
          <img data-private="1" data-src="${escapeHtml(r.thumb_url)}" alt="">
          <div class="ts-dryrun-meta">
            <div>
              <span class="ts-dryrun-badge">${r.matched ? `${icon('check', 'is-xs')}<span>命中</span>` : `${icon('close', 'is-xs')}<span>未中</span>`} ${Math.round((r.confidence || 0) * 100)}%</span>
              ${r.in_tag ? '<span class="ts-dryrun-orig">原標</span>' : '<span class="ts-dryrun-orig">其他</span>'}
            </div>
            <div class="ts-dryrun-ev">${escapeHtml(r.evidence || r.summary_zh || '無證據')}</div>
          </div>
        </div>
      `).join('')}
    </div>
  `;
  observeThumbImages(slot);
  slot.querySelector('#tsd-dryrun-close')?.addEventListener('click', () => {
    const targetId = tagId || getActiveTagId?.();
    const s = targetId ? getStudioSession(targetId) : null;
    if (s) s.dryRunResults = null;
    slot.classList.add('hidden');
    notifyStudioState();
  });
}

export async function runTagDraftTask({
  tag,
  bumpActivity,
  getExternalBusyTask,
  onRefreshUI,
  onReopenTag,
}) {
  const curTask = getActiveStudioTask();
  if (curTask && curTask.kind === 'draft' && curTask.tagId === tag.id) {
    stopActiveTagStudioTask({ silent: false, notifyBackend: true });
    return;
  }
  if (curTask) {
    toast(`「${curTask.tagName}」運行中`, true);
    onRefreshUI?.({ bannerOnly: true });
    return;
  }
  const extBusy = typeof getExternalBusyTask === 'function' ? getExternalBusyTask() : null;
  if (extBusy) {
    toast(`${extBusy.label || 'AI 任務'}運行中`, true);
    onRefreshUI?.({ bannerOnly: true });
    return;
  }

  const latestTag = findTagById(tag.id) || tag;
  const posIds = Array.isArray(latestTag.ai_sample_pos_ids) ? latestTag.ai_sample_pos_ids : [];
  const negIds = Array.isArray(latestTag.ai_sample_neg_ids) ? latestTag.ai_sample_neg_ids : [];
  const ctrl = new AbortController();
  const task = {
    kind: 'draft',
    tagId: tag.id,
    tagName: latestTag.name,
    abortController: ctrl,
    keepAliveTimer: setInterval(() => bumpActivity?.(), 15000),
  };
  setActiveStudioTask(task);
  notifyStudioState();
  bumpActivity?.();
  onRefreshUI?.({ bannerOnly: false });

  try {
    const res = await api.draftTagRule(tag.id, posIds, negIds, { signal: ctrl.signal });
    if (getActiveStudioTask() !== task) return;
    const s = getOrCreateTagSession(tag.id);
    const baseDraft = s.draft || {
      name: latestTag.name,
      ai_enabled: Boolean(latestTag.ai_enabled),
      ai_skip_media: Boolean(latestTag.ai_skip_media),
      pinned: Boolean(latestTag.pinned),
      ai_group: latestTag.ai_group || '',
      ai_mutually_exclusive: Boolean(latestTag.ai_mutually_exclusive),
    };
    s.draft = {
      ...baseDraft,
      include: res.include || '',
      exclude: res.exclude || '',
      notes: res.notes || '',
      dirty: true,
    };
    if (res.wd_anchor && typeof res.wd_anchor === 'object') {
      latestTag.ai_wd_anchor = res.wd_anchor;
      s.anchorOverride = res.wd_anchor;
    }
    const mounted = getMountedStudio();
    const viewingThisTag = mounted?.isConnected?.() && mounted.getActiveTagId() === tag.id;
    if (viewingThisTag) {
      toast('起草完成');
    } else {
      toast(`「${latestTag.name}」起草完成`, {
        undoLabel: '查看',
        durationMs: 7000,
        onUndo: () => onReopenTag?.(tag.id, 'prompt'),
      });
    }
  } catch (err) {
    if (err?.name !== 'AbortError' && getActiveStudioTask() === task) {
      toast(err.detail || '起草失敗', true);
    }
  } finally {
    if (task.keepAliveTimer) {
      clearInterval(task.keepAliveTimer);
      task.keepAliveTimer = null;
    }
    if (getActiveStudioTask() === task) setActiveStudioTask(null);
    notifyStudioState();
    const mounted = getMountedStudio();
    mounted?.refreshBanner?.();
    mounted?.refreshList?.();
    if (mounted?.isConnected?.() && mounted.getActiveTagId() === tag.id) {
      mounted.refreshDetail();
    }
  }
}

export async function runTagDryRunTask({
  tag,
  rulePayload,
  bumpActivity,
  getExternalBusyTask,
  onRefreshUI,
  onReopenTag,
}) {
  const curTask = getActiveStudioTask();
  if (curTask && curTask.kind === 'dry_run' && curTask.tagId === tag.id) {
    stopActiveTagStudioTask({ silent: false, notifyBackend: true });
    return;
  }
  if (curTask) {
    toast(`「${curTask.tagName}」運行中`, true);
    onRefreshUI?.({ bannerOnly: true });
    return;
  }
  const extBusy = typeof getExternalBusyTask === 'function' ? getExternalBusyTask() : null;
  if (extBusy) {
    toast(`${extBusy.label || 'AI 任務'}運行中`, true);
    onRefreshUI?.({ bannerOnly: true });
    return;
  }

  const latestTag = findTagById(tag.id) || tag;
  const ctrl = new AbortController();
  const task = {
    kind: 'dry_run',
    tagId: tag.id,
    tagName: latestTag.name,
    abortController: ctrl,
    keepAliveTimer: setInterval(() => bumpActivity?.(), 15000),
  };
  setActiveStudioTask(task);
  notifyStudioState();
  bumpActivity?.();
  onRefreshUI?.({ bannerOnly: false });

  try {
    const res = await api.dryRunTagRule(tag.id, rulePayload, { signal: ctrl.signal });
    if (getActiveStudioTask() !== task) return;
    const s = getOrCreateTagSession(tag.id);
    s.dryRunResults = res;
    const mounted = getMountedStudio();
    const viewingThisTag = mounted?.isConnected?.() && mounted.getActiveTagId() === tag.id;
    if (!viewingThisTag) {
      toast(`「${latestTag.name}」試測完成`, {
        undoLabel: '查看',
        durationMs: 7000,
        onUndo: () => onReopenTag?.(tag.id, 'prompt'),
      });
    }
  } catch (err) {
    if (err?.name !== 'AbortError' && getActiveStudioTask() === task) {
      toast(err.detail || '試測失敗', true);
    }
  } finally {
    if (task.keepAliveTimer) {
      clearInterval(task.keepAliveTimer);
      task.keepAliveTimer = null;
    }
    if (getActiveStudioTask() === task) setActiveStudioTask(null);
    notifyStudioState();
    const mounted = getMountedStudio();
    mounted?.refreshBanner?.();
    mounted?.refreshList?.();
    if (mounted?.isConnected?.() && mounted.getActiveTagId() === tag.id) {
      mounted.refreshDetail();
    }
  }
}
