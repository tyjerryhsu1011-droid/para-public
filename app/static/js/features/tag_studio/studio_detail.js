// Tag Studio 右側詳情區：WD 統計分頁、煉丹描寫表單、舊版規則進階折疊區與刪除/合併/AI 清理操作

import { api, escapeHtml } from '../../api.js';
import { dom } from '../../core/dom.js';
import { closeModal, confirmDanger } from '../../core/modal_manager.js';
import { events, findTagById, upsertTagInState } from '../../core/store.js';
import { invalidateThumbUrl, observeThumbImages } from '../../core/thumb_cache.js';
import { icon } from '../../ui/icons.js';
import { toast } from '../../ui/toast.js';
import { openTaggedRescanSheet } from '../ai_rescan_sheet.js';
import { formatWdRuleCompact, mountWdTagPanel } from '../wd_stats_sheet.js';
import { renderDryRunResults, runTagDraftTask, runTagDryRunTask } from './studio_ai_draft.js';
import {
  getActiveStudioTask,
  getFilteredTags,
  getOrCreateTagSession,
  getStudioSession,
  getWdDraftStore,
  notifyStudioState,
  SUBJECTIVE_RE,
} from './studio_state.js';

export function renderStudioDetail({
  activeTagId,
  detailTab,
  keyword,
  filterMode,
  sortMode,
  wdStatus,
  onUnmountWdPanel,
  onMountWdPanel,
  onTabChange,
  onSelectTag,
  onAfterDeleteTag,
  onOpenCover,
  onOpenMerge,
  onOpenSamplesPicker,
  onOpenCleanup,
  onOpenTriageForTagAi,
  onOpenAiChat,
  onReloadShell,
  onRefreshBanner,
  onRefreshList,
  onRefreshDetail,
  onWdStatusChange,
  onReopenTag,
  bumpActivity,
  getExternalBusyTask,
}) {
  onUnmountWdPanel?.();
  const host = dom.modalRoot.querySelector('#ts-detail');
  if (!host) return;
  const tag = activeTagId ? findTagById(activeTagId) : null;
  if (!tag) {
    host.innerHTML = `<div class="ts-empty-detail"><p>選擇左側標籤</p></div>`;
    return;
  }

  const list = getFilteredTags({ keyword, filterMode, sortMode });
  const curIdx = list.findIndex((t) => t.id === tag.id);
  const hasNext = curIdx >= 0 && curIdx < list.length - 1;
  const tagSess = getStudioSession(tag.id);
  const dft = tagSess?.draft;
  const nameVal = dft?.name ?? tag.name;
  const aiEnabledVal = dft?.ai_enabled ?? Boolean(tag.ai_enabled);
  const aiSkipVal = dft?.ai_skip_media ?? Boolean(tag.ai_skip_media);
  const pinnedVal = dft?.pinned ?? Boolean(tag.pinned);
  const incVal = dft?.include ?? (tag.ai_rule_include || tag.ai_prompt || '');
  const excVal = dft?.exclude ?? (tag.ai_rule_exclude || '');
  const ntsVal = dft?.notes ?? (tag.ai_rule_notes || '');
  const groupVal = dft?.ai_group ?? (tag.ai_group || '');
  const mutexVal = dft?.ai_mutually_exclusive ?? Boolean(tag.ai_mutually_exclusive);
  const dryRunResults = tagSess?.dryRunResults || null;
  const posIds = Array.isArray(tag.ai_sample_pos_ids) ? tag.ai_sample_pos_ids : [];
  const negIds = Array.isArray(tag.ai_sample_neg_ids) ? tag.ai_sample_neg_ids : [];
  const anchor = (tagSess?.anchorOverride && typeof tagSess.anchorOverride === 'object')
    ? tagSess.anchorOverride
    : ((tag.ai_wd_anchor && typeof tag.ai_wd_anchor === 'object') ? tag.ai_wd_anchor : {});
  const anchorCore = Array.isArray(anchor.contrast_tags) && anchor.contrast_tags.length > 0
    ? anchor.contrast_tags
    : (Array.isArray(anchor.core_tags) ? anchor.core_tags : []);
  const anchorNeg = Array.isArray(anchor.neg_tags) ? anchor.neg_tags : [];
  const canDraft = (tag.count || 0) > 0 || posIds.length > 0;
  const activeTask = getActiveStudioTask();
  const isDraftingHere = Boolean(activeTask && activeTask.kind === 'draft' && activeTask.tagId === tag.id);
  const isDryRunningHere = Boolean(activeTask && activeTask.kind === 'dry_run' && activeTask.tagId === tag.id);
  const wdActive = Boolean(formatWdRuleCompact(tag.wd_rule));

  host.innerHTML = `
    <div class="ts-detail-inner">
      <div class="ts-detail-head">
        <div class="ts-detail-name-row">
          <input id="tsd-name" class="input ts-name-input" type="text" maxlength="60" value="${escapeHtml(nameVal)}" ${tag.is_format_tag ? 'disabled' : ''}>
          <button type="button" class="btn btn-secondary btn-sm" id="tsd-cover-btn">封面</button>
          ${!tag.is_format_tag ? `<button type="button" class="btn btn-secondary btn-sm" id="tsd-merge-btn">合併</button>` : ''}
        </div>
        <div class="ts-detail-meta-row">
          <div class="ts-detail-meta">
            <span><strong>${tag.count}</strong> 項</span>
            <span>· 人工 ${tag.manual_count || 0}</span>
            ${tag.ai_count > 0 ? `<span class="ts-meta-ai">· ${icon('ai', 'is-xs')}<span>AI ${tag.ai_count}</span></span>` : ''}
          </div>
          ${!tag.is_format_tag ? `
            <div class="ts-top-switches">
              <label class="ts-switch">
                <input type="checkbox" id="tsd-pinned" ${pinnedVal ? 'checked' : ''}>
                <span>釘選</span>
              </label>
              <label class="ts-switch">
                <input type="checkbox" id="tsd-ai-skip-media" ${aiSkipVal ? 'checked' : ''}>
                <span>免AI</span>
              </label>
            </div>
          ` : ''}
        </div>
      </div>

      ${tag.ai_count > 0 ? `
        <div class="ts-ai-cleanup-box">
          <div class="ts-ai-cleanup-title">${icon('ai', 'is-sm')}<span>AI 貼標 ${tag.ai_count} 筆</span></div>
          <div class="ts-ai-cleanup-actions">
            <button type="button" class="btn btn-primary btn-sm" id="tsd-triage-ai">${icon('search')}<span>抓錯標</span></button>
            <button type="button" class="btn btn-secondary btn-sm" id="tsd-confirm-ai">${icon('check')}<span>轉人工</span></button>
            <button type="button" class="btn btn-danger-mini" id="tsd-clear-ai">${icon('broom')}<span>拔除</span></button>
          </div>
        </div>
      ` : ''}

      ${tag.is_format_tag ? `
        <div class="ts-format-notice">系統自動標籤</div>
      ` : `
        <div class="ts-detail-tabs" role="tablist">
          <button type="button" class="ts-detail-tab ${detailTab === 'wd' ? 'active' : ''}" data-ts-tab="wd" role="tab" aria-selected="${detailTab === 'wd'}">
            ${icon('barChart', 'is-xs')}<span>WD 統計</span>${wdActive ? '<span class="ts-tab-dot"></span>' : ''}
          </button>
          <button type="button" class="ts-detail-tab ${detailTab === 'prompt' ? 'active' : ''}" data-ts-tab="prompt" role="tab" aria-selected="${detailTab === 'prompt'}">
            ${icon('flame', 'is-xs')}<span>煉丹描寫</span>
          </button>
        </div>

        <div id="ts-tab-wd" class="${detailTab === 'wd' ? '' : 'hidden'}">
          ${aiSkipVal
            ? `<div class="ts-skip-notice">已設免AI</div>`
            : `<div id="ts-wd-panel-host" class="ts-wd-panel-host"></div>`}
        </div>

        <div id="ts-tab-prompt" class="${detailTab === 'prompt' ? '' : 'hidden'}">
          <form id="tsd-rule-form" class="ts-rule-form">
            <div class="field">
              <label class="field-label" for="tsd-inc">煉丹描寫重點</label>
              <textarea id="tsd-inc" class="textarea" rows="3" maxlength="500" placeholder="輸入詞條特徵與描寫重點…">${escapeHtml(incVal)}</textarea>
              <div id="tsd-subj-warn" class="ts-subj-warn hidden">${icon('warn', 'is-xs')}<span>建議改寫為具體視覺特徵</span></div>
            </div>

            <div class="field">
              <label class="field-label" for="tsd-nts">補充關鍵詞</label>
              <input id="tsd-nts" class="input" type="text" maxlength="240" value="${escapeHtml(ntsVal)}" placeholder="關鍵詞，逗號分隔">
            </div>

            <details class="ts-adv-legacy">
              <summary>進階（舊版視覺模型分類）</summary>
              <div class="ts-adv-body">
                <div class="ts-adv-top-row">
                  <label class="ts-switch">
                    <input type="checkbox" id="tsd-ai-enabled" ${aiEnabledVal && !aiSkipVal ? 'checked' : ''} ${aiSkipVal ? 'disabled' : ''}>
                    <span>允許大模型貼標</span>
                  </label>
                  <button type="button" class="btn btn-ghost btn-sm" id="tsd-cleanup-menu-btn">${icon('broom')}<span>大掃除</span></button>
                </div>

                <div class="ts-samples-box" id="tsd-samples-box">
                  <div class="ts-samples-head">
                    <div class="ts-samples-title-wrap">
                      <span class="field-label" style="margin:0">標準樣本</span>
                      <span class="ts-samples-stat">
                        ${posIds.length > 0 || negIds.length > 0
                          ? `正 ${posIds.length}/6${negIds.length > 0 ? ` · 反 ${negIds.length}/4` : ''}`
                          : '未選'}
                      </span>
                    </div>
                    <button type="button" class="btn btn-secondary btn-sm" id="tsd-pick-samples-btn">${icon('image')}<span>選圖</span></button>
                  </div>
                  ${posIds.length > 0 || negIds.length > 0 ? `
                    <div class="ts-samples-strip">
                      ${posIds.map((mid, i) => `
                        <div class="ts-sample-thumb is-pos" title="正樣本 ${i + 1}">
                          <img data-private="1" data-src="/api/media/${encodeURIComponent(mid)}/thumb" alt="" decoding="async">
                          <span class="ts-sample-tag">正</span>
                        </div>
                      `).join('')}
                      ${negIds.map((mid, i) => `
                        <div class="ts-sample-thumb is-neg" title="反例 ${i + 1}">
                          <img data-private="1" data-src="/api/media/${encodeURIComponent(mid)}/thumb" alt="" decoding="async">
                          <span class="ts-sample-tag">反</span>
                        </div>
                      `).join('')}
                    </div>
                  ` : ''}
                  <div id="tsd-anchor-preview" class="ts-anchor-preview ${anchorCore.length > 0 || anchorNeg.length > 0 ? '' : 'hidden'}">
                    ${anchorCore.length > 0 ? `<div class="ts-anchor-row"><span class="ts-anchor-lbl">指紋</span><span class="ts-anchor-tags">${escapeHtml(anchorCore.slice(0, 8).join(', '))}</span></div>` : ''}
                    ${anchorNeg.length > 0 ? `<div class="ts-anchor-row"><span class="ts-anchor-lbl is-neg">反例</span><span class="ts-anchor-tags">${escapeHtml(anchorNeg.slice(0, 5).join(', '))}</span></div>` : ''}
                  </div>
                </div>

                <div class="field">
                  <label class="field-label" for="tsd-exc">排除什麼</label>
                  <textarea id="tsd-exc" class="textarea" rows="2" maxlength="300" placeholder="不包含的情況…">${escapeHtml(excVal)}</textarea>
                </div>

                <div class="ts-rule-helper-btns ts-adv-btns">
                  <button type="button" class="btn ${isDraftingHere ? 'btn-danger-outline' : 'btn-secondary'} btn-sm" id="tsd-draft-btn" ${(!canDraft && !isDraftingHere) ? 'disabled' : ''}>
                    ${isDraftingHere ? `${icon('stop')}<span>停止起草</span>` : `${icon('ai')}<span>看圖起草</span>`}
                  </button>
                  <button type="button" class="btn ${isDryRunningHere ? 'btn-danger-outline' : 'btn-secondary'} btn-sm" id="tsd-dry-run">
                    ${isDryRunningHere ? `${icon('stop')}<span>停止試測</span>` : `${icon('flask')}<span>試測 5 張</span>`}
                  </button>
                  ${!aiSkipVal && tag.count > 0 ? `<button type="button" class="btn btn-secondary btn-sm" id="tsd-rescan-tag-btn">${icon('refresh')}<span>補辨識</span></button>` : ''}
                  <button type="button" class="btn btn-ghost btn-sm" id="tsd-ask-ai-btn">問 AI 詞彙</button>
                </div>

                <div id="tsd-dryrun-slot" class="ts-dryrun-slot ${dryRunResults ? '' : 'hidden'}"></div>

                <div class="ts-group-row">
                  <div class="field" style="flex:1;margin-bottom:0">
                    <label class="field-label" for="tsd-group">分組</label>
                    <input id="tsd-group" class="input" type="text" maxlength="32" value="${escapeHtml(groupVal)}" placeholder="例：畫風">
                  </div>
                  <label class="ts-switch" style="align-self:flex-end;padding-bottom:10px">
                    <input type="checkbox" id="tsd-mutex" ${mutexVal ? 'checked' : ''}>
                    <span>同組互斥</span>
                  </label>
                </div>

                ${tag.has_profile ? `
                  <div class="ts-old-profile-warn">
                    <div class="ts-old-profile-text">
                      <strong>舊版特徵卡：</strong>
                      <span>${escapeHtml(tag.ai_profile)}</span>
                    </div>
                    <button type="button" class="btn btn-danger-mini" id="tsd-clear-profile">清除</button>
                  </div>
                ` : ''}
              </div>
            </details>

            <div class="ts-save-bar">
              <button type="submit" class="btn btn-secondary btn-sm" id="tsd-save-btn">儲存</button>
              ${hasNext
                ? `<button type="button" class="btn btn-primary btn-sm" id="tsd-save-next" style="flex:1"><span>儲存並下一個</span>${icon('arrowRight', 'is-sm')}</button>`
                : `<button type="submit" class="btn btn-primary btn-sm" style="flex:1">儲存並完成</button>`
              }
            </div>
          </form>

          <div class="ts-danger-foot">
            <button type="button" class="btn btn-danger-mini" id="tsd-delete-btn">刪除標籤</button>
          </div>
        </div>
      `}
    </div>
  `;

  observeThumbImages(host);

  const nameEl = host.querySelector('#tsd-name');
  const incEl = host.querySelector('#tsd-inc');
  const warnEl = host.querySelector('#tsd-subj-warn');

  const checkSubjective = () => {
    if (!incEl || !warnEl) return;
    warnEl.classList.toggle('hidden', !SUBJECTIVE_RE.test(incEl.value || ''));
  };

  const captureDraft = () => {
    const s = getOrCreateTagSession(tag.id);
    const prev = s.draft || {};
    s.draft = {
      name: nameEl?.value ?? prev.name ?? tag.name,
      ai_enabled: host.querySelector('#tsd-ai-enabled')
        ? Boolean(host.querySelector('#tsd-ai-enabled').checked)
        : (prev.ai_enabled ?? Boolean(tag.ai_enabled)),
      ai_skip_media: host.querySelector('#tsd-ai-skip-media')
        ? Boolean(host.querySelector('#tsd-ai-skip-media').checked)
        : (prev.ai_skip_media ?? Boolean(tag.ai_skip_media)),
      pinned: host.querySelector('#tsd-pinned')
        ? Boolean(host.querySelector('#tsd-pinned').checked)
        : (prev.pinned ?? Boolean(tag.pinned)),
      include: incEl ? incEl.value : (prev.include ?? (tag.ai_rule_include || tag.ai_prompt || '')),
      exclude: host.querySelector('#tsd-exc')
        ? host.querySelector('#tsd-exc').value
        : (prev.exclude ?? (tag.ai_rule_exclude || '')),
      notes: host.querySelector('#tsd-nts')
        ? host.querySelector('#tsd-nts').value
        : (prev.notes ?? (tag.ai_rule_notes || '')),
      ai_group: host.querySelector('#tsd-group')
        ? host.querySelector('#tsd-group').value
        : (prev.ai_group ?? (tag.ai_group || '')),
      ai_mutually_exclusive: host.querySelector('#tsd-mutex')
        ? Boolean(host.querySelector('#tsd-mutex').checked)
        : (prev.ai_mutually_exclusive ?? Boolean(tag.ai_mutually_exclusive)),
      dirty: true,
    };
    notifyStudioState();
  };

  host.querySelectorAll('[data-ts-tab]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const nextTab = btn.dataset.tsTab;
      if (!nextTab || nextTab === detailTab) return;
      onTabChange?.(nextTab);
    });
  });

  nameEl?.addEventListener('input', captureDraft);
  nameEl?.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') {
      e.preventDefault();
      nameEl.blur();
    }
  });
  nameEl?.addEventListener('blur', async () => {
    if (tag.is_format_tag) return;
    const nextName = nameEl.value.trim();
    if (!nextName || nextName === tag.name) return;
    try {
      const updated = await api.updateTag(tag.id, { name: nextName });
      upsertTagInState(updated);
      tag.name = updated.name;
      const s = getStudioSession(tag.id);
      if (s?.draft) s.draft.name = updated.name;
      events.emit('tags:changed', { silent: true });
      toast(`已更名為「${updated.name}」`);
      onRefreshList?.();
    } catch (err) {
      toast(err.detail || '更名失敗', true);
      nameEl.value = tag.name;
    }
  });

  host.querySelector('#tsd-pinned')?.addEventListener('change', async (e) => {
    const nextPin = Boolean(e.target.checked);
    try {
      const updated = await api.updateTag(tag.id, { pinned: nextPin });
      upsertTagInState(updated);
      const s = getStudioSession(tag.id);
      if (s?.draft) s.draft.pinned = nextPin;
      events.emit('tags:changed', { silent: true });
      toast(nextPin ? `已釘選「${tag.name}」` : '已取消釘選');
      onRefreshList?.();
    } catch (err) {
      e.target.checked = !nextPin;
      toast(err.detail || '切換失敗', true);
    }
  });

  host.querySelector('#tsd-ai-skip-media')?.addEventListener('change', async (e) => {
    const checked = Boolean(e.target.checked);
    try {
      const patch = checked ? { ai_skip_media: true, ai_enabled: false } : { ai_skip_media: false };
      const updated = await api.updateTag(tag.id, patch);
      upsertTagInState(updated);
      const s = getStudioSession(tag.id);
      if (s?.draft) {
        s.draft.ai_skip_media = checked;
        if (checked) s.draft.ai_enabled = false;
      }
      events.emit('tags:changed', { silent: true });
      toast(checked ? '已設免AI' : '已恢復AI參與');
      onRefreshList?.();
      onRefreshDetail?.();
    } catch (err) {
      e.target.checked = !checked;
      toast(err.detail || '切換失敗', true);
    }
  });

  checkSubjective();
  incEl?.addEventListener('input', () => { checkSubjective(); captureDraft(); });
  ['#tsd-exc', '#tsd-nts', '#tsd-group'].forEach((sel) => {
    host.querySelector(sel)?.addEventListener('input', captureDraft);
  });
  ['#tsd-ai-enabled', '#tsd-mutex'].forEach((sel) => {
    host.querySelector(sel)?.addEventListener('change', captureDraft);
  });

  host.querySelector('#tsd-cleanup-menu-btn')?.addEventListener('click', () => onOpenCleanup?.());
  host.querySelector('#tsd-rescan-tag-btn')?.addEventListener('click', () => {
    openTaggedRescanSheet({ useSubmodal: true, presetTagIds: [tag.id] });
  });
  host.querySelector('#tsd-cover-btn')?.addEventListener('click', () => onOpenCover?.(tag));
  host.querySelector('#tsd-merge-btn')?.addEventListener('click', () => onOpenMerge?.(tag));
  host.querySelector('#tsd-triage-ai')?.addEventListener('click', () => {
    closeModal();
    onOpenTriageForTagAi?.(tag);
  });

  host.querySelector('#tsd-confirm-ai')?.addEventListener('click', async (e) => {
    e.currentTarget.disabled = true;
    try {
      const res = await api.confirmTagAiLinks(tag.id);
      toast(`已轉人工 ${res.confirmed_count} 筆`);
      await onReloadShell?.();
    } catch (err) {
      toast(err.detail || '操作失敗', true);
      e.currentTarget.disabled = false;
    }
  });

  host.querySelector('#tsd-clear-ai')?.addEventListener('click', async () => {
    const ok = await confirmDanger({
      title: `拔除「${tag.name}」的 AI 貼標？`,
      message: `將移除 ${tag.ai_count} 筆 AI 關聯，保留人工標記。`,
      confirmText: '拔除',
    });
    if (!ok) return;
    try {
      const res = await api.clearTagAiLinks(tag.id);
      toast(`已拔除 ${res.removed_count} 筆`);
      await onReloadShell?.();
    } catch (err) {
      toast(err.detail || '拔除失敗', true);
    }
  });

  host.querySelector('#tsd-clear-profile')?.addEventListener('click', async () => {
    try {
      const updated = await api.updateTagAiProfile(tag.id, '');
      upsertTagInState(updated);
      toast('已清除舊特徵卡');
      onRefreshList?.();
      onRefreshDetail?.();
    } catch (err) {
      toast(err.detail || '清除失敗', true);
    }
  });

  host.querySelector('#tsd-ask-ai-btn')?.addEventListener('click', () => {
    closeModal();
    onOpenAiChat?.(`請協助為標籤「${tag.name}」建議煉丹描寫重點與補充關鍵詞。`);
  });

  host.querySelector('#tsd-pick-samples-btn')?.addEventListener('click', () => {
    onOpenSamplesPicker?.(tag);
  });

  host.querySelector('#tsd-draft-btn')?.addEventListener('click', () => {
    runTagDraftTask({
      tag,
      bumpActivity,
      getExternalBusyTask,
      onRefreshUI: ({ bannerOnly }) => {
        onRefreshBanner?.();
        if (!bannerOnly) {
          onRefreshList?.();
          onRefreshDetail?.();
        }
      },
      onReopenTag,
    });
  });

  host.querySelector('#tsd-dry-run')?.addEventListener('click', () => {
    runTagDryRunTask({
      tag,
      rulePayload: {
        rule_include: incEl?.value || '',
        rule_exclude: host.querySelector('#tsd-exc')?.value || '',
        rule_notes: host.querySelector('#tsd-nts')?.value || '',
        limit: 5,
      },
      bumpActivity,
      getExternalBusyTask,
      onRefreshUI: ({ bannerOnly }) => {
        onRefreshBanner?.();
        if (!bannerOnly) {
          onRefreshList?.();
          onRefreshDetail?.();
        }
      },
      onReopenTag,
    });
  });

  async function saveCurrent(goNext = false) {
    const s = getStudioSession(tag.id)?.draft || {};
    const aiSkip = host.querySelector('#tsd-ai-skip-media')
      ? Boolean(host.querySelector('#tsd-ai-skip-media').checked)
      : Boolean(tag.ai_skip_media);
    const patch = {
      name: nameEl?.value.trim() || tag.name,
      ai_enabled: aiSkip
        ? false
        : (host.querySelector('#tsd-ai-enabled')
          ? Boolean(host.querySelector('#tsd-ai-enabled').checked)
          : Boolean(s.ai_enabled ?? tag.ai_enabled)),
      ai_skip_media: aiSkip,
      pinned: host.querySelector('#tsd-pinned')
        ? Boolean(host.querySelector('#tsd-pinned').checked)
        : Boolean(tag.pinned),
      ai_rule_include: incEl ? incEl.value : (s.include ?? (tag.ai_rule_include || tag.ai_prompt || '')),
      ai_rule_exclude: host.querySelector('#tsd-exc')
        ? host.querySelector('#tsd-exc').value
        : (s.exclude ?? (tag.ai_rule_exclude || '')),
      ai_rule_notes: host.querySelector('#tsd-nts')
        ? host.querySelector('#tsd-nts').value
        : (s.notes ?? (tag.ai_rule_notes || '')),
      ai_group: host.querySelector('#tsd-group')
        ? host.querySelector('#tsd-group').value
        : (s.ai_group ?? (tag.ai_group || '')),
      ai_mutually_exclusive: host.querySelector('#tsd-mutex')
        ? Boolean(host.querySelector('#tsd-mutex').checked)
        : Boolean(s.ai_mutually_exclusive ?? tag.ai_mutually_exclusive),
    };
    try {
      const updated = await api.updateTag(tag.id, patch);
      upsertTagInState(updated);
      const sess = getStudioSession(tag.id);
      if (sess) sess.draft = null;
      notifyStudioState();
      events.emit('tags:changed', { silent: true });
      toast(`已儲存「${updated.name}」`);
      if (goNext && curIdx >= 0 && curIdx + 1 < list.length) {
        onSelectTag?.(list[curIdx + 1].id);
      }
      onRefreshBanner?.();
      onRefreshList?.();
      onRefreshDetail?.();
    } catch (err) {
      toast(err.detail || '儲存失敗', true);
    }
  }

  const form = host.querySelector('#tsd-rule-form');
  form?.addEventListener('submit', (e) => {
    e.preventDefault();
    saveCurrent(false);
  });
  host.querySelector('#tsd-save-next')?.addEventListener('click', () => saveCurrent(true));
  form?.addEventListener('keydown', (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') {
      e.preventDefault();
      saveCurrent(curIdx >= 0 && curIdx + 1 < list.length);
    }
  });

  host.querySelector('#tsd-delete-btn')?.addEventListener('click', async () => {
    const ok = await confirmDanger({
      title: `刪除標籤「${tag.name}」？`,
      message: '僅移除標籤與關聯。',
      confirmText: '刪除',
    });
    if (!ok) return;
    try {
      await api.deleteTag(tag.id);
      if (tag.cover_url) invalidateThumbUrl(tag.cover_url);
      toast(`已刪除「${tag.name}」`);
      await onAfterDeleteTag?.();
    } catch (err) {
      toast(err.detail || '刪除失敗', true);
    }
  });

  if (dryRunResults) {
    renderDryRunResults(host.querySelector('#tsd-dryrun-slot'), dryRunResults, {
      tagId: tag.id,
      getActiveTagId: () => activeTagId,
    });
  }

  if (!tag.is_format_tag && !aiSkipVal && detailTab === 'wd') {
    const panelHost = host.querySelector('#ts-wd-panel-host');
    const inspHost = dom.modalRoot.querySelector('#ts-wd-inspector');
    if (panelHost) {
      const panel = mountWdTagPanel({
        container: panelHost,
        inspectorHost: inspHost,
        tag,
        status: wdStatus,
        draftStore: getWdDraftStore(),
        onRuleSaved: () => {
          onRefreshList?.();
          onWdStatusChange?.(wdStatus);
        },
        onStatusChanged: (nextStatus) => {
          onWdStatusChange?.(nextStatus);
        },
        onClassified: () => {
          onRefreshList?.();
          onWdStatusChange?.(wdStatus);
        },
      });
      onMountWdPanel?.(panel);
    }
  }
}
