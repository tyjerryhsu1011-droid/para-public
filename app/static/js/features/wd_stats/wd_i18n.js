// WD-Eva02 詞條離線繁體中文翻譯與雙語搜尋工具（按需懶載入一次、純記憶體查表、0 寫盤）

const STORAGE_KEY = 'para_wd_lang_mode';

let dictMap = null;
let dictEntries = null;
let loadPromise = null;
let showZh = (() => {
  try {
    return localStorage.getItem(STORAGE_KEY) !== 'en';
  } catch {
    return true;
  }
})();

export function isWdZhEnabled() {
  return showZh;
}

export function setWdZhEnabled(enabled) {
  showZh = Boolean(enabled);
  try {
    localStorage.setItem(STORAGE_KEY, showZh ? 'zh' : 'en');
  } catch { /* 隱私模式忽略 */ }
}

export function isWdDictLoaded() {
  return dictMap !== null;
}

export function ensureWdDictLoaded() {
  if (dictMap !== null) return Promise.resolve(dictMap);
  if (!loadPromise) {
    loadPromise = import('./wd_zh_dict.js')
      .then((mod) => {
        dictMap = (mod && mod.WD_ZH_DICT && typeof mod.WD_ZH_DICT === 'object') ? mod.WD_ZH_DICT : {};
        dictEntries = null;
        return dictMap;
      })
      .catch(() => {
        dictMap = {};
        dictEntries = null;
        return dictMap;
      });
  }
  return loadPromise;
}

export function splitWdTag(rawTag) {
  const s = String(rawTag || '').trim();
  const low = s.toLowerCase();
  if (low.startsWith('char:')) return { kind: 'char', bare: s.slice(5).trim(), raw: s };
  if (low.startsWith('rating:')) return { kind: 'rating', bare: s.slice(7).trim(), raw: s };
  return { kind: 'general', bare: s, raw: s };
}

export function lookupWdZh(rawTag) {
  if (!dictMap) return '';
  const { kind, bare, raw } = splitWdTag(rawTag);
  if (!bare) return '';
  const rawLow = raw.toLowerCase();
  const bareLow = bare.toLowerCase();
  const spaced = bareLow.replace(/_/g, ' ');
  if (dictMap[rawLow]) return dictMap[rawLow];
  if (kind === 'rating') {
    return dictMap[`rating:${spaced}`] || '';
  }
  if (kind === 'char') {
    return dictMap[`char:${spaced}`] || dictMap[bareLow] || dictMap[spaced] || '';
  }
  return dictMap[bareLow] || dictMap[spaced] || dictMap[`char:${spaced}`] || '';
}

export function matchWdTagQuery(rawTag, query) {
  const q = String(query || '').trim().toLowerCase();
  if (!q) return true;
  const rawLow = String(rawTag || '').toLowerCase();
  if (rawLow.includes(q)) return true;
  const zh = lookupWdZh(rawTag);
  return Boolean(zh && zh.toLowerCase().includes(q));
}

export function hasNonAscii(text) {
  return /[^\x00-\x7F]/.test(String(text || ''));
}

const CARD_RANK_RE = /^(?:two|three|four|five|six|seven|eight|nine|ten|jack|king|ace) of (?:spades|hearts|clubs|diamonds)$/;

// 當使用者以中文（或英文關鍵字）搜尋且不在目前標籤特徵榜時，從詞表反查真實 WD 英文詞條，避免誤把中文塞進英文規則
export function searchWdDictCandidates(query, { excludeSet = null, noiseFilter = null, limit = 10 } = {}) {
  const q = String(query || '').trim().toLowerCase();
  if (!q || !dictMap) return [];
  if (!dictEntries) {
    dictEntries = Object.entries(dictMap).map(([k, v]) => [k, v, String(v).toLowerCase()]);
  }
  const ignoredSet = new Set((noiseFilter?.ignored_tags || []).map((x) => String(x || '').toLowerCase()));
  const hideChars = Boolean(noiseFilter?.hide_characters);
  const hideRatings = Boolean(noiseFilter?.hide_ratings);

  const scored = [];
  for (let i = 0; i < dictEntries.length; i += 1) {
    const [key, zh, zhLow] = dictEntries[i];
    if (hideChars && key.startsWith('char:')) continue;
    if (hideRatings && key.startsWith('rating:')) continue;
    if (ignoredSet.has(key)) continue;
    if (excludeSet && excludeSet.has(key)) continue;

    let rank = 0;
    if (zhLow === q || key === q) rank = 100;
    else if (zhLow.startsWith(q) || key.startsWith(q)) rank = 70;
    else if (zhLow.includes(q) || key.includes(q)) rank = 40;
    else continue;

    // 讓非角色通用詞與關鍵特徵（如刺青／飾品）優先於長串角色名或撲克牌數字點數
    if (key.startsWith('char:')) rank -= 15;
    if (CARD_RANK_RE.test(key)) rank -= 20;
    if (key.includes('tattoo') || key.includes('symbol')) rank += 8;
    rank -= Math.min(10, Math.floor(zh.length / 4));
    scored.push({ tag: key, zh, rank });
  }

  scored.sort((a, b) => (b.rank - a.rank) || (a.tag.length - b.tag.length) || a.tag.localeCompare(b.tag));
  return scored.slice(0, limit).map(({ tag, zh }) => ({ tag, zh }));
}
