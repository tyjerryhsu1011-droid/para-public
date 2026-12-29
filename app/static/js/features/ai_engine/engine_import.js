// 純前端確定性變數掃描與「提示詞高手」三層容錯匯入解析器（零額外 AI 呼叫）

import {
  MAX_ENGINE_VARS,
  normalizeEngineConfig,
  sanitizeVarKey,
} from './engine_core.js';

const RESERVED_KEYS = new Set([
  'thought', 'state', 'reply', 'json', 'true', 'false', 'null',
  'end_status', 'key', 'delta', 'example', 'string', 'number',
]);

const SECRET_HINT_RE = /絕密|不可透露|隱藏|保密|不能說|不告訴玩家|對玩家隱藏|secret|hidden/i;
const TEXT_KEY_HINT_RE = /(?:^|_)(?:status|stage|phase|state|ending|result|mode|mood)(?:$|_)/i;
const TEXT_ASSIGN_RE_TPL = (key) => new RegExp(
  `(?:"${key}"\\s*:\\s*"[^"]+"|\\b${key}\\b[^\\n]{0,16}(?:設為|改為|變為|切換為|更新為)\\s*[「"'][^」"']+[」"'])`,
  'i',
);
const NUM_EXPR_RE_TPL = (key) => new RegExp(
  `(?:\\{${key}\\}|\\b${key}\\b)\\s*(?:>=|<=|==|!=|>|<|\\+|-|\\*|\\/)\\s*\\d|\\d+\\s*(?:>=|<=|>|<|\\+|-|\\*|\\/)\\s*(?:\\{${key}\\}|\\b${key}\\b)`,
  'i',
);

function cleanInferredLabel(raw, fallbackKey) {
  let s = String(raw || '')
    .replace(/^[\s\-•*+\d.、()（）【】[\]]+/, '')
    .replace(/[：:（(【[\s]+$/, '')
    .replace(/[`*_~]/g, '')
    .trim();
  // 若前面是一整句敘述，優先取最後一個逗號／頓號／分號後的短名詞
  const parts = s.split(/[，,；;。!！?？]/).map((x) => x.trim()).filter(Boolean);
  if (parts.length > 0) s = parts[parts.length - 1];
  s = s.replace(/^(?:目前|當前|系統|你的|我的)的?/, (m) => (s.length - m.length >= 2 ? '' : m)).trim();
  if (!s || s.length > 16 || /^[a-zA-Z0-9_]+$/.test(s)) return fallbackKey;
  return s.slice(0, 24);
}

function inferLabelFromLines(lines, key) {
  const tokenRe = new RegExp(`\\{${key}\\}|\\b${key}_delta\\b`, 'i');
  for (const line of lines) {
    if (!tokenRe.test(line)) continue;
    // 常見寫法：- 真實底價：{floor_price} 或 賣方耐心（{patience}）
    const mBefore = line.match(new RegExp(`([^：:，,；;。()（）\\n]{1,22})\\s*[：:（(]\\s*\\{${key}\\}`, 'i'));
    if (mBefore) return cleanInferredLabel(mBefore[1], key);
    const mColon = line.match(new RegExp(`([^：:\\n]{1,22})[：:]\\s*[^\\n]*\\{${key}\\}`, 'i'));
    if (mColon) return cleanInferredLabel(mColon[1], key);
    const mParen = line.match(new RegExp(`([^：:，,；;。()（）\\n]{1,22})\\s*[（(]\\s*${key}(?:_delta)?\\s*[）)]`, 'i'));
    if (mParen) return cleanInferredLabel(mParen[1], key);
  }
  return key;
}

function inferVarFromContext(key, fullText, lines, hasDeltaRef) {
  const relatedLines = lines.filter((ln) => new RegExp(`\\{${key}\\}|\\b${key}(?:_delta)?\\b`, 'i').test(ln));
  const joined = relatedLines.join('\n');
  const secret = SECRET_HINT_RE.test(joined);

  const isMeter = hasDeltaRef
    || new RegExp(`\\{${key}\\}\\s*/\\s*100\\b|\\{${key}\\}\\s*%|\\b${key}_delta\\b`, 'i').test(fullText);
  if (isMeter) {
    return {
      key,
      label: inferLabelFromLines(relatedLines, key),
      type: 'meter',
      initial: 50,
      min: 0,
      max: 100,
      secret,
    };
  }

  const isText = TEXT_ASSIGN_RE_TPL(key).test(fullText) || (TEXT_KEY_HINT_RE.test(key) && !NUM_EXPR_RE_TPL(key).test(fullText));
  if (isText) {
    return {
      key,
      label: inferLabelFromLines(relatedLines, key),
      type: 'text',
      initial: '進行中',
      secret,
    };
  }

  if (NUM_EXPR_RE_TPL(key).test(fullText)) {
    return {
      key,
      label: inferLabelFromLines(relatedLines, key),
      type: 'number',
      initial: 0,
      min: null,
      max: null,
      secret,
    };
  }

  return {
    key,
    label: inferLabelFromLines(relatedLines, key),
    type: 'number',
    initial: 0,
    min: null,
    max: null,
    secret,
  };
}

/**
 * 掃描任意手寫提示詞中的 `{key}` 與 `"key_delta"`，僅補齊黑板缺少的變數（絕不覆蓋既有設定）。
 */
export function scanVariablesFromPrompt(promptText, existingVars = []) {
  const src = String(promptText || '');
  const existingKeys = new Set(
    (Array.isArray(existingVars) ? existingVars : [])
      .map((v) => sanitizeVarKey(v?.key))
      .filter(Boolean),
  );
  const remain = Math.max(0, MAX_ENGINE_VARS - existingKeys.size);
  if (remain === 0 || !src.trim()) return [];

  const foundOrder = [];
  const deltaSet = new Set();
  const seen = new Set();

  const pushKey = (raw, isDelta = false) => {
    const k = sanitizeVarKey(raw);
    if (!k || RESERVED_KEYS.has(k.toLowerCase())) return;
    if (isDelta) deltaSet.add(k);
    if (!seen.has(k)) {
      seen.add(k);
      foundOrder.push(k);
    }
  };

  // 先掃描 {key} 佔位符
  for (const m of src.matchAll(/\{([a-zA-Z_][a-zA-Z0-9_]{0,31})\}/g)) {
    const raw = m[1];
    if (raw.toLowerCase().endsWith('_delta') && raw.length > 6) {
      pushKey(raw.slice(0, -6), true);
    } else {
      pushKey(raw, false);
    }
  }

  // 再掃描 "key_delta" / key_delta 變化量引用
  for (const m of src.matchAll(/["'`]?([a-zA-Z_][a-zA-Z0-9_]{0,31})_delta\b["'`]?/g)) {
    pushKey(m[1], true);
  }

  // 偵測常見狀態賦值（如 "status": "DEAL"）
  for (const m of src.matchAll(/"([a-zA-Z_][a-zA-Z0-9_]{0,31})"\s*:\s*"[^"]+"/g)) {
    const raw = m[1];
    if (!raw.toLowerCase().endsWith('_delta')) pushKey(raw, false);
  }

  const lines = src.split('\n');
  const added = [];
  for (const k of foundOrder) {
    if (existingKeys.has(k)) continue;
    added.push(inferVarFromContext(k, src, lines, deltaSet.has(k)));
    if (added.length >= remain) break;
  }
  return added;
}

function parseLooseJson(raw) {
  let text = String(raw || '').trim();
  if (!text) return null;
  text = text
    .replace(/,\s*([}\]])/g, '$1')
    .replace(/:\s*\+(\d+(?:\.\d+)?)/g, ': $1');
  try {
    return JSON.parse(text);
  } catch {
    return null;
  }
}

function extractCodeBlocks(markdown) {
  const blocks = [];
  const src = String(markdown || '').replace(/\r\n/g, '\n');
  const re = /```([a-zA-Z0-9_-]*)[ \t]*\n([\s\S]*?)```/g;
  for (const m of src.matchAll(re)) {
    blocks.push({ lang: (m[1] || '').toLowerCase(), content: (m[2] || '').trim() });
  }
  return blocks;
}

function parseNumberPair(raw) {
  const s = String(raw || '').trim();
  const m = s.match(/(-?\d+(?:\.\d+)?)\s*(?:~|～|到|to|[-–—])\s*(-?\d+(?:\.\d+)?)/i);
  if (!m) return null;
  return [Number(m[1]), Number(m[2])];
}

function parseBoolZh(raw) {
  const s = String(raw || '').trim().toLowerCase();
  if (!s) return false;
  return /^(?:true|yes|1|y|是|隱藏|絕密|勾選|✓|✔|☑)$/i.test(s) || /絕密|隱藏/.test(s);
}

function parseEngineFromJsonBlocks(blocks) {
  for (const blk of blocks) {
    if (blk.lang && blk.lang !== 'json' && blk.lang !== 'jsonc') continue;
    const obj = parseLooseJson(blk.content);
    if (!obj || typeof obj !== 'object') continue;
    const rawEng = obj.engine && typeof obj.engine === 'object' ? obj.engine : obj;
    const rawVars = Array.isArray(rawEng) ? rawEng : (Array.isArray(rawEng.vars) ? rawEng.vars : (Array.isArray(rawEng.variables) ? rawEng.variables : null));
    if (!rawVars || rawVars.length === 0) continue;

    // 過濾非變數物件（如純狀態更新示例 {"trust_delta": 0}）
    const hasVarDef = rawVars.some((item) => item && typeof item === 'object' && item.key);
    if (!hasVarDef) continue;

    const normalized = normalizeEngineConfig({
      enabled: true,
      append_format: rawEng.append_format !== false,
      include_thought: rawEng.include_thought !== false,
      end_statuses: rawEng.end_statuses || obj.end_statuses || [],
      vars: rawVars.map((v) => ({
        ...v,
        initial: v.initial ?? v.start_value ?? v.default,
      })),
    });
    if (normalized.vars.length > 0) return normalized;
  }
  return null;
}

function isTableSepLine(line) {
  return /^\|?(?:\s*:?-{2,}:?\s*\|)+\s*:?-{2,}:?\s*\|?$/.test(line.trim());
}

function splitTableCells(line) {
  let t = line.trim();
  if (t.startsWith('|')) t = t.slice(1);
  if (t.endsWith('|')) t = t.slice(0, -1);
  return t.split('|').map((c) => c.trim().replace(/[`*]/g, ''));
}

function parseEngineFromMarkdownTable(markdown) {
  const lines = String(markdown || '').replace(/\r\n/g, '\n').split('\n');
  for (let i = 0; i + 1 < lines.length; i += 1) {
    if (!lines[i].includes('|') || !isTableSepLine(lines[i + 1])) continue;
    const headers = splitTableCells(lines[i]).map((h) => h.toLowerCase());
    const idxKey = headers.findIndex((h) => /鍵名|key/.test(h));
    if (idxKey < 0) continue;

    const idxLabel = headers.findIndex((h) => /顯示名|名稱|label/.test(h));
    const idxType = headers.findIndex((h) => /型別|類型|type/.test(h));
    const idxInit = headers.findIndex((h) => /初始|start_value|initial/.test(h));
    const idxRange = headers.findIndex((h) => /上下限|範圍|隨機|min|max/.test(h));
    const idxSecret = headers.findIndex((h) => /絕密|隱藏|secret/.test(h));
    const idxEnd = headers.findIndex((h) => /結束狀態|end_status/.test(h));

    const vars = [];
    const endStatuses = [];
    for (let r = i + 2; r < lines.length && lines[r].includes('|') && lines[r].trim(); r += 1) {
      const cells = splitTableCells(lines[r]);
      const key = sanitizeVarKey(cells[idxKey]);
      if (!key) continue;
      const label = (idxLabel >= 0 ? cells[idxLabel] : '') || key;
      const rawType = (idxType >= 0 ? cells[idxType] : '').toLowerCase();
      let type = 'number';
      if (/meter|進度|百分比/.test(rawType)) type = 'meter';
      else if (/text|文字|字串|狀態/.test(rawType)) type = 'text';

      const rawInit = idxInit >= 0 ? cells[idxInit] : '';
      const rawRange = idxRange >= 0 ? cells[idxRange] : '';
      const secret = idxSecret >= 0 ? parseBoolZh(cells[idxSecret]) : false;

      if (idxEnd >= 0 && cells[idxEnd] && !/^(?:無|-|—|\/|否|none)$/i.test(cells[idxEnd])) {
        for (const s of cells[idxEnd].split(/[,，、;/]+/).map((x) => x.trim()).filter(Boolean)) {
          if (!endStatuses.includes(s)) endStatuses.push(s);
        }
      }

      if (type === 'text') {
        vars.push({ key, label, type, initial: rawInit || '進行中', secret });
      } else {
        const entry = {
          key,
          label,
          type,
          initial: Number.isFinite(Number(rawInit)) && rawInit !== '' ? Number(rawInit) : (type === 'meter' ? 50 : 0),
          min: type === 'meter' ? 0 : null,
          max: type === 'meter' ? 100 : null,
          secret,
        };
        const randMatch = rawRange.match(/隨機[^0-9-]*(-?\d+(?:\.\d+)?)\s*(?:~|～|到|[-–—])\s*(-?\d+(?:\.\d+)?)/i);
        const boundMatch = rawRange.match(/(?:範圍|上下限)?[^0-9-]*(-?\d+(?:\.\d+)?)\s*(?:~|～|到|[-–—])\s*(-?\d+(?:\.\d+)?)/i);
        if (randMatch) {
          entry.random_min = Number(randMatch[1]);
          entry.random_max = Number(randMatch[2]);
        }
        const pair = parseNumberPair(rawRange.replace(/隨機[^/]*/i, ''));
        if (pair) {
          entry.min = pair[0];
          entry.max = pair[1];
        } else if (boundMatch && !randMatch) {
          entry.min = Number(boundMatch[1]);
          entry.max = Number(boundMatch[2]);
        }
        vars.push(entry);
      }
      if (vars.length >= MAX_ENGINE_VARS) break;
    }

    if (vars.length > 0) {
      return normalizeEngineConfig({
        enabled: true,
        append_format: true,
        include_thought: true,
        end_statuses: endStatuses,
        vars,
      });
    }
  }
  return null;
}

function extractBestPromptBlock(blocks) {
  const candidates = blocks.filter((b) => {
    if (b.lang === 'json' || b.lang === 'jsonc' || b.lang === 'xml') return false;
    if (!b.content || b.content.length < 15) return false;
    // 排除純 <thought>/<state>/<reply> 示範區塊
    if (/^\s*<thought>[\s\S]*<\/reply>\s*$/i.test(b.content)) return false;
    return true;
  });
  if (candidates.length === 0) return '';
  candidates.sort((a, b) => b.content.length - a.content.length);
  return candidates[0].content;
}

/**
 * 三層容錯解析「提示詞高手」回覆：
 *   1. 優先讀取標準 ```json 區塊（精準含初始值／上下限／隨機區間／絕密／結束狀態詞）
 *   2. 若模型漏寫 JSON，改讀 Markdown 變數設定表
 *   3. 最後退回掃描手寫提示詞中的 `{變數}` 與 `key_delta`
 *
 * @returns {{ prompt: string, engine: object, source: 'json'|'table'|'scan' } | null}
 */
export function extractInteractiveSetupFromReply(markdownText) {
  const src = String(markdownText || '').trim();
  if (!src || src.length < 20) return null;

  const blocks = extractCodeBlocks(src);
  const promptText = extractBestPromptBlock(blocks);

  // Layer 1: 標準 JSON 設定區塊
  const jsonEngine = parseEngineFromJsonBlocks(blocks);
  if (jsonEngine) {
    return { prompt: promptText, engine: jsonEngine, source: 'json' };
  }

  // Layer 2: Markdown 變數設定表
  const tableEngine = parseEngineFromMarkdownTable(src);
  if (tableEngine) {
    return { prompt: promptText, engine: tableEngine, source: 'table' };
  }

  // Layer 3: 僅在存在非 JSON 提示詞區塊（避免一般聊天誤亮按鈕）且掃出變數時退回掃描
  if (promptText) {
    const scanned = scanVariablesFromPrompt(promptText, []);
    if (scanned.length > 0) {
      return {
        prompt: promptText,
        engine: normalizeEngineConfig({
          enabled: true,
          append_format: true,
          include_thought: true,
          end_statuses: [],
          vars: scanned,
        }),
        source: 'scan',
      };
    }
  }

  return null;
}
