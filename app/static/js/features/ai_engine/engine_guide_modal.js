// 互動引擎獨立寫法教學彈窗（Markdown 完整渲染、一鍵複製格式區塊、插入空白骨架與載入拍賣示範）

import { ICONS } from '../../ui/icons.js';
import { bindMarkdownCopyButtons, renderMarkdown } from '../../ui/markdown.js';
import {
  BARGAIN_DEMO_CONFIG,
  buildEngineGuideMarkdown,
  buildFormatContractPreview,
  normalizeEngine,
} from './engine_core.js';

let _activeGuideCleanup = null;

export function closeEngineGuideModal() {
  if (_activeGuideCleanup) {
    const fn = _activeGuideCleanup;
    _activeGuideCleanup = null;
    fn();
  }
}

export function openEngineGuideModal({
  engine,
  onInsertSkeleton,
  onLoadDemo,
  toast,
} = {}) {
  closeEngineGuideModal();

  const norm = normalizeEngine(engine);
  const mdText = buildEngineGuideMarkdown(norm);
  const { html, codeBlocks } = renderMarkdown(mdText, { copyableBlocks: true });
  const fmtText = buildFormatContractPreview(
    norm.vars.length > 0 || norm.enable_thought
      ? { ...norm, enabled: true }
      : BARGAIN_DEMO_CONFIG.engine,
  );

  const overlay = document.createElement('div');
  overlay.className = 'ait-guide-overlay';
  overlay.id = 'ait-guide-overlay';
  overlay.setAttribute('role', 'dialog');
  overlay.setAttribute('aria-modal', 'true');
  overlay.setAttribute('aria-label', '互動引擎寫法教學');
  overlay.innerHTML = `
    <div class="sheet ait-guide-sheet">
      <div class="sheet-header ait-guide-header">
        <h2 class="sheet-title">互動引擎寫法教學</h2>
        <button type="button" class="icon-btn" id="ait-guide-close" aria-label="關閉">${ICONS.close}</button>
      </div>
      <div class="sheet-body ait-guide-body">
        <article class="md-content" id="ait-guide-md">${html}</article>
      </div>
      <div class="sheet-footer ait-guide-footer">
        <button type="button" class="btn btn-secondary btn-sm" id="ait-guide-copy-fmt">複製格式指令</button>
        <button type="button" class="btn btn-secondary btn-sm" id="ait-guide-ins-skel">插入空白骨架</button>
        <button type="button" class="btn btn-primary btn-sm" id="ait-guide-load-demo">載入拍賣示範</button>
      </div>
    </div>
  `;

  const onKeyDown = (e) => {
    if (e.key === 'Escape') {
      e.stopPropagation();
      closeEngineGuideModal();
    }
  };

  _activeGuideCleanup = () => {
    window.removeEventListener('keydown', onKeyDown, true);
    overlay.remove();
  };

  document.body.appendChild(overlay);
  window.addEventListener('keydown', onKeyDown, true);

  overlay.addEventListener('click', (e) => {
    if (e.target === overlay) closeEngineGuideModal();
  });
  overlay.querySelector('#ait-guide-close')?.addEventListener('click', closeEngineGuideModal);

  bindMarkdownCopyButtons(overlay.querySelector('#ait-guide-md'), codeBlocks, { toast });

  overlay.querySelector('#ait-guide-copy-fmt')?.addEventListener('click', async () => {
    if (!fmtText) {
      toast?.('目前無格式指令可複製', true);
      return;
    }
    try {
      await navigator.clipboard.writeText(fmtText);
      toast?.('已複製管線格式指令到剪貼簿');
    } catch {
      toast?.('複製失敗', true);
    }
  });

  overlay.querySelector('#ait-guide-ins-skel')?.addEventListener('click', () => {
    closeEngineGuideModal();
    onInsertSkeleton?.();
  });

  overlay.querySelector('#ait-guide-load-demo')?.addEventListener('click', () => {
    closeEngineGuideModal();
    onLoadDemo?.(BARGAIN_DEMO_CONFIG);
  });
}
