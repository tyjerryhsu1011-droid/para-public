// 輕量零依賴安全 Markdown 渲染器（共用：主頁 AI 對話、思維小抄、互動引擎教學彈窗）
// 支援標題、粗斜刪、行內碼、多行程式碼區塊（可附一鍵複製）、有序／無序清單、引用、分隔線與表格

import { escapeHtml } from '../api.js';

function formatInlineMarkdown(escapedLine) {
  const codeTokens = [];
  let text = escapedLine.replace(/`([^`\n]+)`/g, (_m, code) => {
    const idx = codeTokens.length;
    codeTokens.push(`<code class="ai-inline-code">${code}</code>`);
    return `\u0000CODE${idx}\u0000`;
  });

  text = text
    .replace(/\*\*\*([^*\n]+)\*\*\*/g, '<strong><em>$1</em></strong>')
    .replace(/\*\*([^*\n]+)\*\*/g, '<strong>$1</strong>')
    .replace(/~~([^~\n]+)~~/g, '<del>$1</del>')
    .replace(/(^|[\s(（[「【])\*([^*\n]+)\*(?=$|[\s.,!?;:)）\]」】、，。！？])/g, '$1<em>$2</em>');

  return text.replace(/\u0000CODE(\d+)\u0000/g, (_m, i) => codeTokens[Number(i)] || '');
}

function splitTableRow(rawLine) {
  const trimmed = rawLine.trim().replace(/^\|/, '').replace(/\|$/, '');
  return trimmed.split('|').map((cell) => cell.trim());
}

function isTableSeparator(rawLine) {
  const trimmed = rawLine.trim();
  if (!trimmed.includes('|') || !trimmed.includes('-')) return false;
  const cells = splitTableRow(trimmed);
  return cells.length >= 2 && cells.every((c) => /^:?-{3,}:?$/.test(c));
}

export function renderMarkdown(rawText, { copyableBlocks = true } = {}) {
  const src = String(rawText || '').replace(/\r\n/g, '\n');
  const lines = src.split('\n');
  const out = [];
  const codeBlocks = [];

  let i = 0;
  let listType = null; // 'ul' | 'ol' | null
  let inQuote = false;

  const closeList = () => {
    if (listType) {
      out.push(`</${listType}>`);
      listType = null;
    }
  };
  const closeQuote = () => {
    if (inQuote) {
      out.push('</blockquote>');
      inQuote = false;
    }
  };

  while (i < lines.length) {
    const rawLine = lines[i];
    const trimmed = rawLine.trim();

    // 1. 多行程式碼區塊（```）
    if (trimmed.startsWith('```')) {
      closeList();
      closeQuote();
      const lang = trimmed.slice(3).trim().slice(0, 24);
      const buf = [];
      i += 1;
      while (i < lines.length && !lines[i].trim().startsWith('```')) {
        buf.push(lines[i]);
        i += 1;
      }
      if (i < lines.length) i += 1; // 跳過結尾 ```
      const rawCode = buf.join('\n');
      const idx = codeBlocks.length;
      codeBlocks.push(rawCode);
      const headHtml = (lang || copyableBlocks)
        ? `
          <div class="md-code-head">
            <span class="md-code-lang">${escapeHtml(lang || 'text')}</span>
            ${copyableBlocks ? `<button type="button" class="md-code-copy" data-md-copy="${idx}">複製</button>` : ''}
          </div>
        `
        : '';
      out.push(`<div class="md-code-block">${headHtml}<pre class="md-code-pre"><code>${escapeHtml(rawCode)}</code></pre></div>`);
      continue;
    }

    // 2. 空行
    if (!trimmed) {
      closeList();
      closeQuote();
      out.push('<div class="ai-chat-gap"></div>');
      i += 1;
      continue;
    }

    // 3. 分隔線
    if (/^(?:-{3,}|\*{3,}|_{3,})$/.test(trimmed)) {
      closeList();
      closeQuote();
      out.push('<hr class="md-hr">');
      i += 1;
      continue;
    }

    // 4. 標題（# ~ ####）
    const heading = trimmed.match(/^(#{1,4})\s+(.+)$/);
    if (heading) {
      closeList();
      closeQuote();
      const lvl = Math.min(4, heading[1].length);
      out.push(`<h${lvl + 2} class="md-h md-h${lvl}">${formatInlineMarkdown(escapeHtml(heading[2]))}</h${lvl + 2}>`);
      i += 1;
      continue;
    }

    // 5. 表格
    if (rawLine.includes('|') && i + 1 < lines.length && isTableSeparator(lines[i + 1])) {
      closeList();
      closeQuote();
      const headers = splitTableRow(rawLine);
      i += 2;
      const bodyRows = [];
      while (i < lines.length && lines[i].trim() && lines[i].includes('|')) {
        bodyRows.push(splitTableRow(lines[i]));
        i += 1;
      }
      out.push(`
        <div class="md-table-wrap">
          <table class="md-table">
            <thead><tr>${headers.map((h) => `<th>${formatInlineMarkdown(escapeHtml(h))}</th>`).join('')}</tr></thead>
            <tbody>${bodyRows.map((r) => `<tr>${headers.map((_, ci) => `<td>${formatInlineMarkdown(escapeHtml(r[ci] ?? ''))}</td>`).join('')}</tr>`).join('')}</tbody>
          </table>
        </div>
      `);
      continue;
    }

    // 6. 引用（>）
    const quote = rawLine.match(/^\s*>\s?(.*)$/);
    if (quote) {
      closeList();
      if (!inQuote) {
        out.push('<blockquote class="md-quote">');
        inQuote = true;
      }
      out.push(`<p>${formatInlineMarkdown(escapeHtml(quote[1]))}</p>`);
      i += 1;
      continue;
    }
    closeQuote();

    // 7. 無序清單 / 有序清單
    const ulMatch = trimmed.match(/^[-•*]\s+(.+)$/);
    const olMatch = trimmed.match(/^\d+[.)、]\s+(.+)$/);
    if (ulMatch || olMatch) {
      const nextType = ulMatch ? 'ul' : 'ol';
      if (listType !== nextType) {
        closeList();
        out.push(`<${nextType} class="ai-chat-list${nextType === 'ol' ? ' is-ordered' : ''}">`);
        listType = nextType;
      }
      const itemTxt = ulMatch ? ulMatch[1] : olMatch[1];
      out.push(`<li>${formatInlineMarkdown(escapeHtml(itemTxt))}</li>`);
      i += 1;
      continue;
    }
    closeList();

    // 8. 一般段落
    out.push(`<p>${formatInlineMarkdown(escapeHtml(rawLine))}</p>`);
    i += 1;
  }

  closeList();
  closeQuote();
  return { html: out.join(''), codeBlocks };
}

export function bindMarkdownCopyButtons(rootEl, codeBlocks, { toast } = {}) {
  if (!rootEl || !Array.isArray(codeBlocks) || codeBlocks.length === 0) return;
  rootEl.querySelectorAll('[data-md-copy]').forEach((btn) => {
    btn.addEventListener('click', async (e) => {
      e.stopPropagation();
      const idx = Number(btn.dataset.mdCopy);
      const raw = codeBlocks[idx];
      if (typeof raw !== 'string') return;
      try {
        await navigator.clipboard.writeText(raw);
        const orig = btn.textContent;
        btn.textContent = '已複製';
        toast?.('已複製格式到剪貼簿');
        setTimeout(() => {
          if (btn.isConnected) btn.textContent = orig;
        }, 1200);
      } catch {
        toast?.('複製失敗', true);
      }
    });
  });
}
