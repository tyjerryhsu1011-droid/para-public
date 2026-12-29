from __future__ import annotations

from typing import Any


def normalize_wd_rule(raw: dict[str, Any] | None) -> dict[str, Any]:
    src = raw if isinstance(raw, dict) else {}

    def _clean_list(vals: Any, exclude: set[str]) -> list[str]:
        out: list[str] = []
        seen: set[str] = set()
        for v in (vals or []):
            s = str(v or "").strip().casefold()
            if not s or s in seen or s in exclude:
                continue
            seen.add(s)
            out.append(s)
            if len(out) >= 24:
                break
        return out

    must = _clean_list(src.get("must"), set())
    must_set = set(must)
    any_tags = _clean_list(src.get("any"), must_set)
    not_tags = _clean_list(src.get("not"), must_set | set(any_tags))
    try:
        min_score = round(max(0.20, min(0.85, float(src.get("min_score", 0.35)))), 2)
    except Exception:
        min_score = 0.35
    enabled = bool(src.get("enabled", True))
    return {
        "must": must,
        "any": any_tags,
        "not": not_tags,
        "min_score": min_score,
        "enabled": enabled,
    }


def is_active_wd_rule(rule: dict[str, Any] | None) -> bool:
    if not isinstance(rule, dict):
        return False
    if not rule.get("enabled", True):
        return False
    return bool(rule.get("must")) or bool(rule.get("any"))


def extract_tag_scores_map(wd_obj: dict[str, Any] | None) -> dict[str, float]:
    if not isinstance(wd_obj, dict):
        return {}
    scores: dict[str, float] = {}
    scored_list = wd_obj.get("scored_tags")
    if isinstance(scored_list, list):
        for item in scored_list:
            if not isinstance(item, dict):
                continue
            name = str(item.get("tag") or "").strip().casefold()
            if not name:
                continue
            try:
                sc = float(item.get("score") or 0.0)
            except Exception:
                sc = 0.0
            if sc > scores.get(name, 0.0):
                scores[name] = sc
    # 相容僅含 general_tags 的舊快取或測試 mock
    for raw_t in (wd_obj.get("general_tags") or []):
        name = str(raw_t or "").strip().casefold()
        if name and name not in scores:
            scores[name] = 0.65
    for ch in (wd_obj.get("characters") or []):
        cname = str(ch or "").strip().casefold()
        if cname:
            scores[f"char:{cname}"] = max(0.9, scores.get(f"char:{cname}", 0.0))
    rating = str(wd_obj.get("rating") or "").strip().casefold()
    if rating:
        try:
            r_sc = float(wd_obj.get("rating_score") or 0.85)
        except Exception:
            r_sc = 0.85
        scores[f"rating:{rating}"] = max(r_sc, scores.get(f"rating:{rating}", 0.0))
    return scores


def evaluate_wd_rule(
    tag_scores: dict[str, float],
    rule: dict[str, Any] | None,
) -> tuple[bool, float, list[str]]:
    norm = normalize_wd_rule(rule)
    if not is_active_wd_rule(norm) or not tag_scores:
        return False, 0.0, []

    min_sc = float(norm["min_score"])
    matched_scores: list[float] = []
    matched_names: list[str] = []

    for w in norm["must"]:
        sc = tag_scores.get(w, 0.0)
        if sc < min_sc:
            return False, 0.0, []
        matched_scores.append(sc)
        matched_names.append(w)

    if norm["any"]:
        best_any: tuple[str, float] | None = None
        for w in norm["any"]:
            sc = tag_scores.get(w, 0.0)
            if sc >= min_sc and (best_any is None or sc > best_any[1]):
                best_any = (w, sc)
        if best_any is None:
            return False, 0.0, []
        matched_names.append(best_any[0])
        matched_scores.append(best_any[1])

    for w in norm["not"]:
        if tag_scores.get(w, 0.0) >= min_sc:
            return False, 0.0, []

    avg_sc = sum(matched_scores) / float(max(1, len(matched_scores)))
    conf = round(max(0.75, min(0.99, 0.65 + avg_sc * 0.34)), 3)
    return True, conf, matched_names
