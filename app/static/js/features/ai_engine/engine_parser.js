// 互動引擎純代碼偵測與一鍵匯入解析器（零 DOM 依賴、純記憶體運算）
// 支援：
// 1. 掃描任意手寫提示詞中的 {變數} 與 key_delta，自動推斷顯示名、型別、絕密與結束狀態詞
// 2. 三層容錯解析「提示詞高手」回覆（para-engine/json 區塊 → Markdown 變數表 → 純代碼變數掃描）

import { normalizeEngine } from './engine_core.js';

const KEY_RE = /^[a-zA-Z_][a-zA-Z0-9_]{0,31}$/;

const METER_KEY_HINTS = /(?:patience|hp|mp|sanity|san|trust|affection|favor|favour|mood|stamina|energy|alert|stress|anger|progress|affinity|hp_|_hp|meter|gauge|bar|level|score|rate|ratio|耐心|好感|理智|體力|精力|警戒|壓力|怒氣|情緒|信任|進度|飽食|生命|血量|魔力)/i;
const NUMBER_KEY_HINTS = /(?:price|offer|cost|gold|money|coin|cash|budget|round|turn|day|time|count|qty|amount|num|age|distance|weight|height|step|limit|cap|底價|報價|價格|出價|金錢|金幣|金額|回合|次數|天數|數量|距離)/i;
const TEXT_KEY_HINTS = /(?:^|_)(?:status|state|stage|phase|item|name|title|role|location|place|scene|mode|ending|result|target|weapon|clue|secret_info|info|desc)(?:$|_)/i;
const SECRET_LINE_RE = /(?:絕密|機密|保密|不可透露|禁止透露|嚴禁透露|不得透露|不公開|隱藏|暗數|\bsecret\b)/i;
const ONGOING_STATUS_WORDS = new Set([
  'NEGOTIATING', 'ACTIVE', 'PLAYING', 'ONGOING', 'RUNNING', 'NORMAL',
  'START', 'INIT', 'INITIAL', 'OPEN', 'IDLE', 'WAITING', 'IN_PROGRESS', 'PENDING',
]);

function toOptNum(val) {
  if (val === null || val === undefined || val === '' || typeof val === 'boolean') return null;
  if (typeof val === 'string') {
    const cleaned = val.trim().replace(/,/g, '');
    if (!cleaned || !/^-?\d+(?:\.\d+)?$/.test(cleaned)) return null;
    const n = Number(cleaned);
    return Number.isFinite(n) ? n : null;
  }
  const n = Number(val);
  return Number.isFinite(n) ? n : null;
}

function parseBoolLoose(val) {
  if (typeof val === 'boolean') return val;
  if (typeof val === 'number') return val !== 0;
  const s = String(val ?? '').trim().toLowerCase();
  if (!s) return false;
  return /^(?:true|yes|y|1|是|對|要|有|絕密|隱藏|secret|✓|✔|☑)$/.test(s) || (s.includes('絕密') && !s.includes('否') && !s.includes('非'));
}

function parseTypeLoose(rawType) {
  const s = String(rawType ?? '').trim().toLowerCase();
  if (!s) return '';
  if (s.includes('meter') || s.includes('進度') || s.includes('量表') || s.includes('血條') || s.includes('gauge') || s.includes('bar')) {
    return 'meter';
  }
  if (s.includes('number') || s.includes('num') || s.includes('int') || s.includes('float') || s.includes('數值') || s.includes('數字')) {
    return 'number';
  }
  if (s.includes('text') || s.includes('str') || s.includes('enum') || s.includes('文字') || s.includes('狀態') || s.includes('字串')) {
    return 'text';
  }
  return '';
}

function parseNumberPair(str) {
  const m = String(str || '').match(/(-?\d+(?:\.\d+)?)\s*(?:~|～|至|到|\.{2,3}|-|—)\s*(-?\d+(?:\.\d+)?)/);
  if (!m) return null;
  const a = toOptNum(m[1]);
  const b = toOptNum(m[2]);
  if (a === null || b === null) return null;
  return a <= b ? [a, b] : [b, a];
}

function normalizeRawVarSpec(item) {
  if (!item || typeof item !== 'object') return null;
  const key = String(item.key || item.var || item.id || '').trim().replace(/^\{+|\}+$/g, '');
  if (!key || !KEY_RE.test(key)) return null;

  const rawLabel = item.label ?? item.display_name ?? item.displayName ?? item.title ?? item.name ?? key;
  const label = String(rawLabel || key).trim().slice(0, 24) || key;
  let type = parseTypeLoose(item.type ?? item.var_type ?? item.kind);

  const rawInit = item.initial ?? item.start_value ?? item.startValue ?? item.default ?? item.value;
  let min = toOptNum(item.min ?? item.min_value ?? item.minValue);
  let max = toOptNum(item.max ?? item.max_value ?? item.maxValue);
  let rmin = toOptNum(item.random_min ?? item.randomMin ?? item.rand_min);
  let rmax = toOptNum(item.random_max ?? item.randomMax ?? item.rand_max);

  if (Array.isArray(item.range) && item.range.length >= 2) {
    if (min === null) min = toOptNum(item.range[0]);
    if (max === null) max = toOptNum(item.range[1]);
  }
  const randArr = item.random_range ?? item.randomRange ?? item.random;
  if (Array.isArray(randArr) && randArr.length >= 2) {
    if (rmin === null) rmin = toOptNum(randArr[0]);
    if (rmax === null) rmax = toOptNum(randArr[1]);
  } else if (typeof randArr === 'string') {
    const pair = parseNumberPair(randArr);
    if (pair) {
      if (rmin === null) rmin = pair[0];
      if (rmax === null) rmax = pair[1];
    }
  }

  if (!type) {
    if (rmin !== null || rmax !== null || min !== null || max !== null || typeof rawInit === 'number') {
      type = METER_KEY_HINTS.test(`${key} ${label}`) ? 'meter' : 'number';
    } else if (toOptNum(rawInit) !== null && !TEXT_KEY_HINTS.test(key)) {
      type = METER_KEY_HINTS.test(`${key} ${label}`) ? 'meter' : 'number';
    } else {
      type = 'text';
    }
  }

  const secret = parseBoolLoose(item.secret ?? item.is_secret ?? item.isSecret ?? item.hidden);
  const out = { key, label, type, secret };
  if (type === 'text') {
    out.initial = String(rawInit ?? '').trim().slice(0, 120);
  } else {
    let initNum = toOptNum(rawInit);
    if (initNum === null) {
      if (rmin !== null && rmax !== null) initNum = Math.round((rmin + rmax) / 2);
      else initNum = type === 'meter' ? (max ?? 100) : 0;
    }
    out.initial = initNum;
    if (min !== null) out.min = min;
    if (max !== null) out.max = max;
    if (rmin !== null && rmax !== null) {
      out.random_min = Math.min(rmin, rmax);
      out.random_max = Math.max(rmin, rmax);
    }
  }
  return out;
}

function cleanLabelCandidate(raw) {
  let s = String(raw || '')
    .replace(/^\s*[-*•・]+\s*/, '')
    .replace(/^\s*\d+[.)、]\s*/, '')
    .replace(/[*`#]/g, '')
    .replace(/[（(][^()（）]*[）)]/g, '')
    .trim();
  s = s.replace(/[:：]\s*$/, '').trim();
  if (!s || s.length > 24 || /[{}<>]/.test(s)) return '';
  if (/^(?:如果|若|當|當作|輸出|動作|規則|步驟|step\s*\d+|注意|請|系統|目前|當前)$/i.test(s)) return '';
  return s;
}

function extractEndStatusesFromText(text) {
  const src = String(text || '');
  const found = [];
  const pushTok = (tok) => {
    const clean = String(tok || '').trim().replace(/^["'`]+|["'`]+$/g, '');
    if (!clean || clean.length > 32) return;
    if (!/^[A-Z][A-Z0-9_]{1,31}$/.test(clean)) return;
    if (ONGOING_STATUS_WORDS.has(clean)) return;
    if (!found.includes(clean) && found.length < 8) found.push(clean);
  };

  // 1. 明確標註「結束狀態詞：...」或 end_statuses
  for (const line of src.split('\n')) {
    if (/(?:結束狀態詞|結束詞|結算狀態|end_statuses)/i.test(line)) {
      const m = line.match(/[A-Z][A-Z0-9_]{1,31}/g);
      if (m) m.forEach(pushTok);
    }
  }

  // 2. JSON 賦值形式："status": "DEAL"
  const assignRe = /["'](?:status|state|ending|result)["']\s*[:：]\s*["']([A-Z][A-Z0-9_]{1,31})["']/g;
  let m;
  while ((m = assignRe.exec(src)) !== null) {
    pushTok(m[1]);
  }
  return found;
}

export function detectVariablesFromPrompt(promptText, existingEngine = null) {
  const src = String(promptText || '').replace(/\r\n/g, '\n');
  const existing = existingEngine ? normalizeEngine(existingEngine) : null;
  const existingKeys = new Set((existing?.vars || []).map((v) => v.key));

  if (!src.trim()) {
    const base = existing || normalizeEngine({ enabled: true });
    return {
      detectedVars: [],
      addedVars: [],
      addedEndStatuses: [],
      mergedEngine: base,
    };
  }

  const lines = src.split('\n');
  const order = [];
  const meta = new Map();

  const touch = (key) => {
    if (!KEY_RE.test(key)) return null;
    if (!meta.has(key)) {
      order.push(key);
      meta.set(key, {
        key,
        label: '',
        lines: [],
        hasDelta: false,
        hasPlaceholder: false,
        hasSlashMax: null,
        hasNumberAssign: null,
        hasTextAssign: '',
        hasNumericOp: false,
        secret: false,
        randomPair: null,
        rangePair: null,
        explicitInit: null,
      });
    }
    return meta.get(key);
  };

  // 1. 掃描 {key} 佔位符與行上下文
  for (const line of lines) {
    const phRe = /(?<!\{)\{([a-zA-Z_][a-zA-Z0-9_]{0,31})\}(?!\})/g;
    let m;
    while ((m = phRe.exec(line)) !== null) {
      const k = m[1];
      const info = touch(k);
      if (!info) continue;
      info.hasPlaceholder = true;
      info.lines.push(line);

      if (!info.label) {
        const before = line.slice(0, m.index);
        const colonIdx = Math.max(before.lastIndexOf('：'), before.lastIndexOf(':'));
        if (colonIdx !== -1) {
          const cand = cleanLabelCandidate(before.slice(0, colonIdx));
          if (cand) info.label = cand;
        }
      }

      if (SECRET_LINE_RE.test(line)) info.secret = true;

      const after = line.slice(m.index + m[0].length);
      const slashM = after.match(/^\s*\/\s*(\d+(?:\.\d+)?)/);
      if (slashM && info.hasSlashMax === null) {
        info.hasSlashMax = toOptNum(slashM[1]);
      }

      const escapedKey = k.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
      const numOpRe = new RegExp(`(?:\\{${escapedKey}\\}\\s*(?:[*+\\-/<>=]|元|塊|金|分|次|天|歲|%|倍)|(?:<=|>=|<|>)\\s*\\{${escapedKey}\\})`);
      if (numOpRe.test(line)) info.hasNumericOp = true;

      if (!info.randomPair && /隨機/i.test(line)) {
        const rm = line.match(/隨機[^0-9-]{0,6}(-?\d+(?:\.\d+)?)\s*(?:~|～|至|到|-|—)\s*(-?\d+(?:\.\d+)?)/);
        if (rm) {
          const a = toOptNum(rm[1]);
          const b = toOptNum(rm[2]);
          if (a !== null && b !== null) info.randomPair = a <= b ? [a, b] : [b, a];
        }
      }

      if (!info.rangePair && /(?:範圍|上下限|區間)/i.test(line)) {
        const rg = line.match(/(?:範圍|上下限|區間)[^0-9-]{0,6}(-?\d+(?:\.\d+)?)\s*(?:~|～|至|到|-|—)\s*(-?\d+(?:\.\d+)?)/);
        if (rg) {
          const a = toOptNum(rg[1]);
          const b = toOptNum(rg[2]);
          if (a !== null && b !== null) info.rangePair = a <= b ? [a, b] : [b, a];
        }
      }

      if (info.explicitInit === null && /(?:初始|預設|開局)/i.test(line) && !/隨機/i.test(line)) {
        const im = line.match(/(?:初始值?|預設值?|開局)\s*[:：=]?\s*(-?\d+(?:\.\d+)?)/);
        if (im) info.explicitInit = toOptNum(im[1]);
      }
    }
  }

  // 2. 掃描 "key_delta" / 'key_delta'
  const deltaRe = /["']([a-zA-Z_][a-zA-Z0-9_]{0,25})_delta["']/g;
  let dm;
  while ((dm = deltaRe.exec(src)) !== null) {
    const info = touch(dm[1]);
    if (info) info.hasDelta = true;
  }

  // 3. 掃描明確 JSON 狀態賦值："key": 123 或 "key": "VALUE"（排除 _delta 與思維/回覆保留鍵）
  const reservedKeys = new Set(['thought', 'reply', 'state', 'key', 'label', 'type', 'secret', 'initial', 'min', 'max', 'random_min', 'random_max', 'end_statuses', 'vars']);
  const numAssignRe = /["']([a-zA-Z_][a-zA-Z0-9_]{0,31})["']\s*:\s*(-?\d+(?:\.\d+)?)/g;
  let nm;
  while ((nm = numAssignRe.exec(src)) !== null) {
    const k = nm[1];
    if (k.endsWith('_delta') || reservedKeys.has(k)) continue;
    const info = touch(k);
    if (info && info.hasNumberAssign === null) info.hasNumberAssign = toOptNum(nm[2]);
  }

  const strAssignRe = /["']([a-zA-Z_][a-zA-Z0-9_]{0,31})["']\s*:\s*["']([^"'\n]{1,40})["']/g;
  let sm;
  while ((sm = strAssignRe.exec(src)) !== null) {
    const k = sm[1];
    if (k.endsWith('_delta') || reservedKeys.has(k)) continue;
    const val = sm[2].trim();
    // 僅在鍵已出現於佔位符、或屬於常見狀態文字鍵時納入，避免誤抓無關範例 JSON
    if (!meta.has(k) && !TEXT_KEY_HINTS.test(k)) continue;
    const info = touch(k);
    if (info && !info.hasTextAssign) info.hasTextAssign = val;
  }

  const detectedVars = [];
  for (const key of order) {
    if (detectedVars.length >= 16) break;
    const info = meta.get(key);
    if (!info) continue;
    const hintText = `${key} ${info.label}`;

    let type = 'text';
    if (info.hasSlashMax !== null) {
      type = 'meter';
    } else if (info.hasDelta && METER_KEY_HINTS.test(hintText)) {
      type = 'meter';
    } else if (info.hasDelta || info.hasNumericOp || info.randomPair || info.rangePair || info.hasNumberAssign !== null) {
      type = (METER_KEY_HINTS.test(hintText) && !NUMBER_KEY_HINTS.test(hintText)) ? 'meter' : 'number';
    } else if (TEXT_KEY_HINTS.test(key) || info.hasTextAssign) {
      type = 'text';
    } else if (METER_KEY_HINTS.test(hintText)) {
      type = 'meter';
    } else if (NUMBER_KEY_HINTS.test(hintText)) {
      type = 'number';
    }

    const entry = {
      key,
      label: info.label || key,
      type,
      secret: Boolean(info.secret),
    };
    if (type === 'meter') {
      const lo = info.rangePair ? info.rangePair[0] : 0;
      const hi = info.hasSlashMax ?? (info.rangePair ? info.rangePair[1] : 100);
      entry.min = Math.min(lo, hi);
      entry.max = Math.max(lo, hi);
      entry.initial = info.explicitInit ?? entry.max;
      if (info.randomPair) {
        entry.random_min = info.randomPair[0];
        entry.random_max = info.randomPair[1];
      }
    } else if (type === 'number') {
      if (info.rangePair) {
        entry.min = info.rangePair[0];
        entry.max = info.rangePair[1];
      }
      if (info.randomPair) {
        entry.random_min = info.randomPair[0];
        entry.random_max = info.randomPair[1];
        entry.initial = info.explicitInit ?? Math.round((info.randomPair[0] + info.randomPair[1]) / 2);
      } else {
        entry.initial = info.explicitInit ?? info.hasNumberAssign ?? 0;
      }
    } else {
      const initStr = (info.hasTextAssign && ONGOING_STATUS_WORDS.has(info.hasTextAssign))
        ? info.hasTextAssign
        : (key === 'status' ? 'ACTIVE' : '');
      entry.initial = initStr;
    }
    detectedVars.push(entry);
  }

  const endCandidates = extractEndStatusesFromText(src);
  const addedVars = [];
  const baseVars = existing ? [...existing.vars] : [];
  for (const v of detectedVars) {
    if (existingKeys.has(v.key) || baseVars.length >= 16) continue;
    baseVars.push(v);
    addedVars.push(v);
    existingKeys.add(v.key);
  }

  const baseEnds = existing
    ? [...(existing.end_statuses || [])]
    : (endCandidates.length > 0 ? [] : ['DEAL', 'KICK_OUT', 'END']);
  const addedEndStatuses = [];
  for (const tok of endCandidates) {
    if (!baseEnds.includes(tok) && baseEnds.length < 8) {
      baseEnds.push(tok);
      addedEndStatuses.push(tok);
    }
  }

  const mergedEngine = normalizeEngine({
    ...(existing || {}),
    enabled: true,
    vars: baseVars,
    end_statuses: baseEnds,
  });

  return {
    detectedVars,
    addedVars,
    addedEndStatuses,
    mergedEngine,
  };
}

export function countMissingVarsInPrompt(promptText, existingEngine = null) {
  const { addedVars } = detectVariablesFromPrompt(promptText, existingEngine);
  return addedVars.length;
}

function extractFencedBlocks(rawText) {
  const src = String(rawText || '').replace(/\r\n/g, '\n');
  const blocks = [];
  const re = /```([a-zA-Z0-9_-]*)[ \t]*\n([\s\S]*?)```/g;
  let m;
  while ((m = re.exec(src)) !== null) {
    blocks.push({
      lang: (m[1] || '').trim().toLowerCase(),
      content: (m[2] || '').trim(),
      index: m.index,
      endIndex: m.index + m[0].length,
    });
  }
  return blocks;
}

function tryParseJsonLoose(raw) {
  const src = String(raw || '').trim();
  if (!src || (!src.startsWith('{') && !src.startsWith('['))) return null;
  try {
    return JSON.parse(src);
  } catch {
    // 容錯處理本機模型偶發的尾隨逗號（, } 或 , ]）
    try {
      const cleaned = src.replace(/,\s*([}\]])/g, '$1');
      return JSON.parse(cleaned);
    } catch {
      return null;
    }
  }
}

function parseJsonEngineBlock(blocks) {
  const sorted = [...blocks].sort((a, b) => {
    const score = (bItem) => {
      if (bItem.lang === 'para-engine') return 3;
      if (bItem.lang === 'json' || bItem.lang === 'jsonc') return 2;
      return bItem.content.startsWith('{') ? 1 : 0;
    };
    return score(b) - score(a);
  });

  for (const blk of sorted) {
    if (!blk.content.startsWith('{')) continue;
    const obj = tryParseJsonLoose(blk.content);
    if (!obj || typeof obj !== 'object' || Array.isArray(obj)) continue;

    const engNode = (obj.engine && typeof obj.engine === 'object' && Array.isArray(obj.engine.vars))
      ? obj.engine
      : (Array.isArray(obj.vars) ? obj : null);
    if (!engNode) continue;

    const vars = engNode.vars.map(normalizeRawVarSpec).filter(Boolean);
    if (vars.length === 0) continue;

    const rawEnds = engNode.end_statuses ?? obj.end_statuses;
    const endStatuses = Array.isArray(rawEnds)
      ? rawEnds.map((s) => String(s || '').trim()).filter(Boolean)
      : (typeof rawEnds === 'string' ? rawEnds.split(/[,，\s]+/).map((s) => s.trim()).filter(Boolean) : undefined);

    return {
      block: blk,
      name: String(obj.name || obj.title || '').trim().slice(0, 40),
      role: String(obj.role || '').trim().slice(0, 120),
      focus: String(obj.focus || '').trim().slice(0, 200),
      engine: normalizeEngine({
        enabled: true,
        enable_thought: engNode.enable_thought !== false,
        auto_format_prompt: engNode.auto_format_prompt !== false,
        vars,
        ...(endStatuses && endStatuses.length > 0 ? { end_statuses: endStatuses } : {}),
      }),
    };
  }
  return null;
}

function splitMdTableRow(line) {
  return String(line || '').trim().replace(/^\|/, '').replace(/\|$/, '').split('|').map((c) => c.trim());
}

function isMdTableSep(line) {
  const t = String(line || '').trim();
  if (!t.includes('|') || !t.includes('-')) return false;
  const cells = splitMdTableRow(t);
  return cells.length >= 2 && cells.every((c) => /^:?-{2,}:?$/.test(c));
}

function parseTableInitialAndBounds(type, initCell, rangeCell) {
  const combined = `${initCell || ''} ${rangeCell || ''}`.trim();
  const out = {};
  if (type === 'text') {
    const cleanInit = String(initCell || '')
      .replace(/[`*]/g, '')
      .replace(/^(?:初始值?|預設)\s*[:：]\s*/i, '')
      .trim();
    out.initial = (/^(?:無|空|-|—|none|null)$/i.test(cleanInit)) ? '' : cleanInit.slice(0, 120);
    return out;
  }

  let rmin = null;
  let rmax = null;
  let min = null;
  let max = null;

  const randMatch = combined.match(/隨機[^0-9-]{0,8}(-?\d+(?:\.\d+)?)\s*(?:~|～|至|到|-|—)\s*(-?\d+(?:\.\d+)?)/i)
    || combined.match(/(-?\d+(?:\.\d+)?)\s*(?:~|～|至|到|-|—)\s*(-?\d+(?:\.\d+)?)\s*[（(]?\s*隨機/i);
  if (randMatch) {
    const a = toOptNum(randMatch[1]);
    const b = toOptNum(randMatch[2]);
    if (a !== null && b !== null) {
      rmin = Math.min(a, b);
      rmax = Math.max(a, b);
    }
  }

  // 解析上下限（扣除隨機段，避免把隨機區間當成上下限）
  const withoutRand = randMatch ? combined.replace(randMatch[0], ' ') : combined;
  const boundMatch = withoutRand.match(/(?:上下限|範圍|區間)?[^0-9-]{0,6}(-?\d+(?:\.\d+)?)\s*(?:~|～|至|到|-|—)\s*(-?\d+(?:\.\d+)?)/);
  if (boundMatch) {
    const a = toOptNum(boundMatch[1]);
    const b = toOptNum(boundMatch[2]);
    if (a !== null && b !== null) {
      min = Math.min(a, b);
      max = Math.max(a, b);
    }
  }

  let initNum = toOptNum(String(initCell || '').replace(/[`*]/g, '').trim());
  if (initNum === null) {
    const mInit = String(initCell || '').match(/(?:初始值?|預設)?\s*[:：=]?\s*(-?\d+(?:\.\d+)?)/);
    if (mInit) initNum = toOptNum(mInit[1]);
  }
  if (initNum === null) {
    if (rmin !== null && rmax !== null) initNum = Math.round((rmin + rmax) / 2);
    else initNum = type === 'meter' ? (max ?? 100) : 0;
  }

  out.initial = initNum;
  if (min !== null) out.min = min;
  if (max !== null) out.max = max;
  if (rmin !== null && rmax !== null) {
    out.random_min = rmin;
    out.random_max = rmax;
  }
  return out;
}

function parseMarkdownVarTable(rawText) {
  const lines = String(rawText || '').replace(/\r\n/g, '\n').split('\n');
  let vars = [];
  const endTokens = [];

  for (let i = 0; i + 2 < lines.length; i += 1) {
    if (!lines[i].includes('|') || !isMdTableSep(lines[i + 1])) continue;
    const headers = splitMdTableRow(lines[i]).map((h) => h.replace(/[*`]/g, '').trim());
    const idxKey = headers.findIndex((h) => /^(?:鍵名|變數鍵名|key)$/i.test(h) || /鍵名|\bkey\b/i.test(h));
    const idxType = headers.findIndex((h) => /型別|類型|\btype\b/i.test(h));
    if (idxKey === -1 || idxType === -1) continue;

    const idxLabel = headers.findIndex((h) => /顯示名|名稱|中文名|\blabel\b/i.test(h));
    const idxInit = headers.findIndex((h) => /初始|start_value|initial|預設/i.test(h));
    const idxRange = headers.findIndex((h, idx) => idx !== idxInit && /上下限|隨機|範圍|區間|range/i.test(h));
    const idxSecret = headers.findIndex((h) => /絕密|隱藏|機密|\bsecret\b/i.test(h));
    const idxEnd = headers.findIndex((h) => /結束狀態|結算/i.test(h));

    const parsedRows = [];
    let j = i + 2;
    while (j < lines.length && lines[j].trim() && lines[j].includes('|')) {
      const cells = splitMdTableRow(lines[j]);
      j += 1;
      const rawKey = (cells[idxKey] || '').replace(/[`*{}]/g, '').trim();
      if (!KEY_RE.test(rawKey)) continue;
      const label = ((idxLabel !== -1 ? cells[idxLabel] : '') || rawKey).replace(/[`*]/g, '').trim().slice(0, 24) || rawKey;
      const type = parseTypeLoose(cells[idxType]) || (METER_KEY_HINTS.test(`${rawKey} ${label}`) ? 'meter' : 'text');
      const secret = idxSecret !== -1 ? parseBoolLoose(cells[idxSecret]) : false;
      const initCell = idxInit !== -1 ? cells[idxInit] : '';
      const rangeCell = idxRange !== -1 ? cells[idxRange] : '';
      const nums = parseTableInitialAndBounds(type, initCell, rangeCell);
      parsedRows.push({
        key: rawKey,
        label,
        type,
        secret,
        ...nums,
      });
      if (idxEnd !== -1 && cells[idxEnd]) {
        const toks = cells[idxEnd].match(/[A-Z][A-Z0-9_]{1,31}/g);
        if (toks) {
          for (const t of toks) {
            if (!ONGOING_STATUS_WORDS.has(t) && !endTokens.includes(t) && endTokens.length < 8) {
              endTokens.push(t);
            }
          }
        }
      }
    }

    if (parsedRows.length > 0) {
      vars = parsedRows;
      break;
    }
  }

  if (vars.length === 0) return null;
  for (const tok of extractEndStatusesFromText(rawText)) {
    if (!endTokens.includes(tok) && endTokens.length < 8) endTokens.push(tok);
  }
  return normalizeEngine({
    enabled: true,
    enable_thought: true,
    auto_format_prompt: true,
    vars,
    ...(endTokens.length > 0 ? { end_statuses: endTokens } : {}),
  });
}

function pickPromptBlock(rawText, blocks, usedJsonBlock) {
  const candidates = blocks.filter((b) => {
    if (usedJsonBlock && b.index === usedJsonBlock.index) return false;
    if (b.lang === 'para-engine' || b.lang === 'json' || b.lang === 'jsonc') return false;
    if (b.content.length < 30) return false;
    if (b.content.startsWith('{') && tryParseJsonLoose(b.content)) return false;
    return true;
  });

  if (candidates.length > 0) {
    // 優先挑位於「手寫提示詞／系統提示詞」標題之後、或最像完整提示詞的區塊
    const promptHeadingIdx = rawText.search(/#{1,4}\s*[^\n]*(?:手寫提示詞|系統提示詞|提示詞|Prompt)/i);
    let best = candidates[0];
    let bestScore = -1;
    for (const c of candidates) {
      let score = Math.min(200, c.content.length / 8);
      if (promptHeadingIdx !== -1 && c.index > promptHeadingIdx) score += 120;
      if (/(?:text|txt|markdown|md|prompt|^)$/.test(c.lang)) score += 30;
      if (/\{[a-zA-Z_][a-zA-Z0-9_]*\}/.test(c.content)) score += 50;
      if (/(?:規則|角色|Step\s*1|<thought>|<state>)/i.test(c.content)) score += 40;
      if (score > bestScore) {
        bestScore = score;
        best = c;
      }
    }
    return best.content;
  }

  // 備援：模型忘了加 ``` 時，嘗試抓取「## 2. ...提示詞」到下一個「## 」之間的正文
  const secMatch = rawText.match(/#{1,4}\s*[^\n]*(?:可直接貼上|手寫提示詞|系統提示詞)[^\n]*\n+([\s\S]+?)(?=\n#{1,3}\s+\d|\n#{1,2}\s+試玩|$)/i);
  if (secMatch) {
    const body = secMatch[1].trim();
    if (body.length >= 40) return body;
  }
  return '';
}

function guessPresetName(rawText, promptText) {
  const src = `${rawText || ''}\n${promptText || ''}`;
  const m1 = src.match(/(?:玩法名稱|預設名稱|主題|標題)\s*[:：]\s*[「『"']?([^「」『』"'\n]{2,24})[」』"']?/);
  if (m1) return m1[1].trim();
  const m2 = String(promptText || '').match(/你是(?:一位|一名|一個)?([^，。,\n]{2,18})/);
  if (m2) return m2[1].replace(/[「」『』"'*`]/g, '').trim().slice(0, 24);
  return '';
}

export function parseEngineImportFromMessage(rawText) {
  const src = String(rawText || '').replace(/\r\n/g, '\n').trim();
  if (src.length < 40) return null;

  const blocks = extractFencedBlocks(src);
  const jsonHit = parseJsonEngineBlock(blocks);
  const prompt = pickPromptBlock(src, blocks, jsonHit?.block || null);

  // 第 1 層：結構化 JSON 區塊（精準度最高）
  if (jsonHit) {
    const enriched = prompt
      ? detectVariablesFromPrompt(prompt, jsonHit.engine).mergedEngine
      : jsonHit.engine;
    return {
      name: jsonHit.name || guessPresetName(src, prompt),
      role: jsonHit.role || '',
      focus: jsonHit.focus || '',
      prompt,
      engine: enriched,
      source: 'json',
    };
  }

  // 第 2 層：Markdown 變數設定表（相容未輸出 JSON 的回覆）
  const tableEngine = parseMarkdownVarTable(src);
  if (tableEngine) {
    const enriched = prompt
      ? detectVariablesFromPrompt(prompt, tableEngine).mergedEngine
      : tableEngine;
    return {
      name: guessPresetName(src, prompt),
      role: '',
      focus: '',
      prompt,
      engine: enriched,
      source: 'table',
    };
  }

  // 第 3 層：僅有手寫提示詞程式碼區塊時，純代碼掃描變數（須符合提示詞特徵，避免一般對話誤判）
  if (prompt && prompt.length >= 60) {
    const looksLikePrompt = /(?:^#\s|規則\s*[01]|Step\s*1|<thought>|<state>|角色設定|絕對禁令)/m.test(prompt);
    if (looksLikePrompt) {
      const scanned = detectVariablesFromPrompt(prompt, null);
      if (scanned.detectedVars.length > 0) {
        return {
          name: guessPresetName(src, prompt),
          role: '',
          focus: '',
          prompt,
          engine: scanned.mergedEngine,
          source: 'scan',
        };
      }
    }
  }

  return null;
}
