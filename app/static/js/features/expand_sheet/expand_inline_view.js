// 懸浮極簡擴寫工作區 UI：4 顆核心懸浮鈕、提示詞浮框與 40% 透明可收合畫布

import { api, escapeHtml } from '../../api.js';
import { clearServerStreamJobs } from '../../core/sse_stream.js';
import { state } from '../../core/store.js';
import { icon, ICONS } from '../../ui/icons.js';
import { toast } from '../../ui/toast.js';
import { openAiPromptsSheet } from '../ai_prompts_sheet.js';
import { bindFocusPickerEvents, positionFocusPin } from './expand_focus_picker.js';
import {
  getDetailMeta,
  getOrCreateSession,
  getOtherRunningSession,
  nextDetailLevel,
  notifyExpandState,
  PULSE_HTML,
  runExpandStream,
  runPolishStream,
  stopSessionStream,
} from './expand_state.js';

export function mountExpandWorkspace(hostEl, mediaItem, opts = {}) {
  const {
    isInline = true,
    getMediaEl = null,
    onCloseOverlay = null,
    onUnauthorized = null,
    onJumpToMedia = null,
    onOpenFallbackSheet = null,
    bumpActivity = null,
    getExternalBusyTask = null,
  } = opts;

  const sess = getOrCreateSession(mediaItem);

  // 非同步載入既有已保存擴寫草稿，不阻塞畫面即時展開
  if (!sess.loadedSavedOnce) {
    sess.loadedSavedOnce = true;
    api.listExpansions(mediaItem.id)
      .then((saved) => {
        const hit = (saved.items || []).find((x) => x.mode === 'story_expand') || (saved.items || [])[0];
        if (!hit) return;
        let changed = false;
        if (hit.raw_text && !sess.text) {
          sess.text = hit.raw_text;
          changed = true;
        }
        if (hit.keywords && !sess.keywords) {
          sess.keywords = hit.keywords;
          changed = true;
        }
        if (changed) sess.uiRender?.();
      })
      .catch(() => { /* 忽略讀取失敗 */ });
  }

  hostEl.className = `exp-overlay${isInline ? ' is-inline' : ' is-in-modal'}`;
  hostEl.innerHTML = `
    <div id="exp-focus-picker-layer" class="exp-focus-picker-layer hidden" aria-label="設定焦點">
      <div class="exp-focus-hint">
        ${icon('crosshair', 'is-sm')}
        <span>點圖設焦點</span>
        <button type="button" class="exp-mini-pill hidden" id="exp-focus-clear-btn">清除</button>
        <button type="button" class="exp-mini-pill" id="exp-focus-cancel-btn">取消</button>
      </div>
    </div>

    <div id="exp-focus-pin" class="exp-focus-pin hidden" aria-hidden="true">
      <span class="exp-focus-ring"></span>
      <span class="exp-focus-core"></span>
    </div>

    <div class="exp-dock" id="exp-dock" role="toolbar" aria-label="擴寫控制">
      <button type="button" class="exp-dock-btn" id="exp-detail-btn">
        ${icon('sliders', 'is-sm')}
        <span class="exp-lbl-desktop"></span>
        <span class="exp-lbl-mobile"></span>
      </button>
      <button type="button" class="exp-dock-btn is-primary" id="exp-run-btn">
        <span class="exp-run-ico"></span>
        <span class="exp-lbl-desktop"></span>
        <span class="exp-lbl-mobile"></span>
      </button>
      <button type="button" class="exp-dock-btn" id="exp-prompt-btn">
        ${icon('pen', 'is-sm')}
        <span class="exp-lbl-desktop">提示詞</span>
        <span class="exp-lbl-mobile">提示詞</span>
      </button>
      <button type="button" class="exp-dock-btn" id="exp-focus-btn">
        ${icon('crosshair', 'is-sm')}
        <span class="exp-lbl-desktop"></span>
        <span class="exp-lbl-mobile"></span>
      </button>
    </div>

    <div class="exp-prompt-popover hidden" id="exp-prompt-popover">
      <div class="exp-prompt-pop-head">
        <span>提示詞</span>
        <div class="exp-prompt-pop-acts">
          <button type="button" class="exp-mini-pill" id="exp-prompt-clear">清空</button>
          <button type="button" class="exp-mini-pill" id="exp-prompt-hide">收起</button>
        </div>
      </div>
      <input id="exp-keywords" class="input exp-prompt-input" type="text" maxlength="300" placeholder="部位、風格或方向">
    </div>

    <aside class="exp-canvas" id="exp-canvas" aria-label="擴寫畫布">
      <div class="exp-canvas-head">
        <button type="button" class="exp-canvas-toggle-btn" id="exp-canvas-toggle" aria-label="展開或收合">
          <span class="exp-toggle-ico"></span>
          <span class="exp-toggle-lbl"></span>
          <span id="exp-guard-badge" class="ai-pulse-dot hidden" aria-hidden="true"></span>
        </button>
        <div class="exp-canvas-acts" id="exp-canvas-acts">
          <button type="button" class="exp-canvas-ico-btn" id="exp-fewshot-btn" aria-label="存範本">${ICONS.save}</button>
          <button type="button" class="exp-canvas-ico-btn" id="exp-copy-btn" aria-label="複製">${ICONS.copy}</button>
          <button type="button" class="exp-canvas-ico-btn" id="exp-reset-btn" aria-label="清空">${ICONS.broom}</button>
          <button type="button" class="exp-canvas-ico-btn" id="exp-prompts-btn" aria-label="指令">${ICONS.more}</button>
          <button type="button" class="exp-canvas-ico-btn" id="exp-close-btn" aria-label="關閉">${ICONS.close}</button>
        </div>
      </div>
      <div id="exp-bg-banner" class="ai-bg-banner exp-bg-banner hidden"></div>
      <div id="exp-status" class="exp-status hidden"></div>
      <div class="exp-canvas-body" id="exp-output"></div>
    </aside>
  `;

  function jumpToTargetMedia(targetItem) {
    if (typeof onJumpToMedia === 'function') onJumpToMedia(targetItem);
    else onOpenFallbackSheet?.(targetItem, opts);
  }

  function renderState() {
    if (!hostEl.isConnected) return;
    const text = sess.text || '';
    const hasText = Boolean(text.trim());
    const detail = getDetailMeta(sess.length);
    const otherRunning = getOtherRunningSession(sess.mediaId);
    const extBusy = !otherRunning && typeof getExternalBusyTask === 'function' ? getExternalBusyTask() : null;

    hostEl.classList.toggle('is-picking-focus', Boolean(sess.pickingFocus));
    hostEl.classList.toggle('has-prompt-open', Boolean(sess.promptBarOpen));

    const detailBtn = hostEl.querySelector('#exp-detail-btn');
    if (detailBtn) {
      detailBtn.querySelector('.exp-lbl-desktop').textContent = detail.desktopLabel;
      detailBtn.querySelector('.exp-lbl-mobile').textContent = detail.mobileLabel;
      detailBtn.setAttribute('aria-label', detail.desktopLabel);
      detailBtn.classList.toggle('is-active', sess.length !== 'medium');
    }

    const runBtn = hostEl.querySelector('#exp-run-btn');
    if (runBtn) {
      const icoSlot = runBtn.querySelector('.exp-run-ico');
      const dLbl = runBtn.querySelector('.exp-lbl-desktop');
      const mLbl = runBtn.querySelector('.exp-lbl-mobile');
      if (sess.streaming) {
        icoSlot.innerHTML = icon('stop', 'is-sm');
        dLbl.textContent = '停止';
        mLbl.textContent = '停止';
      } else if (hasText) {
        icoSlot.innerHTML = icon('plus', 'is-sm');
        dLbl.textContent = '繼續';
        mLbl.textContent = '繼續';
      } else {
        icoSlot.innerHTML = icon('sparkle', 'is-sm');
        dLbl.textContent = '開始';
        mLbl.textContent = '開始';
      }
      runBtn.classList.toggle('is-stop', Boolean(sess.streaming));
    }

    const promptBtn = hostEl.querySelector('#exp-prompt-btn');
    const promptPop = hostEl.querySelector('#exp-prompt-popover');
    const kwInput = hostEl.querySelector('#exp-keywords');
    if (promptBtn) {
      promptBtn.classList.toggle('is-active', Boolean(sess.promptBarOpen || (sess.keywords || '').trim()));
    }
    if (promptPop) {
      promptPop.classList.toggle('hidden', !sess.promptBarOpen);
    }
    if (kwInput && document.activeElement !== kwInput && kwInput.value !== (sess.keywords || '')) {
      kwInput.value = sess.keywords || '';
    }

    const focusBtn = hostEl.querySelector('#exp-focus-btn');
    const pickerLayer = hostEl.querySelector('#exp-focus-picker-layer');
    const clearFocusBtn = hostEl.querySelector('#exp-focus-clear-btn');
    if (focusBtn) {
      const dLbl = focusBtn.querySelector('.exp-lbl-desktop');
      const mLbl = focusBtn.querySelector('.exp-lbl-mobile');
      if (sess.pickingFocus) {
        dLbl.textContent = '點圖…';
        mLbl.textContent = '點圖';
      } else if (sess.focusPoint) {
        dLbl.textContent = `${Math.round(sess.focusPoint.x)}%,${Math.round(sess.focusPoint.y)}%`;
        mLbl.textContent = '已聚焦';
      } else {
        dLbl.textContent = '焦點';
        mLbl.textContent = '焦點';
      }
      focusBtn.classList.toggle('is-active', Boolean(sess.focusPoint));
      focusBtn.classList.toggle('is-picking', Boolean(sess.pickingFocus));
    }
    if (pickerLayer) pickerLayer.classList.toggle('hidden', !sess.pickingFocus);
    if (clearFocusBtn) clearFocusBtn.classList.toggle('hidden', !sess.focusPoint);
    positionFocusPin(hostEl, sess, getMediaEl);

    const canvasEl = hostEl.querySelector('#exp-canvas');
    const toggleBtn = hostEl.querySelector('#exp-canvas-toggle');
    const guardDot = hostEl.querySelector('#exp-guard-badge');
    const bgBanner = hostEl.querySelector('#exp-bg-banner');
    const stEl = hostEl.querySelector('#exp-status');
    const outEl = hostEl.querySelector('#exp-output');
    const copyBtn = hostEl.querySelector('#exp-copy-btn');
    const resetBtn = hostEl.querySelector('#exp-reset-btn');
    const polishBtn = hostEl.querySelector('#exp-polish-btn');
    const fewshotBtn = hostEl.querySelector('#exp-fewshot-btn');

    if (canvasEl) {
      canvasEl.classList.toggle('is-collapsed', Boolean(sess.canvasCollapsed));
      canvasEl.classList.toggle('is-empty', !hasText && !sess.streaming && !otherRunning && !extBusy);
    }
    if (toggleBtn) {
      const tIco = toggleBtn.querySelector('.exp-toggle-ico');
      const tLbl = toggleBtn.querySelector('.exp-toggle-lbl');
      if (sess.canvasCollapsed) {
        tIco.innerHTML = icon('chevronDown', 'is-sm');
        tLbl.textContent = '展開';
      } else {
        tIco.innerHTML = icon('chevronUp', 'is-sm');
        tLbl.textContent = '收合';
      }
    }
    if (guardDot) guardDot.classList.toggle('hidden', !sess.streaming);

    if (bgBanner) {
      if ((otherRunning || extBusy) && !sess.canvasCollapsed) {
        const label = otherRunning ? '其他圖片' : (extBusy.label || '其他任務');
        bgBanner.classList.remove('hidden');
        bgBanner.innerHTML = `
          <span class="ai-pulse-dot" aria-hidden="true"></span>
          <span>${escapeHtml(label)}</span>
          <button type="button" class="btn btn-secondary btn-sm" id="exp-jump-other">切換</button>
          <button type="button" class="btn btn-danger-mini" id="exp-stop-other">停止</button>
        `;
        bgBanner.querySelector('#exp-jump-other')?.addEventListener('click', () => {
          if (otherRunning) jumpToTargetMedia(otherRunning.mediaItem);
          else extBusy?.open?.();
        });
        bgBanner.querySelector('#exp-stop-other')?.addEventListener('click', () => {
          if (otherRunning) {
            stopSessionStream(otherRunning);
            otherRunning.uiRender?.();
          } else {
            extBusy?.stop?.();
          }
          renderState();
        });
      } else {
        bgBanner.classList.add('hidden');
        bgBanner.innerHTML = '';
      }
    }

    if (stEl) {
      const showErr = !sess.canvasCollapsed && !sess.streaming && Boolean(sess.errorText);
      stEl.textContent = showErr ? sess.errorText : '';
      stEl.classList.toggle('hidden', !showErr);
    }

    if (outEl) {
      if (!hasText && !sess.streaming) {
        outEl.innerHTML = '';
      } else if (!hasText && sess.streaming) {
        outEl.innerHTML = `<div class="exp-pulse-wrap">${PULSE_HTML}</div>`;
      } else {
        const nearBottom = outEl.scrollHeight - outEl.scrollTop - outEl.clientHeight < 96;
        outEl.innerHTML = `<div class="exp-text">${escapeHtml(text).replace(/\n/g, '<br>')}${sess.streaming ? '<span class="ai-cursor"></span>' : ''}</div>`;
        if (nearBottom) outEl.scrollTop = outEl.scrollHeight;
      }
    }

    if (copyBtn) copyBtn.disabled = sess.streaming || !hasText;
    if (resetBtn) resetBtn.disabled = sess.streaming || !hasText;
    if (polishBtn) polishBtn.disabled = sess.streaming || !hasText;
    if (fewshotBtn) fewshotBtn.disabled = sess.streaming || text.trim().length < 20;
  }

  function triggerExpand(continueWriting = false) {
    runExpandStream({
      sess,
      mediaItem,
      continueWriting,
      readKeywords: () => {
        const kwEl = hostEl.querySelector('#exp-keywords');
        return kwEl ? (kwEl.value || '').trim() : sess.keywords;
      },
      onUnauthorized,
      bumpActivity,
      getExternalBusyTask,
      onBlocked: renderState,
      onViewFinished: (finishedSess) => jumpToTargetMedia(finishedSess.mediaItem),
    });
  }

  hostEl.querySelector('#exp-detail-btn')?.addEventListener('click', (e) => {
    e.stopPropagation();
    sess.length = nextDetailLevel(sess.length);
    renderState();
  });

  hostEl.querySelector('#exp-run-btn')?.addEventListener('click', (e) => {
    e.stopPropagation();
    if (sess.streaming) {
      triggerExpand(false);
    } else {
      triggerExpand(Boolean((sess.text || '').trim()));
    }
  });

  hostEl.querySelector('#exp-prompt-btn')?.addEventListener('click', (e) => {
    e.stopPropagation();
    sess.promptBarOpen = !sess.promptBarOpen;
    if (sess.promptBarOpen) sess.pickingFocus = false;
    renderState();
    if (sess.promptBarOpen) {
      hostEl.querySelector('#exp-keywords')?.focus();
    }
  });

  hostEl.querySelector('#exp-focus-btn')?.addEventListener('click', (e) => {
    e.stopPropagation();
    sess.pickingFocus = !sess.pickingFocus;
    if (sess.pickingFocus) sess.promptBarOpen = false;
    renderState();
  });

  bindFocusPickerEvents(hostEl, sess, { getMediaEl, onChanged: renderState });

  const kwEl = hostEl.querySelector('#exp-keywords');
  kwEl?.addEventListener('input', () => {
    sess.keywords = kwEl.value || '';
    notifyExpandState();
    hostEl.querySelector('#exp-prompt-btn')?.classList.toggle('is-active', Boolean(sess.promptBarOpen || sess.keywords.trim()));
  });
  kwEl?.addEventListener('keydown', (e) => {
    e.stopPropagation();
    if (e.key === 'Enter' && !e.isComposing) {
      e.preventDefault();
      if (!sess.streaming) triggerExpand(Boolean((sess.text || '').trim()));
    } else if (e.key === 'Escape') {
      e.preventDefault();
      sess.promptBarOpen = false;
      renderState();
    }
  });
  hostEl.querySelector('#exp-prompt-clear')?.addEventListener('click', (e) => {
    e.stopPropagation();
    sess.keywords = '';
    if (kwEl) kwEl.value = '';
    notifyExpandState();
    renderState();
  });
  hostEl.querySelector('#exp-prompt-hide')?.addEventListener('click', (e) => {
    e.stopPropagation();
    sess.promptBarOpen = false;
    renderState();
  });

  hostEl.querySelector('#exp-canvas-toggle')?.addEventListener('click', (e) => {
    e.stopPropagation();
    sess.canvasCollapsed = !sess.canvasCollapsed;
    renderState();
  });
  hostEl.querySelector('#exp-polish-btn')?.addEventListener('click', (e) => {
    e.stopPropagation();
    runPolishStream({
      sess,
      mediaItem,
      onUnauthorized,
      bumpActivity,
      getExternalBusyTask,
      onBlocked: renderState,
    });
  });
  hostEl.querySelector('#exp-fewshot-btn')?.addEventListener('click', async (e) => {
    e.stopPropagation();
    if (sess.streaming || (sess.text || '').trim().length < 20) return;
    const btn = e.currentTarget;
    btn.disabled = true;
    try {
      await api.appendWritingFewShot(sess.text.trim());
      toast('已存為範本');
    } catch (err) {
      toast(err.detail || '儲存失敗', true);
    } finally {
      if (btn.isConnected) renderState();
    }
  });
  hostEl.querySelector('#exp-copy-btn')?.addEventListener('click', async (e) => {
    e.stopPropagation();
    if (!sess.text.trim()) return;
    try {
      await navigator.clipboard.writeText(sess.text);
      toast('已複製');
    } catch {
      toast('複製失敗', true);
    }
  });
  hostEl.querySelector('#exp-reset-btn')?.addEventListener('click', (e) => {
    e.stopPropagation();
    if (sess.streaming) return;
    sess.text = '';
    sess.errorText = '';
    state.expandCache.delete(`${mediaItem.id}:story_expand`);
    clearServerStreamJobs({ scopeKey: `expand:${mediaItem.id}`, kinds: ['expand'] });
    notifyExpandState();
    renderState();
  });
  hostEl.querySelector('#exp-prompts-btn')?.addEventListener('click', (e) => {
    e.stopPropagation();
    openAiPromptsSheet({ useSubmodal: true, focusKey: 'expand_story' });
  });
  hostEl.querySelector('#exp-close-btn')?.addEventListener('click', (e) => {
    e.stopPropagation();
    onCloseOverlay?.();
  });

  // 阻止懸浮面板內的點擊冒泡進 Viewer 舞台造成誤觸縮放或隱藏 HUD
  ['#exp-dock', '#exp-prompt-popover', '#exp-canvas'].forEach((sel) => {
    const el = hostEl.querySelector(sel);
    el?.addEventListener('pointerdown', (e) => e.stopPropagation());
    el?.addEventListener('click', (e) => e.stopPropagation());
  });

  sess.uiRender = renderState;
  renderState();

  return {
    sess,
    renderState,
    unmount({ silent = false } = {}) {
      sess.pickingFocus = false;
      if (sess.uiRender === renderState) sess.uiRender = null;
      notifyExpandState();
    },
  };
}
