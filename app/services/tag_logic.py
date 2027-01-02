from __future__ import annotations

import json
import secrets
import time
from typing import Any

from app.db import UNTAGGED_ID, Database
from app.infra.fs_utils import AUTO_FORMAT_TAG_NAMES_CF, is_ai_skip_tag_name
from app.services.wd_rules_core import extract_tag_scores_map

VALID_RULE_TYPES = ("implies", "excludes", "mutex")
MAX_EVAL_ROUNDS = 8
_MAX_TAG_COND = 12
_MAX_WD_COND = 16
_MAX_TARGETS = 8


def _clean_tag_ids(raw: Any, *, limit: int = _MAX_TAG_COND) -> list[str]:
    if isinstance(raw, list):
        arr = raw
    elif isinstance(raw, str):
        try:
            arr = json.loads(raw or "[]")
        except Exception:
            arr = []
    else:
        arr = []
    if not isinstance(arr, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for x in arr:
        s = str(x or "").strip()
        if not s or s == UNTAGGED_ID or s in seen:
            continue
        seen.add(s)
        out.append(s)
        if len(out) >= limit:
            break
    return out


def _clean_wd_terms(raw: Any, *, limit: int = _MAX_WD_COND) -> list[str]:
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for x in raw:
        s = str(x or "").strip().casefold()
        if not s or s in seen:
            continue
        seen.add(s)
        out.append(s[:120])
        if len(out) >= limit:
            break
    return out


def _parse_spec_json(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
    return {}


def rule_uses_wd(rule: dict[str, Any]) -> bool:
    return bool(rule.get("wd_must") or rule.get("wd_any") or rule.get("wd_not"))


def rules_use_wd(rules: list[dict[str, Any]]) -> bool:
    return any(rule_uses_wd(r) for r in rules)


def load_media_wd_scores(conn: Any, media_id: str) -> dict[str, float]:
    """讀取單張媒體已萃取的 WD/Camie 詞條分數表（單一來源，供手動貼標與 AI 分類共用）。"""
    row = conn.execute("SELECT wd_tags_json FROM media_items WHERE id = ?", (media_id,)).fetchone()
    raw = row["wd_tags_json"] if row else None
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return extract_tag_scores_map(parsed)
    except Exception:
        return {}


def _rule_signature(r: dict[str, Any]) -> tuple[Any, ...]:
    rtype = r["rule_type"]
    if rtype == "mutex":
        members = sorted(dict.fromkeys([*r["source_tag_ids"], *r["target_tag_ids"]]))
        return ("mutex", tuple(members))
    return (
        rtype,
        tuple(sorted(r["source_tag_ids"])),
        tuple(sorted(r["any_tag_ids"])),
        int(r.get("any_min_count", 1) or 1),
        tuple(sorted(r["not_tag_ids"])),
        tuple(sorted(r["wd_must"])),
        tuple(sorted(r["wd_any"])),
        tuple(sorted(r["wd_not"])),
        round(float(r.get("wd_min_score", 0.35)), 2) if rule_uses_wd(r) else 0.0,
        tuple(sorted(r["target_tag_ids"])),
    )


class TagLogicService:
    """複合標籤邏輯門服務：支援必備(AND)／任一(OR)／排除(NOT)、混用 Camie/WD 詞條、多目標輸出與互斥群組。"""

    def __init__(self, db: Database) -> None:
        self.db = db

    def load_tag_lookup(self, conn: Any) -> dict[str, dict[str, Any]]:
        rows = conn.execute(
            "SELECT id, name, COALESCE(ai_skip_media, 0) AS ai_skip_media FROM tags WHERE id != ?",
            (UNTAGGED_ID,),
        ).fetchall()
        out: dict[str, dict[str, Any]] = {}
        for r in rows:
            name = str(r["name"] or "").strip()
            out[r["id"]] = {
                "id": r["id"],
                "name": name,
                "is_format_tag": name.casefold() in AUTO_FORMAT_TAG_NAMES_CF,
                "ai_skip_media": bool(int(r["ai_skip_media"] or 0) == 1 or is_ai_skip_tag_name(name)),
            }
        return out

    @staticmethod
    def _build_spec_dict(norm: dict[str, Any]) -> dict[str, Any]:
        spec: dict[str, Any] = {}
        if norm.get("name"):
            spec["name"] = norm["name"]
        if norm.get("any_tag_ids"):
            spec["any_tag_ids"] = norm["any_tag_ids"]
        if int(norm.get("any_min_count", 1) or 1) > 1:
            spec["any_min_count"] = int(norm["any_min_count"])
        if norm.get("not_tag_ids"):
            spec["not_tag_ids"] = norm["not_tag_ids"]
        if norm.get("wd_must"):
            spec["wd_must"] = norm["wd_must"]
        if norm.get("wd_any"):
            spec["wd_any"] = norm["wd_any"]
        if norm.get("wd_not"):
            spec["wd_not"] = norm["wd_not"]
        if rule_uses_wd(norm):
            spec["wd_min_score"] = norm["wd_min_score"]
        if len(norm.get("target_tag_ids") or []) > 1:
            spec["target_tag_ids"] = norm["target_tag_ids"]
        return spec

    def _validate_and_normalize(
        self,
        *,
        rule_type: str,
        source_tag_ids: list[str] | None,
        target_tag_id: str | None = None,
        target_tag_ids: list[str] | None = None,
        any_tag_ids: list[str] | None = None,
        any_min_count: int = 1,
        not_tag_ids: list[str] | None = None,
        wd_must: list[str] | None = None,
        wd_any: list[str] | None = None,
        wd_not: list[str] | None = None,
        wd_min_score: float = 0.35,
        name: str = "",
        tag_lookup: dict[str, dict[str, Any]],
    ) -> dict[str, Any]:
        rtype = (rule_type or "").strip().lower()
        if rtype not in VALID_RULE_TYPES:
            raise ValueError("不支援的邏輯門類型（僅支援 implies / excludes / mutex）")

        clean_name = str(name or "").strip()[:48]
        must_ids = _clean_tag_ids(source_tag_ids or [], limit=6)
        any_ids = [t for t in _clean_tag_ids(any_tag_ids or [], limit=_MAX_TAG_COND) if t not in must_ids]
        not_ids = [t for t in _clean_tag_ids(not_tag_ids or [], limit=_MAX_TAG_COND) if t not in must_ids and t not in any_ids]
        w_must = _clean_wd_terms(wd_must or [])
        w_any = [w for w in _clean_wd_terms(wd_any or []) if w not in w_must]
        w_not = [w for w in _clean_wd_terms(wd_not or []) if w not in w_must and w not in w_any]
        try:
            min_sc = round(max(0.05, min(0.85, float(wd_min_score))), 2)
        except Exception:
            min_sc = 0.35
        any_pool_size = len(any_ids) + len(w_any)
        try:
            any_min = int(any_min_count or 1)
        except Exception:
            any_min = 1
        any_min = max(1, min(any_min, max(1, any_pool_size)))

        raw_targets = list(target_tag_ids or [])
        if target_tag_id and str(target_tag_id).strip() and str(target_tag_id).strip() not in raw_targets:
            raw_targets.insert(0, str(target_tag_id).strip())
        tgt_ids = _clean_tag_ids(raw_targets, limit=_MAX_TARGETS)

        if rtype == "mutex":
            members = list(dict.fromkeys([*must_ids, *tgt_ids]))
            if len(members) < 2:
                raise ValueError("「互斥群組」至少需要選擇 2 個不同的標籤")
            if len(members) > _MAX_TARGETS:
                raise ValueError(f"「互斥群組」最多支援 {_MAX_TARGETS} 個標籤")
            for mid in members:
                if mid not in tag_lookup:
                    raise ValueError("找不到指定的互斥標籤")
                if tag_lookup[mid]["is_format_tag"]:
                    raise ValueError("系統自動格式標籤不可設為雙向互斥，請改用單向「移標」規則")
            return {
                "name": clean_name,
                "rule_type": "mutex",
                "source_tag_ids": [members[0]],
                "any_tag_ids": [],
                "any_min_count": 1,
                "not_tag_ids": [],
                "wd_must": [],
                "wd_any": [],
                "wd_not": [],
                "wd_min_score": 0.35,
                "target_tag_id": members[1],
                "target_tag_ids": members[1:],
            }

        # implies / excludes
        if not tgt_ids:
            raise ValueError("請至少選擇 1 個目標標籤")
        if not (must_ids or any_ids or w_must or w_any):
            raise ValueError("請至少設定 1 個正向條件（必備／任一 Para 標籤，或 WD/Camie 詞條）")

        for tid in (*must_ids, *any_ids, *not_ids):
            if tid not in tag_lookup:
                raise ValueError("找不到指定的條件標籤")
        for tid in tgt_ids:
            if tid not in tag_lookup:
                raise ValueError("找不到指定的目標標籤")
            if tag_lookup[tid]["is_format_tag"]:
                raise ValueError("系統自動格式標籤（影片／GIF）不可設為自動增刪目標，僅可作為條件")

        cond_set = set(must_ids) | set(any_ids) | set(not_ids)
        if any(tid in cond_set for tid in tgt_ids):
            raise ValueError("條件與目標不可包含同一個標籤")

        return {
            "name": clean_name,
            "rule_type": rtype,
            "source_tag_ids": must_ids,
            "any_tag_ids": any_ids,
            "any_min_count": any_min,
            "not_tag_ids": not_ids,
            "wd_must": w_must,
            "wd_any": w_any,
            "wd_not": w_not,
            "wd_min_score": min_sc,
            "target_tag_id": tgt_ids[0],
            "target_tag_ids": tgt_ids,
        }

    def _format_rule(self, row: Any, tag_lookup: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
        keys = set(row.keys())
        spec = _parse_spec_json(row["spec_json"] if "spec_json" in keys else "{}")
        rtype = str(row["rule_type"] or "").strip().lower()
        src_ids = _clean_tag_ids(row["source_tag_ids"], limit=6)
        primary_tgt = str(row["target_tag_id"] or "").strip()
        spec_tgts = _clean_tag_ids(spec.get("target_tag_ids") or [], limit=_MAX_TARGETS)
        tgt_ids = list(dict.fromkeys([*([primary_tgt] if primary_tgt else []), *spec_tgts]))
        any_ids = _clean_tag_ids(spec.get("any_tag_ids") or [], limit=_MAX_TAG_COND)
        not_ids = _clean_tag_ids(spec.get("not_tag_ids") or [], limit=_MAX_TAG_COND)
        w_must = _clean_wd_terms(spec.get("wd_must") or [])
        w_any = _clean_wd_terms(spec.get("wd_any") or [])
        w_not = _clean_wd_terms(spec.get("wd_not") or [])
        any_pool_size = len(any_ids) + len(w_any)
        try:
            any_min = max(1, min(int(spec.get("any_min_count", 1) or 1), max(1, any_pool_size)))
        except Exception:
            any_min = 1
        try:
            min_sc = round(max(0.05, min(0.85, float(spec.get("wd_min_score", 0.35)))), 2)
        except Exception:
            min_sc = 0.35

        if not tgt_ids or any(t not in tag_lookup for t in tgt_ids):
            return None
        if any(s not in tag_lookup for s in (*src_ids, *any_ids, *not_ids)):
            return None
        if rtype == "mutex":
            members = list(dict.fromkeys([*src_ids, *tgt_ids]))
            if len(members) < 2:
                return None
            src_ids = [members[0]]
            tgt_ids = members[1:]
        elif not (src_ids or any_ids or w_must or w_any):
            return None

        return {
            "id": row["id"],
            "name": str(spec.get("name") or "").strip()[:48],
            "rule_type": rtype,
            "source_tag_ids": src_ids,
            "source_tag_names": [tag_lookup[sid]["name"] for sid in src_ids],
            "any_tag_ids": any_ids,
            "any_tag_names": [tag_lookup[sid]["name"] for sid in any_ids],
            "any_min_count": any_min,
            "not_tag_ids": not_ids,
            "not_tag_names": [tag_lookup[sid]["name"] for sid in not_ids],
            "wd_must": w_must,
            "wd_any": w_any,
            "wd_not": w_not,
            "wd_min_score": min_sc,
            "uses_wd": bool(w_must or w_any or w_not),
            "target_tag_id": tgt_ids[0],
            "target_tag_name": tag_lookup[tgt_ids[0]]["name"],
            "target_tag_ids": tgt_ids,
            "target_tag_names": [tag_lookup[tid]["name"] for tid in tgt_ids],
            "enabled": bool(row["enabled"]),
            "apply_to_manual": bool(row["apply_to_manual"]),
            "apply_to_ai": bool(row["apply_to_ai"]),
            "created_at": float(row["created_at"]),
        }

    def list_rules(self, *, only_enabled: bool = False) -> list[dict[str, Any]]:
        with self.db.read() as conn:
            return self.list_rules_with_conn(conn, only_enabled=only_enabled)

    def list_rules_with_conn(self, conn: Any, *, only_enabled: bool = False) -> list[dict[str, Any]]:
        tag_lookup = self.load_tag_lookup(conn)
        sql = "SELECT * FROM tag_logic_rules"
        if only_enabled:
            sql += " WHERE enabled = 1"
        sql += " ORDER BY created_at ASC, id ASC"
        rows = conn.execute(sql).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            fmt = self._format_rule(r, tag_lookup)
            if fmt is not None:
                out.append(fmt)
        return out

    def _check_conflicts(
        self,
        existing: list[dict[str, Any]],
        cand: dict[str, Any],
        *,
        skip_rule_id: str | None = None,
    ) -> None:
        cand_sig = _rule_signature(cand)
        rtype = cand["rule_type"]
        cand_simple = (
            not cand["any_tag_ids"]
            and not cand["not_tag_ids"]
            and not rule_uses_wd(cand)
        )
        for ex in existing:
            if skip_rule_id and ex["id"] == skip_rule_id:
                continue
            if _rule_signature(ex) == cand_sig:
                raise ValueError("相同的邏輯門規則已經存在")

            ex_simple = (
                not ex.get("any_tag_ids")
                and not ex.get("not_tag_ids")
                and not rule_uses_wd(ex)
            )
            if not (cand_simple and ex_simple):
                continue

            ex_type = ex["rule_type"]
            ex_src_set = set(ex["source_tag_ids"])
            ex_tgt_set = set(ex["target_tag_ids"])
            cand_src_set = set(cand["source_tag_ids"])
            cand_tgt_set = set(cand["target_tag_ids"])

            # 相同單純條件與目標不可同時蘊含又排除／互斥
            if ex_src_set == cand_src_set and (ex_tgt_set & cand_tgt_set):
                if {ex_type, rtype} & {"implies"} and {ex_type, rtype} & {"excludes", "mutex"}:
                    raise ValueError("與既有規則直接衝突（相同條件不能同時設定「必加」與「排除／互斥」）")
            if rtype == "mutex":
                m_set = cand_src_set | cand_tgt_set
                if ex_type == "implies" and len(ex_src_set) == 1:
                    s0 = next(iter(ex_src_set))
                    if s0 in m_set and (ex_tgt_set & m_set):
                        raise ValueError("與既有「補標」規則衝突，請先刪除或停用衝突規則")
            if rtype == "implies" and len(cand_src_set) == 1:
                s0 = next(iter(cand_src_set))
                if ex_type == "mutex":
                    m_set = ex_src_set | ex_tgt_set
                    if s0 in m_set and (cand_tgt_set & m_set):
                        raise ValueError("與既有「互斥」規則衝突，請先刪除或停用衝突規則")

    def create_rule(
        self,
        rule_type: str,
        source_tag_ids: list[str] | None,
        target_tag_id: str | None = None,
        *,
        target_tag_ids: list[str] | None = None,
        any_tag_ids: list[str] | None = None,
        any_min_count: int = 1,
        not_tag_ids: list[str] | None = None,
        wd_must: list[str] | None = None,
        wd_any: list[str] | None = None,
        wd_not: list[str] | None = None,
        wd_min_score: float = 0.35,
        name: str = "",
        enabled: bool = True,
        apply_to_manual: bool = True,
        apply_to_ai: bool = True,
    ) -> dict[str, Any]:
        now = time.time()
        with self.db.session() as conn:
            tag_lookup = self.load_tag_lookup(conn)
            norm = self._validate_and_normalize(
                rule_type=rule_type,
                source_tag_ids=source_tag_ids,
                target_tag_id=target_tag_id,
                target_tag_ids=target_tag_ids,
                any_tag_ids=any_tag_ids,
                any_min_count=any_min_count,
                not_tag_ids=not_tag_ids,
                wd_must=wd_must,
                wd_any=wd_any,
                wd_not=wd_not,
                wd_min_score=wd_min_score,
                name=name,
                tag_lookup=tag_lookup,
            )
            existing = self.list_rules_with_conn(conn, only_enabled=False)
            self._check_conflicts(existing, norm)

            rule_id = f"lr_{secrets.token_hex(5)}"
            spec_str = json.dumps(self._build_spec_dict(norm), ensure_ascii=False)
            conn.execute(
                """
                INSERT INTO tag_logic_rules
                    (id, rule_type, source_tag_ids, target_tag_id, spec_json, enabled, apply_to_manual, apply_to_ai, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    rule_id,
                    norm["rule_type"],
                    json.dumps(norm["source_tag_ids"], ensure_ascii=False),
                    norm["target_tag_id"],
                    spec_str,
                    1 if enabled else 0,
                    1 if apply_to_manual else 0,
                    1 if apply_to_ai else 0,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM tag_logic_rules WHERE id = ?", (rule_id,)).fetchone()
            return self._format_rule(row, tag_lookup)  # type: ignore[return-value]

    def update_rule(
        self,
        rule_id: str,
        *,
        enabled: bool | None = None,
        apply_to_manual: bool | None = None,
        apply_to_ai: bool | None = None,
        rule_type: str | None = None,
        source_tag_ids: list[str] | None = None,
        target_tag_id: str | None = None,
        target_tag_ids: list[str] | None = None,
        any_tag_ids: list[str] | None = None,
        any_min_count: int | None = None,
        not_tag_ids: list[str] | None = None,
        wd_must: list[str] | None = None,
        wd_any: list[str] | None = None,
        wd_not: list[str] | None = None,
        wd_min_score: float | None = None,
        name: str | None = None,
    ) -> dict[str, Any]:
        with self.db.session() as conn:
            row = conn.execute("SELECT * FROM tag_logic_rules WHERE id = ?", (rule_id,)).fetchone()
            if not row:
                raise ValueError("找不到指定的邏輯門規則")
            tag_lookup = self.load_tag_lookup(conn)
            cur = self._format_rule(row, tag_lookup)
            if cur is None:
                raise ValueError("該規則引用的標籤已不存在")

            updates: dict[str, Any] = {}
            if enabled is not None:
                updates["enabled"] = 1 if enabled else 0
            if apply_to_manual is not None:
                updates["apply_to_manual"] = 1 if apply_to_manual else 0
            if apply_to_ai is not None:
                updates["apply_to_ai"] = 1 if apply_to_ai else 0

            def_changed = any(
                v is not None
                for v in (
                    rule_type,
                    source_tag_ids,
                    target_tag_id,
                    target_tag_ids,
                    any_tag_ids,
                    any_min_count,
                    not_tag_ids,
                    wd_must,
                    wd_any,
                    wd_not,
                    wd_min_score,
                    name,
                )
            )
            if def_changed:
                next_targets = target_tag_ids if target_tag_ids is not None else (
                    [target_tag_id] if target_tag_id is not None else cur["target_tag_ids"]
                )
                norm = self._validate_and_normalize(
                    rule_type=rule_type if rule_type is not None else cur["rule_type"],
                    source_tag_ids=source_tag_ids if source_tag_ids is not None else cur["source_tag_ids"],
                    target_tag_ids=next_targets,
                    any_tag_ids=any_tag_ids if any_tag_ids is not None else cur["any_tag_ids"],
                    any_min_count=any_min_count if any_min_count is not None else cur.get("any_min_count", 1),
                    not_tag_ids=not_tag_ids if not_tag_ids is not None else cur["not_tag_ids"],
                    wd_must=wd_must if wd_must is not None else cur["wd_must"],
                    wd_any=wd_any if wd_any is not None else cur["wd_any"],
                    wd_not=wd_not if wd_not is not None else cur["wd_not"],
                    wd_min_score=wd_min_score if wd_min_score is not None else cur["wd_min_score"],
                    name=name if name is not None else cur["name"],
                    tag_lookup=tag_lookup,
                )
                existing = self.list_rules_with_conn(conn, only_enabled=False)
                self._check_conflicts(existing, norm, skip_rule_id=rule_id)
                updates["rule_type"] = norm["rule_type"]
                updates["source_tag_ids"] = json.dumps(norm["source_tag_ids"], ensure_ascii=False)
                updates["target_tag_id"] = norm["target_tag_id"]
                updates["spec_json"] = json.dumps(self._build_spec_dict(norm), ensure_ascii=False)

            if updates:
                cols = ", ".join(f"{k} = ?" for k in updates)
                conn.execute(f"UPDATE tag_logic_rules SET {cols} WHERE id = ?", (*updates.values(), rule_id))
                row = conn.execute("SELECT * FROM tag_logic_rules WHERE id = ?", (rule_id,)).fetchone()
            fmt = self._format_rule(row, tag_lookup)
            if fmt is None:
                raise ValueError("該規則引用的標籤已不存在")
            return fmt

    def delete_rule(self, rule_id: str) -> dict[str, Any]:
        with self.db.session() as conn:
            cur = conn.execute("DELETE FROM tag_logic_rules WHERE id = ?", (rule_id,))
            if cur.rowcount == 0:
                raise ValueError("找不到指定的邏輯門規則")
        return {"ok": True, "id": rule_id}

    def cleanup_for_deleted_tag(self, conn: Any, tag_id: str) -> int:
        rows = conn.execute("SELECT * FROM tag_logic_rules").fetchall()
        removed = 0
        for r in rows:
            keys = set(r.keys())
            spec = _parse_spec_json(r["spec_json"] if "spec_json" in keys else "{}")
            srcs = _clean_tag_ids(r["source_tag_ids"], limit=6)
            any_ids = _clean_tag_ids(spec.get("any_tag_ids") or [], limit=_MAX_TAG_COND)
            not_ids = _clean_tag_ids(spec.get("not_tag_ids") or [], limit=_MAX_TAG_COND)
            tgt_ids = list(dict.fromkeys([r["target_tag_id"], *_clean_tag_ids(spec.get("target_tag_ids") or [], limit=_MAX_TARGETS)]))
            if tag_id in srcs or tag_id in any_ids or tag_id in not_ids or tag_id in tgt_ids:
                conn.execute("DELETE FROM tag_logic_rules WHERE id = ?", (r["id"],))
                removed += 1
        return removed

    def rewrite_for_merged_tags(self, conn: Any, source_ids: list[str], target_id: str) -> None:
        src_set = set(source_ids)
        rows = conn.execute("SELECT * FROM tag_logic_rules").fetchall()
        seen_sigs: set[tuple[Any, ...]] = set()
        for r in rows:
            keys = set(r.keys())
            spec = _parse_spec_json(r["spec_json"] if "spec_json" in keys else "{}")
            orig_srcs = _clean_tag_ids(r["source_tag_ids"], limit=6)
            orig_any = _clean_tag_ids(spec.get("any_tag_ids") or [], limit=_MAX_TAG_COND)
            orig_not = _clean_tag_ids(spec.get("not_tag_ids") or [], limit=_MAX_TAG_COND)
            orig_tgts = list(dict.fromkeys([r["target_tag_id"], *_clean_tag_ids(spec.get("target_tag_ids") or [], limit=_MAX_TARGETS)]))

            remap = lambda arr: list(dict.fromkeys(target_id if x in src_set else x for x in arr))
            new_srcs = remap(orig_srcs)
            new_any = [x for x in remap(orig_any) if x not in new_srcs]
            new_not = [x for x in remap(orig_not) if x not in new_srcs and x not in new_any]
            new_tgts = remap(orig_tgts)
            rtype = str(r["rule_type"] or "").strip().lower()

            if rtype == "mutex":
                members = list(dict.fromkeys([*new_srcs, *new_tgts]))
                if len(members) < 2:
                    conn.execute("DELETE FROM tag_logic_rules WHERE id = ?", (r["id"],))
                    continue
                new_srcs = [members[0]]
                new_tgts = members[1:]
                new_any, new_not = [], []
            else:
                has_wd_pos = bool(_clean_wd_terms(spec.get("wd_must") or []) or _clean_wd_terms(spec.get("wd_any") or []))
                if not new_tgts or not (new_srcs or new_any or has_wd_pos):
                    conn.execute("DELETE FROM tag_logic_rules WHERE id = ?", (r["id"],))
                    continue
                cond_all = set(new_srcs) | set(new_any) | set(new_not)
                if any(t in cond_all for t in new_tgts):
                    conn.execute("DELETE FROM tag_logic_rules WHERE id = ?", (r["id"],))
                    continue

            new_spec = dict(spec)
            if new_any:
                new_spec["any_tag_ids"] = new_any
            else:
                new_spec.pop("any_tag_ids", None)
            if new_not:
                new_spec["not_tag_ids"] = new_not
            else:
                new_spec.pop("not_tag_ids", None)
            if len(new_tgts) > 1:
                new_spec["target_tag_ids"] = new_tgts
            else:
                new_spec.pop("target_tag_ids", None)

            cand_for_sig = {
                "rule_type": rtype,
                "source_tag_ids": new_srcs,
                "any_tag_ids": new_any,
                "not_tag_ids": new_not,
                "wd_must": _clean_wd_terms(new_spec.get("wd_must") or []),
                "wd_any": _clean_wd_terms(new_spec.get("wd_any") or []),
                "wd_not": _clean_wd_terms(new_spec.get("wd_not") or []),
                "wd_min_score": float(new_spec.get("wd_min_score", 0.35)),
                "target_tag_ids": new_tgts,
            }
            sig = _rule_signature(cand_for_sig)
            if sig in seen_sigs:
                conn.execute("DELETE FROM tag_logic_rules WHERE id = ?", (r["id"],))
                continue
            seen_sigs.add(sig)
            conn.execute(
                "UPDATE tag_logic_rules SET source_tag_ids = ?, target_tag_id = ?, spec_json = ? WHERE id = ?",
                (
                    json.dumps(new_srcs, ensure_ascii=False),
                    new_tgts[0],
                    json.dumps(new_spec, ensure_ascii=False),
                    r["id"],
                ),
            )

    # ── 條件評估輔助（支援複合 Para 標籤 ＋ WD/Camie 詞條）───────────

    @staticmethod
    def _matches_conditions(
        rule: dict[str, Any],
        working: set[str],
        wd_scores: dict[str, float] | None,
    ) -> bool:
        must_ids = rule.get("source_tag_ids") or []
        any_ids = rule.get("any_tag_ids") or []
        not_ids = rule.get("not_tag_ids") or []
        w_must = rule.get("wd_must") or []
        w_any = rule.get("wd_any") or []
        w_not = rule.get("wd_not") or []

        min_sc = float(rule.get("wd_min_score", 0.35))
        scores = wd_scores or {}

        # 1. 必備 (AND) 槽：所有 Para 必備與 WD 必備都須同時成立
        if must_ids and not all(s in working for s in must_ids):
            return False
        if w_must and (not scores or not all(scores.get(w, 0.0) >= min_sc for w in w_must)):
            return False

        # 2. 任一 (OR / K-of-N) 槽：Para 任一與 WD 任一同屬聯集，命中數 >= any_min_count 即成立
        if any_ids or w_any:
            hits = sum(1 for s in any_ids if s in working)
            if scores and w_any:
                hits += sum(1 for w in w_any if scores.get(w, 0.0) >= min_sc)
            need = max(1, min(int(rule.get("any_min_count", 1) or 1), len(any_ids) + len(w_any)))
            if hits < need:
                return False

        # 3. 排除 (NOT) 槽：命中任一 Para 排除或 WD 排除即不觸發
        if not_ids and any(s in working for s in not_ids):
            return False
        if w_not and scores and any(scores.get(w, 0.0) >= min_sc for w in w_not):
            return False

        return True

    # ── 核心多輪固定點邏輯推導引擎（純函式，保證有限步收斂）──────────

    def evaluate_tag_set(
        self,
        current_ids: set[str] | list[str],
        *,
        rules: list[dict[str, Any]],
        mode: str = "manual",  # 'manual' | 'ai' | 'retrofit'
        newly_added_ids: set[str] | None = None,
        explicitly_removed_ids: set[str] | None = None,
        source_map: dict[str, str] | None = None,
        confidence_map: dict[str, float] | None = None,
        protected_ids: set[str] | None = None,
        wd_scores: dict[str, float] | None = None,
    ) -> dict[str, Any]:
        """計算套用複合邏輯門後的最終標籤集合（支援多條件 AND/OR/NOT、WD 詞條與多跳連鎖）。"""
        initial = set(current_ids)
        working = set(initial)
        active_rules = [
            r
            for r in rules
            if r.get("enabled", True)
            and (
                (mode == "manual" and r.get("apply_to_manual", True))
                or (mode == "ai" and r.get("apply_to_ai", True))
                or mode == "retrofit"
            )
        ]
        if not active_rules:
            return {
                "final_ids": working,
                "added_ids": [],
                "removed_ids": [],
                "applied_rule_ids": [],
            }

        recent = set(newly_added_ids or ())
        exp_removed = set(explicitly_removed_ids or ())
        protected = set(protected_ids or ())
        src_map = dict(source_map or {})
        conf_map = dict(confidence_map or {})

        blocked: set[str] = set()
        applied_rules: list[str] = []

        for _ in range(MAX_EVAL_ROUNDS):
            changed = False

            # 階段 1：蘊含補標（條件成立 → 加上全部目標標籤）
            for r in active_rules:
                if r["rule_type"] != "implies":
                    continue
                targets = r.get("target_tag_ids") or ([r["target_tag_id"]] if r.get("target_tag_id") else [])
                pending_targets = [t for t in targets if t not in working and t not in blocked]
                if not pending_targets:
                    continue
                if not self._matches_conditions(r, working, wd_scores):
                    continue
                pos_srcs = [*(r.get("source_tag_ids") or []), *(r.get("any_tag_ids") or [])]
                for tgt in pending_targets:
                    # 單次手動操作中，若使用者剛顯式移除了 B 且未新加入觸發條件，尊重當次移除
                    if mode == "manual" and tgt in exp_removed and not any(s in recent for s in pos_srcs):
                        continue
                    working.add(tgt)
                    recent.add(tgt)
                    if mode == "ai":
                        src_confs = [conf_map[s] for s in pos_srcs if s in conf_map]
                        if src_confs:
                            conf_map[tgt] = max(src_confs)
                    if r["id"] not in applied_rules:
                        applied_rules.append(r["id"])
                    changed = True

            # 階段 2：單向排除移標（條件成立 → 移除全部目標標籤）
            for r in active_rules:
                if r["rule_type"] != "excludes":
                    continue
                targets = r.get("target_tag_ids") or ([r["target_tag_id"]] if r.get("target_tag_id") else [])
                hit_targets = [t for t in targets if t in working and t not in protected]
                if not hit_targets:
                    continue
                if not self._matches_conditions(r, working, wd_scores):
                    continue
                pos_srcs = [*(r.get("source_tag_ids") or []), *(r.get("any_tag_ids") or [])]
                has_manual_trigger = any(src_map.get(s) == "manual" for s in pos_srcs)
                for tgt in hit_targets:
                    # AI 階段不可用純 AI 條件擠掉使用者既有手動標
                    if mode == "ai" and src_map.get(tgt) == "manual" and not has_manual_trigger:
                        continue
                    working.remove(tgt)
                    blocked.add(tgt)
                    if r["id"] not in applied_rules:
                        applied_rules.append(r["id"])
                    changed = True

            # 階段 3：雙向互斥／互斥群組（多於 1 個成員同時存在時僅留最高優先 1 個）
            for r in active_rules:
                if r["rule_type"] != "mutex":
                    continue
                members = list(
                    dict.fromkeys(
                        [
                            *(r.get("source_tag_ids") or []),
                            *(r.get("target_tag_ids") or ([r["target_tag_id"]] if r.get("target_tag_id") else [])),
                        ]
                    )
                )
                present = [m for m in members if m in working]
                if len(present) < 2:
                    continue

                def _keep_priority(tid: str) -> tuple[int, int, float, int]:
                    is_prot = 1 if tid in protected else 0
                    is_man = 1 if src_map.get(tid) == "manual" else 0
                    is_rec = 1 if tid in recent else 0
                    conf = float(conf_map.get(tid, 0.0))
                    # 位置越前面順序優先（維持舊版 A 優先於 B 的平手語意）
                    order_bias = -members.index(tid)
                    if mode == "manual":
                        return (is_prot, is_rec, float(is_man), order_bias)
                    if mode == "ai":
                        return (is_prot, is_man, conf, order_bias)
                    return (is_prot, is_man, conf, order_bias)

                winner = max(present, key=_keep_priority)
                for m in present:
                    if m == winner or m in protected:
                        continue
                    working.remove(m)
                    blocked.add(m)
                    if r["id"] not in applied_rules:
                        applied_rules.append(r["id"])
                    changed = True

            if not changed:
                break

        added = [tid for tid in working if tid not in initial]
        removed = [tid for tid in initial if tid not in working]
        return {
            "final_ids": working,
            "added_ids": added,
            "removed_ids": removed,
            "applied_rule_ids": applied_rules,
        }

    # ── 全庫／單條／草稿試算預覽與單交易套用（含縮圖與免AI保護）──────

    def _run_rules_batch(
        self,
        rules: list[dict[str, Any]],
        tag_lookup: dict[str, dict[str, Any]],
        *,
        dry_run: bool = True,
        preview_limit: int = 36,
    ) -> dict[str, Any]:
        if not rules:
            return {
                "ok": True,
                "dry_run": dry_run,
                "affected_media": 0,
                "total_added": 0,
                "total_removed": 0,
                "added_media_count": 0,
                "removed_media_count": 0,
                "added_samples": [],
                "removed_samples": [],
                "samples": [],
            }

        need_wd = rules_use_wd(rules)
        # 無「必備 Para 標籤」且有 WD 正向條件時，原本未貼任何 Para 標籤的已掃圖也可能命中
        include_untagged = any(
            not (r.get("source_tag_ids") or []) and bool(r.get("wd_must") or r.get("wd_any"))
            for r in rules
        )
        protected_ids = {tid for tid, info in tag_lookup.items() if info["is_format_tag"]}
        skip_tag_ids = {tid for tid, info in tag_lookup.items() if info["ai_skip_media"]}

        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT media_id, tag_id, source, confidence FROM media_tags"
            ).fetchall()
            wd_scores_map: dict[str, dict[str, float]] = {}
            wd_mids_order: list[str] = []
            if need_wd:
                for mr in conn.execute(
                    "SELECT id, wd_tags_json FROM media_items WHERE wd_tags_json IS NOT NULL ORDER BY mtime DESC"
                ).fetchall():
                    mid = str(mr["id"])
                    try:
                        parsed = json.loads(mr["wd_tags_json"])
                        sc = extract_tag_scores_map(parsed)
                    except Exception:
                        sc = {}
                    if sc:
                        wd_scores_map[mid] = sc
                        wd_mids_order.append(mid)
            rejections_map: dict[str, set[str]] = {}
            if need_wd:
                for rr in conn.execute("SELECT media_id, tag_id FROM media_tag_rejections").fetchall():
                    rejections_map.setdefault(str(rr["media_id"]), set()).add(str(rr["tag_id"]))

        by_media: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            by_media.setdefault(str(r["media_id"]), []).append(
                {
                    "tag_id": str(r["tag_id"]),
                    "source": r["source"] or "manual",
                    "confidence": r["confidence"],
                }
            )

        candidate_mids: list[str] = list(by_media.keys())
        if include_untagged and wd_mids_order:
            seen_m = set(candidate_mids)
            for mid in wd_mids_order:
                if mid not in seen_m:
                    candidate_mids.append(mid)
                    seen_m.add(mid)

        cap = max(1, min(48, int(preview_limit)))
        changes: list[tuple[str, list[str], list[str], str]] = []
        total_added = 0
        total_removed = 0
        added_media_count = 0
        removed_media_count = 0
        added_samples: list[dict[str, Any]] = []
        removed_samples: list[dict[str, Any]] = []
        samples: list[dict[str, Any]] = []

        for mid in candidate_mids:
            entries = by_media.get(mid, [])
            cur_ids = {e["tag_id"] for e in entries}
            # 含 WD 條件時嚴格跳過「免AI」圖片
            is_skip_media = bool(cur_ids & skip_tag_ids)
            active_for_item = [r for r in rules if not (is_skip_media and rule_uses_wd(r))]
            if not active_for_item:
                continue

            src_map = {e["tag_id"]: e["source"] for e in entries}
            conf_map = {e["tag_id"]: float(e["confidence"]) for e in entries if e["confidence"] is not None}
            ev = self.evaluate_tag_set(
                cur_ids,
                rules=active_for_item,
                mode="retrofit",
                source_map=src_map,
                confidence_map=conf_map,
                protected_ids=protected_ids,
                wd_scores=wd_scores_map.get(mid) if need_wd else None,
            )
            rej = rejections_map.get(mid, set()) if need_wd else set()
            # 針對純 WD 推導新增的標記，尊重單圖否決黑名單（純 Para 標籤邏輯門不攔）
            applied_set = set(ev["applied_rule_ids"])
            only_wd_rules = bool(applied_set) and all(
                rule_uses_wd(r) for r in active_for_item if r["id"] in applied_set
            )
            added = [tid for tid in ev["added_ids"] if not (only_wd_rules and tid in rej)]
            removed = ev["removed_ids"]
            if not added and not removed:
                continue

            add_src = "manual" if (entries and any(e["source"] == "manual" for e in entries) and not only_wd_rules) else "ai"
            changes.append((mid, added, removed, add_src))
            total_added += len(added)
            total_removed += len(removed)
            added_names = [tag_lookup[t]["name"] for t in added if t in tag_lookup]
            removed_names = [tag_lookup[t]["name"] for t in removed if t in tag_lookup]
            sample_item = {
                "media_id": mid,
                "thumb_url": f"/api/media/{mid}/thumb",
                "added_names": added_names,
                "removed_names": removed_names,
            }
            if added:
                added_media_count += 1
                if len(added_samples) < cap:
                    added_samples.append(sample_item)
            if removed:
                removed_media_count += 1
                if len(removed_samples) < cap:
                    removed_samples.append(sample_item)
            if len(samples) < min(12, cap):
                samples.append(sample_item)

        if not dry_run and changes:
            now = time.time()
            with self.db.session() as conn:
                for mid, added, removed, add_src in changes:
                    for tid in added:
                        conn.execute(
                            "DELETE FROM media_tag_rejections WHERE media_id = ? AND tag_id = ?",
                            (mid, tid),
                        )
                        conn.execute(
                            """
                            INSERT OR IGNORE INTO media_tags
                                (media_id, tag_id, created_at, source, assigned_at)
                            VALUES (?, ?, ?, ?, ?)
                            """,
                            (mid, tid, now, add_src, now),
                        )
                    for tid in removed:
                        conn.execute(
                            "DELETE FROM media_tags WHERE media_id = ? AND tag_id = ?",
                            (mid, tid),
                        )

        return {
            "ok": True,
            "dry_run": dry_run,
            "affected_media": len(changes),
            "total_added": total_added,
            "total_removed": total_removed,
            "added_media_count": added_media_count,
            "removed_media_count": removed_media_count,
            "added_samples": added_samples,
            "removed_samples": removed_samples,
            "samples": samples,
        }

    def preview_rule_draft(
        self,
        *,
        rule_type: str,
        source_tag_ids: list[str] | None,
        target_tag_id: str | None = None,
        target_tag_ids: list[str] | None = None,
        any_tag_ids: list[str] | None = None,
        any_min_count: int = 1,
        not_tag_ids: list[str] | None = None,
        wd_must: list[str] | None = None,
        wd_any: list[str] | None = None,
        wd_not: list[str] | None = None,
        wd_min_score: float = 0.35,
        name: str = "",
        preview_limit: int = 36,
    ) -> dict[str, Any]:
        """針對尚未存檔或編輯中的單條規則即時試算全庫影響並回傳縮圖清單。"""
        with self.db.read() as conn:
            tag_lookup = self.load_tag_lookup(conn)
        norm = self._validate_and_normalize(
            rule_type=rule_type,
            source_tag_ids=source_tag_ids,
            target_tag_id=target_tag_id,
            target_tag_ids=target_tag_ids,
            any_tag_ids=any_tag_ids,
            any_min_count=any_min_count,
            not_tag_ids=not_tag_ids,
            wd_must=wd_must,
            wd_any=wd_any,
            wd_not=wd_not,
            wd_min_score=wd_min_score,
            name=name,
            tag_lookup=tag_lookup,
        )
        draft_rule = {
            **norm,
            "id": "_draft_",
            "enabled": True,
            "apply_to_manual": True,
            "apply_to_ai": True,
        }
        return self._run_rules_batch([draft_rule], tag_lookup, dry_run=True, preview_limit=preview_limit)

    def apply_rules_to_library(
        self,
        *,
        dry_run: bool = False,
        rule_ids: list[str] | None = None,
        preview_limit: int = 36,
    ) -> dict[str, Any]:
        with self.db.read() as conn:
            tag_lookup = self.load_tag_lookup(conn)
            target_set = {str(x).strip() for x in (rule_ids or []) if str(x).strip()}
            if target_set:
                all_rules = self.list_rules_with_conn(conn, only_enabled=False)
                rules = [{**r, "enabled": True} for r in all_rules if r["id"] in target_set]
            else:
                rules = self.list_rules_with_conn(conn, only_enabled=True)
        return self._run_rules_batch(rules, tag_lookup, dry_run=dry_run, preview_limit=preview_limit)
