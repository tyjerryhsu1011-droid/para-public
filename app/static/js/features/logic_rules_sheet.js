// 標籤邏輯門管理面板 v2（複合 AND/OR/NOT、混用 Camie/WD 詞條、多目標／互斥群組、原地編輯與即時縮圖預覽）

import { api, escapeHtml } from '../api.js';
import { dom } from '../core/dom.js';
import { closeModal, closeSubmodal, confirmDanger, openModal, openSubmodal } from '../core/modal_manager.js';
import { events, state } from '../core/store.js';
import { icon, ICONS } from '../ui/icons.js';
import { toast } from '../ui/toast.js';
import { createWdInspector } from './wd_stats/wd_inspector.js';
import { ensureWdDictLoaded, isWdDictLoaded } from './wd_stats/wd_i18n.js';
import { SCORE_PRESETS } from './wd_stats/wd_rule_preview.js';
import { createLogicPicker, formatWdChipText, formatWdChipTitle } from './logic_rules/logic_picker.js';
import { renderLogicPreviewBox } from './logic_rules/logic_preview.js';

export function formatLogicNotice(res) {
  const added = Array.isArray(res?.logic_added_names) ? res.logic_added_names : [];
  const removed = Array.isArray(res?.logic_removed_names) ? res.logic_removed_names : [];
  const parts = [];
  if (added.length > 0) parts.push(`+${added.join('、')}`);
  if (removed.length > 0) parts.push(`−${removed.join('、')}`);
  return parts.length > 0 ? `（邏輯門聯動：${parts.join('，')}）` : '';
}

function createEmptyDraft(presetSourceTagId = '') {
  return {
    name: '',
    ruleType: 'implies', // 'implies' | 'excludes' | 'mutex'
    mustTagIds: presetSourceTagId ? [presetSourceTagId] : [],
    anyTagIds: [],
    anyMinCount: 1,
    notTagIds: [],
    wdMust: [],
    wdAny: [],
    wdNot: [],
    wdMinScore: 0.35,
    targetTagIds: [],
    mutexTagIds: presetSourceTagId ? [presetSourceTagId] : [],
    applyManual: true,
    applyAi: true,
  };
}

function ruleToDraft(r) {
  const isMutex = r.rule_type === 'mutex';
  const targets = Array.isArray(r.target_tag_ids) && r.target_tag_ids.length
    ? [...r.target_tag_ids]
    : (r.target_tag_id ? [r.target_tag_id] : []);
  const sources = Array.isArray(r.source_tag_ids) ? [...r.source_tag_ids] : [];
  return {
    name: String(r.name || ''),
    ruleType: r.rule_type || 'implies',
    mustTagIds: isMutex ? [] : sources,
    anyTagIds: isMutex ? [] : [...(r.any_tag_ids || [])],
    anyMinCount: isMutex ? 1 : Math.max(1, Number(r.any_min_count) || 1),
    notTagIds: isMutex ? [] : [...(r.not_tag_ids || [])],
    wdMust: isMutex ? [] : [...(r.wd_must || [])],
    wdAny: isMutex ? [] : [...(r.wd_any || [])],
    wdNot: isMutex ? [] : [...(r.wd_not || [])],
    wdMinScore: Number.isFinite(Number(r.wd_min_score)) ? Number(r.wd_min_score) : 0.35,
    targetTagIds: isMutex ? [] : targets,
    mutexTagIds: isMutex ? Array.from(new Set([...sources, ...targets])) : [],
    applyManual: r.apply_to_manual !== false,
    applyAi: r.apply_to_ai !== false,
  };
}

function draftToApiPayload(draft) {
  if (draft.ruleType === 'mutex') {
    const members = draft.mutexTagIds;
    return {
      rule_type: 'mutex',
      name: draft.name.trim(),
      source_tag_ids: members.length > 0 ? [members[0]] : [],
      target_tag_ids: members.slice(1),
      any_tag_ids: [],
      any_min_count: 1,
      not_tag_ids: [],
      wd_must: [],
      wd_any: [],
      wd_not: [],
      wd_min_score: 0.35,
      apply_to_manual: draft.applyManual,
      apply_to_ai: draft.applyAi,
    };
  }
  return {
    rule_type: draft.ruleType,
    name: draft.name.trim(),
    source_tag_ids: [...draft.mustTagIds],
    any_tag_ids: [...draft.anyTagIds],
    any_min_count: Math.max(1, Math.min(Number(draft.anyMinCount) || 1, Math.max(1, draft.anyTagIds.length + draft.wdAny.length))),
    not_tag_ids: [...draft.notTagIds],
    wd_must: [...draft.wdMust],
    wd_any: [...draft.wdAny],
    wd_not: [...draft.wdNot],
    wd_min_score: draft.wdMinScore,
    target_tag_ids: [...draft.targetTagIds],
    apply_to_manual: draft.applyManual,
    apply_to_ai: draft.applyAi,
  };
}

function isDraftReady(draft) {
  if (draft.ruleType === 'mutex') {
    return draft.mutexTagIds.length >= 2;
  }
  const hasPos = draft.mustTagIds.length > 0
    || draft.anyTagIds.length > 0
    || draft.wdMust.length > 0
    || draft.wdAny.length > 0;
  return hasPos && draft.targetTagIds.length > 0;
}

function draftUsesWd(draft) {
  return draft.ruleType !== 'mutex'
    && (draft.wdMust.length > 0 || draft.wdAny.length > 0 || draft.wdNot.length > 0);
}

export async function openLogicRulesSheet({
  useSubmodal = true,
  presetSourceTagId = '',
  onOpenTagStudio,
  onChanged,
} = {}) {
  let rules = [];
  let draft = createEmptyDraft(presetSourceTagId);
  let editingRuleId = '';
  let draftPreview = { loading: false, error: '', data: null, tab: 'auto' };
  let batchPreview = null; // { mode: 'all' | 'single', ruleId, title, loading, error, data, tab }
  let draftTimer = null;
  let draftReqSeq = 0;
  let picker = null;
  let inspector = null;
  let sheetEl = null;

  const hostRoot = useSubmodal ? dom.submodalRoot : dom.modalRoot;
  const closeAttr = useSubmodal ? 'data-close-submodal' : 'data-close-modal';

  function isUnmounted() {
    return !sheetEl || !sheetEl.isConnected;
  }

  function tagNameById(id) {
    const t = (state.tags || []).find((x) => x.id === id);
    return t ? t.name : id;
  }

  async function loadRules() {
    const res = await api.listLogicRules();
    rules = res.rules || [];
    state.logicRulesCount = rules.filter((r) => r.enabled).length;
  }

  try {
    await loadRules();
  } catch (err) {
    toast(err.detail || '無法讀取邏輯門規則', true);
    return;
  }

  // 若已有規則用到 WD/Camie 詞條，載完繁中詞表後自動補翻規則卡片上的詞條譯名
  if (!isWdDictLoaded() && rules.some((r) => r.uses_wd)) {
    ensureWdDictLoaded().then(() => {
      if (!isUnmounted()) {
        renderSlots();
        renderRulesList();
      }
    });
  }

  function renderRuleFormula(r) {
    if (r.rule_type === 'mutex') {
      const names = Array.from(new Set([...(r.source_tag_names || []), ...(r.target_tag_names || [r.target_tag_name])])).filter(Boolean);
      return `
        <div class="lg-formula">
          <span class="lg-arrow is-mutex">${icon('swap', 'is-xs')}<span>互斥群組</span></span>
          ${names.map((n) => `<span class="lg-tag-pill">${escapeHtml(n)}</span>`).join('<span class="lg-op-sep">/</span>')}
        </div>
      `;
    }

    const mustPills = [
      ...(r.source_tag_names || []).map((n) => `<span class="lg-tag-pill is-must">${escapeHtml(n)}</span>`),
      ...(r.wd_must || []).map((w) => `<span class="lg-tag-pill is-must is-wd" title="${escapeHtml(formatWdChipTitle(w))}">${icon('bolt', 'is-xs')}<span>${escapeHtml(formatWdChipText(w))}</span></span>`),
    ];
    const anyPills = [
      ...(r.any_tag_names || []).map((n) => `<span class="lg-tag-pill is-any">${escapeHtml(n)}</span>`),
      ...(r.wd_any || []).map((w) => `<span class="lg-tag-pill is-any is-wd" title="${escapeHtml(formatWdChipTitle(w))}">${icon('bolt', 'is-xs')}<span>${escapeHtml(formatWdChipText(w))}</span></span>`),
    ];
    const notPills = [
      ...(r.not_tag_names || []).map((n) => `<span class="lg-tag-pill is-not">${escapeHtml(n)}</span>`),
      ...(r.wd_not || []).map((w) => `<span class="lg-tag-pill is-not is-wd" title="${escapeHtml(formatWdChipTitle(w))}">${icon('bolt', 'is-xs')}<span>${escapeHtml(formatWdChipText(w))}</span></span>`),
    ];

    const groups = [];
    if (mustPills.length) {
      groups.push(`<span class="lg-cond-grp"><span class="lg-op-tag is-must">必備</span>${mustPills.join('')}</span>`);
    }
    if (anyPills.length) {
      const kMin = Math.max(1, Number(r.any_min_count) || 1);
      const opLabel = kMin >= 2 ? `任一 ≥${kMin}` : '任一';
      groups.push(`<span class="lg-cond-grp"><span class="lg-op-tag is-any">${opLabel}</span>${anyPills.join('')}</span>`);
    }
    if (notPills.length) {
      groups.push(`<span class="lg-cond-grp"><span class="lg-op-tag is-not">排除</span>${notPills.join('')}</span>`);
    }
    if (r.uses_wd) {
      groups.push(`<span class="lg-thr-badge">≥${Number(r.wd_min_score || 0.35).toFixed(2)}</span>`);
    }

    const tgtNames = Array.isArray(r.target_tag_names) && r.target_tag_names.length
      ? r.target_tag_names
      : [r.target_tag_name];
    const tgtHtml = tgtNames.map((n) => `<span class="lg-tag-pill is-target">${escapeHtml(n)}</span>`).join('');
    const arrowCls = r.rule_type === 'implies' ? 'is-add' : 'is-rem';
    const arrowTxt = r.rule_type === 'implies' ? '補標' : '移標';

    return `
      <div class="lg-formula">
        ${groups.join('')}
        <span class="lg-arrow ${arrowCls}">${icon('arrowRight', 'is-xs')}<span>${arrowTxt}</span></span>
        ${tgtHtml}
      </div>
    `;
  }

  function renderSlots() {
    if (isUnmounted()) return;
    const wrap = sheetEl.querySelector('#lg-slots-wrap');
    if (!wrap) return;

    if (draft.ruleType === 'mutex') {
      const chips = draft.mutexTagIds.map((tid) => `
        <button type="button" class="lg-chip is-any" data-lg-rm-para="mutex" data-lg-rm-val="${escapeHtml(tid)}">
          <span>${escapeHtml(tagNameById(tid))}</span><span class="wd-chip-x">×</span>
        </button>
      `).join('');
      wrap.innerHTML = `
        <div class="lg-slot-row">
          <span class="lg-slot-pill is-mutex">互斥成員</span>
          <div class="lg-chip-list">
            ${chips || '<span class="lg-slot-empty">從下方點選 2～8 個互斥的 Para 標籤（同時命中只保留最高優先 1 個）</span>'}
          </div>
        </div>
      `;
    } else {
      const renderSlotChips = (paraIds, wdTerms, role, cls) => {
        const pHtml = paraIds.map((tid) => `
          <button type="button" class="lg-chip ${cls}" data-lg-rm-para="${role}" data-lg-rm-val="${escapeHtml(tid)}">
            <span>${escapeHtml(tagNameById(tid))}</span><span class="wd-chip-x">×</span>
          </button>
        `).join('');
        const wHtml = wdTerms.map((term) => `
          <button type="button" class="lg-chip ${cls} is-wd" data-lg-rm-wd="${role}" data-lg-rm-val="${escapeHtml(term)}" title="${escapeHtml(formatWdChipTitle(term))}">
            ${icon('bolt', 'is-xs')}<span>${escapeHtml(formatWdChipText(term))}</span><span class="wd-chip-x">×</span>
          </button>
        `).join('');
        return pHtml + wHtml;
      };

      const mustHtml = renderSlotChips(draft.mustTagIds, draft.wdMust, 'must', 'is-must');
      const anyHtml = renderSlotChips(draft.anyTagIds, draft.wdAny, 'any', 'is-any');
      const anyPoolLen = draft.anyTagIds.length + draft.wdAny.length;
      const safeAnyMin = Math.max(1, Math.min(Number(draft.anyMinCount) || 1, Math.max(1, anyPoolLen)));
      draft.anyMinCount = safeAnyMin;
      const notHtml = renderSlotChips(draft.notTagIds, draft.wdNot, 'not', 'is-not');
      const tgtHtml = draft.targetTagIds.map((tid) => `
        <button type="button" class="lg-chip is-target" data-lg-rm-para="target" data-lg-rm-val="${escapeHtml(tid)}">
          <span>${escapeHtml(tagNameById(tid))}</span><span class="wd-chip-x">×</span>
        </button>
      `).join('');

      const targetLabel = draft.ruleType === 'implies' ? '就補標' : '就移標';
      const targetCls = draft.ruleType === 'implies' ? 'is-add' : 'is-rem';

      wrap.innerHTML = `
        <div class="lg-slot-row">
          <span class="lg-slot-pill is-must">必備</span>
          <div class="lg-chip-list">${mustHtml || '<span class="lg-slot-empty">全部都要符合（可空，改由「任一」觸發）</span>'}</div>
        </div>
        <div class="lg-slot-row">
          <span class="lg-slot-pill is-any">任一</span>
          <div class="lg-chip-list">
            ${anyPoolLen >= 2 ? `
              <span class="lg-k-stepper" title="設定「任一」條件池至少要命中幾項才成立">
                <button type="button" class="lg-k-btn" data-lg-k-step="-1" ${safeAnyMin <= 1 ? 'disabled' : ''}>−</button>
                <span class="lg-k-val">至少 ${safeAnyMin}/${anyPoolLen}</span>
                <button type="button" class="lg-k-btn" data-lg-k-step="1" ${safeAnyMin >= anyPoolLen ? 'disabled' : ''}>+</button>
              </span>
            ` : ''}
            ${anyHtml || '<span class="lg-slot-empty">命中其中任一項即成立（選滿 ≥2 項可調「至少幾項」）</span>'}
          </div>
        </div>
        <div class="lg-slot-row">
          <span class="lg-slot-pill is-not">排除</span>
          <div class="lg-chip-list">${notHtml || '<span class="lg-slot-empty">選填：含有任一項則略過不觸發</span>'}</div>
        </div>
        ${draftUsesWd(draft) ? `
          <div class="lg-slot-row is-thr">
            <span class="lg-slot-pill is-wd">詞條門檻</span>
            <div class="wd-thr-group">
              ${SCORE_PRESETS.map((sc) => `
                <button type="button" class="wd-thr-btn ${Math.abs(draft.wdMinScore - sc) < 0.005 ? 'active' : ''}" data-lg-wd-thr="${sc}">${sc.toFixed(2)}</button>
              `).join('')}
            </div>
          </div>
        ` : ''}
        <div class="lg-slot-row is-target-row">
          <span class="lg-slot-pill ${targetCls}">${targetLabel}</span>
          <div class="lg-chip-list">${tgtHtml || '<span class="lg-slot-empty">從下方點選 1～8 個目標 Para 標籤</span>'}</div>
        </div>
      `;
    }

    wrap.querySelectorAll('[data-lg-rm-para]').forEach((btn) => {
      btn.addEventListener('click', () => {
        toggleParaRole(btn.dataset.lgRmVal, btn.dataset.lgRmPara);
      });
    });
    wrap.querySelectorAll('[data-lg-rm-wd]').forEach((btn) => {
      btn.addEventListener('click', () => {
        toggleWdRole(btn.dataset.lgRmVal, btn.dataset.lgRmWd);
      });
    });
    wrap.querySelectorAll('[data-lg-wd-thr]').forEach((btn) => {
      btn.addEventListener('click', () => {
        draft.wdMinScore = Number(btn.dataset.lgWdThr) || 0.35;
        renderSlots();
        scheduleDraftPreview();
      });
    });
    wrap.querySelectorAll('[data-lg-k-step]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const delta = Number(btn.dataset.lgKStep) || 0;
        const poolLen = Math.max(1, draft.anyTagIds.length + draft.wdAny.length);
        draft.anyMinCount = Math.max(1, Math.min(poolLen, (Number(draft.anyMinCount) || 1) + delta));
        renderSlots();
        scheduleDraftPreview();
      });
    });
  }

  function renderDraftPreview() {
    if (isUnmounted()) return;
    const box = sheetEl.querySelector('#lg-draft-preview');
    if (!box) return;
    if (!isDraftReady(draft)) {
      renderLogicPreviewBox(box, {
        idleText: draft.ruleType === 'mutex'
          ? '選滿至少 2 個標籤後將自動即時試算全庫影響'
          : '選好「必備／任一」條件與至少 1 個目標標籤後，將自動即時試算全庫影響',
        compact: true,
      });
      return;
    }
    renderLogicPreviewBox(box, {
      title: editingRuleId ? '編輯中即時試算' : '草稿即時試算',
      loading: draftPreview.loading,
      error: draftPreview.error,
      data: draftPreview.data,
      activeTab: draftPreview.tab,
      compact: true,
      onChangeTab: (nextTab) => {
        draftPreview.tab = nextTab;
        renderDraftPreview();
      },
      onInspectMedia: (mid, url) => inspector?.open(mid, url),
    });
  }

  function scheduleDraftPreview(immediate = false) {
    if (draftTimer) {
      clearTimeout(draftTimer);
      draftTimer = null;
    }
    draftReqSeq += 1;
    const seq = draftReqSeq;
    if (!isDraftReady(draft)) {
      draftPreview = { loading: false, error: '', data: null, tab: 'auto' };
      renderDraftPreview();
      return;
    }
    const run = async () => {
      draftPreview = { ...draftPreview, loading: true, error: '' };
      renderDraftPreview();
      try {
        const res = await api.previewLogicRule({ ...draftToApiPayload(draft), preview_limit: 24 });
        if (isUnmounted() || seq !== draftReqSeq) return;
        draftPreview = { loading: false, error: '', data: res, tab: 'auto' };
        renderDraftPreview();
      } catch (err) {
        if (isUnmounted() || seq !== draftReqSeq) return;
        draftPreview = { loading: false, error: err.detail || '試算失敗', data: null, tab: 'auto' };
        renderDraftPreview();
      }
    };
    if (immediate) run();
    else draftTimer = setTimeout(run, 320);
  }

  function renderBatchPreview() {
    if (isUnmounted()) return;
    const box = sheetEl.querySelector('#lg-batch-preview');
    if (!box) return;
    if (!batchPreview) {
      box.innerHTML = '';
      return;
    }
    const bp = batchPreview;
    renderLogicPreviewBox(box, {
      title: bp.title,
      loading: bp.loading,
      error: bp.error,
      data: bp.data,
      activeTab: bp.tab,
      applyLabel: bp.mode === 'single'
        ? `立即套用此規則（${bp.data?.affected_media || 0} 張）`
        : `立即套用全部啟用規則（${bp.data?.affected_media || 0} 張）`,
      onChangeTab: (nextTab) => {
        bp.tab = nextTab;
        renderBatchPreview();
      },
      onInspectMedia: (mid, url) => inspector?.open(mid, url),
      onClose: () => {
        batchPreview = null;
        renderBatchPreview();
      },
      onApply: async () => {
        if (!bp.data || bp.data.affected_media <= 0) return;
        const ok = await confirmDanger({
          title: bp.mode === 'single'
            ? `套用此規則至 ${bp.data.affected_media} 個項目？`
            : `套用至 ${bp.data.affected_media} 個項目？`,
          message: `補上 +${bp.data.total_added}、移除 −${bp.data.total_removed}。`,
          confirmText: '套用',
        });
        if (!ok) return;
        try {
          const payload = bp.mode === 'single'
            ? { dry_run: false, rule_ids: [bp.ruleId] }
            : { dry_run: false };
          const res = await api.applyLogicRules(payload);
          batchPreview = null;
          toast(`已套用：${res.affected_media} 項（+${res.total_added} / −${res.total_removed}）`);
          events.emit('media:changed');
          onChanged?.(rules);
          renderBatchPreview();
          scheduleDraftPreview(true);
        } catch (err) {
          toast(err.detail || '套用失敗', true);
        }
      },
    });
  }

  function renderEditorChrome() {
    if (isUnmounted()) return;
    const editBanner = sheetEl.querySelector('#lg-edit-banner');
    const submitLabel = sheetEl.querySelector('#lg-submit-label');
    const cancelBtn = sheetEl.querySelector('#lg-cancel-edit');
    const nameInput = sheetEl.querySelector('#lg-rule-name');
    const manualChk = sheetEl.querySelector('#lg-apply-manual');
    const aiChk = sheetEl.querySelector('#lg-apply-ai');

    sheetEl.querySelectorAll('[data-lg-type]').forEach((btn) => {
      btn.classList.toggle('active', btn.dataset.lgType === draft.ruleType);
    });
    if (editBanner) editBanner.classList.toggle('hidden', !editingRuleId);
    if (submitLabel) submitLabel.textContent = editingRuleId ? '儲存修改' : '新增規則';
    if (cancelBtn) cancelBtn.classList.toggle('hidden', !editingRuleId);
    if (nameInput && nameInput.value !== draft.name) nameInput.value = draft.name;
    if (manualChk) manualChk.checked = draft.applyManual;
    if (aiChk) aiChk.checked = draft.applyAi;
  }

  function renderRulesList() {
    if (isUnmounted()) return;
    const headCount = sheetEl.querySelector('#lg-rules-count');
    const listEl = sheetEl.querySelector('#lg-rules-list');
    const previewAllBtn = sheetEl.querySelector('#lg-preview-btn');
    if (headCount) headCount.textContent = String(rules.length);
    if (previewAllBtn) previewAllBtn.disabled = !rules.some((r) => r.enabled);
    if (!listEl) return;

    if (rules.length === 0) {
      listEl.innerHTML = `<div class="lg-empty">尚無邏輯門規則</div>`;
      return;
    }

    listEl.innerHTML = rules.map((r) => `
      <div class="lg-rule-row ${r.enabled ? '' : 'is-disabled'} ${editingRuleId === r.id ? 'is-editing' : ''}" data-rule-id="${escapeHtml(r.id)}">
        <div class="lg-rule-main">
          ${r.name ? `<div class="lg-rule-name">${escapeHtml(r.name)}</div>` : ''}
          ${renderRuleFormula(r)}
          <div class="lg-rule-meta">
            <div class="lg-rule-toggles">
              <button type="button" class="lg-mini-toggle ${r.apply_to_manual ? 'active' : ''}" data-lg-toggle-manual="${escapeHtml(r.id)}">手動</button>
              <button type="button" class="lg-mini-toggle ${r.apply_to_ai ? 'active' : ''}" data-lg-toggle-ai="${escapeHtml(r.id)}">AI</button>
            </div>
            <div class="lg-rule-ops">
              <button type="button" class="lg-mini-act" data-lg-test-one="${escapeHtml(r.id)}" title="試算並可單獨套用此規則">${icon('search', 'is-xs')}<span>試算</span></button>
              <button type="button" class="lg-mini-act ${editingRuleId === r.id ? 'active' : ''}" data-lg-edit="${escapeHtml(r.id)}" title="原地編輯此規則">${icon('pen', 'is-xs')}<span>編輯</span></button>
              <label class="lg-switch-pill" title="啟用或停用此規則">
                <input type="checkbox" data-lg-toggle-en="${escapeHtml(r.id)}" ${r.enabled ? 'checked' : ''}>
                <span>${r.enabled ? '啟用' : '停用'}</span>
              </label>
              <button type="button" class="viewer-del-mini lg-del-btn" data-lg-del="${escapeHtml(r.id)}" aria-label="刪除規則" title="刪除規則">${ICONS.trash}</button>
            </div>
          </div>
        </div>
      </div>
    `).join('');

    listEl.querySelectorAll('[data-lg-toggle-en]').forEach((chk) => {
      chk.addEventListener('change', async () => {
        try {
          await api.updateLogicRule(chk.dataset.lgToggleEn, { enabled: chk.checked });
          await loadRules();
          onChanged?.(rules);
          renderRulesList();
        } catch (err) {
          toast(err.detail || '更新失敗', true);
          chk.checked = !chk.checked;
        }
      });
    });

    listEl.querySelectorAll('[data-lg-toggle-manual]').forEach((btn) => {
      btn.addEventListener('click', async () => {
        const rid = btn.dataset.lgToggleManual;
        const r = rules.find((x) => x.id === rid);
        if (!r) return;
        try {
          await api.updateLogicRule(rid, { apply_to_manual: !r.apply_to_manual });
          await loadRules();
          renderRulesList();
        } catch (err) {
          toast(err.detail || '更新失敗', true);
        }
      });
    });

    listEl.querySelectorAll('[data-lg-toggle-ai]').forEach((btn) => {
      btn.addEventListener('click', async () => {
        const rid = btn.dataset.lgToggleAi;
        const r = rules.find((x) => x.id === rid);
        if (!r) return;
        try {
          await api.updateLogicRule(rid, { apply_to_ai: !r.apply_to_ai });
          await loadRules();
          renderRulesList();
        } catch (err) {
          toast(err.detail || '更新失敗', true);
        }
      });
    });

    listEl.querySelectorAll('[data-lg-edit]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const rid = btn.dataset.lgEdit;
        const r = rules.find((x) => x.id === rid);
        if (!r) return;
        editingRuleId = rid;
        draft = ruleToDraft(r);
        renderEditorChrome();
        renderSlots();
        picker?.syncRuleType();
        renderRulesList();
        scheduleDraftPreview(true);
        sheetEl.querySelector('.lg-body')?.scrollTo({ top: 0, behavior: 'smooth' });
      });
    });

    listEl.querySelectorAll('[data-lg-test-one]').forEach((btn) => {
      btn.addEventListener('click', async () => {
        const rid = btn.dataset.lgTestOne;
        const r = rules.find((x) => x.id === rid);
        if (!r) return;
        const label = r.name || `${(r.target_tag_names || [r.target_tag_name]).join('、')}`;
        batchPreview = {
          mode: 'single',
          ruleId: rid,
          title: `單條試算：${label}`,
          loading: true,
          error: '',
          data: null,
          tab: 'auto',
        };
        renderBatchPreview();
        sheetEl.querySelector('#lg-batch-preview')?.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
        try {
          const data = await api.applyLogicRules({ dry_run: true, rule_ids: [rid], preview_limit: 36 });
          if (isUnmounted() || batchPreview?.ruleId !== rid) return;
          batchPreview = { ...batchPreview, loading: false, data };
          renderBatchPreview();
        } catch (err) {
          if (isUnmounted() || batchPreview?.ruleId !== rid) return;
          batchPreview = { ...batchPreview, loading: false, error: err.detail || '試算失敗' };
          renderBatchPreview();
        }
      });
    });

    listEl.querySelectorAll('[data-lg-del]').forEach((btn) => {
      btn.addEventListener('click', async () => {
        const rid = btn.dataset.lgDel;
        const ok = await confirmDanger({
          title: '刪除此邏輯門規則？',
          message: '不會移除已貼上的標籤，僅停止後續自動聯動。',
          confirmText: '刪除',
        });
        if (!ok) return;
        try {
          await api.deleteLogicRule(rid);
          if (editingRuleId === rid) {
            editingRuleId = '';
            draft = createEmptyDraft(presetSourceTagId);
            renderEditorChrome();
            renderSlots();
            picker?.syncRuleType();
            scheduleDraftPreview();
          }
          if (batchPreview?.ruleId === rid) {
            batchPreview = null;
            renderBatchPreview();
          }
          await loadRules();
          toast('已刪除邏輯門規則');
          onChanged?.(rules);
          renderRulesList();
        } catch (err) {
          toast(err.detail || '刪除失敗', true);
        }
      });
    });
  }

  function toggleParaRole(tagId, role) {
    if (!tagId) return;
    if (draft.ruleType === 'mutex' || role === 'mutex') {
      const idx = draft.mutexTagIds.indexOf(tagId);
      if (idx >= 0) draft.mutexTagIds.splice(idx, 1);
      else if (draft.mutexTagIds.length < 8) draft.mutexTagIds.push(tagId);
      else toast('互斥群組最多 8 個標籤', true);
    } else {
      const map = {
        must: draft.mustTagIds,
        any: draft.anyTagIds,
        not: draft.notTagIds,
        target: draft.targetTagIds,
      };
      const arr = map[role];
      if (!arr) return;
      const already = arr.includes(tagId);
      // 同一標籤不可同時出現在多個槽位（點別的槽自動搬移，點同槽則移除）
      for (const list of Object.values(map)) {
        const i = list.indexOf(tagId);
        if (i >= 0) list.splice(i, 1);
      }
      if (!already) {
        const cap = role === 'target' ? 8 : 12;
        if (arr.length >= cap) {
          toast(role === 'target' ? '目標標籤最多 8 個' : '單槽條件最多 12 個', true);
        } else {
          arr.push(tagId);
        }
      }
    }
    renderSlots();
    picker?.renderResults();
    scheduleDraftPreview();
  }

  function toggleWdRole(term, role) {
    const t = String(term || '').trim().toLowerCase();
    if (!t) return;
    if (draft.ruleType === 'mutex') {
      toast('互斥群組僅適用 Para 標籤', true);
      return;
    }
    const map = { must: draft.wdMust, any: draft.wdAny, not: draft.wdNot };
    const arr = map[role];
    if (!arr) return;
    const already = arr.includes(t);
    for (const list of Object.values(map)) {
      const i = list.indexOf(t);
      if (i >= 0) list.splice(i, 1);
    }
    if (!already) {
      if (arr.length >= 16) toast('單槽詞條最多 16 個', true);
      else arr.push(t);
    }
    renderSlots();
    picker?.renderResults();
    inspector?.renderIfOpen();
    scheduleDraftPreview();
  }

  function buildInitialHtml() {
    return `
      <div class="sheet lg-sheet">
        <div class="sheet-header">
          <div>
            <h2 class="sheet-title ico-row">${icon('logicGate', 'is-md')}<span>規則與邏輯門</span></h2>
          </div>
          <div class="lg-head-acts">
            ${typeof onOpenTagStudio === 'function' ? `
              <button type="button" class="btn btn-secondary btn-sm" id="lg-switch-wd-stats" title="前往標籤中心 WD 統計分頁">
                ${icon('barChart', 'is-xs')}<span>WD 統計</span>
              </button>
            ` : ''}
            <button type="button" class="icon-btn" ${closeAttr} aria-label="關閉">${ICONS.close}</button>
          </div>
        </div>

        <div class="sheet-body lg-body">
          <form id="lg-create-form" class="lg-builder-card">
            <div class="lg-edit-banner hidden" id="lg-edit-banner">
              <span>${icon('pen', 'is-xs')} 正在編輯既有規則</span>
              <button type="button" class="btn btn-ghost btn-sm" id="lg-banner-cancel">取消</button>
            </div>

            <div class="seg-group lg-type-tabs" role="tablist">
              <button type="button" class="seg-btn active" data-lg-type="implies">複合條件 → 補標</button>
              <button type="button" class="seg-btn" data-lg-type="excludes">複合條件 → 移標</button>
              <button type="button" class="seg-btn" data-lg-type="mutex">互斥群組</button>
            </div>

            <div class="lg-name-row">
              <input
                type="text"
                id="lg-rule-name"
                class="input lg-name-input"
                maxlength="48"
                placeholder="規則名稱（選填，例如：夜景自動歸類）"
                value="${escapeHtml(draft.name)}"
              >
            </div>

            <div class="lg-slots-wrap" id="lg-slots-wrap"></div>
            <div id="lg-picker-wrap"></div>
            <div id="lg-draft-preview"></div>

            <div class="lg-builder-foot">
              <div class="lg-scope-checks">
                <label class="ts-switch">
                  <input type="checkbox" id="lg-apply-manual" ${draft.applyManual ? 'checked' : ''}>
                  <span>手動觸發</span>
                </label>
                <label class="ts-switch">
                  <input type="checkbox" id="lg-apply-ai" ${draft.applyAi ? 'checked' : ''}>
                  <span>AI 觸發</span>
                </label>
              </div>
              <div class="lg-builder-acts">
                <button type="button" class="btn btn-ghost btn-sm" id="lg-clear-draft">清空</button>
                <button type="button" class="btn btn-ghost btn-sm hidden" id="lg-cancel-edit">取消編輯</button>
                <button type="submit" class="btn btn-primary btn-sm">${icon('save', 'is-sm')}<span id="lg-submit-label">新增規則</span></button>
              </div>
            </div>
          </form>

          <div id="lg-batch-preview"></div>

          <div class="lg-list-head">
            <span>已建立（<span id="lg-rules-count">${rules.length}</span>）</span>
          </div>
          <div class="lg-rules-list" id="lg-rules-list"></div>
        </div>

        <div class="sheet-footer lg-footer">
          <button type="button" class="btn btn-secondary btn-sm" id="lg-preview-btn" ${rules.some((r) => r.enabled) ? '' : 'disabled'}>
            ${icon('search', 'is-sm')}<span>檢查全庫套用</span>
          </button>
          <button type="button" class="btn btn-ghost btn-sm" ${closeAttr}>關閉</button>
        </div>

        <div class="wd-inspector hidden" id="lg-wd-inspector"></div>
      </div>
    `;
  }

  function cancelEdit() {
    editingRuleId = '';
    draft = createEmptyDraft(presetSourceTagId);
    renderEditorChrome();
    renderSlots();
    picker?.syncRuleType();
    renderRulesList();
    scheduleDraftPreview();
  }

  function mount() {
    if (useSubmodal) openSubmodal(buildInitialHtml());
    else openModal('logic-rules', buildInitialHtml());

    sheetEl = hostRoot.querySelector('.sheet.lg-sheet');
    if (!sheetEl) return;

    inspector = createWdInspector({
      inspEl: sheetEl.querySelector('#lg-wd-inspector'),
      getRule: () => ({ must: draft.wdMust, any: draft.wdAny, not: draft.wdNot }),
      onSetFeatureRole: (tag, role) => toggleWdRole(tag, role),
      isUnmounted,
    });

    picker = createLogicPicker({
      rootEl: sheetEl.querySelector('#lg-picker-wrap'),
      getDraft: () => draft,
      getAllTags: () => state.tags || [],
      onToggleParaRole: toggleParaRole,
      onToggleWdRole: toggleWdRole,
    });

    sheetEl.querySelector('#lg-switch-wd-stats')?.addEventListener('click', () => {
      if (useSubmodal) closeSubmodal();
      else closeModal();
      onOpenTagStudio?.();
    });

    sheetEl.querySelectorAll('[data-lg-type]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const nextType = btn.dataset.lgType;
        if (nextType === draft.ruleType) return;
        draft.ruleType = nextType;
        if (nextType === 'mutex') {
          const seed = Array.from(new Set([...draft.mustTagIds, ...draft.targetTagIds]))
            .filter((tid) => {
              const t = (state.tags || []).find((x) => x.id === tid);
              return t && !t.is_format_tag;
            })
            .slice(0, 8);
          if (draft.mutexTagIds.length === 0 && seed.length > 0) {
            draft.mutexTagIds = seed;
          }
        }
        renderEditorChrome();
        renderSlots();
        picker?.syncRuleType();
        scheduleDraftPreview();
      });
    });

    sheetEl.querySelector('#lg-rule-name')?.addEventListener('input', (e) => {
      draft.name = e.target.value;
    });
    sheetEl.querySelector('#lg-apply-manual')?.addEventListener('change', (e) => {
      draft.applyManual = Boolean(e.target.checked);
    });
    sheetEl.querySelector('#lg-apply-ai')?.addEventListener('change', (e) => {
      draft.applyAi = Boolean(e.target.checked);
    });
    sheetEl.querySelector('#lg-clear-draft')?.addEventListener('click', () => {
      const keepType = draft.ruleType;
      draft = createEmptyDraft('');
      draft.ruleType = keepType;
      renderEditorChrome();
      renderSlots();
      picker?.renderResults();
      scheduleDraftPreview();
    });
    sheetEl.querySelector('#lg-cancel-edit')?.addEventListener('click', cancelEdit);
    sheetEl.querySelector('#lg-banner-cancel')?.addEventListener('click', cancelEdit);

    sheetEl.querySelector('#lg-create-form')?.addEventListener('submit', async (e) => {
      e.preventDefault();
      if (!isDraftReady(draft)) {
        toast(
          draft.ruleType === 'mutex'
            ? '互斥群組至少需要選擇 2 個 Para 標籤'
            : '請至少選 1 個條件（必備或任一）與 1 個目標標籤',
          true,
        );
        return;
      }
      const payload = draftToApiPayload(draft);
      try {
        if (editingRuleId) {
          await api.updateLogicRule(editingRuleId, payload);
          toast('已儲存規則修改');
          editingRuleId = '';
        } else {
          await api.createLogicRule({ ...payload, enabled: true });
          toast('已新增標籤邏輯門');
        }
        draft = createEmptyDraft(presetSourceTagId);
        await loadRules();
        renderEditorChrome();
        renderSlots();
        picker?.syncRuleType();
        renderRulesList();
        scheduleDraftPreview();
        onChanged?.(rules);
      } catch (err) {
        toast(err.detail || '儲存規則失敗', true);
      }
    });

    sheetEl.querySelector('#lg-preview-btn')?.addEventListener('click', async () => {
      batchPreview = {
        mode: 'all',
        ruleId: '',
        title: '全庫影響預覽（全部啟用規則）',
        loading: true,
        error: '',
        data: null,
        tab: 'auto',
      };
      renderBatchPreview();
      sheetEl.querySelector('#lg-batch-preview')?.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
      try {
        const data = await api.applyLogicRules({ dry_run: true, preview_limit: 36 });
        if (isUnmounted() || batchPreview?.mode !== 'all') return;
        batchPreview = { ...batchPreview, loading: false, data };
        renderBatchPreview();
      } catch (err) {
        if (isUnmounted() || batchPreview?.mode !== 'all') return;
        batchPreview = { ...batchPreview, loading: false, error: err.detail || '預覽失敗' };
        renderBatchPreview();
      }
    });

    renderEditorChrome();
    renderSlots();
    renderDraftPreview();
    renderRulesList();
  }

  mount();
}
