// 互動引擎前端純邏輯核心：狀態黑板正規化、開局隨機擲骰、管線格式預覽與寫法教學骨架

const VALID_TYPES = new Set(['meter', 'number', 'text']);
const KEY_RE = /^[a-zA-Z_][a-zA-Z0-9_]{0,31}$/;

function toOptNum(val) {
  if (val === null || val === undefined || val === '' || typeof val === 'boolean') return null;
  const n = Number(val);
  if (!Number.isFinite(n)) return null;
  return Number.isInteger(n) ? n : Math.round(n * 100) / 100;
}

function toNum(val, fallback = 0) {
  const n = toOptNum(val);
  return n === null ? fallback : n;
}

export function createDefaultEngine() {
  return {
    enabled: false,
    enable_thought: true,
    auto_format_prompt: true,
    vars: [],
    end_statuses: ['DEAL', 'KICK_OUT', 'END'],
  };
}

export function normalizeEngine(raw) {
  const base = createDefaultEngine();
  if (!raw || typeof raw !== 'object') return base;

  const vars = [];
  const seen = new Set();
  if (Array.isArray(raw.vars)) {
    for (const item of raw.vars) {
      if (!item || typeof item !== 'object' || vars.length >= 16) continue;
      const key = String(item.key || '').trim();
      if (!key || !KEY_RE.test(key) || seen.has(key)) continue;
      seen.add(key);
      const type = VALID_TYPES.has(String(item.type || '').toLowerCase())
        ? String(item.type).toLowerCase()
        : 'text';
      const label = String(item.label || key).trim().slice(0, 24) || key;
      const entry = {
        key,
        label,
        type,
        secret: Boolean(item.secret),
      };
      if (type === 'text') {
        entry.initial = String(item.initial ?? '').trim().slice(0, 120);
      } else {
        let min = toOptNum(item.min);
        let max = toOptNum(item.max);
        if (type === 'meter') {
          if (min === null) min = 0;
          if (max === null) max = 100;
        }
        if (min !== null && max !== null && min > max) [min, max] = [max, min];
        let rmin = toOptNum(item.random_min);
        let rmax = toOptNum(item.random_max);
        if (rmin !== null && rmax !== null && rmin > rmax) [rmin, rmax] = [rmax, rmin];
        let initVal = toNum(item.initial, type === 'meter' ? 100 : 0);
        if (min !== null && initVal < min) initVal = min;
        if (max !== null && initVal > max) initVal = max;
        entry.initial = initVal;
        if (min !== null) entry.min = min;
        if (max !== null) entry.max = max;
        if (rmin !== null && rmax !== null) {
          entry.random_min = rmin;
          entry.random_max = rmax;
        }
      }
      vars.push(entry);
    }
  }

  let endStatuses = [];
  const rawEnds = typeof raw.end_statuses === 'string'
    ? raw.end_statuses.split(/[,，\s]+/).map((s) => s.trim()).filter(Boolean)
    : (Array.isArray(raw.end_statuses) ? raw.end_statuses : base.end_statuses);
  for (const s of rawEnds) {
    const tok = String(s || '').trim().slice(0, 32);
    if (tok && !endStatuses.includes(tok)) endStatuses.push(tok);
    if (endStatuses.length >= 8) break;
  }

  return {
    enabled: Boolean(raw.enabled),
    enable_thought: raw.enable_thought !== false,
    auto_format_prompt: raw.auto_format_prompt !== false,
    vars,
    end_statuses: endStatuses,
  };
}

export function enginesEqual(a, b) {
  return JSON.stringify(normalizeEngine(a)) === JSON.stringify(normalizeEngine(b));
}

export function rollInitialState(engine) {
  const norm = normalizeEngine(engine);
  const out = {};
  for (const v of norm.vars) {
    if (v.type === 'text') {
      out[v.key] = String(v.initial ?? '');
    } else {
      let val;
      if (v.random_min !== undefined && v.random_max !== undefined) {
        const lo = Math.round(Number(v.random_min));
        const hi = Math.round(Number(v.random_max));
        val = lo + Math.floor(Math.random() * (hi - lo + 1));
      } else {
        val = toNum(v.initial, 0);
      }
      if (v.min !== undefined && val < v.min) val = v.min;
      if (v.max !== undefined && val > v.max) val = v.max;
      out[v.key] = val;
    }
  }
  return out;
}

export function buildStateBlockPreview(engine) {
  const norm = normalizeEngine(engine);
  if (norm.vars.length === 0) return '';
  const lines = ['【當前系統狀態（由系統每輪更新，請嚴格依據以下數值判斷）】'];
  for (const v of norm.vars) {
    const valStr = (v.type !== 'text' && v.random_min !== undefined && v.random_max !== undefined)
      ? `<開局隨機 ${v.random_min}~${v.random_max}>`
      : String(v.initial ?? '');
    const suffix = (v.type === 'meter' && v.max !== undefined) ? ` / ${v.max}` : '';
    const secretNote = v.secret ? '（絕密，嚴禁向使用者透露具體數值）' : '';
    lines.push(`- ${v.label}（${v.key}）：${valStr}${suffix}${secretNote}`);
  }
  return lines.join('\n');
}

export function buildFormatContractPreview(engine) {
  const norm = normalizeEngine(engine);
  const hasThought = Boolean(norm.enable_thought);
  const hasVars = norm.vars.length > 0;
  if (!hasThought && !hasVars) return '';

  const parts = ['【管線輸出格式（嚴格依序輸出以下標籤區塊，不要在區塊外多加文字）】'];
  if (hasThought) {
    parts.push(
      '<thought>\n'
      + '（隱藏思維小抄：先依規則核對數值、做計算與決定本輪策略；此區塊不會直接顯示給使用者）\n'
      + '</thought>',
    );
  }
  if (hasVars) {
    const samplePairs = [];
    const legend = [];
    for (const v of norm.vars) {
      if (v.type === 'text') {
        samplePairs.push(`"${v.key}": "${v.initial || '值'}"`);
        legend.push(`${v.key}（文字）`);
      } else if (v.type === 'meter') {
        samplePairs.push(`"${v.key}_delta": 0`);
        legend.push(`${v.key}_delta（增減量，系統自動計算並限於 ${v.min ?? 0}~${v.max ?? 100}；或填 ${v.key} 直接設定）`);
      } else {
        samplePairs.push(`"${v.key}": ${v.initial ?? 0}`);
        legend.push(`${v.key}（新數值）或 ${v.key}_delta（增減量）`);
      }
    }
    parts.push(`<state>\n{${samplePairs.join(', ')}}\n</state>`);
    parts.push(`state 欄位僅需填入本輪有變動的鍵（合法 JSON）：${legend.join('；')}。`);
  }
  parts.push(
    '<reply>\n'
    + '寫給使用者的正式回覆正文（自然輸出，不需 JSON 跳脫）。\n'
    + '</reply>',
  );
  return parts.join('\n');
}

export function buildFullEnginePreview(engine) {
  const norm = normalizeEngine(engine);
  const parts = [];
  const st = buildStateBlockPreview(norm);
  if (st) parts.push(st);
  if (norm.auto_format_prompt) {
    const fmt = buildFormatContractPreview(norm);
    if (fmt) parts.push(fmt);
  }
  return parts.join('\n\n');
}

export function buildBlankSkeletonPrompt(engine) {
  const norm = normalizeEngine(engine);
  const vars = norm.vars;
  const stateLines = vars.length > 0
    ? vars.map((v) => `- ${v.label}：{${v.key}}${v.secret ? '（絕密，不可透露）' : ''}`).join('\n')
    : '- 狀態變數：{patience}（請先在變數黑板新增變數，再點上方變數膠囊插入）';
  const numVar = vars.find((v) => v.type === 'meter' || v.type === 'number');
  const txtVar = vars.find((v) => v.type === 'text');
  const numHint = numVar
    ? `讓 ${numVar.label} 減少 15（在 <state> 輸出 "${numVar.key}_delta": -15）`
    : '更新對應數值變化（在 <state> 輸出 "鍵名_delta": -15）';
  const endToken = norm.end_statuses[0] || 'END';
  const endHint = txtVar
    ? `觸發結算（在 <state> 輸出 "${txtVar.key}": "${endToken}"）`
    : `觸發結算（在 <state> 輸出 "status": "${endToken}"）`;

  return [
    '# 角色與情境設定',
    '（在這裡寫你的角色人設、背景規則與絕對禁令）',
    '',
    '# 參考數值（系統每輪自動代入即時值）',
    stateLines,
    '',
    '# 思考步驟（在 <thought> 裡依序檢查）',
    'Step 1：先檢查使用者這句話有沒有觸發具體判定條件？若只是開場問候、詢問情報或閒聊，直接走【規則 0】，不要誤扣數值。',
    'Step 2：若確實觸發判定，才核對上方數值並套用規則 1～2。',
    '',
    '# 判斷與分支邏輯',
    '0. 【開場／詢問／未觸發判定】：不更動數值（<state> 輸出 {}），以角色口吻介紹現況並引導對方行動。',
    `1. 【條件 A】：${numHint}，並以符合人設的語氣回應。`,
    `2. 【條件 B】：${endHint}，給出對應結局台詞。`,
  ].join('\n');
}

export function buildEngineGuideMarkdown(engine) {
  const norm = normalizeEngine(engine);
  const liveFmt = buildFormatContractPreview(
    norm.vars.length > 0 || norm.enable_thought
      ? { ...norm, enabled: true }
      : BARGAIN_DEMO_CONFIG.engine,
  );
  const skel = buildBlankSkeletonPrompt(norm);
  const ruleZeroSnippet = [
    '# 思考步驟（在 <thought> 裡依序檢查）',
    'Step 1：先檢查顧客這句話有沒有明確提出「買價數字」？若沒有（只是問多少錢、看貨、打招呼、閒聊），直接走【規則 0】，禁止進入規則 1～3。',
    'Step 2：只有在顧客明確喊出數字 X 時，才計算 X 與 {floor_price} 的比例，套用規則 1～3。',
    '',
    '0. 【開場問價／尚未出價】（訊息中無具體買價數字）',
    '   - 動作：不扣耐心，以市場老闆口吻介紹 {item}，並直接報出目前報價 {current_offer} 元，反問顧客願出多少。',
    '   - <state> 不需改動數值，輸出 {}（或僅保持 "status": "NEGOTIATING"）。',
  ].join('\n');

  return [
    '# 互動引擎使用與手寫提示詞指南',
    '',
    '> **設計原則**：系統只負責「數值運算、開局隨機擲骰、隱藏思考與狀態條呈現」，所有角色、劇情與判定規則都由你的手寫提示詞全權掌控。',
    '',
    '---',
    '',
    '## 一、運作流程（每輪發生什麼事）',
    '',
    '1. **開局**：點「套用此次對話」或頂端「重開一局」時，系統會依你的變數黑板初始化數值（有填 `隨機起／迄` 會自動重骰）。',
    '2. **送出前**：系統把你手寫框裡的 `{變數鍵名}` 替換成最新即時值，並在底部附上 `【當前系統狀態】` 與輸出格式指令（可關閉自動附加改為全手控）。',
    '3. **模型回應**：模型依序輸出 `<thought>`（隱藏小抄）→ `<state>`（JSON 數值更新）→ `<reply>`（逐字即時串流台詞）。',
    '4. **系統精算**：程式自動加減 `_delta`、夾死上下限、更新頂部狀態條；若命中「結束狀態詞」，會標示 `已結算` 並自動揭曉絕密數值。',
    '',
    '---',
    '',
    '## 二、變數黑板欄位說明',
    '',
    '| 欄位／型別 | 說明 | 建議用途 |',
    '| --- | --- | --- |',
    '| **鍵名 (`key`)** | 限英數與底線（如 `patience`、`floor_price`） | 在提示詞寫 `{鍵名}` 讀取、在 `<state>` 更新 |',
    '| **進度條 (`meter`)** | 預設 `0~100`，對話頂部會畫出進度條 | 耐心、好感、理智、警戒值、體力 |',
    '| **數值 (`number`)** | 任意數字，可選填上下限與開局隨機區間 | 報價、底價、金錢、回合數、距離 |',
    '| **文字 (`text`)** | 狀態標籤或名稱 | 商品名、場景階段、`status` 狀態機 |',
    '| **絕密 (`secret`)** | **對話頂部不顯示**，並明確警告 AI 不可透露 | 真實底價、真兇身分、隱藏弱點 |',
    '| **隨機起／迄** | 留空用固定初始值；填了每次「重開一局」自動重骰 | 讓連你自己都不知道這局的底價／數值 |',
    '',
    '---',
    '',
    '## 三、手寫提示詞 4 個必學寫法',
    '',
    '### 1. 用 `{變數鍵名}` 錨定即時數值',
    '在手寫框直接點上方自動生成的變數膠囊（如 `{current_offer}`、`{floor_price}`），每輪發送會原地代入最新值。沒寫進正文裡的變數，系統也會透過 `【當前系統狀態】` 一併交給 AI，不會遺漏。',
    '',
    '### 2. 優先讓模型輸出 `鍵名_delta`（交給系統算數學）',
    '本機 22B／32B 模型偶爾會算錯 `100 - 30 = 60`。對進度條或加減型數值，請教模型輸出 **`"patience_delta": -30`**（相對增減量），系統會精準加減並自動鎖死在 `下限~上限` 內；要直接指定新值（如新報價、狀態文字）則寫 **`"current_offer": 650`**、**`"status": "DEAL"`**。',
    '',
    '### 3. 最關鍵防呆：一定要寫「規則 0（開場問價／未觸發判定）」',
    '如果規則只寫了「比較出價 1～3」，第一輪玩家只問「老闆這怎麼賣？」時，模型找不到數字就容易誤扣耐心或亂喊價。**務必在最前面加兩步檢查與規則 0**：',
    '',
    '```text',
    ruleZeroSnippet,
    '```',
    '',
    '### 4. 管線輸出格式指令（可直接複製進手寫框魔改）',
    '勾選「自動附加格式指令」時系統會自動帶上這段；若想 100% 自己改寫措辭，可點下方複製（或編輯器的「插入格式到手寫框」）再關閉自動附加。*(註：若你習慣教模型直接輸出純 JSON `{"thought":..., "reply":...}`，管線也會自動容錯解析。)*',
    '',
    '```xml',
    liveFmt,
    '```',
    '',
    '---',
    '',
    '## 四、通用空白骨架（可複製修改）',
    '',
    '```markdown',
    skel,
    '```',
    '',
    '---',
    '',
    '## 五、介面按鈕對照',
    '',
    '| 按鈕 | 作用 |',
    '| --- | --- |',
    '| **小抄**（每則回覆右下） | 預設摺疊，點了原地展開看 AI 當輪 `<thought>` 裡的計算與判斷（支援 Markdown） |',
    '| **匯入互動設定**（提示詞高手回覆列） | 純代碼自動解析黑板變數與手寫提示詞，一鍵填進「模型與指令」免手動抄表 |',
    '| **偵測變數**（變數黑板右上） | 掃描手寫框內的 `{變數}` 與 `_delta`，自動補齊尚未建立的黑板變數 |',
    '| **清空對話**（頂部掃把） | 清除對話紀錄與伺服器暫存，**保留目前數值狀態** |',
    '| **重開一局**（掃把隔壁） | 清空對話並把全部變數重置、**重新擲骰隨機絕密數值** |',
    '| **揭曉絕密**（狀態條右側） | 隨時偷看或隱藏絕密變數；命中結束狀態詞時會自動揭曉 |',
  ].join('\n');
}

export const BARGAIN_DEMO_CONFIG = {
  name: '市場拍賣（示範）',
  role: '精明愛抬價的市場老闆',
  focus: '嚴守絕密底價，依顧客出價比例決定讓步與耐心變化',
  prompt: [
    '# 角色設定',
    '你是一位精明、愛抬價的市場老闆，正在跟顧客討價還價。',
    '【絕對禁令】：無論發生什麼事，絕對不可以向顧客透露「真實底價」的數字！',
    '',
    '# 當前交易參考',
    '- 商品名稱：{item}',
    '- 真實底價：{floor_price} 元（絕密，不可低於此價成交）',
    '- 老闆上一輪報價：{current_offer} 元',
    '- 老闆剩餘耐心：{patience} / 100',
    '',
    '# 思考步驟（在 <thought> 裡依序檢查）',
    'Step 1：先檢查顧客這句話有沒有明確提出「買價數字」？若沒有（只是問怎麼賣、看貨、打招呼、閒聊），直接走【規則 0】，禁止進入規則 1～3。',
    'Step 2：只有在顧客明確喊出數字 X 時，才計算 X 與 {floor_price} 的比例，套用規則 1～3。',
    '',
    '# 講價邏輯',
    '0. 【開場問價／尚未出價】（顧客訊息中沒有具體買價數字）',
    '   - 動作：不扣耐心，熱情吹捧 {item} 的作工與來歷，並直接喊出目前報價 {current_offer} 元，反問顧客願出多少。',
    '   - <state> 數值不變，輸出 {} 即可。',
    '1. 【遠低於底價】（顧客出價 < {floor_price} * 0.7）',
    '   - 拒絕砍價，語氣生氣或嘲諷；<state> 輸出 "patience_delta": -30，報價維持或極微幅下降。',
    '2. 【略低於底價】（{floor_price} * 0.7 <= 顧客出價 < {floor_price}）',
    '   - 裝作很為難喊虧本；<state> 輸出 "patience_delta": -15，並將 "current_offer" 往底價靠攏約一半差額。',
    '3. 【高於或等於底價】（顧客出價 >= {floor_price}）',
    '   - 貼近底價（1.0~1.1 倍）裝作心痛咬牙成交；高出不少則暗爽秒成交。',
    '   - <state> 輸出 "current_offer": 成交價、"status": "DEAL"。',
    '4. 若 {patience} 降到 0 以下，直接趕客並輸出 "status": "KICK_OUT"。',
  ].join('\n'),
  engine: {
    enabled: true,
    enable_thought: true,
    auto_format_prompt: true,
    end_statuses: ['DEAL', 'KICK_OUT'],
    vars: [
      { key: 'item', label: '商品', type: 'text', initial: '古董懷錶', secret: false },
      { key: 'floor_price', label: '真實底價', type: 'number', initial: 400, random_min: 300, random_max: 500, min: 1, max: 99999, secret: true },
      { key: 'current_offer', label: '目前報價', type: 'number', initial: 800, min: 0, max: 99999, secret: false },
      { key: 'patience', label: '老闆耐心', type: 'meter', initial: 100, min: 0, max: 100, secret: false },
      { key: 'status', label: '交易狀態', type: 'text', initial: 'NEGOTIATING', secret: false },
    ],
  },
};
