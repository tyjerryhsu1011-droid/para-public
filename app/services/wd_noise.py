from __future__ import annotations

import re
from typing import Any

# 全域 WD 詞條降噪過濾器（僅影響統計排行、單圖顯示與誤判建議，絕不刪除 DB 原始資料）

_MAX_IGNORED_TAGS = 500

WD_NOISE_FLAG_KEYS: tuple[str, ...] = (
    "hide_characters",
    "hide_ratings",
    "hide_censor",
    "hide_background",
    "hide_hair",
    "hide_eyes",
    "hide_people",
)

_CENSOR_TAGS: frozenset[str] = frozenset(
    {
        "censored",
        "uncensored",
        "mosaic censoring",
        "bar censor",
        "pointless censoring",
        "convenient censoring",
        "light censor",
        "steam censor",
        "heart censor",
        "blur censor",
        "novelty censor",
        "blank censor",
        "glitch censor",
        "flower censor",
        "out-of-frame censoring",
    }
)

_BACKGROUND_META_TAGS: frozenset[str] = frozenset(
    {
        "simple background",
        "white background",
        "grey background",
        "gray background",
        "black background",
        "blue background",
        "pink background",
        "yellow background",
        "green background",
        "red background",
        "purple background",
        "orange background",
        "brown background",
        "gradient background",
        "transparent background",
        "two-tone background",
        "colored background",
        "pattern background",
        "border",
        "white border",
        "black border",
        "letterboxed",
        "pillarboxed",
        "speech bubble",
        "thought bubble",
        "text",
        "english text",
        "japanese text",
        "chinese text",
        "korean text",
        "comic",
        "4koma",
        "greyscale",
        "monochrome",
        "watermark",
        "sample watermark",
        "signature",
        "artist name",
        "web address",
        "twitter username",
        "pixiv id",
        "dated",
        "commentary",
        "commentary request",
        "translated",
        "translation request",
        "highres",
        "absurdres",
        "lowres",
        "looking at viewer",
        "looking back",
        "looking away",
        "looking to the side",
        "looking up",
        "looking down",
        "looking at another",
        "depth of field",
        "blurry",
        "blurry background",
        "blurry foreground",
        "chromatic aberration",
        "lens flare",
        "backlighting",
        "drop shadow",
    }
)

_COUNT_AND_PEOPLE_RE = re.compile(
    r"^(?:solo|solo focus|no humans|everyone|crowd|"
    r"\d+\+?(?:girl|boy|other)s?|"
    r"multiple (?:girls|boys|others)|"
    r"(?:male|female) focus)$"
)

_HAIR_COLOR_OR_LEN_RE = re.compile(
    r"^(?:(?:very |absurdly |extremely |light |dark |pale |platinum |strawberry )?"
    r"(?:black|blonde|brown|red|blue|green|purple|pink|white|grey|gray|silver|orange|"
    r"aqua|yellow|teal|indigo|violet|auburn|ginger|brunette|multicolored|two-tone|"
    r"gradient|streaked|colored inner|short|medium|long) hair|"
    r"bangs|blunt bangs|swept bangs|parted bangs|crossed bangs|long bangs|short bangs|"
    r"hair between eyes|hair over one eye|hair over eyes|sidelocks|ahoge|floating hair|"
    r"shiny hair|very short hair)$"
)

_EYE_COLOR_RE = re.compile(
    r"^(?:(?:light |dark |pale )?"
    r"(?:blue|red|green|brown|yellow|purple|pink|orange|black|grey|gray|aqua|amber|"
    r"gold|golden|silver|white|teal|violet|multicolored|gradient) eyes|"
    r"heterochromia|closed eyes|one eye closed|half-closed eyes|narrowed eyes)$"
)


def default_wd_noise_filter() -> dict[str, Any]:
    out: dict[str, Any] = {k: False for k in WD_NOISE_FLAG_KEYS}
    out["ignored_tags"] = []
    return out


def normalize_wd_noise_filter(raw: Any) -> dict[str, Any]:
    base = default_wd_noise_filter()
    if not isinstance(raw, dict):
        return base
    ignored: list[str] = []
    seen: set[str] = set()
    for item in (raw.get("ignored_tags") or []):
        tok = str(item or "").strip().casefold()
        if not tok or tok in seen:
            continue
        seen.add(tok)
        ignored.append(tok[:80])
        if len(ignored) >= _MAX_IGNORED_TAGS:
            break
    # 新拆分的細項不繼承舊合併鍵，確保全部預設關閉由使用者獨立開啟
    out: dict[str, Any] = {k: bool(raw.get(k, False)) for k in WD_NOISE_FLAG_KEYS}
    out["ignored_tags"] = ignored
    return out


def merge_wd_noise_filter(current: Any, patch: dict[str, Any]) -> dict[str, Any]:
    cur = normalize_wd_noise_filter(current)
    # 向下相容舊版合併欄位：僅在未明確指定對應細項時展開
    if patch.get("hide_censor_meta") is not None:
        v = bool(patch["hide_censor_meta"])
        for k in ("hide_censor", "hide_background"):
            if patch.get(k) is None:
                cur[k] = v
    if patch.get("hide_appearance") is not None:
        v = bool(patch["hide_appearance"])
        for k in ("hide_hair", "hide_eyes", "hide_people"):
            if patch.get(k) is None:
                cur[k] = v

    for k in WD_NOISE_FLAG_KEYS:
        if patch.get(k) is not None:
            cur[k] = bool(patch[k])

    tags = list(cur["ignored_tags"])
    if patch.get("ignored_tags") is not None:
        tags = list(patch["ignored_tags"] or [])
    if patch.get("add_tags"):
        for t in patch["add_tags"]:
            tok = str(t or "").strip().casefold()
            if tok and tok not in tags:
                tags.append(tok)
    if patch.get("remove_tags"):
        rm_set = {str(t or "").strip().casefold() for t in patch["remove_tags"] if str(t or "").strip()}
        tags = [t for t in tags if t not in rm_set]

    cur["ignored_tags"] = tags
    return normalize_wd_noise_filter(cur)


def is_wd_tag_ignored(
    tag: str,
    noise_filter: dict[str, Any] | None,
    *,
    ignored_set: set[str] | frozenset[str] | None = None,
) -> bool:
    if not noise_filter:
        return False
    low = str(tag or "").strip().casefold()
    if not low:
        return False
    ig = ignored_set if ignored_set is not None else set(noise_filter.get("ignored_tags") or [])
    if low in ig:
        return True
    if low.startswith("char:"):
        return bool(noise_filter.get("hide_characters"))
    if low.startswith("rating:"):
        return bool(noise_filter.get("hide_ratings"))
    if noise_filter.get("hide_censor"):
        if low in _CENSOR_TAGS or low.endswith(" censor") or low.endswith(" censoring"):
            return True
    if noise_filter.get("hide_background") and low in _BACKGROUND_META_TAGS:
        return True
    if noise_filter.get("hide_hair") and _HAIR_COLOR_OR_LEN_RE.match(low):
        return True
    if noise_filter.get("hide_eyes") and _EYE_COLOR_RE.match(low):
        return True
    if noise_filter.get("hide_people") and _COUNT_AND_PEOPLE_RE.match(low):
        return True
    return False
