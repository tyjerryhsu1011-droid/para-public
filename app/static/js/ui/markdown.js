// 共用安全 Markdown 渲染器（全先 HTML 跳脫防 XSS，支援標題、粗斜刪、程式碼區塊一鍵複製、清單、引用、分隔線與表格）

import { escapeHtml } from '../api.js';

function renderInlineMarkdown(rawEscaped) {
  const codeSlots = [];
  let s = rawEscaped.replace(/`([^`\n]+)`/g, (_m, code) => {
    const idx = codeSlots.length;
    codeSlots.push(`<code class="ai-inline-code">${code}</code>`);
    return `\u0000CODE${idx}\u0000`;
  });

  s = s
    .replace(/\*\*\*([^*\n]+)\*\*\*/g, '<strong><em>$1</em></strong>')
    .replace(/\*\*([^*\n]+)\*\*/g, '<strong>$1</strong>')
    .replace(/(^|[^*\w])\*([^*\n]+)\*(?!\*)/g, '$1<em>$2</em>')
    .replace(/~~([^~\n]+)~~/g, '<del>$1</del>');

  return s.replace(/\u0000CODE(\d+)\u0000/g, (_m, i) => codeSlots[Number(i)] || '');
}

function isTableSeparator(line) {
  return /^\|?(?:\s*:?-{2,}:?\s*\|)+\s*:?-{2,}:?\s*\|?$/.test(line.trim());
}

function splitTableRow(line) {
  let t = line.trim();
  if (t.startsWith('|')) t = t.slice(1);
  if (t.endsWith('|')) t = t.slice(0, -1);
  return t.split('|').map((c) => c.trim());
}

export function renderMarkdown(rawText) {
  const src = String(rawText || '').replace(/\r\n/g, '\n');
  if (!src.trim()) return '';

  const lines = src.split('\n');
  const out = [];
  let i = 0;

  while (i < lines.length) {
    const line = lines[i];
    const trimmed = line.trim();

    // 1. 多行程式碼區塊（附一鍵複製鈕）
    const fence = trimmed.match(/^```([a-zA-Z0-9_-]*)\s*$/);
    if (fence) {
      const lang = fence[1] || '';
      const buf = [];
      i += 1;
      while (i < lines.length && !lines[i].trim().startsWith('```')) {
        buf.push(lines[i]);
        i += 1;
      }
      if (i < lines.length) i += 1;
      const codeText = escapeHtml(buf.join('\n'));
      const langLabel = lang ? `<span class="md-code-lang">${escapeHtml(lang)}</span>` : '<span class="md-code-lang"></span>';
      out.push(
        `<div class="md-code-block"><div class="md-code-head">${langLabel}<button type="button" class="md-copy-btn" data-md-copy>複製</button></div><pre><code>${codeText}</code></pre></div>`,
      );
      continue;
    }

    // 2. 空行
    if (!trimmed) {
      out.push('<div class="ai-chat-gap"></div>');
      i += 1;
      continue;
    }

    // 3. 分隔線
    if (/^(?:-{3,}|\*{3,}|_{3,})$/.test(trimmed)) {
      out.push('<hr class="md-hr">');
      i += 1;
      continue;
    }

    // 4. 標題 H1-H4
    const heading = trimmed.match(/^(#{1,4})\s+(.+)$/);
    if (heading) {
      const lvl = heading[1].length;
      out.push(`<h${lvl} class="md-h md-h${lvl}">${renderInlineMarkdown(escapeHtml(heading[2]))}</h${lvl}>`);
      i += 1;
      continue;
    }

    // 5. 表格
    if (trimmed.includes('|') && i + 1 < lines.length && isTableSeparator(lines[i + 1])) {
      const headers = splitTableRow(line);
      i += 2;
      const rows = [];
      while (i < lines.length && lines[i].trim().includes('|') && lines[i].trim()) {
        rows.push(splitTableRow(lines[i]));
        i += 1;
      }
      const thead = `<thead><tr>${headers.map((h) => `<th>${renderInlineMarkdown(escapeHtml(h))}</th>`).join('')}</tr></thead>`;
      const tbody = `<tbody>${rows.map((r) => `<tr>${headers.map((_h, idx) => `<td>${renderInlineMarkdown(escapeHtml(r[idx] || ''))}</td>`).join('')}</tr>`).join('')}</tbody>`;
      out.push(`<div class="md-table-wrap"><table class="md-table">${thead}${tbody}</table></div>`);
      continue;
    }

    // 6. 引用
    if (trimmed.startsWith('>')) {
      const qLines = [];
      while (i < lines.length && lines[i].trim().startsWith('>')) {
        qLines.push(lines[i].trim().replace(/^>\s?/, ''));
        i += 1;
      }
      out.push(`<blockquote class="md-quote">${qLines.map((q) => renderInlineMarkdown(escapeHtml(q))).join('<br>')}</blockquote>`);
      continue;
    }

    // 7. 無序清單
    if (/^[-•*]\s+/.test(trimmed)) {
      const items = [];
      while (i < lines.length && /^[-•*]\s+/.test(lines[i].trim())) {
        items.push(lines[i].trim().replace(/^[-•*]\s+/, ''));
        i += 1;
      }
      out.push(`<ul class="ai-chat-list">${items.map((it) => `<li>${renderInlineMarkdown(escapeHtml(it))}</li>`).join('')}</ul>`);
      continue;
    }

    // 8. 有序清單
    if (/^\d+[.)、]\s+/.test(trimmed)) {
      const items = [];
      while (i < lines.length && /^\d+[.)、]\s+/.test(lines[i].trim())) {
        items.push(lines[i].trim().replace(/^\d+[.)、]\s+/, ''));
        i += 1;
      }
      out.push(`<ol class="ai-chat-list is-ordered">${items.map((it) => `<li>${renderInlineMarkdown(escapeHtml(it))}</li>`).join('')}</ol>`);
      continue;
    }

    // 9. 一般段落
    out.push(`<p>${renderInlineMarkdown(escapeHtml(line))}</p>`);
    i += 1;
  }

  return out.join('');
}

export function bindMarkdownCopyButtons(rootEl, notify = null) {
  if (!rootEl) return;
  rootEl.querySelectorAll('[data-md-copy]').forEach((btn) => {
    if (btn.dataset.mdBound === '1') return;
    btn.dataset.mdBound = '1';
    btn.addEventListener('click', async (e) => {
      e.stopPropagation();
      const pre = btn.closest('.md-code-block')?.querySelector('pre code');
      const text = pre ? pre.textContent || '' : '';
      if (!text) return;
      try {
        await navigator.clipboard.writeText(text);
        const orig = btn.textContent;
        btn.textContent = '已複製';
        setTimeout(() => { if (btn.isConnected) btn.textContent = orig; }, 1400);
        notify?.('已複製程式碼');
      } catch {
        notify?.('複製失敗', true);
      }
    });
  });
}
