// WD-Eva02 特徵統計與純程式碼規則面板（可嵌入 Tag Studio 分頁或獨立視窗共用）

import { api, escapeHtml } from '../api.js';
import { dom } from '../core/dom.js';
import { confirmDanger, openModal, openSubmodal } from '../core/modal_manager.js';
import { applyTagsPayload, events, findTagById, state, upsertTagInState } from '../core/store.js';
import { icon, ICONS } from '../ui/icons.js';
import { toast } from '../ui/toast.js';
import { createWdInspector } from './wd_stats/wd_inspector.js';
import {
  cloneRule,
  formatWdRuleCompact,
  isRuleActive,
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
  let unmounted = false;
  let previewDebounce = null;
  let statsSeq = 0;
  let previewSeq = 0;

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
    isUnmounted: () => unmounted,
  });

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
      const res = await api.getTagWdStats(tagId, { min_score: ms, limit: 180 });
      if (unmounted || mySeq !== statsSeq) return;
      statsData = res;
      savedRule = cloneRule(res.wd_rule);
      if (!draftRules.has(tagId)) {
        draftRules.set(tagId, cloneRule(res.wd_rule));
      }
      renderRuleCard();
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
      const res = await api.previewTagWdRule(tagId, rule, 24);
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
    renderWdPreviewBox({
      box: container.querySelector('[data-wd-preview-box]'),
      rule: getRule(),
      previewData,
      previewTab,
      onChangeTab: (nextTab) => {
        previewTab = nextTab;
        renderPreviewBox();
      },
      onQuickNot: (feat) => setFeatureRole(feat, 'not'),
      onInspectMedia: (mediaId, thumbUrl) => inspector.open(mediaId, thumbUrl),
    });
  }

  function renderFeatureList() {
    renderWdFeatureList({
      listEl: container.querySelector('[data-wd-feat-list]'),
      curStatus,
      statsData,
      rule: getRule(),
      searchQuery,
      sortMode,
      onlySelected,
      onSetRole: (feat, role) => setFeatureRole(feat, role),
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
            <input class="input wd-search-input" data-wd-feat-search type="search" placeholder="篩選或輸入詞條…" autocomplete="off">
          </div>
          <div class="wd-toolbar-right">
            <select class="ts-sort-select wd-sort-sel" data-wd-feat-sort>
              <option value="diff">區分度</option>
              <option value="in_rate">出現率</option>
              <option value="selected">已勾選</option>
            </select>
            <button type="button" class="wd-ptab-btn" data-wd-only-sel>已勾選</button>
          </div>
        </div>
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

  renderRuleCard();
  renderPreviewBox();
  loadStats();
  runPreview();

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
      if (previewDebounce) {
        clearTimeout(previewDebounce);
        previewDebounce = null;
      }
      inspector.close();
    },
  };
}

// 獨立 WD 統計彈窗，複用 mountWdTagPanel
export async function openWdStatsSheet({
  initialTagId = null,
  useSubmodal = true,
  onUpdated = null,
} = {}) {
  const hostRoot = useSubmodal ? dom.submodalRoot : dom.modalRoot;
  const closeAttr = useSubmodal ? 'data-close-submodal' : 'data-close-modal';

  try {
    if (!state.tags || state.tags.length === 0) {
      const fresh = await api.listTags(false);
      applyTagsPayload(fresh);
    }
  } catch { /* 使用記憶體現有標籤 */ }

  let status = null;
  try {
    status = await api.getWdStatus();
  } catch (err) {
    toast(err.detail || '無法讀取 WD 狀態', true);
    return;
  }

  const getCustomTags = () => state.tags.filter((t) => !t.is_format_tag && !t.ai_skip_media);
  const customTags = getCustomTags();
  let activeTagId = (initialTagId && customTags.some((t) => t.id === initialTagId))
    ? initialTagId
    : (customTags[0]?.id || null);

  let closed = false;
  let pollTimer = null;
  let wasRunning = Boolean(status?.running);
  let activePanel = null;
  const draftRules = new Map();

  function cleanup() {
    closed = true;
    activePanel?.unmount?.();
    activePanel = null;
    if (pollTimer) {
      clearInterval(pollTimer);
      pollTimer = null;
    }
  }

  function ensurePolling() {
    if (status?.running && !pollTimer) {
      pollTimer = setInterval(async () => {
        if (closed) {
          cleanup();
          return;
        }
        try {
          const next = await api.getWdStatus();
          if (closed) return;
          const justFinished = wasRunning && !next.running;
          wasRunning = Boolean(next.running);
          status = next;
          renderTopBar();
          activePanel?.setStatus?.(status);
          if (justFinished) {
            clearInterval(pollTimer);
            pollTimer = null;
            if (next.last_summary) toast(next.last_summary, Boolean(next.last_error));
            activePanel?.refresh?.();
          }
        } catch { /* 略過單次輪詢失敗 */ }
      }, 1200);
    } else if (!status?.running && pollTimer) {
      clearInterval(pollTimer);
      pollTimer = null;
    }
  }

  function renderTopBar() {
    const bar = hostRoot.querySelector('#wd-ctrl-bar');
    if (!bar || !status) return;
    const total = Number(status.total_images || 0);
    const scanned = Number(status.scanned_images || 0);
    const unscanned = Number(status.unscanned_images || 0);
    const ruledCount = Number(status.tags_with_wd_rules || 0);
    const pct = status.running
      ? (status.total > 0 ? Math.min(100, Math.round((status.current / status.total) * 100)) : 12)
      : (total > 0 ? Math.min(100, Math.round((scanned / total) * 100)) : 0);

    const sub = hostRoot.querySelector('#wd-sheet-sub');
    if (sub) sub.textContent = `已掃 ${scanned}/${total} · 規則 ${ruledCount}`;

    if (status.running) {
      bar.innerHTML = `
        <div class="wd-ctrl-status">
          <div class="wd-ctrl-line">
            <span class="ai-status-pill is-active">萃取中</span>
            <span class="wd-ctrl-text">${escapeHtml(status.current_label || '處理中…')}</span>
          </div>
          <div class="ai-progress-track"><div class="ai-progress-fill" style="width:${pct}%"></div></div>
        </div>
        <div class="wd-ctrl-actions">
          <button type="button" class="btn btn-danger-outline btn-sm" id="wd-stop-extract">${icon('stop')}<span>停止</span></button>
        </div>
      `;
      bar.querySelector('#wd-stop-extract')?.addEventListener('click', async (e) => {
        e.currentTarget.disabled = true;
        try {
          const res = await api.cancelWdExtract();
          status = res.status || status;
          toast('已送出停止指令');
          renderTopBar();
        } catch (err) {
          toast(err.detail || '無法停止', true);
        }
      });
      return;
    }

    const extractLabel = unscanned > 0 ? `萃取(${unscanned})` : '重掃全庫';
    const extractForce = unscanned === 0;
    bar.innerHTML = `
      <div class="wd-ctrl-status">
        <div class="wd-ctrl-line">
          <span class="wd-stat-pill ${scanned >= total && total > 0 ? 'is-ok' : ''}">${scanned}/${total}</span>
          ${!status.wd_ready ? '<span class="wd-stat-pill is-err">未就緒</span>' : ''}
        </div>
        <div class="ai-progress-track"><div class="ai-progress-fill is-wd" style="width:${pct}%"></div></div>
      </div>
      <div class="wd-ctrl-actions">
        <button type="button" class="btn ${unscanned > 0 ? 'btn-primary' : 'btn-secondary'} btn-sm" id="wd-start-extract" ${status.wd_ready && total > 0 ? '' : 'disabled'}>
          ${icon('bolt')}<span>${extractLabel}</span>
        </button>
        <button type="button" class="btn btn-secondary btn-sm" id="wd-classify-all" ${ruledCount > 0 && scanned > 0 ? '' : 'disabled'}>
          ${icon('checkCircle')}<span>純碼分析</span>
        </button>
      </div>
    `;

    bar.querySelector('#wd-start-extract')?.addEventListener('click', async (e) => {
      if (extractForce) {
        const ok = await confirmDanger({
          title: `重新萃取 ${total} 張詞條？`,
          message: '將重新掃描全庫靜態圖。',
          confirmText: '重新萃取',
        });
        if (!ok) return;
      }
      e.currentTarget.disabled = true;
      try {
        const res = await api.startWdExtract({ force: extractForce, auto_apply_rules: false });
        status = res.status || status;
        wasRunning = true;
        toast('已開始背景萃取');
        renderTopBar();
        ensurePolling();
      } catch (err) {
        toast(err.detail || '無法啟動', true);
        e.currentTarget.disabled = false;
      }
    });

    bar.querySelector('#wd-classify-all')?.addEventListener('click', async (e) => {
      const btn = e.currentTarget;
      btn.disabled = true;
      try {
        const dry = await api.runWdClassify({ only_untagged: false, dry_run: true });
        if (dry.added_links === 0 && dry.removed_links === 0) {
          toast('全庫已符合規則');
          return;
        }
        const ok = await confirmDanger({
          title: `套用 ${dry.active_rules_count} 條規則？`,
          message: `更新 ${dry.updated_media} 張（+${dry.added_links}${dry.removed_links ? ` / −${dry.removed_links}` : ''}）`,
          confirmText: '套用',
        });
        if (!ok) return;
        const res = await api.runWdClassify({ only_untagged: false, dry_run: false });
        toast(`完成：更新 ${res.updated_media} 張（+${res.added_links}）`);
        const [freshTags, freshStatus] = await Promise.all([api.listTags(false), api.getWdStatus()]);
        applyTagsPayload(freshTags);
        status = freshStatus;
        events.emit('tags:changed', { silent: false });
        events.emit('media:changed');
        onUpdated?.();
        renderTopBar();
        renderTagNav();
        activePanel?.setStatus?.(status);
        activePanel?.refresh?.();
      } catch (err) {
        toast(err.detail || '純碼分析失敗', true);
      } finally {
        btn.disabled = false;
      }
    });
  }

  function renderTagNav() {
    const nav = hostRoot.querySelector('#wd-tag-nav');
    if (!nav) return;
    const list = getCustomTags();
    if (list.length === 0) {
      nav.innerHTML = `<div class="wd-empty-box">尚無標籤</div>`;
      return;
    }
    nav.innerHTML = list.map((t) => {
      const rule = draftRules.get(t.id) || t.wd_rule;
      const compact = formatWdRuleCompact(rule);
      const isActive = t.id === activeTagId;
      return `
        <button type="button" class="wd-tag-item ${isActive ? 'active' : ''}" data-wd-tag="${escapeHtml(t.id)}">
          <span class="wd-tag-name">${escapeHtml(t.name)}</span>
          <span class="wd-tag-meta">
            ${compact ? `<span class="wd-tag-pill is-rule">${escapeHtml(compact)}</span>` : ''}
            <span class="wd-tag-cnt">${t.count || 0}</span>
          </span>
        </button>
      `;
    }).join('');

    nav.querySelectorAll('[data-wd-tag]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const nextId = btn.dataset.wdTag;
        if (!nextId || nextId === activeTagId) return;
        activeTagId = nextId;
        renderTagNav();
        mountActiveTag();
      });
    });
  }

  function mountActiveTag() {
    activePanel?.unmount?.();
    activePanel = null;
    const main = hostRoot.querySelector('#wd-main');
    const insp = hostRoot.querySelector('#wd-inspector');
    if (!main) return;
    const tag = activeTagId ? findTagById(activeTagId) : null;
    if (!tag) {
      main.innerHTML = `<div class="wd-empty-box">請選擇標籤</div>`;
      return;
    }
    activePanel = mountWdTagPanel({
      container: main,
      inspectorHost: insp,
      tag,
      status,
      draftStore: draftRules,
      onRuleSaved: (updatedTag) => {
        renderTagNav();
        onUpdated?.(updatedTag);
      },
      onStatusChanged: (nextStatus) => {
        status = nextStatus;
        renderTopBar();
      },
      onClassified: () => {
        renderTagNav();
        onUpdated?.();
      },
    });
  }

  const shellHtml = `
    <div class="sheet wd-sheet">
      <div class="sheet-header wd-header">
        <div class="wd-head-title">
          <h2 class="sheet-title ico-row">${icon('barChart', 'is-md')}<span>WD 統計</span></h2>
          <div class="ts-subtitle" id="wd-sheet-sub">載入中…</div>
        </div>
        <button type="button" class="icon-btn" ${closeAttr} aria-label="關閉">${ICONS.close}</button>
      </div>
      <div class="wd-ctrl-bar" id="wd-ctrl-bar"></div>
      <div class="wd-layout">
        <aside class="wd-tag-nav" id="wd-tag-nav"></aside>
        <section class="wd-main" id="wd-main"></section>
      </div>
      <div id="wd-inspector" class="wd-inspector hidden"></div>
    </div>
  `;

  if (useSubmodal) openSubmodal(shellHtml, cleanup);
  else openModal('wd-stats', shellHtml, cleanup);

  renderTopBar();
  renderTagNav();
  mountActiveTag();
  ensurePolling();
}
