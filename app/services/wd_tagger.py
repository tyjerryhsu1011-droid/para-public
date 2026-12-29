from __future__ import annotations

import base64
import csv
import importlib.util
import io
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable

from PIL import Image, ImageOps

from app.config import ConfigManager, DEFAULT_WD_MODEL_DIR, resolve_project_path

# WD-Eva02-Large-Tagger-v3 閒置超過 3 分鐘自動卸載，釋放約 1.4GB RAM
_WD_IDLE_UNLOAD_SEC = 180.0
_WD_TARGET_SIZE = 448


def _preprocess_pil_for_wd(img: Image.Image, target_size: int = _WD_TARGET_SIZE) -> Any:
    """SmilingWolf WD v3 ONNX 標準預處理：白底去透明 → 正方形等比補白 → 448x448 → BGR float32 [0,255]。"""
    import numpy as np

    im = ImageOps.exif_transpose(img)
    if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
        rgba = im.convert("RGBA")
        bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        bg.alpha_composite(rgba)
        rgb = bg.convert("RGB")
    else:
        rgb = im.convert("RGB")

    w, h = rgb.size
    side = max(w, h, 1)
    if w != h:
        square = Image.new("RGB", (side, side), (255, 255, 255))
        square.paste(rgb, ((side - w) // 2, (side - h) // 2))
        rgb = square

    if rgb.size != (target_size, target_size):
        rgb = rgb.resize((target_size, target_size), Image.Resampling.BICUBIC)

    arr = np.asarray(rgb, dtype=np.float32)
    # WD ONNX 權重訓練輸入為 BGR 順序且保留 [0, 255] 像素範圍
    arr = arr[:, :, ::-1]
    return np.expand_dims(arr, axis=0)


def format_wd_hint_block(wd_res: dict[str, Any] | None, *, max_tags: int = 34) -> str:
    """將 WD-Eva02 掃出的專業 Danbooru 標籤整理成緊湊小抄，供視覺模型與純文字寫手參考。"""
    if not isinstance(wd_res, dict):
        return ""
    rating = str(wd_res.get("rating") or "").strip()
    chars = [str(c).strip() for c in (wd_res.get("characters") or []) if str(c).strip()]
    tags = [str(t).strip() for t in (wd_res.get("general_tags") or []) if str(t).strip()][:max_tags]
    if not rating and not chars and not tags:
        return ""
    lines = ["【WD-Eva02 專精二次元／NSFW 視覺標註參考（高信心 Danbooru 術語）】"]
    if rating:
        lines.append(f"- 尺度分級：{rating}")
    if chars:
        lines.append(f"- 辨識角色：{', '.join(chars)}")
    if tags:
        lines.append(f"- 畫面細節標籤：{', '.join(tags)}")
    return "\n".join(lines)


# 計算標準樣本指紋時略過過於泛用的噪音標籤，避免誤把所有二次元單人圖混在一起
_ANCHOR_NOISE_TAGS = {
    "1girl",
    "solo",
    "highres",
    "absurdres",
    "commentary request",
    "translated",
    "translation request",
    "simple background",
    "white background",
    "looking at viewer",
    "open mouth",
    "blush",
    "breasts",
    "long hair",
}


def compute_wd_anchor(
    pos_tag_lists: list[list[str]],
    neg_tag_lists: list[list[str]] | None = None,
) -> dict[str, Any]:
    """從使用者挑選的正／反標準樣本 WD 標籤中，提煉共同核心特徵指紋與正反例差異詞。"""
    clean_pos = [
        {str(t).strip().casefold() for t in lst if str(t).strip()}
        for lst in (pos_tag_lists or [])
        if lst
    ]
    clean_neg = [
        {str(t).strip().casefold() for t in lst if str(t).strip()}
        for lst in (neg_tag_lists or [])
        if lst
    ]
    n_pos = len(clean_pos)
    n_neg = len(clean_neg)
    if n_pos == 0:
        return {}

    pos_counts: dict[str, int] = {}
    for s in clean_pos:
        for tag in s:
            pos_counts[tag] = pos_counts.get(tag, 0) + 1

    neg_counts: dict[str, int] = {}
    for s in clean_neg:
        for tag in s:
            neg_counts[tag] = neg_counts.get(tag, 0) + 1

    # 出現於 >= 60% 正樣本（或單張樣本全部非噪音詞）的共同核心特徵
    min_pos_hits = 1 if n_pos == 1 else max(2, int((n_pos * 0.6) + 0.999))
    ranked_pos = sorted(
        [(t, c) for t, c in pos_counts.items() if t not in _ANCHOR_NOISE_TAGS and c >= min_pos_hits],
        key=lambda kv: (-kv[1], kv[0]),
    )
    core_tags = [t for t, _ in ranked_pos[:16]]

    contrast_tags: list[str] = []
    neg_tags: list[str] = []
    if n_neg > 0:
        for t, pc in ranked_pos:
            p_rate = pc / n_pos
            n_rate = neg_counts.get(t, 0) / n_neg
            if p_rate - n_rate >= 0.35:
                contrast_tags.append(t)
        contrast_tags = contrast_tags[:12]

        ranked_neg = sorted(
            [
                (t, nc)
                for t, nc in neg_counts.items()
                if t not in _ANCHOR_NOISE_TAGS and (nc / n_neg) >= 0.5 and (pos_counts.get(t, 0) / n_pos) <= 0.2
            ],
            key=lambda kv: (-kv[1], kv[0]),
        )
        neg_tags = [t for t, _ in ranked_neg[:10]]

    return {
        "core_tags": core_tags,
        "contrast_tags": contrast_tags,
        "neg_tags": neg_tags,
        "pos_count": n_pos,
        "neg_count": n_neg,
        "updated_at": time.time(),
    }


def score_tags_against_anchor(item_tags: list[str], anchor: dict[str, Any] | None) -> dict[str, Any]:
    """比對新圖 WD 標籤與該標籤標準樣本指紋，供預篩提速與高吻合極速直貼判定。"""
    if not isinstance(anchor, dict):
        return {"has_anchor": False, "ratio": 0.0, "hits": [], "neg_hits": [], "fast_pass": False, "can_skip": False}

    contrast_tags = [str(t).strip().casefold() for t in (anchor.get("contrast_tags") or []) if str(t).strip()]
    core_tags = [str(t).strip().casefold() for t in (anchor.get("core_tags") or []) if str(t).strip()]
    has_contrast = len(contrast_tags) >= 2
    key_tags = contrast_tags if has_contrast else core_tags
    neg_tags = [str(t).strip().casefold() for t in (anchor.get("neg_tags") or []) if str(t).strip()]
    if not key_tags:
        return {"has_anchor": False, "ratio": 0.0, "hits": [], "neg_hits": [], "fast_pass": False, "can_skip": False}

    item_set = {str(t).strip().casefold() for t in (item_tags or []) if str(t).strip()}
    hits = [t for t in key_tags if t in item_set]
    neg_hits = [t for t in neg_tags if t in item_set]
    denom = min(len(key_tags), 8)
    ratio = len(hits) / float(max(1, denom))

    # 安全預篩：具明確反例差異詞（>=2）或純正例核心詞（>=3）、圖片有足夠 WD 標籤（>=6）且完全 0 命中時直接淘汰加速
    min_key = 2 if has_contrast else 3
    can_skip = len(key_tags) >= min_key and len(item_set) >= 6 and len(hits) == 0
    # 極速直貼：核心詞高吻合（>=75%）且未碰任何反例特徵詞
    fast_pass = len(hits) >= min_key and ratio >= 0.75 and len(neg_hits) == 0
    return {
        "has_anchor": True,
        "ratio": round(ratio, 3),
        "hits": hits,
        "neg_hits": neg_hits,
        "fast_pass": fast_pass,
        "can_skip": can_skip,
    }


class WDTaggerService:
    """純本地 CPU ONNX 二次元／NSFW 專業視覺標註外掛（零 VRAM 衝突、延遲載入、閒置自動釋放）。"""

    def __init__(
        self,
        config: ConfigManager,
        predict_fn: Callable[[Image.Image], dict[str, Any] | None] | None = None,
        allow_disk_model: bool = True,
    ) -> None:
        self.config = config
        self._predict_fn = predict_fn
        self._allow_disk_model = allow_disk_model
        self._lock = threading.RLock()
        self._session: Any = None
        self._input_name: str = ""
        self._target_size: int = _WD_TARGET_SIZE
        self._loaded_dir: str = ""
        self._tag_names: list[str] = []
        self._rating_idx: list[int] = []
        self._general_idx: list[int] = []
        self._char_idx: list[int] = []
        self._last_used_at: float = 0.0
        self._unload_timer: threading.Timer | None = None

    @property
    def enabled(self) -> bool:
        return bool(self.config.get("ai_wd_enabled", True))

    @property
    def model_dir(self) -> Path:
        return resolve_project_path(self.config.get("ai_wd_model_dir"), DEFAULT_WD_MODEL_DIR)

    @property
    def threshold(self) -> float:
        return max(0.15, min(0.85, float(self.config.get("ai_wd_threshold", 0.35))))

    def is_ready(self) -> bool:
        if self._predict_fn is not None:
            return True
        if not self._allow_disk_model:
            return False
        if importlib.util.find_spec("onnxruntime") is None or importlib.util.find_spec("numpy") is None:
            return False
        d = self.model_dir
        return (d / "model.onnx").is_file() and (d / "selected_tags.csv").is_file()

    def _schedule_idle_unload(self) -> None:
        if self._unload_timer is not None:
            self._unload_timer.cancel()
        t = threading.Timer(_WD_IDLE_UNLOAD_SEC, self._maybe_unload_idle)
        t.daemon = True
        t.start()
        self._unload_timer = t

    def _maybe_unload_idle(self) -> None:
        with self._lock:
            if self._session is not None and (time.monotonic() - self._last_used_at) >= (_WD_IDLE_UNLOAD_SEC - 5.0):
                self._session = None
                self._loaded_dir = ""

    def unload(self) -> None:
        with self._lock:
            if self._unload_timer is not None:
                self._unload_timer.cancel()
                self._unload_timer = None
            self._session = None
            self._loaded_dir = ""

    def _ensure_loaded(self) -> bool:
        if self._predict_fn is not None:
            return True
        d = self.model_dir
        onnx_path = d / "model.onnx"
        csv_path = d / "selected_tags.csv"
        if not onnx_path.is_file() or not csv_path.is_file():
            return False

        dir_key = str(d.resolve())
        with self._lock:
            if self._session is not None and self._loaded_dir == dir_key:
                self._last_used_at = time.monotonic()
                return True

            try:
                import onnxruntime as ort
            except ImportError:
                return False

            tag_names: list[str] = []
            rating_idx: list[int] = []
            general_idx: list[int] = []
            char_idx: list[int] = []
            with csv_path.open("r", encoding="utf-8", newline="") as f:
                reader = csv.DictReader(f)
                for idx, row in enumerate(reader):
                    raw_name = str(row.get("name") or "").strip()
                    # 保留 Kaomoji，其餘底線轉空白便於大模型直接理解
                    clean_name = raw_name if (len(raw_name) <= 4 and "_" in raw_name) else raw_name.replace("_", " ")
                    tag_names.append(clean_name)
                    cat = int(row.get("category") or 0)
                    if cat == 9:
                        rating_idx.append(idx)
                    elif cat == 4:
                        char_idx.append(idx)
                    elif cat == 0:
                        general_idx.append(idx)

            opts = ort.SessionOptions()
            opts.intra_op_num_threads = min(8, max(2, (os.cpu_count() or 4) // 2))
            opts.inter_op_num_threads = 1
            opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL

            sess = ort.InferenceSession(str(onnx_path), sess_options=opts, providers=["CPUExecutionProvider"])
            inp = sess.get_inputs()[0]
            shape = inp.shape
            target = int(shape[1]) if len(shape) >= 3 and isinstance(shape[1], int) and shape[1] > 0 else _WD_TARGET_SIZE

            self._session = sess
            self._input_name = inp.name
            self._target_size = target
            self._loaded_dir = dir_key
            self._tag_names = tag_names
            self._rating_idx = rating_idx
            self._general_idx = general_idx
            self._char_idx = char_idx
            self._last_used_at = time.monotonic()
            self._schedule_idle_unload()
            return True

    def analyze_pil(
        self,
        img: Image.Image,
        *,
        max_tags: int = 38,
        threshold_override: float | None = None,
        ignore_enabled_flag: bool = False,
    ) -> dict[str, Any] | None:
        if not ignore_enabled_flag and not self.enabled:
            return None
        if self._predict_fn is not None:
            try:
                return self._predict_fn(img)
            except Exception:
                return None

        try:
            if not self._ensure_loaded():
                return None
            with self._lock:
                sess = self._session
                if sess is None:
                    return None
                arr = _preprocess_pil_for_wd(img, self._target_size)
                probs = sess.run(None, {self._input_name: arr})[0][0]
                self._last_used_at = time.monotonic()
                self._schedule_idle_unload()

                best_rating = ""
                best_rating_score = -1.0
                for idx in self._rating_idx:
                    if idx < len(probs):
                        sc = float(probs[idx])
                        if sc > best_rating_score:
                            best_rating_score = sc
                            best_rating = self._tag_names[idx]

                chars: list[tuple[str, float]] = []
                for idx in self._char_idx:
                    if idx < len(probs):
                        sc = float(probs[idx])
                        if sc >= 0.80:
                            chars.append((self._tag_names[idx], sc))
                chars.sort(key=lambda x: x[1], reverse=True)

                gen_th = (
                    max(0.15, min(0.85, float(threshold_override)))
                    if threshold_override is not None
                    else self.threshold
                )
                generals: list[tuple[str, float]] = []
                for idx in self._general_idx:
                    if idx < len(probs):
                        sc = float(probs[idx])
                        if sc >= gen_th:
                            generals.append((self._tag_names[idx], sc))
                generals.sort(key=lambda x: x[1], reverse=True)
                top_gen = generals[:max_tags]

                return {
                    "rating": best_rating,
                    "rating_score": round(max(0.0, best_rating_score), 3),
                    "characters": [c[0] for c in chars[:4]],
                    "general_tags": [g[0] for g in top_gen],
                    "scored_tags": [{"tag": g[0], "score": round(g[1], 3)} for g in top_gen],
                }
        except Exception:
            return None

    def analyze_path(
        self,
        abs_path: Path,
        kind: str = "image",
        *,
        max_tags: int = 38,
        threshold_override: float | None = None,
        ignore_enabled_flag: bool = False,
    ) -> dict[str, Any] | None:
        if (not ignore_enabled_flag and not self.enabled) or kind != "image":
            return None
        if abs_path.suffix.lower() == ".gif":
            return None
        if not self.is_ready():
            return None
        try:
            with Image.open(abs_path) as im:
                return self.analyze_pil(
                    im,
                    max_tags=max_tags,
                    threshold_override=threshold_override,
                    ignore_enabled_flag=ignore_enabled_flag,
                )
        except Exception:
            return None

    def analyze_base64(self, img_b64: str, *, max_tags: int = 38) -> dict[str, Any] | None:
        if not self.enabled or not img_b64 or not self.is_ready():
            return None
        try:
            raw = img_b64.split(",", 1)[1] if "," in img_b64 else img_b64
            data = base64.b64decode(raw)
            with Image.open(io.BytesIO(data)) as im:
                return self.analyze_pil(im, max_tags=max_tags)
        except Exception:
            return None
