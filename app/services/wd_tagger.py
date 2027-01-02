from __future__ import annotations

import base64
import csv
import importlib.util
import io
import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable

from PIL import Image, ImageOps

from app.config import ConfigManager, DEFAULT_WD_MODEL_DIR, resolve_project_path

# 標註 ONNX 模型閒置超過 3 分鐘自動卸載，釋放 RAM
_WD_IDLE_UNLOAD_SEC = 180.0
_WD_TARGET_SIZE = 448
_CAMIE_TARGET_SIZE = 512
_CAMIE_PAD_COLOR = (124, 116, 104)
_CAMIE_MEAN = (0.485, 0.456, 0.406)
_CAMIE_STD = (0.229, 0.224, 0.225)
_SPEC_CACHE_LOCK = threading.Lock()
_SPEC_CACHE: dict[str, tuple[float, dict[str, Any] | None]] = {}


def _clean_booru_tag_name(raw_name: str, *, strip_rating_prefix: bool = False) -> str:
    s = str(raw_name or "").strip()
    if strip_rating_prefix and s.lower().startswith("rating_"):
        s = s[7:]
    # 保留 Kaomoji，其餘底線轉空白便於規則與大模型閱讀
    return s if (len(s) <= 4 and "_" in s) else s.replace("_", " ")


def _preprocess_pil_for_camie(img: Image.Image, target_size: int = _CAMIE_TARGET_SIZE) -> Any:
    """Camie Tagger v2 ONNX 官方預處理：等比縮放(LANCZOS) → ImageNet 均值灰補邊 → RGB ImageNet 正規化 → NCHW。"""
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
    if w <= 0 or h <= 0:
        w, h = target_size, target_size
    if w >= h:
        new_w = target_size
        new_h = max(1, int(target_size * h / w))
    else:
        new_h = target_size
        new_w = max(1, int(target_size * w / h))

    if (w, h) != (new_w, new_h):
        rgb = rgb.resize((new_w, new_h), Image.Resampling.LANCZOS)

    canvas = Image.new("RGB", (target_size, target_size), _CAMIE_PAD_COLOR)
    canvas.paste(rgb, ((target_size - new_w) // 2, (target_size - new_h) // 2))

    arr = np.asarray(canvas, dtype=np.float32) / 255.0
    mean = np.asarray(_CAMIE_MEAN, dtype=np.float32)
    std = np.asarray(_CAMIE_STD, dtype=np.float32)
    arr = (arr - mean) / std
    # HWC → NCHW (1, 3, H, W)
    arr = np.transpose(arr, (2, 0, 1))
    return np.expand_dims(arr, axis=0).astype(np.float32, copy=False)


def detect_tagger_model_spec(model_dir: Path) -> dict[str, Any] | None:
    """自動識別目錄為 Camie Tagger v2 或 WD-Eva02 v3 模型（附快取避免重複讀取大 JSON）。"""
    try:
        resolved = model_dir.resolve()
    except Exception:
        return None
    if not resolved.is_dir():
        return None

    key = str(resolved)
    camie_meta = resolved / "camie-tagger-v2-metadata.json"
    if not camie_meta.is_file():
        alt_meta = resolved / "metadata.json"
        camie_meta = alt_meta if alt_meta.is_file() else camie_meta
    wd_csv = resolved / "selected_tags.csv"

    sig_mtime = 0.0
    for p in (camie_meta, wd_csv):
        if p.is_file():
            try:
                sig_mtime = max(sig_mtime, p.stat().st_mtime)
            except OSError:
                pass
    with _SPEC_CACHE_LOCK:
        cached = _SPEC_CACHE.get(key)
        if cached is not None and cached[0] == sig_mtime and cached[1] is not None:
            if Path(cached[1]["onnx_path"]).is_file():
                return dict(cached[1])

    spec: dict[str, Any] | None = None
    # 1. Camie Tagger v2 格式：*.onnx + camie-tagger-v2-metadata.json
    if camie_meta.is_file():
        onnx_cand = resolved / "camie-tagger-v2.onnx"
        if not onnx_cand.is_file():
            onnx_cand = resolved / "model.onnx"
        if not onnx_cand.is_file():
            others = sorted(resolved.glob("*.onnx"))
            onnx_cand = others[0] if others else onnx_cand
        if onnx_cand.is_file():
            tag_count = 70527
            img_size = _CAMIE_TARGET_SIZE
            try:
                raw_m = json.loads(camie_meta.read_text(encoding="utf-8"))
                tag_count = int(raw_m.get("dataset_info", {}).get("total_tags") or tag_count)
                img_size = int(raw_m.get("model_info", {}).get("img_size") or img_size)
            except Exception:
                pass
            spec = {
                "id": resolved.name,
                "name": "Camie v2",
                "arch": "camie_v2",
                "dir": key,
                "onnx_path": str(onnx_cand),
                "meta_path": str(camie_meta),
                "tag_count": tag_count,
                "img_size": img_size,
            }

    # 2. SmilingWolf WD v3 格式：model.onnx + selected_tags.csv
    if spec is None and wd_csv.is_file():
        onnx_cand = resolved / "model.onnx"
        if onnx_cand.is_file():
            tag_count = 10861
            try:
                with wd_csv.open("r", encoding="utf-8", errors="ignore") as f:
                    tag_count = max(0, sum(1 for _ in f) - 1)
            except Exception:
                pass
            low_name = resolved.name.lower()
            disp = "WD-Eva02 v3" if "eva02" in low_name else resolved.name
            spec = {
                "id": resolved.name,
                "name": disp,
                "arch": "wd_v3",
                "dir": key,
                "onnx_path": str(onnx_cand),
                "meta_path": str(wd_csv),
                "tag_count": tag_count,
                "img_size": _WD_TARGET_SIZE,
            }

    with _SPEC_CACHE_LOCK:
        _SPEC_CACHE[key] = (sig_mtime, dict(spec) if spec else None)
    return spec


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
    """將 WD/Camie 掃出的 Danbooru 標籤整理成緊湊小抄，供視覺模型與純文字對話參考。"""
    if not isinstance(wd_res, dict):
        return ""
    rating = str(wd_res.get("rating") or "").strip()
    chars = [str(c).strip() for c in (wd_res.get("characters") or []) if str(c).strip()]
    tags = [str(t).strip() for t in (wd_res.get("general_tags") or []) if str(t).strip()][:max_tags]
    if not rating and not chars and not tags:
        return ""
    lines = ["【視覺標註引擎參考（高信心 Danbooru 術語）】"]
    if rating:
        lines.append(f"- 分級參考：{rating}")
    if chars:
        lines.append(f"- 辨識角色：{', '.join(chars)}")
    if tags:
        lines.append(f"- 畫面細節標籤：{', '.join(tags)}")
    return "\n".join(lines)


# 計算標準樣本指紋時略過過於泛用的噪音標籤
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

    min_key = 2 if has_contrast else 3
    can_skip = len(key_tags) >= min_key and len(item_set) >= 6 and len(hits) == 0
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
    """純本地 CPU ONNX 視覺標註引擎（支援 WD v3 / Camie v2；延遲載入、閒置自動釋放）。"""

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
        self._loaded_arch: str = "wd_v3"
        self._tag_names: list[str] = []
        self._rating_idx: Any = []
        self._general_idx: Any = []
        self._char_idx: Any = []
        self._general_name_to_idx: dict[str, int] = {}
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
        return detect_tagger_model_spec(self.model_dir) is not None

    def get_active_engine_info(self) -> dict[str, Any]:
        if self._predict_fn is not None:
            return {
                "id": "mock",
                "name": "WD-Eva02 v3",
                "arch": "wd_v3",
                "dir": str(self.model_dir),
                "tag_count": 10861,
                "img_size": _WD_TARGET_SIZE,
                "ready": True,
            }
        has_deps = importlib.util.find_spec("onnxruntime") is not None and importlib.util.find_spec("numpy") is not None
        spec = detect_tagger_model_spec(self.model_dir) if (self._allow_disk_model and has_deps) else None
        if spec:
            return {
                "id": spec["id"],
                "name": spec["name"],
                "arch": spec["arch"],
                "dir": spec["dir"],
                "tag_count": spec["tag_count"],
                "img_size": spec["img_size"],
                "ready": True,
            }
        return {
            "id": self.model_dir.name,
            "name": self.model_dir.name,
            "arch": "unknown",
            "dir": str(self.model_dir),
            "tag_count": 0,
            "img_size": 0,
            "ready": False,
        }

    def list_available_engines(self) -> list[dict[str, Any]]:
        """掃描 WD 模型父目錄底下所有可用引擎（WD v3 / Camie v2），供設定頁一鍵切換。"""
        if self._predict_fn is not None or not self._allow_disk_model:
            info = self.get_active_engine_info()
            return [{**info, "active": True}] if info["ready"] else []
        if importlib.util.find_spec("onnxruntime") is None or importlib.util.find_spec("numpy") is None:
            return []

        cur_dir = self.model_dir
        try:
            cur_resolved = str(cur_dir.resolve()).lower()
        except Exception:
            cur_resolved = str(cur_dir).lower()

        candidates: list[Path] = [cur_dir]
        parent = cur_dir.parent
        if parent.is_dir():
            try:
                for sub in sorted(parent.iterdir()):
                    if sub.is_dir():
                        candidates.append(sub)
            except OSError:
                pass

        seen: set[str] = set()
        engines: list[dict[str, Any]] = []
        for cand in candidates:
            spec = detect_tagger_model_spec(cand)
            if not spec:
                continue
            key = spec["dir"].lower()
            if key in seen:
                continue
            seen.add(key)
            engines.append(
                {
                    "id": spec["id"],
                    "name": spec["name"],
                    "arch": spec["arch"],
                    "dir": spec["dir"],
                    "tag_count": spec["tag_count"],
                    "img_size": spec["img_size"],
                    "active": key == cur_resolved,
                }
            )
        engines.sort(key=lambda e: (-int(e["tag_count"]), e["name"].lower()))
        return engines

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
        spec = detect_tagger_model_spec(self.model_dir)
        if not spec:
            return False

        dir_key = spec["dir"]
        with self._lock:
            if self._session is not None and self._loaded_dir == dir_key:
                self._last_used_at = time.monotonic()
                return True

            try:
                import numpy as np
                import onnxruntime as ort
            except ImportError:
                return False

            arch = spec["arch"]
            onnx_path = Path(spec["onnx_path"])
            meta_path = Path(spec["meta_path"])
            tag_names: list[str] = []
            rating_idx: list[int] = []
            general_idx: list[int] = []
            char_idx: list[int] = []
            target = int(spec.get("img_size") or (_CAMIE_TARGET_SIZE if arch == "camie_v2" else _WD_TARGET_SIZE))

            if arch == "camie_v2":
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                tm = meta["dataset_info"]["tag_mapping"]
                idx_to_tag: dict[str, str] = tm["idx_to_tag"]
                tag_to_cat: dict[str, str] = tm["tag_to_category"]
                total_tags = int(meta["dataset_info"].get("total_tags") or len(idx_to_tag))
                tag_names = [""] * total_tags
                for idx_s, raw_name in idx_to_tag.items():
                    idx = int(idx_s)
                    if idx < 0 or idx >= total_tags:
                        continue
                    cat = str(tag_to_cat.get(raw_name, "general")).lower()
                    clean = _clean_booru_tag_name(raw_name, strip_rating_prefix=(cat == "rating"))
                    tag_names[idx] = clean
                    if cat == "rating":
                        rating_idx.append(idx)
                    elif cat == "character":
                        char_idx.append(idx)
                    elif cat == "general":
                        general_idx.append(idx)
                target = int(meta.get("model_info", {}).get("img_size") or _CAMIE_TARGET_SIZE)
            else:
                with meta_path.open("r", encoding="utf-8", newline="") as f:
                    reader = csv.DictReader(f)
                    for idx, row in enumerate(reader):
                        clean_name = _clean_booru_tag_name(str(row.get("name") or ""))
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
            if arch == "wd_v3" and len(shape) >= 3 and isinstance(shape[1], int) and shape[1] > 0:
                target = int(shape[1])
            elif arch == "camie_v2" and len(shape) >= 4 and isinstance(shape[2], int) and shape[2] > 0:
                target = int(shape[2])

            self._session = sess
            self._input_name = inp.name
            self._target_size = target
            self._loaded_dir = dir_key
            self._loaded_arch = arch
            self._tag_names = tag_names
            self._rating_idx = np.asarray(rating_idx, dtype=np.int64)
            self._general_idx = np.asarray(general_idx, dtype=np.int64)
            self._char_idx = np.asarray(char_idx, dtype=np.int64)
            self._general_name_to_idx = {
                tag_names[i].casefold(): i for i in general_idx if tag_names[i]
            }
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
        watch_tags: list[str] | set[str] | frozenset[str] | None = None,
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
            import numpy as np

            with self._lock:
                sess = self._session
                if sess is None:
                    return None
                if self._loaded_arch == "camie_v2":
                    arr = _preprocess_pil_for_camie(img, self._target_size)
                    outputs = sess.run(None, {self._input_name: arr})
                    raw_logits = outputs[1][0] if len(outputs) >= 2 else outputs[0][0]
                    probs = 1.0 / (1.0 + np.exp(-np.clip(raw_logits, -40.0, 40.0)))
                    # 不再用 outputs[2] 的 256 候選池硬截斷 general 詞條，保留全詞表評分以救回低信心長尾詞
                    char_th = 0.72
                else:
                    arr = _preprocess_pil_for_wd(img, self._target_size)
                    probs = sess.run(None, {self._input_name: arr})[0][0]
                    char_th = 0.80

                self._last_used_at = time.monotonic()
                self._schedule_idle_unload()

                n_probs = len(probs)
                best_rating = ""
                best_rating_score = -1.0
                r_idx = self._rating_idx
                if len(r_idx) > 0:
                    valid_r = r_idx[r_idx < n_probs]
                    if len(valid_r) > 0:
                        r_scores = probs[valid_r]
                        best_pos = int(np.argmax(r_scores))
                        best_rating_score = float(r_scores[best_pos])
                        best_rating = self._tag_names[int(valid_r[best_pos])]

                chars: list[tuple[str, float]] = []
                c_idx = self._char_idx
                if len(c_idx) > 0:
                    valid_c = c_idx[c_idx < n_probs]
                    if len(valid_c) > 0:
                        c_scores = probs[valid_c]
                        hit_pos = np.where(c_scores >= char_th)[0]
                        for pos in hit_pos:
                            t_idx = int(valid_c[int(pos)])
                            name = self._tag_names[t_idx]
                            if name:
                                chars.append((name, float(c_scores[int(pos)])))
                chars.sort(key=lambda x: x[1], reverse=True)

                gen_th = (
                    max(0.05, min(0.85, float(threshold_override)))
                    if threshold_override is not None
                    else self.threshold
                )
                generals: list[tuple[str, float]] = []
                g_idx = self._general_idx
                if len(g_idx) > 0:
                    valid_g = g_idx[g_idx < n_probs]
                    if len(valid_g) > 0:
                        g_scores = probs[valid_g]
                        hit_pos = np.where(g_scores >= gen_th)[0]
                        for pos in hit_pos:
                            t_idx = int(valid_g[int(pos)])
                            name = self._tag_names[t_idx]
                            if name:
                                generals.append((name, float(g_scores[int(pos)])))
                generals.sort(key=lambda x: x[1], reverse=True)
                top_gen = generals[:max_tags]
                scored_out = [{"tag": g[0], "score": round(g[1], 3)} for g in top_gen]

                # 規則已選用的長尾詞強制保留真實分數，不寫入 general_tags 以免干擾對話提示
                if watch_tags and self._general_name_to_idx:
                    seen_scored = {g[0].casefold() for g in top_gen}
                    extra_watched: list[dict[str, Any]] = []
                    for raw_w in watch_tags:
                        key = str(raw_w or "").strip().casefold()
                        if not key or key.startswith(("char:", "rating:")) or key in seen_scored:
                            continue
                        t_idx = self._general_name_to_idx.get(key)
                        if t_idx is None or t_idx >= n_probs:
                            continue
                        seen_scored.add(key)
                        name = self._tag_names[t_idx]
                        if name:
                            extra_watched.append({"tag": name, "score": round(float(probs[t_idx]), 3)})
                    if extra_watched:
                        scored_out.extend(extra_watched)
                        scored_out.sort(key=lambda item: float(item["score"]), reverse=True)

                return {
                    "engine": self._loaded_arch,
                    "rating": best_rating,
                    "rating_score": round(max(0.0, best_rating_score), 3),
                    "characters": [c[0] for c in chars[:4]],
                    "general_tags": [g[0] for g in top_gen],
                    "scored_tags": scored_out,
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
        watch_tags: list[str] | set[str] | frozenset[str] | None = None,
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
                    watch_tags=watch_tags,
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
