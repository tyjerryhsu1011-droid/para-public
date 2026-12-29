// 標籤邏輯門管理面板（有 A 就有 B / 有 A 就無 B / A 與 B 互斥；支援多條件且、連鎖推導與全庫預覽套用）

import { api, escapeHtml } from '../api.js';
import { dom } from '../core/dom.js';
import { confirmDanger, openModal, openSubmodal } from '../core/modal_manager.js';
import { events, state } from '../core/store.js';
import { icon, ICONS } from '../ui/icons.js';
import { toast } from '../ui/toast.js';

export function formatLogicNotice(res) {
  const added = Array.isArray(res?.logic_added_names) ? res.logic_added_names : [];
  const removed = Array.isArray(res?.logic_removed_names) ? res.logic_removed_names : [];
  const parts = [];
  if (added.length > 0) parts.push(`+${added.join('、')}`);
  if (removed.length > 0) parts.push(`−${removed.join('、')}`);
  return parts.length > 0 ? `（邏輯門聯動：${parts.join('，')}）` : '';
}

export async function openLogicRulesSheet({
  useSubmodal = true,
  presetSourceTagId = '',
  onChanged,
} = {}) {
  let rules = [];
  let ruleType = 'implies'; // 'implies' | 'excludes' | 'mutex'
  let sourceIds = presetSourceTagId ? [presetSourceTagId] : [''];
  let targetId = '';
  let applyManual = true;
  let applyAi = true;
  let previewData = null;

  const hostRoot = useSubmodal ? dom.submodalRoot : dom.modalRoot;
  const closeAttr = useSubmodal ? 'data-close-submodal' : 'data-close-modal';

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

  function getSelectableSourceTags() {
    if (ruleType === 'mutex') {
      return state.tags.filter((t) => !t.is_format_tag);
    }
    return state.tags;
  }

  function getSelectableTargetTags() {
    return state.tags.filter((t) => !t.is_format_tag);
  }

  function buildTagOptions(list, selectedId, placeholder) {
    const opts = [`<option value="">${escapeHtml(placeholder)}</option>`];
    for (const t of list) {
      opts.push(
        `<option value="${escapeHtml(t.id)}" ${t.id === selectedId ? 'selected' : ''}>${escapeHtml(t.name)}</option>`,
      );
    }
    return opts.join('');
  }

  function renderRuleBadge(r) {
    const srcHtml = r.source_tag_names
      .map((n) => `<span class="lg-tag-pill">${escapeHtml(n)}</span>`)
      .join('<span class="lg-op-and">且</span>');
    const tgtHtml = `<span class="lg-tag-pill is-target">${escapeHtml(r.target_tag_name)}</span>`;

    if (r.rule_type === 'implies') {
      return `
        <div class="lg-formula">
          <span class="lg-word">有</span>${srcHtml}
          <span class="lg-arrow is-add">${icon('arrowRight', 'is-xs')}<span>就有</span></span>
          ${tgtHtml}
        </div>
      `;
    }
    if (r.rule_type === 'excludes') {
      return `
        <div class="lg-formula">
          <span class="lg-word">有</span>${srcHtml}
          <span class="lg-arrow is-rem">${icon('arrowRight', 'is-xs')}<span>就無</span></span>
          ${tgtHtml}
        </div>
      `;
    }
    return `
      <div class="lg-formula">
        ${srcHtml}
        <span class="lg-arrow is-mutex">${icon('swap', 'is-xs')}<span>互斥</span></span>
        ${tgtHtml}
      </div>
    `;
  }

  function buildBodyHtml() {
    const srcOptions = getSelectableSourceTags();
    const tgtOptions = getSelectableTargetTags();
    const canAddAnd = ruleType !== 'mutex' && sourceIds.length < 4;

    const builderSentence = ruleType === 'implies'
      ? { lead: '有', mid: '就有' }
      : ruleType === 'excludes'
        ? { lead: '有', mid: '就無' }
        : { lead: '標籤', mid: '互斥於' };

    return `
      <div class="sheet lg-sheet">
        <div class="sheet-header">
          <div>
            <h2 class="sheet-title ico-row">${icon('logicGate', 'is-md')}<span>標籤邏輯門</span></h2>
          </div>
          <button type="button" class="icon-btn" ${closeAttr} aria-label="關閉">${ICONS.close}</button>
        </div>

        <div class="sheet-body lg-body">
          <form id="lg-create-form" class="lg-builder-card">
            <div class="seg-group lg-type-tabs" role="tablist">
              <button type="button" class="seg-btn ${ruleType === 'implies' ? 'active' : ''}" data-lg-type="implies">有 A → 就有 B</button>
              <button type="button" class="seg-btn ${ruleType === 'excludes' ? 'active' : ''}" data-lg-type="excludes">有 A → 就無 B</button>
              <button type="button" class="seg-btn ${ruleType === 'mutex' ? 'active' : ''}" data-lg-type="mutex">A 與 B 互斥</button>
            </div>

            <div class="lg-builder-flow">
              <div class="lg-slot-group">
                <span class="lg-slot-label">${builderSentence.lead}</span>
                <div class="lg-src-list">
                  ${sourceIds.map((sid, idx) => `
                    <div class="lg-src-item">
                      ${idx > 0 ? '<span class="lg-op-and">且</span>' : ''}
                      <select class="ts-sort-select lg-select" data-lg-src="${idx}" required>
                        ${buildTagOptions(srcOptions, sid, idx === 0 ? '選擇標籤 A…' : '選擇條件標籤…')}
                      </select>
                      ${idx > 0 ? `<button type="button" class="lg-del-src" data-lg-rm-src="${idx}" aria-label="移除條件">${icon('close', 'is-xs')}</button>` : ''}
                    </div>
                  `).join('')}
                  ${canAddAnd ? `
                    <button type="button" class="btn btn-ghost btn-sm lg-add-and-btn" id="lg-add-and">${icon('plus', 'is-xs')}<span>且條件</span></button>
                  ` : ''}
                </div>
              </div>

              <div class="lg-slot-group">
                <span class="lg-slot-label ${ruleType === 'implies' ? 'is-add' : ruleType === 'excludes' ? 'is-rem' : 'is-mutex'}">${builderSentence.mid}</span>
                <select id="lg-target" class="ts-sort-select lg-select" required>
                  ${buildTagOptions(tgtOptions, targetId, '選擇目標標籤 B…')}
                </select>
              </div>
            </div>

            <div class="lg-builder-foot">
              <div class="lg-scope-checks">
                <label class="ts-switch">
                  <input type="checkbox" id="lg-apply-manual" ${applyManual ? 'checked' : ''}>
                  <span>手動觸發</span>
                </label>
                <label class="ts-switch">
                  <input type="checkbox" id="lg-apply-ai" ${applyAi ? 'checked' : ''}>
                  <span>AI 觸發</span>
                </label>
              </div>
              <button type="submit" class="btn btn-primary btn-sm">${icon('plus', 'is-sm')}<span>新增</span></button>
            </div>
          </form>

          <div class="lg-list-head">
            <span>已建立（${rules.length}）</span>
          </div>

          <div class="lg-rules-list" id="lg-rules-list">
            ${rules.length === 0 ? `
              <div class="lg-empty">尚無邏輯門規則</div>
            ` : rules.map((r) => `
              <div class="lg-rule-row ${r.enabled ? '' : 'is-disabled'}" data-rule-id="${escapeHtml(r.id)}">
                <div class="lg-rule-main">
                  ${renderRuleBadge(r)}
                  <div class="lg-rule-toggles">
                    <button type="button" class="lg-mini-toggle ${r.apply_to_manual ? 'active' : ''}" data-lg-toggle-manual="${escapeHtml(r.id)}">手動</button>
                    <button type="button" class="lg-mini-toggle ${r.apply_to_ai ? 'active' : ''}" data-lg-toggle-ai="${escapeHtml(r.id)}">AI</button>
                  </div>
                </div>
                <div class="lg-rule-actions">
                  <label class="lg-switch-pill" title="啟用或停用此規則">
                    <input type="checkbox" data-lg-toggle-en="${escapeHtml(r.id)}" ${r.enabled ? 'checked' : ''}>
                    <span>${r.enabled ? '啟用' : '停用'}</span>
                  </label>
                  <button type="button" class="viewer-del-mini lg-del-btn" data-lg-del="${escapeHtml(r.id)}" aria-label="刪除規則" title="刪除規則">${ICONS.trash}</button>
                </div>
              </div>
            `).join('')}
          </div>

          ${previewData ? `
            <div class="lg-preview-box">
              <div class="lg-preview-head">
                <strong>全庫影響預覽</strong>
                <button type="button" class="btn btn-ghost btn-sm" id="lg-preview-close">關閉</button>
              </div>
              ${previewData.affected_media === 0
                ? `<p class="form-hint" style="margin:4px 0 0">全庫已符合規則</p>`
                : `
                  <p class="form-hint" style="margin:4px 0 8px">
                    將更新 <strong>${previewData.affected_media}</strong> 項（+${previewData.total_added} / −${previewData.total_removed}）
                  </p>
                  ${previewData.samples?.length > 0 ? `
                    <div class="lg-preview-samples">
                      ${previewData.samples.slice(0, 5).map((s) => `
                        <div class="lg-sample-line">
                          ${s.added_names?.length ? `<span class="lg-sample-add">+${escapeHtml(s.added_names.join('、'))}</span>` : ''}
                          ${s.removed_names?.length ? `<span class="lg-sample-rem">−${escapeHtml(s.removed_names.join('、'))}</span>` : ''}
                        </div>
                      `).join('')}
                    </div>
                  ` : ''}
                  <button type="button" class="btn btn-primary btn-sm btn-block" id="lg-apply-now" style="margin-top:10px">立即套用（${previewData.affected_media} 項）</button>
                `
              }
            </div>
          ` : ''}
        </div>

        <div class="sheet-footer lg-footer">
          <button type="button" class="btn btn-secondary btn-sm" id="lg-preview-btn" ${rules.some((r) => r.enabled) ? '' : 'disabled'}>
            ${icon('search', 'is-sm')}<span>檢查套用</span>
          </button>
          <button type="button" class="btn btn-ghost btn-sm" ${closeAttr}>關閉</button>
        </div>
      </div>
    `;
  }

  function render() {
    if (useSubmodal) openSubmodal(buildBodyHtml());
    else openModal('logic-rules', buildBodyHtml());
    bindEvents();
  }

  function bindEvents() {
    hostRoot.querySelectorAll('[data-lg-type]').forEach((btn) => {
      btn.addEventListener('click', () => {
        ruleType = btn.dataset.lgType;
        if (ruleType === 'mutex' && sourceIds.length > 1) sourceIds = [sourceIds[0]];
        render();
      });
    });

    hostRoot.querySelectorAll('[data-lg-src]').forEach((sel) => {
      sel.addEventListener('change', () => {
        sourceIds[Number(sel.dataset.lgSrc)] = sel.value;
      });
    });

    hostRoot.querySelectorAll('[data-lg-rm-src]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const idx = Number(btn.dataset.lgRmSrc);
        sourceIds.splice(idx, 1);
        if (sourceIds.length === 0) sourceIds = [''];
        render();
      });
    });

    hostRoot.querySelector('#lg-add-and')?.addEventListener('click', () => {
      if (sourceIds.length < 4) {
        sourceIds.push('');
        render();
      }
    });

    hostRoot.querySelector('#lg-target')?.addEventListener('change', (e) => {
      targetId = e.target.value;
    });

    hostRoot.querySelector('#lg-apply-manual')?.addEventListener('change', (e) => {
      applyManual = Boolean(e.target.checked);
    });
    hostRoot.querySelector('#lg-apply-ai')?.addEventListener('change', (e) => {
      applyAi = Boolean(e.target.checked);
    });

    hostRoot.querySelector('#lg-create-form')?.addEventListener('submit', async (e) => {
      e.preventDefault();
      const srcs = sourceIds.filter(Boolean);
      if (srcs.length === 0 || !targetId) {
        toast('請先選好條件標籤與目標標籤', true);
        return;
      }
      try {
        await api.createLogicRule({
          rule_type: ruleType,
          source_tag_ids: srcs,
          target_tag_id: targetId,
          enabled: true,
          apply_to_manual: applyManual,
          apply_to_ai: applyAi,
        });
        sourceIds = presetSourceTagId ? [presetSourceTagId] : [''];
        targetId = '';
        previewData = null;
        await loadRules();
        toast('已新增標籤邏輯門');
        onChanged?.(rules);
        render();
      } catch (err) {
        toast(err.detail || '新增規則失敗', true);
      }
    });

    hostRoot.querySelectorAll('[data-lg-toggle-en]').forEach((chk) => {
      chk.addEventListener('change', async () => {
        try {
          await api.updateLogicRule(chk.dataset.lgToggleEn, { enabled: chk.checked });
          previewData = null;
          await loadRules();
          onChanged?.(rules);
          render();
        } catch (err) {
          toast(err.detail || '更新失敗', true);
          chk.checked = !chk.checked;
        }
      });
    });

    hostRoot.querySelectorAll('[data-lg-toggle-manual]').forEach((btn) => {
      btn.addEventListener('click', async () => {
        const rid = btn.dataset.lgToggleManual;
        const r = rules.find((x) => x.id === rid);
        if (!r) return;
        try {
          await api.updateLogicRule(rid, { apply_to_manual: !r.apply_to_manual });
          await loadRules();
          render();
        } catch (err) {
          toast(err.detail || '更新失敗', true);
        }
      });
    });

    hostRoot.querySelectorAll('[data-lg-toggle-ai]').forEach((btn) => {
      btn.addEventListener('click', async () => {
        const rid = btn.dataset.lgToggleAi;
        const r = rules.find((x) => x.id === rid);
        if (!r) return;
        try {
          await api.updateLogicRule(rid, { apply_to_ai: !r.apply_to_ai });
          await loadRules();
          render();
        } catch (err) {
          toast(err.detail || '更新失敗', true);
        }
      });
    });

    hostRoot.querySelectorAll('[data-lg-del]').forEach((btn) => {
      btn.addEventListener('click', async () => {
        try {
          await api.deleteLogicRule(btn.dataset.lgDel);
          previewData = null;
          await loadRules();
          toast('已刪除邏輯門規則');
          onChanged?.(rules);
          render();
        } catch (err) {
          toast(err.detail || '刪除失敗', true);
        }
      });
    });

    hostRoot.querySelector('#lg-preview-btn')?.addEventListener('click', async (e) => {
      const btn = e.currentTarget;
      btn.disabled = true;
      try {
        previewData = await api.applyLogicRules(true);
        render();
      } catch (err) {
        toast(err.detail || '預覽失敗', true);
        btn.disabled = false;
      }
    });

    hostRoot.querySelector('#lg-preview-close')?.addEventListener('click', () => {
      previewData = null;
      render();
    });

    hostRoot.querySelector('#lg-apply-now')?.addEventListener('click', async () => {
      if (!previewData || previewData.affected_media <= 0) return;
      const ok = await confirmDanger({
        title: `套用至 ${previewData.affected_media} 個項目？`,
        message: `補上 +${previewData.total_added}、移除 −${previewData.total_removed}。`,
        confirmText: '套用',
      });
      if (!ok) return;
      try {
        const res = await api.applyLogicRules(false);
        previewData = null;
        toast(`已套用：${res.affected_media} 項（+${res.total_added} / −${res.total_removed}）`);
        events.emit('media:changed');
        onChanged?.(rules);
        render();
      } catch (err) {
        toast(err.detail || '套用失敗', true);
      }
    });
  }

  render();
}
