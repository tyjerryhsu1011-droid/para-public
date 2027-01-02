// WD-Eva02 / Camie 特徵統計與純程式碼規則面板（嵌入 Tag Studio 分頁）

import { api, escapeHtml } from '../api.js';
import { confirmDanger } from '../core/modal_manager.js';
import { applyTagsPayload, events, findTagById, upsertTagInState } from '../core/store.js';
import { ICONS } from '../ui/icons.js';
import { toast } from '../ui/toast.js';
import { createWdInspector } from './wd_stats/wd_inspector.js';
import { ensureWdDictLoaded, isWdDictLoaded, isWdZhEnabled, setWdZhEnabled } from './wd_stats/wd_i18n.js';
import {
  cloneRule,
  formatFeatTitle,
  formatWdRuleCompact,
  isRuleActive,
  renderFeatLabel,
  renderWdFeatureList,
  renderWdPreviewBox,
  renderWdRuleCard,
  rulesEqual,
} from './wd_stats/wd_rule_preview.js';

export { formatWdRuleCompact };

// 掛載單一標籤的 WD 特徵統計與純碼規則面板，供 Tag Studio 分頁與獨立彈窗共用
export function mountWdTagPanel({
  container,
  inspectorHost = null,
  tag,
  status = null,
  draftStore = null,
  onRuleSaved = null,
  onStatusChanged = null,
  onClassified = null,
} = {}) {
  if (!container || !tag?.id) {
    return { unmount() {}, setStatus() {}, refresh() {}, getRule: () => cloneRule({}), isDirty: () => false };
  }

  const tagId = tag.id;
  const inspEl = inspectorHost || container.closest('.sheet')?.querySelector('.wd-inspector') || container;
  const draftRules = draftStore instanceof Map ? draftStore : new Map();
  let curStatus = status;
  let savedRule = cloneRule(tag.wd_rule);
  let statsData = null;
  let previewData = null;
  let previewTab = 'new'; // 'new' | 'missed' | 'hide'
  let searchQuery = '';
  let sortMode = 'diff'; // 'diff' | 'in_rate' | 'selected'
  let onlySelected = false;
  const NOISE_PRESETS = [
    { key: 'hide_characters', label: '隱藏角色名' },
    { key: 'hide_ratings', label: '隱藏分級' },
    { key: 'hide_censor', label: '隱藏馬賽克' },
    { key: 'hide_background', label: '隱藏背景' },
    { key: 'hide_hair', label: '隱藏髮色' },
    { key: 'hide_eyes', label: '隱藏瞳色' },
    { key: 'hide_people', label: '隱藏人數' },
  ];
  const makeDefaultNoiseFilter = () => ({
    ...Object.fromEntries(NOISE_PRESETS.map((p) => [p.key, false])),
    ignored_tags: [],
  });
  let noiseOpen = false;
  let noiseFilter = (status?.noise_filter && typeof status.noise_filter === 'object')
    ? { ...makeDefaultNoiseFilter(), ...status.noise_filter, ignored_tags: [...(status.noise_filter.ignored_tags || [])] }
    : makeDefaultNoiseFilter();
  let unmounted = false;
  let previewDebounce = null;
  let localPollTimer = null;
  let statsSeq = 0;
  let previewSeq = 0;

  function stopLocalPoll() {
    if (localPollTimer) {
      clearInterval(localPollTimer);
      localPollTimer = null;
    }
  }

  function startLocalPoll() {
    if (localPollTimer || unmounted) return;
    localPollTimer = setInterval(async () => {
      if (unmounted) {
        stopLocalPoll();
        return;
      }
      try {
        const next = await api.getWdStatus();
        if (unmounted) {
          stopLocalPoll();
          return;
        }
        curStatus = next;
        onStatusChanged?.(curStatus);
        renderRuleCard();
        if (!next.running) {
          stopLocalPoll();
          if (next.last_summary) toast(next.last_summary, Boolean(next.last_error));
          await Promise.all([loadStats(), runPreview()]);
        }
      } catch { /* 略過單次輪詢失敗 */ }
    }, 1200);
  }

  function getTag() {
    return findTagById(tagId) || tag;
  }

  function getRule() {
    if (draftRules.has(tagId)) return draftRules.get(tagId);
    return cloneRule(savedRule);
  }

  function isDirty() {
    if (!draftRules.has(tagId)) return false;
    return !rulesEqual(draftRules.get(tagId), savedRule);
  }

  const inspector = createWdInspector({
    inspEl,
    getRule,
    onSetFeatureRole: (feat, role) => setFeatureRole(feat, role),
    onRemoveFromTag: (mediaId, btn) => removeMissedMediaIds([mediaId], { askConfirm: false, btn }),
    onIgnoreTag: (feat) => applyNoisePatch({ add_tags: [feat] }, `已全域屏蔽「${formatFeatTitle(feat)}」`),
    isUnmounted: () => unmounted,
  });

  function countNoiseActive(nf) {
    if (!nf) return 0;
    let n = 0;
    for (const p of NOISE_PRESETS) {
      if (nf[p.key]) n += 1;
    }
    return n + (Array.isArray(nf.ignored_tags) ? nf.ignored_tags.length : 0);
  }

  async function applyNoisePatch(patch, okMsg = '') {
    try {
      const updated = await api.patchWdNoiseFilter(patch);
      noiseFilter = updated;
      if (curStatus && typeof curStatus === 'object') {
        curStatus = { ...curStatus, noise_filter: updated };
      }
      renderNoisePanel();
      if (okMsg) toast(okMsg);
      if (!unmounted) {
        await Promise.all([loadStats(), runPreview()]);
      }
      return true;
    } catch (err) {
      toast(err?.detail || '更新降噪設定失敗', true);
      return false;
    }
  }

  async function removeMissedMediaIds(mediaIds, { askConfirm = false, btn = null } = {}) {
    const ids = [...new Set((Array.isArray(mediaIds) ? mediaIds : []).map((x) => String(x || '').trim()).filter(Boolean))];
    if (ids.length === 0) return false;
    const latestTag = getTag();
    const tagName = latestTag?.name || '此標籤';
    if (askConfirm) {
      const ok = await confirmDanger({
        title: `從 ${ids.length} 張圖移除「${tagName}」？`,
        message: '僅移除這批漏掉圖片上的此標籤，不會刪除圖片檔案本身。',
        confirmText: '移除標籤',
      });
      if (!ok) return false;
    }
    if (btn) btn.disabled = true;
    try {
      await api.batchUpdateMediaTags({
        media_ids: ids,
        remove_tag_ids: [tagId],
      });
      const freshTags = await api.listTags(false).catch(() => null);
      if (freshTags) applyTagsPayload(freshTags);
      events.emit('tags:changed', { silent: false });
      events.emit('media:changed');
      onClassified?.({ removed_links: ids.length });
      toast(ids.length === 1 ? `已從此圖移除「${tagName}」` : `已從 ${ids.length} 張漏掉圖片移除「${tagName}」`);
      if (!unmounted) {
        await Promise.all([loadStats(), runPreview()]);
      }
      return true;
    } catch (err) {
      toast(err?.detail || '移除標籤失敗', true);
      return false;
    } finally {
      if (btn && btn.isConnected) btn.disabled = false;
    }
  }

  function setFeatureRole(featRaw, nextRole) {
    const feat = String(featRaw || '').trim().toLowerCase();
    if (!feat) return;
    const cur = cloneRule(getRule());
    const already =
      (nextRole === 'must' && cur.must.includes(feat))
      || (nextRole === 'any' && cur.any.includes(feat))
      || (nextRole === 'not' && cur.not.includes(feat));

    cur.must = cur.must.filter((x) => x !== feat);
    cur.any = cur.any.filter((x) => x !== feat);
    cur.not = cur.not.filter((x) => x !== feat);
    if (!already && nextRole) {
      if (nextRole === 'must') cur.must.push(feat);
      else if (nextRole === 'any') cur.any.push(feat);
      else if (nextRole === 'not') cur.not.push(feat);
    }
    draftRules.set(tagId, cur);
    renderRuleCard();
    renderFeatureList();
    inspector.renderIfOpen();
    schedulePreview();
  }

  function setMinScore(val) {
    const num = Number(val);
    if (!Number.isFinite(num)) return;
    const cur = cloneRule(getRule());
    cur.min_score = num;
    draftRules.set(tagId, cur);
    renderRuleCard();
    loadStats(num);
    schedulePreview();
  }

  function schedulePreview() {
    if (previewDebounce) clearTimeout(previewDebounce);
    previewDebounce = setTimeout(() => {
      previewDebounce = null;
      runPreview();
    }, 65);
  }

  async function loadStats(minScoreOverride = null) {
    if (unmounted) return;
    const mySeq = ++statsSeq;
    const rule = getRule();
    const ms = minScoreOverride !== null ? minScoreOverride : rule.min_score;
    const listEl = container.querySelector('[data-wd-feat-list]');
    if (listEl && !statsData) {
      listEl.innerHTML = `<div class="wd-empty-box">統計載入中…</div>`;
    }
    try {
      const res = await api.getTagWdStats(tagId, { min_score: ms, limit: 260 });
      if (unmounted || mySeq !== statsSeq) return;
      statsData = res;
      if (res.noise_filter && typeof res.noise_filter === 'object') {
        noiseFilter = res.noise_filter;
      }
      savedRule = cloneRule(res.wd_rule);
      if (!draftRules.has(tagId)) {
        draftRules.set(tagId, cloneRule(res.wd_rule));
      }
      renderRuleCard();
      renderNoisePanel();
      renderFeatureList();
    } catch (err) {
      if (unmounted || mySeq !== statsSeq) return;
      if (listEl) listEl.innerHTML = `<div class="form-error">${escapeHtml(err.detail || '統計讀取失敗')}</div>`;
    }
  }

  async function runPreview() {
    if (unmounted) return;
    const mySeq = ++previewSeq;
    const rule = getRule();
    try {
      const res = await api.previewTagWdRule(tagId, rule, 48);
      if (unmounted || mySeq !== previewSeq) return;
      previewData = res;
      renderPreviewBox();
    } catch (err) {
      if (unmounted || mySeq !== previewSeq) return;
      const box = container.querySelector('[data-wd-preview-box]');
      if (box) box.innerHTML = `<div class="form-error">${escapeHtml(err.detail || '試算失敗')}</div>`;
    }
  }

  async function saveRule({ silent = false } = {}) {
    const rule = cloneRule(getRule());
    const updatedTag = await api.saveTagWdRule(tagId, rule);
    upsertTagInState(updatedTag);
    savedRule = cloneRule(updatedTag.wd_rule);
    draftRules.delete(tagId);
    const nextStatus = await api.getWdStatus().catch(() => curStatus);
    if (nextStatus && nextStatus !== curStatus) {
      curStatus = nextStatus;
      onStatusChanged?.(curStatus);
    }
    events.emit('tags:changed', { silent: true });
    onRuleSaved?.(updatedTag);
    renderRuleCard();
    if (!silent) {
      toast(isRuleActive(updatedTag.wd_rule)
        ? `已儲存「${updatedTag.name}」規則`
        : `已清空「${updatedTag.name}」規則`);
    }
    return updatedTag;
  }

  function renderRuleCard() {
    const rule = getRule();
    renderWdRuleCard({
      card: container.querySelector('[data-wd-rule-card]'),
      curTag: getTag(),
      rule,
      dirty: isDirty(),
      statsData,
      curStatus,
      onRemoveRole: (feat, role) => setFeatureRole(feat, role),
      onSetMinScore: (val) => setMinScore(val),
      onClear: () => {
        draftRules.set(tagId, { must: [], any: [], not: [], min_score: rule.min_score, enabled: true });
        renderRuleCard();
        renderFeatureList();
        inspector.renderIfOpen();
        schedulePreview();
      },
      onRescanTag: async (btn) => {
        const latest = getTag();
        const engName = curStatus?.wd_engine?.name || '目前底模';
        const cnt = statsData ? Number(statsData.tag_total_images || 0) : Number(latest?.count || 0);
        const ok = await confirmDanger({
          title: `以「${engName}」重掃「${latest?.name || '此標籤'}」？`,
          message: `將使用 ${engName} 重新萃取此標籤的 ${cnt} 張靜態圖特徵詞條（純 CPU 背景執行）。`,
          confirmText: '開始重掃',
        });
        if (!ok) return;
        btn.disabled = true;
        try {
          const res = await api.startWdExtract({ force: true, tag_id: tagId, auto_apply_rules: false });
          curStatus = res.status || curStatus;
          onStatusChanged?.(curStatus);
          renderRuleCard();
          toast(`已開始重掃「${latest?.name || ''}」(${engName})`);
          if (typeof onStatusChanged !== 'function') startLocalPoll();
        } catch (err) {
          toast(err?.detail || '啟動重掃失敗', true);
          if (btn.isConnected) btn.disabled = false;
        }
      },
      onSave: async (btn) => {
        btn.disabled = true;
        try {
          await saveRule({ silent: false });
        } catch (err) {
          toast(err.detail || '儲存失敗', true);
        } finally {
          if (!unmounted) btn.disabled = false;
        }
      },
      onApplyOne: async (btn) => {
        btn.disabled = true;
        try {
          if (isDirty()) await saveRule({ silent: true });
          const res = await api.runWdClassify({ tag_ids: [tagId], only_untagged: false, dry_run: false });
          const latest = getTag();
          toast(res.added_links > 0 ? `「${latest.name}」已補標 +${res.added_links}` : `「${latest.name}」無新增命中`);
          const [freshTags, freshStatus] = await Promise.all([
            api.listTags(false),
            api.getWdStatus(),
          ]);
          applyTagsPayload(freshTags);
          curStatus = freshStatus;
          events.emit('tags:changed', { silent: false });
          events.emit('media:changed');
          onStatusChanged?.(curStatus);
          onClassified?.(res);
          if (!unmounted) {
            await loadStats();
            await runPreview();
          }
        } catch (err) {
          toast(err.detail || '補標失敗', true);
        } finally {
          if (!unmounted) btn.disabled = false;
        }
      },
    });
  }

  function renderPreviewBox() {
    const curTagName = getTag()?.name || '';
    renderWdPreviewBox({
      box: container.querySelector('[data-wd-preview-box]'),
      curTagName,
      rule: getRule(),
      previewData,
      previewTab,
      onChangeTab: (nextTab) => {
        previewTab = nextTab;
        renderPreviewBox();
      },
      onQuickNot: (feat) => setFeatureRole(feat, 'not'),
      onInspectMedia: (mediaId, thumbUrl, fromMissed) => inspector.open(mediaId, thumbUrl, {
        canRemoveTag: Boolean(fromMissed),
        tagName: curTagName,
      }),
      onRemoveMissed: (mediaId, btn) => removeMissedMediaIds([mediaId], { askConfirm: false, btn }),
      onRemoveAllMissed: (allIds, btn) => removeMissedMediaIds(allIds, { askConfirm: true, btn }),
    });
  }

  function renderNoisePanel() {
    const toggleBtn = container.querySelector('[data-wd-noise-toggle]');
    const activeCnt = countNoiseActive(noiseFilter);
    if (toggleBtn) {
      toggleBtn.classList.toggle('active', noiseOpen || activeCnt > 0);
      toggleBtn.textContent = activeCnt > 0 ? `降噪·${activeCnt}` : '降噪';
    }
    const panel = container.querySelector('[data-wd-noise-panel]');
    if (!panel) return;
    if (!noiseOpen) {
      panel.classList.add('hidden');
      panel.innerHTML = '';
      return;
    }
    const filteredOut = Number(statsData?.filtered_out_count || 0);
    const ignoredList = Array.isArray(noiseFilter?.ignored_tags) ? noiseFilter.ignored_tags : [];
    panel.classList.remove('hidden');
    panel.innerHTML = `
      <div class="wd-noise-head">
        <span class="wd-noise-title">全域降噪（全標籤共用・不刪原始詞條${filteredOut > 0 ? ` · 本標已濾 ${filteredOut} 詞` : ''}）</span>
        ${ignoredList.length > 0 ? '<button type="button" class="btn btn-ghost btn-sm" data-wd-noise-clear-manual>清空手動屏蔽</button>' : ''}
      </div>
      <div class="wd-noise-toggles">
        ${NOISE_PRESETS.map((p) => `
          <button type="button" class="wd-ptab-btn ${noiseFilter?.[p.key] ? 'active' : ''}" data-wd-noise-cat="${p.key}">${p.label}</button>
        `).join('')}
      </div>
      ${ignoredList.length > 0 ? `
        <div class="wd-noise-manual">
          <span class="wd-noise-sub">已手動屏蔽（${ignoredList.length}）：</span>
          <div class="wd-chip-wrap">
            ${ignoredList.map((t) => `
              <button type="button" class="wd-noise-chip" data-wd-unignore="${escapeHtml(t)}" title="點擊解除屏蔽 · ${escapeHtml(formatFeatTitle(t))}">
                ${renderFeatLabel(t, { showEn: false })}<span class="wd-chip-x">×</span>
              </button>
            `).join('')}
          </div>
        </div>
      ` : '<div class="wd-noise-sub">提示：點下方任何詞條最右側的 ⊘ 即可一鍵加入全域屏蔽。</div>'}
    `;

    panel.querySelectorAll('[data-wd-noise-cat]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const k = btn.dataset.wdNoiseCat;
        if (!k) return;
        applyNoisePatch({ [k]: !Boolean(noiseFilter?.[k]) });
      });
    });
    panel.querySelectorAll('[data-wd-unignore]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const t = btn.dataset.wdUnignore;
        if (t) applyNoisePatch({ remove_tags: [t] }, `已解除屏蔽「${formatFeatTitle(t)}」`);
      });
    });
    panel.querySelector('[data-wd-noise-clear-manual]')?.addEventListener('click', () => {
      applyNoisePatch({ ignored_tags: [] }, '已清空手動屏蔽詞');
    });
  }

  function renderFeatureList() {
    renderWdFeatureList({
      listEl: container.querySelector('[data-wd-feat-list]'),
      curStatus,
      statsData,
      rule: getRule(),
      noiseFilter,
      searchQuery,
      sortMode,
      onlySelected,
      onSetRole: (feat, role) => setFeatureRole(feat, role),
      onIgnoreTag: (feat) => applyNoisePatch({ add_tags: [feat] }, `已全域屏蔽「${formatFeatTitle(feat)}」`),
    });
  }

  container.innerHTML = `
    <div class="wd-panel">
      <div class="wd-rule-card" data-wd-rule-card></div>
      <div class="wd-preview-box" data-wd-preview-box></div>
      <div class="wd-feat-section">
        <div class="wd-feat-toolbar">
          <div class="search-input-wrap wd-search-wrap">
            <span class="search-input-icon">${ICONS.search}</span>
            <input class="input wd-search-input" data-wd-feat-search type="search" placeholder="搜中／英詞條…" autocomplete="off">
          </div>
          <div class="wd-toolbar-right">
            <select class="ts-sort-select wd-sort-sel" data-wd-feat-sort>
              <option value="diff">區分度</option>
              <option value="in_rate">出現率</option>
              <option value="selected">已勾選</option>
            </select>
            <button type="button" class="wd-ptab-btn" data-wd-only-sel>已勾選</button>
            <button type="button" class="wd-ptab-btn" data-wd-noise-toggle title="全域降噪：整類隱藏角色／馬賽克／髮色與管理屏蔽詞">降噪</button>
            <button type="button" class="wd-ptab-btn ${isWdZhEnabled() ? 'active' : ''}" data-wd-lang-toggle title="切換繁體中文對照／純英文顯示">${isWdZhEnabled() ? '中' : 'EN'}</button>
          </div>
        </div>
        <div class="wd-noise-panel hidden" data-wd-noise-panel></div>
        <div class="wd-feat-list" data-wd-feat-list></div>
      </div>
    </div>
  `;

  container.querySelector('[data-wd-feat-search]')?.addEventListener('input', (e) => {
    searchQuery = e.target.value || '';
    renderFeatureList();
  });
  container.querySelector('[data-wd-feat-sort]')?.addEventListener('change', (e) => {
    sortMode = e.target.value || 'diff';
    renderFeatureList();
  });
  container.querySelector('[data-wd-only-sel]')?.addEventListener('click', (e) => {
    onlySelected = !onlySelected;
    e.currentTarget.classList.toggle('active', onlySelected);
    renderFeatureList();
  });
  container.querySelector('[data-wd-noise-toggle]')?.addEventListener('click', () => {
    noiseOpen = !noiseOpen;
    renderNoisePanel();
  });
  container.querySelector('[data-wd-lang-toggle]')?.addEventListener('click', (e) => {
    const next = !isWdZhEnabled();
    setWdZhEnabled(next);
    e.currentTarget.classList.toggle('active', next);
    e.currentTarget.textContent = next ? '中' : 'EN';
    renderRuleCard();
    renderPreviewBox();
    renderNoisePanel();
    renderFeatureList();
    inspector.renderIfOpen();
  });

  renderRuleCard();
  renderPreviewBox();
  renderNoisePanel();
  loadStats();
  runPreview();

  // 按需懶載入一次繁體中文詞典，載完即補上所有繁中對照顯示
  if (!isWdDictLoaded()) {
    ensureWdDictLoaded().then(() => {
      if (unmounted) return;
      renderRuleCard();
      renderPreviewBox();
      renderNoisePanel();
      renderFeatureList();
      inspector.renderIfOpen();
    });
  }

  return {
    setStatus(nextStatus) {
      curStatus = nextStatus;
      renderRuleCard();
      renderFeatureList();
    },
    async refresh() {
      await loadStats();
      await runPreview();
    },
    getRule,
    isDirty,
    unmount() {
      unmounted = true;
      stopLocalPoll();
      if (previewDebounce) {
        clearTimeout(previewDebounce);
        previewDebounce = null;
      }
      inspector.close();
    },
  };
}
