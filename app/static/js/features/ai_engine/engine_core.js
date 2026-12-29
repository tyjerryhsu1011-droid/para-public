// 互動狀態黑板引擎共用核心（設定正規化、開局擲骰、格式契約預覽與示範範本）

export const MAX_ENGINE_VARS = 16;

export function sanitizeVarKey(raw) {
  let s = String(raw || '').trim().replace(/[^a-zA-Z0-9_]/g, '_').replace(/_+/g, '_').replace(/^_+|_+$/g, '');
  if (s && /^\d/.test(s)) s = `v_${s}`;
  return s.slice(0, 32);
}

export function createEmptyEngineConfig() {
  return {
    enabled: false,
    append_format: true,
    include_thought: true,
    end_statuses: [],
    vars: [],
  };
}

export function normalizeEngineConfig(raw) {
  if (!raw || typeof raw !== 'object') return createEmptyEngineConfig();
  const endsRaw = Array.isArray(raw.end_statuses)
    ? raw.end_statuses
    : String(raw.end_statuses || '').split(/[,，;\n]+/);
  const endStatuses = [];
  for (const item of endsRaw) {
    const s = String(item || '').trim().slice(0, 32);
    if (s && !endStatuses.includes(s)) endStatuses.push(s);
    if (endStatuses.length >= 12) break;
  }

  const varsOut = [];
  const seen = new Set();
  for (const v of Array.isArray(raw.vars) ? raw.vars : []) {
    if (!v || typeof v !== 'object') continue;
    const key = sanitizeVarKey(v.key);
    if (!key || seen.has(key)) continue;
    seen.add(key);
    const type = ['meter', 'number', 'text'].includes(v.type) ? v.type : 'number';
    const label = String(v.label || key).trim().slice(0, 24) || key;
    const secret = Boolean(v.secret);
    if (type === 'text') {
      varsOut.push({ key, label, type, initial: String(v.initial || '').trim().slice(0, 60), secret });
    } else {
      const min = v.min !== '' && v.min !== null && v.min !== undefined ? Number(v.min) : (type === 'meter' ? 0 : null);
      const max = v.max !== '' && v.max !== null && v.max !== undefined ? Number(v.max) : (type === 'meter' ? 100 : null);
      const entry = {
        key,
        label,
        type,
        initial: Number.isFinite(Number(v.initial)) ? Number(v.initial) : (min ?? 0),
        min: Number.isFinite(min) ? min : null,
        max: Number.isFinite(max) ? max : null,
        secret,
      };
      if (v.random_min !== '' && v.random_min !== null && v.random_min !== undefined
        && v.random_max !== '' && v.random_max !== null && v.random_max !== undefined) {
        let rmin = Number(v.random_min);
        let rmax = Number(v.random_max);
        if (Number.isFinite(rmin) && Number.isFinite(rmax)) {
          if (rmin > rmax) [rmin, rmax] = [rmax, rmin];
          entry.random_min = rmin;
          entry.random_max = rmax;
        }
      }
      varsOut.push(entry);
    }
    if (varsOut.length >= MAX_ENGINE_VARS) break;
  }

  return {
    enabled: Boolean(raw.enabled),
    append_format: raw.append_format !== false,
    include_thought: raw.include_thought !== false,
    end_statuses: endStatuses,
    vars: varsOut,
  };
}

export function initEngineState(engineCfg) {
  const cfg = normalizeEngineConfig(engineCfg);
  const values = {};
  for (const v of cfg.vars) {
    if (v.type === 'text') {
      values[v.key] = String(v.initial || '');
    } else if (v.random_min !== undefined && v.random_max !== undefined) {
      const lo = Math.min(v.random_min, v.random_max);
      const hi = Math.max(v.random_min, v.random_max);
      const rolled = (Number.isInteger(lo) && Number.isInteger(hi))
        ? Math.floor(Math.random() * (hi - lo + 1)) + lo
        : Math.round((lo + Math.random() * (hi - lo)) * 100) / 100;
      let val = rolled;
      if (v.min !== null && val < v.min) val = v.min;
      if (v.max !== null && val > v.max) val = v.max;
      values[v.key] = val;
    } else {
      let val = Number(v.initial) || 0;
      if (v.min !== null && val < v.min) val = v.min;
      if (v.max !== null && val > v.max) val = v.max;
      values[v.key] = val;
    }
  }
  return { values, deltas: {}, ended: false, end_status: '', turn: 0 };
}

export function buildFormatContractText(engineCfg) {
  const cfg = normalizeEngineConfig(engineCfg);
  const sample = {};
  for (const v of cfg.vars) {
    if (v.type === 'text') sample[v.key] = v.initial || '進行中';
    else sample[`${v.key}_delta`] = 0;
  }
  if (Object.keys(sample).length === 0) sample.status = '進行中';
  const jsonText = JSON.stringify(sample);
  const lines = ['【輸出格式契約（嚴格遵守標籤順序，標籤外不輸出多餘文字）】'];
  if (cfg.include_thought) {
    lines.push('<thought>\n先做簡短判定檢查：1) 本輪是否符合觸發條件？ 2) 各變數變化量為何？\n</thought>');
  }
  lines.push(`<state>\n${jsonText}\n</state>`);
  lines.push('<reply>\n在此輸出給玩家閱讀的正式劇情與台詞正文。\n</reply>');
  lines.push('數值規則：\n- 數值變數優先輸出 `<鍵名>_delta`（正負變化量，如 `+10` 或 `-5`），由程式負責精算與夾住上下限。');
  if (cfg.end_statuses.length > 0) {
    lines.push(`- 觸發結束條件時，請將對應文字狀態欄位設為以下之一：${cfg.end_statuses.join(', ')}`);
  }
  return lines.join('\n');
}

export function getBlankSkeletonTemplate() {
  return {
    prompt: `你是互動劇本的主持人，請以繁體中文自然演繹並嚴格維護系統狀態。

【規則 0（最重要）】
開場或本輪未觸發關鍵事件時，所有 \`_delta\` 一律保持 \`0\`，不得隨意扣減或增加數值。

【兩步思考檢查（寫在 <thought> 內）】
1. 本輪玩家行動是否確實觸發了規則條件？
2. 若觸發，變化量應該是多少（合理且符合範圍）？`,
    engine: {
      enabled: true,
      append_format: true,
      include_thought: true,
      end_statuses: ['結束', '成功', '失敗'],
      vars: [
        { key: 'trust', label: '信任度', type: 'meter', initial: 50, min: 0, max: 100, secret: false },
        { key: 'status', label: '狀態', type: 'text', initial: '進行中', secret: false },
      ],
    },
  };
}

export function getAuctionDemoTemplate() {
  return {
    prompt: `你是一場古典藝術品拍賣會的賣方代表兼拍賣官，以繁體中文進行議價互動。
拍品底價為 {reserve_price}（對玩家保密），目前出價為 {current_bid}，賣方耐心值為 {patience}。

【規則 0（最重要）】
開場介紹拍品或玩家只是詢問細節而未出價時，所有 \`_delta\` 一律保持 \`0\`。

【兩步思考檢查（寫在 <thought> 內）】
1. 玩家本輪是否提出明確出價或冒犯要求？
2. 計算出價距離底價的差距，決定 \`current_bid_delta\` 與 \`patience_delta\`，若耐心歸零設為「流標」，若成交則設為「成交」。`,
    engine: {
      enabled: true,
      append_format: true,
      include_thought: true,
      end_statuses: ['成交', '流標'],
      vars: [
        { key: 'current_bid', label: '目前出價', type: 'number', initial: 100, min: 0, max: 9999, secret: false },
        { key: 'patience', label: '賣方耐心', type: 'meter', initial: 100, min: 0, max: 100, secret: false },
        { key: 'reserve_price', label: '隱藏底價', type: 'number', initial: 300, min: 150, max: 600, random_min: 220, random_max: 480, secret: true },
        { key: 'status', label: '拍賣狀態', type: 'text', initial: '競標中', secret: false },
      ],
    },
  };
}
