from __future__ import annotations

import json
import secrets
import time
from typing import Any

from app.db import UNTAGGED_ID, Database
from app.infra.fs_utils import AUTO_FORMAT_TAG_NAMES_CF

VALID_RULE_TYPES = ("implies", "excludes", "mutex")
MAX_EVAL_ROUNDS = 8


def _parse_source_ids(raw: str | list[str]) -> list[str]:
    if isinstance(raw, list):
        arr = raw
    else:
        try:
            arr = json.loads(raw or "[]")
        except Exception:
            arr = []
    if not isinstance(arr, list):
        return []
    return list(dict.fromkeys(str(x).strip() for x in arr if str(x).strip() and str(x).strip() != UNTAGGED_ID))


class TagLogicService:
    """標籤邏輯門服務：支援「有 A 就有 B (implies)」、「有 A 就無 B (excludes)」、「A 與 B 互斥 (mutex)」與連鎖推導。"""

    def __init__(self, db: Database) -> None:
        self.db = db

    def load_tag_lookup(self, conn: Any) -> dict[str, dict[str, Any]]:
        rows = conn.execute("SELECT id, name FROM tags WHERE id != ?", (UNTAGGED_ID,)).fetchall()
        out: dict[str, dict[str, Any]] = {}
        for r in rows:
            name = str(r["name"] or "").strip()
            out[r["id"]] = {
                "id": r["id"],
                "name": name,
                "is_format_tag": name.casefold() in AUTO_FORMAT_TAG_NAMES_CF,
            }
        return out

    _load_tag_lookup = load_tag_lookup

    def _format_rule(self, row: Any, tag_lookup: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
        src_ids = _parse_source_ids(row["source_tag_ids"])
        tgt_id = str(row["target_tag_id"] or "").strip()
        if not src_ids or not tgt_id or tgt_id not in tag_lookup:
            return None
        if any(sid not in tag_lookup for sid in src_ids):
            return None
        return {
            "id": row["id"],
            "rule_type": row["rule_type"],
            "source_tag_ids": src_ids,
            "source_tag_names": [tag_lookup[sid]["name"] for sid in src_ids],
            "target_tag_id": tgt_id,
            "target_tag_name": tag_lookup[tgt_id]["name"],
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

    _load_tag_lookup = load_tag_lookup

    def create_rule(
        self,
        rule_type: str,
        source_tag_ids: list[str],
        target_tag_id: str,
        *,
        enabled: bool = True,
        apply_to_manual: bool = True,
        apply_to_ai: bool = True,
    ) -> dict[str, Any]:
        rtype = (rule_type or "").strip().lower()
        if rtype not in VALID_RULE_TYPES:
            raise ValueError("不支援的邏輯門類型（僅支援 implies / excludes / mutex）")

        clean_sources = _parse_source_ids(source_tag_ids)
        clean_target = str(target_tag_id or "").strip()
        if not clean_sources:
            raise ValueError("請至少選擇一個條件標籤")
        if len(clean_sources) > 5:
            raise ValueError("單條規則最多支援 5 個條件標籤")
        if not clean_target or clean_target == UNTAGGED_ID:
            raise ValueError("請選擇目標標籤")
        if rtype == "mutex" and len(clean_sources) != 1:
            raise ValueError("「互相排斥」規則請選擇一對標籤（A 與 B）")
        if clean_target in clean_sources:
            raise ValueError("條件與目標不可為同一個標籤")

        now = time.time()
        with self.db.session() as conn:
            tag_lookup = self.load_tag_lookup(conn)
            for sid in clean_sources:
                if sid not in tag_lookup:
                    raise ValueError("找不到指定的條件標籤")
            if clean_target not in tag_lookup:
                raise ValueError("找不到指定的目標標籤")

            if tag_lookup[clean_target]["is_format_tag"]:
                raise ValueError("系統自動格式標籤（影片／GIF）不可設為自動增刪目標，僅可作為條件")
            if rtype == "mutex" and tag_lookup[clean_sources[0]]["is_format_tag"]:
                raise ValueError("系統自動格式標籤不可設為雙向互斥，請改用單向「有 A 就無 B」")

            existing = self.list_rules_with_conn(conn, only_enabled=False)
            src_set = set(clean_sources)
            for ex in existing:
                ex_type = ex["rule_type"]
                ex_src_set = set(ex["source_tag_ids"])
                ex_tgt = ex["target_tag_id"]

                # 重複檢查
                if ex_type == rtype:
                    if rtype == "mutex" and {ex["source_tag_ids"][0], ex_tgt} == {clean_sources[0], clean_target}:
                        raise ValueError("這組標籤的互斥規則已經存在")
                    if ex_src_set == src_set and ex_tgt == clean_target:
                        raise ValueError("相同的邏輯門規則已經存在")

                # 直接矛盾檢查（同對標籤不可同時蘊含又排除／互斥）
                if ex_src_set == src_set and ex_tgt == clean_target:
                    if {ex_type, rtype} & {"implies"} and {ex_type, rtype} & {"excludes", "mutex"}:
                        raise ValueError("與既有規則直接衝突（同一對標籤不能同時設定「必加」與「排除／互斥」）")
                if rtype == "mutex":
                    pair = {clean_sources[0], clean_target}
                    if ex_type == "implies" and len(ex_src_set) == 1 and {next(iter(ex_src_set)), ex_tgt} == pair:
                        raise ValueError("與既有「有 A 就有 B」規則衝突，請先刪除或停用衝突規則")
                if rtype == "implies" and len(src_set) == 1:
                    pair = {clean_sources[0], clean_target}
                    if ex_type == "mutex" and {ex["source_tag_ids"][0], ex_tgt} == pair:
                        raise ValueError("與既有「互斥」規則衝突，請先刪除或停用衝突規則")

            rule_id = f"lr_{secrets.token_hex(5)}"
            conn.execute(
                """
                INSERT INTO tag_logic_rules
                    (id, rule_type, source_tag_ids, target_tag_id, enabled, apply_to_manual, apply_to_ai, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    rule_id,
                    rtype,
                    json.dumps(clean_sources, ensure_ascii=False),
                    clean_target,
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
    ) -> dict[str, Any]:
        updates: dict[str, Any] = {}
        if enabled is not None:
            updates["enabled"] = 1 if enabled else 0
        if apply_to_manual is not None:
            updates["apply_to_manual"] = 1 if apply_to_manual else 0
        if apply_to_ai is not None:
            updates["apply_to_ai"] = 1 if apply_to_ai else 0

        with self.db.session() as conn:
            row = conn.execute("SELECT * FROM tag_logic_rules WHERE id = ?", (rule_id,)).fetchone()
            if not row:
                raise ValueError("找不到指定的邏輯門規則")
            if updates:
                cols = ", ".join(f"{k} = ?" for k in updates)
                conn.execute(f"UPDATE tag_logic_rules SET {cols} WHERE id = ?", (*updates.values(), rule_id))
                row = conn.execute("SELECT * FROM tag_logic_rules WHERE id = ?", (rule_id,)).fetchone()
            tag_lookup = self.load_tag_lookup(conn)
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
        rows = conn.execute("SELECT id, source_tag_ids, target_tag_id FROM tag_logic_rules").fetchall()
        removed = 0
        for r in rows:
            srcs = _parse_source_ids(r["source_tag_ids"])
            if r["target_tag_id"] == tag_id or tag_id in srcs:
                conn.execute("DELETE FROM tag_logic_rules WHERE id = ?", (r["id"],))
                removed += 1
        return removed

    def rewrite_for_merged_tags(self, conn: Any, source_ids: list[str], target_id: str) -> None:
        src_set = set(source_ids)
        rows = conn.execute("SELECT * FROM tag_logic_rules").fetchall()
        seen_sigs: set[tuple[Any, ...]] = set()
        for r in rows:
            orig_srcs = _parse_source_ids(r["source_tag_ids"])
            new_srcs = list(dict.fromkeys(target_id if s in src_set else s for s in orig_srcs))
            new_tgt = target_id if r["target_tag_id"] in src_set else r["target_tag_id"]
            if not new_srcs or new_tgt in new_srcs:
                conn.execute("DELETE FROM tag_logic_rules WHERE id = ?", (r["id"],))
                continue
            rtype = r["rule_type"]
            sig = (
                (rtype, tuple(sorted([new_srcs[0], new_tgt])))
                if rtype == "mutex"
                else (rtype, tuple(sorted(new_srcs)), new_tgt)
            )
            if sig in seen_sigs:
                conn.execute("DELETE FROM tag_logic_rules WHERE id = ?", (r["id"],))
                continue
            seen_sigs.add(sig)
            if new_srcs != orig_srcs or new_tgt != r["target_tag_id"]:
                conn.execute(
                    "UPDATE tag_logic_rules SET source_tag_ids = ?, target_tag_id = ? WHERE id = ?",
                    (json.dumps(new_srcs, ensure_ascii=False), new_tgt, r["id"]),
                )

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
    ) -> dict[str, Any]:
        """計算套用邏輯門後的最終標籤集合（支援多跳連鎖如 A→+B 且 B→-C，防死迴圈）。"""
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

        # 記錄已被排除／互斥移除的標籤，杜絕「A→+B 與 C→-B」來回震盪
        blocked: set[str] = set()
        applied_rules: list[str] = []

        for _ in range(MAX_EVAL_ROUNDS):
            changed = False

            # 階段 1：蘊含補齊（有 A 就有 B）
            for r in active_rules:
                if r["rule_type"] != "implies":
                    continue
                srcs = r["source_tag_ids"]
                tgt = r["target_tag_id"]
                if tgt in working or tgt in blocked:
                    continue
                if not all(s in working for s in srcs):
                    continue
                # 單次手動操作中，若使用者剛顯式移除了 B 且未新加入觸發條件 A，尊重當次移除
                if mode == "manual" and tgt in exp_removed and not any(s in recent for s in srcs):
                    continue
                working.add(tgt)
                recent.add(tgt)
                if mode == "ai":
                    # 推導補出的標籤繼承觸發條件最高信心值
                    src_confs = [conf_map[s] for s in srcs if s in conf_map]
                    if src_confs:
                        conf_map[tgt] = max(src_confs)
                if r["id"] not in applied_rules:
                    applied_rules.append(r["id"])
                changed = True

            # 階段 2：單向排除（有 B 則無 C）
            for r in active_rules:
                if r["rule_type"] != "excludes":
                    continue
                srcs = r["source_tag_ids"]
                tgt = r["target_tag_id"]
                if tgt not in working or tgt in protected:
                    continue
                if not all(s in working for s in srcs):
                    continue
                # AI 階段不可用新 AI 標擠掉使用者既有的手動標
                if mode == "ai" and src_map.get(tgt) == "manual" and not any(src_map.get(s) == "manual" for s in srcs):
                    continue
                working.remove(tgt)
                blocked.add(tgt)
                if r["id"] not in applied_rules:
                    applied_rules.append(r["id"])
                changed = True

            # 階段 3：雙向互斥（A 與 B 二選一）
            for r in active_rules:
                if r["rule_type"] != "mutex":
                    continue
                a = r["source_tag_ids"][0]
                b = r["target_tag_id"]
                if a not in working or b not in working:
                    continue

                loser: str | None = None
                if a in protected and b not in protected:
                    loser = b
                elif b in protected and a not in protected:
                    loser = a
                elif mode == "ai":
                    a_man = src_map.get(a) == "manual"
                    b_man = src_map.get(b) == "manual"
                    if a_man and not b_man:
                        loser = b
                    elif b_man and not a_man:
                        loser = a
                    else:
                        ca = conf_map.get(a, 0.0)
                        cb = conf_map.get(b, 0.0)
                        loser = b if ca >= cb else a
                elif mode == "manual":
                    a_new = a in recent
                    b_new = b in recent
                    if a_new and not b_new:
                        loser = b
                    elif b_new and not a_new:
                        loser = a
                    else:
                        loser = b
                else:
                    # retrofit：人工標優先於 AI 標
                    a_man = src_map.get(a) == "manual"
                    b_man = src_map.get(b) == "manual"
                    if a_man and not b_man:
                        loser = b
                    elif b_man and not a_man:
                        loser = a
                    else:
                        loser = b

                if loser and loser not in protected and loser in working:
                    working.remove(loser)
                    blocked.add(loser)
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

    # ── 全庫預覽與單交易套用（保護 SSD）──────────────────────────────

    def apply_rules_to_library(self, *, dry_run: bool = False) -> dict[str, Any]:
        with self.db.read() as conn:
            tag_lookup = self.load_tag_lookup(conn)
            rules = self.list_rules_with_conn(conn, only_enabled=True)
            if not rules:
                return {
                    "ok": True,
                    "dry_run": dry_run,
                    "affected_media": 0,
                    "total_added": 0,
                    "total_removed": 0,
                    "samples": [],
                }
            protected_ids = {tid for tid, info in tag_lookup.items() if info["is_format_tag"]}
            rows = conn.execute(
                "SELECT media_id, tag_id, source, confidence FROM media_tags"
            ).fetchall()

        by_media: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            by_media.setdefault(r["media_id"], []).append(
                {
                    "tag_id": r["tag_id"],
                    "source": r["source"] or "manual",
                    "confidence": r["confidence"],
                }
            )

        changes: list[tuple[str, list[str], list[str], str]] = []
        total_added = 0
        total_removed = 0
        samples: list[dict[str, Any]] = []

        for mid, entries in by_media.items():
            cur_ids = {e["tag_id"] for e in entries}
            src_map = {e["tag_id"]: e["source"] for e in entries}
            conf_map = {e["tag_id"]: float(e["confidence"]) for e in entries if e["confidence"] is not None}
            ev = self.evaluate_tag_set(
                cur_ids,
                rules=rules,
                mode="retrofit",
                source_map=src_map,
                confidence_map=conf_map,
                protected_ids=protected_ids,
            )
            added = ev["added_ids"]
            removed = ev["removed_ids"]
            if not added and not removed:
                continue
            # 若此圖已有任何手動標籤，補齊的標籤記為 manual；全為 AI 時記為 ai
            add_src = "manual" if any(e["source"] == "manual" for e in entries) else "ai"
            changes.append((mid, added, removed, add_src))
            total_added += len(added)
            total_removed += len(removed)
            if len(samples) < 10:
                samples.append(
                    {
                        "media_id": mid,
                        "added_names": [tag_lookup[t]["name"] for t in added if t in tag_lookup],
                        "removed_names": [tag_lookup[t]["name"] for t in removed if t in tag_lookup],
                    }
                )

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
            "samples": samples,
        }
