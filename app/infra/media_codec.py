from __future__ import annotations

import base64
import io
import os
import re
import secrets
import subprocess
from pathlib import Path
from typing import Any

from PIL import Image, ImageFilter, ImageOps, ImageStat

try:
    from pillow_heif import register_heif_opener

    register_heif_opener()
except Exception:
    # 未安裝 pillow-heif 時仍可正常處理常見圖檔，僅不支援 .heic/.heif
    pass

from app.config import resolve_ffmpeg_exe
from app.infra.fs_utils import safe_unlink

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")
_VIDEO_RES_RE = re.compile(r",\s*(\d{2,5})x(\d{2,5})(?:\s|,|\[|$)")

THUMB_MAX_WIDTH = 360
THUMB_QUALITY = 72
THUMB_VERSION_TAG = "w360"
COVER_MAX_WIDTH = 1080
VLM_CLASSIFY_MAX_SIDE = 672  # 28 的倍數，對齊常見 ViT 視覺 patch 並降低 prefill 負載
VLM_DETAIL_MAX_SIDE = 896
COLLAGE_MAX_SIDE = 896

# 預覽圖「先霧化再降解析」三檔參數：(目標寬, 霧化半徑, WebP quality, WebP method)
BLUR_PRESETS: dict[str, tuple[int, float, int, int]] = {
    "light": (220, 1.4, 58, 1),
    "medium": (180, 2.2, 55, 1),
    "strong": (160, 3.0, 50, 0),
}


def to_rgb(img: Image.Image) -> Image.Image:
    if img.mode == "RGB":
        return img
    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (18, 18, 22))
        bg.paste(rgba, mask=rgba.split()[-1])
        return bg
    return img.convert("RGB")


def fit_resize(img: Image.Image, max_side: int) -> Image.Image:
    w, h = img.size
    longest = max(w, h)
    if longest <= max_side or longest <= 0:
        return img
    scale = max_side / float(longest)
    return img.resize((max(1, round(w * scale)), max(1, round(h * scale))), Image.Resampling.LANCZOS)


def encode_jpeg_b64(img: Image.Image, quality: int = 84) -> str:
    buf = io.BytesIO()
    to_rgb(img).save(buf, format="JPEG", quality=quality, optimize=True)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def crop_focus_region_pil(
    path: Path,
    focus_x: float,
    focus_y: float,
    *,
    box_ratio: float = 0.48,
) -> Image.Image | None:
    """依使用者點選的百分比座標 (0~100) 裁出局部特寫區域，讓 WD-Eva02 與視覺模型細看該焦點。"""
    try:
        fx = max(0.0, min(100.0, float(focus_x))) / 100.0
        fy = max(0.0, min(100.0, float(focus_y))) / 100.0
        with Image.open(path) as raw:
            im = to_rgb(ImageOps.exif_transpose(raw))
            w, h = im.size
            if w < 32 or h < 32:
                return None
            cw = max(96, int(round(w * box_ratio)))
            ch = max(96, int(round(h * box_ratio)))
            cx = int(round(w * fx))
            cy = int(round(h * fy))
            left = max(0, min(w - cw, cx - cw // 2))
            top = max(0, min(h - ch, cy - ch // 2))
            right = min(w, left + cw)
            bottom = min(h, top + ch)
            return im.crop((left, top, right, bottom)).copy()
    except Exception:
        return None


def prepare_focus_crop_b64(
    path: Path,
    focus_x: float,
    focus_y: float,
    *,
    max_side: int = 672,
) -> str | None:
    cropped = crop_focus_region_pil(path, focus_x, focus_y)
    if cropped is None:
        return None
    return encode_jpeg_b64(fit_resize(cropped, max_side), quality=86)


def probe_image_dimensions(path: Path) -> tuple[int, int] | None:
    try:
        with Image.open(path) as img:
            width, height = img.size
            orient = img.getexif().get(274)
            if orient in (5, 6, 7, 8):
                width, height = height, width
            return int(width), int(height)
    except Exception:
        return None


def save_pil_webp_atomic(img: Image.Image, dest_path: Path, max_width: int, quality: int = 82) -> None:
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        out = img.convert("RGBA")
    elif img.mode != "RGB":
        out = img.convert("RGB")
    else:
        out = img

    if out.width > max_width:
        new_h = max(1, round(out.height * (max_width / out.width)))
        resample = Image.Resampling.BILINEAR if max_width <= THUMB_MAX_WIDTH else Image.Resampling.LANCZOS
        out = out.resize((max_width, new_h), resample)

    tmp_path = dest_path.parent / f".{dest_path.stem}_{secrets.token_hex(4)}.tmp.webp"
    try:
        method = 2 if max_width <= THUMB_MAX_WIDTH else 4
        out.save(tmp_path, format="WEBP", quality=quality, method=method)
        os.replace(tmp_path, dest_path)
    finally:
        safe_unlink(tmp_path)


def render_blur_preview_webp(src_path: Path, level: str = "medium") -> bytes | None:
    """純記憶體衍生「先霧化再降解析」極輕量 WebP（~3-5KB），零 SSD 額外寫入。"""
    target_w, radius, quality, method = BLUR_PRESETS.get(level, BLUR_PRESETS["medium"])
    try:
        with Image.open(src_path) as raw:
            im = to_rgb(ImageOps.exif_transpose(raw))
            w, h = im.size
            if w <= 0 or h <= 0:
                return None
            # 先於約 2x 目標寬度輕量去高頻再降解析，保留構圖色調且徹底壓平細碎雜訊
            mid_w = min(w, target_w * 2)
            if w > mid_w:
                mid_h = max(1, round(h * (mid_w / float(w))))
                im = im.resize((mid_w, mid_h), Image.Resampling.BILINEAR)
            if im.width > target_w:
                im = im.filter(ImageFilter.BoxBlur(radius * 1.15))
                new_h = max(1, round(im.height * (target_w / float(im.width))))
                im = im.resize((target_w, new_h), Image.Resampling.BILINEAR)
            else:
                im = im.filter(ImageFilter.BoxBlur(radius))
            buf = io.BytesIO()
            im.save(buf, format="WEBP", quality=quality, method=method)
            return buf.getvalue()
    except Exception:
        return None


def parse_ffmpeg_video_meta(stderr: str) -> tuple[int | None, int | None, float | None]:
    duration: float | None = None
    dur_match = _DURATION_RE.search(stderr)
    if dur_match:
        hours, mins, secs = dur_match.groups()
        duration = round(int(hours) * 3600 + int(mins) * 60 + float(secs), 2)

    width: int | None = None
    height: int | None = None
    for line in stderr.splitlines():
        if "Video:" in line:
            res_match = _VIDEO_RES_RE.search(line)
            if res_match:
                width = int(res_match.group(1))
                height = int(res_match.group(2))
                break

    return width, height, duration


def probe_video_duration(ffmpeg: str, src_path: Path) -> float | None:
    try:
        proc = subprocess.run(
            [ffmpeg, "-hide_banner", "-i", str(src_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            creationflags=_CREATE_NO_WINDOW,
        )
        _, _, dur = parse_ffmpeg_video_meta(proc.stderr or "")
        return dur
    except Exception:
        return None


def grab_video_frame_pil(
    ffmpeg: str,
    src_path: Path,
    ts: float,
    max_width: int = 448,
) -> tuple[Image.Image | None, int | None, int | None, float | None]:
    """透過 stdout pipe 直接讀入記憶體，完全不落地寫出暫存圖檔，保護 SSD 與 NSFW 隱私。"""
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-ss",
        f"{max(0.0, float(ts)):.3f}",
        "-i",
        str(src_path),
        "-frames:v",
        "1",
        "-vf",
        f"scale='min({max_width},iw)':-2:flags=fast_bilinear",
        "-f",
        "image2pipe",
        "-vcodec",
        "mjpeg",
        "-q:v",
        "3",
        "-",
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            timeout=25,
            creationflags=_CREATE_NO_WINDOW,
        )
        stderr_text = (proc.stderr or b"").decode("utf-8", errors="replace")
        meta_w, meta_h, meta_dur = parse_ffmpeg_video_meta(stderr_text)
        if proc.stdout:
            with Image.open(io.BytesIO(proc.stdout)) as im:
                frame = to_rgb(im).copy()
            fw, fh = frame.size
            if meta_w and meta_h and meta_w != meta_h and fw != fh:
                if (meta_w > meta_h) != (fw > fh):
                    meta_w, meta_h = meta_h, meta_w
            elif not meta_w or not meta_h:
                meta_w, meta_h = fw, fh
            return frame, meta_w, meta_h, meta_dur
        return None, meta_w, meta_h, meta_dur
    except Exception:
        return None, None, None, None


def extract_video_frame_webp(
    src_path: Path,
    dest_webp: Path,
    max_width: int,
    timestamp_sec: float,
    quality: int = 72,
    fallback_zero: bool = True,
) -> tuple[bool, int | None, int | None, float | None]:
    ffmpeg = resolve_ffmpeg_exe()
    if not ffmpeg:
        return False, None, None, None

    ts_candidates = [max(0.0, float(timestamp_sec))]
    if fallback_zero and ts_candidates[0] > 0.0:
        ts_candidates.append(0.0)

    meta_w: int | None = None
    meta_h: int | None = None
    meta_dur: float | None = None

    for ts in ts_candidates:
        frame, pw, ph, pdur = grab_video_frame_pil(ffmpeg, src_path, ts, max_width=max_width)
        if pw and ph:
            meta_w, meta_h = pw, ph
        if pdur is not None:
            meta_dur = pdur
        if frame is not None:
            save_pil_webp_atomic(frame, dest_webp, max_width=max_width, quality=quality)
            return True, meta_w, meta_h, meta_dur

    return False, meta_w, meta_h, meta_dur


def _frame_visual_score(frame: Image.Image) -> tuple[float, float, bytes]:
    """回傳 (亮度均值, 亮度標準差, 16x16 灰階指紋) 以濾除黑畫面與重複靜止幀。"""
    tiny = frame.convert("L").resize((16, 16), Image.Resampling.BILINEAR)
    stat = ImageStat.Stat(tiny)
    mean = float(stat.mean[0]) if stat.mean else 0.0
    std = float(stat.stddev[0]) if stat.stddev else 0.0
    return mean, std, tiny.tobytes()


def _select_distinct_clear_frames(frames: list[Image.Image], limit: int = 4) -> list[Image.Image]:
    if len(frames) <= 1:
        return frames
    scored: list[tuple[Image.Image, float, float, bytes]] = []
    for f in frames:
        mean, std, fp = _frame_visual_score(f)
        scored.append((f, mean, std, fp))

    # 過濾純黑或幾乎純色的轉場幀；若全被過濾則退回保留全部
    non_blank = [s for s in scored if s[1] >= 12.0 and s[2] >= 10.0]
    pool = non_blank if non_blank else scored

    chosen: list[tuple[Image.Image, bytes]] = []
    for item in pool:
        f, _m, _s, fp = item
        is_dup = False
        for _, prev_fp in chosen:
            diff = sum(abs(a - b) for a, b in zip(fp, prev_fp)) / 256.0
            if diff < 7.5:
                is_dup = True
                break
        if not is_dup:
            chosen.append((f, fp))
        if len(chosen) >= limit:
            break

    return [c[0] for c in chosen] if chosen else [pool[0][0]]


def compose_adaptive_grid(frames: list[Image.Image], max_side: int) -> Image.Image:
    """長寬比自適應無黑邊拼圖：直式影格橫排 1xN，橫式影格 2x2，避免細節被黑邊壓糊。"""
    clean = [to_rgb(f) for f in frames if f is not None][:4]
    if not clean:
        raise ValueError("沒有可用的影格")
    if len(clean) == 1:
        return fit_resize(clean[0], max_side)

    avg_ratio = sum(f.width / max(1.0, float(f.height)) for f in clean) / len(clean)
    if avg_ratio < 0.78 and len(clean) <= 4:
        # 直式影片／直式圖：1 排橫列，完整保留直向人物解析度
        cell_w = max(140, max_side // len(clean))
        resized = [
            f.resize((cell_w, max(1, round(f.height * (cell_w / float(f.width))))), Image.Resampling.LANCZOS)
            for f in clean
        ]
        target_h = min(max_side, max(r.height for r in resized))
        canvas = Image.new("RGB", (cell_w * len(resized), target_h), (16, 16, 20))
        for idx, r in enumerate(resized):
            if r.height > target_h:
                r = fit_resize(r, target_h)
            cx = idx * cell_w + (cell_w - r.width) // 2
            cy = (target_h - r.height) // 2
            canvas.paste(r, (cx, cy))
        return fit_resize(canvas, max_side)

    cols = 2
    rows = 1 if len(clean) == 2 else 2
    cell_w = max(160, max_side // cols)
    resized = [
        f.resize((cell_w, max(1, round(f.height * (cell_w / float(f.width))))), Image.Resampling.LANCZOS)
        for f in clean
    ]
    cell_h = min(max(160, max_side // rows), max(r.height for r in resized))
    canvas = Image.new("RGB", (cell_w * cols, cell_h * rows), (16, 16, 20))
    for idx, r in enumerate(resized):
        if r.height > cell_h:
            scale = cell_h / float(r.height)
            r = r.resize((max(1, round(r.width * scale)), cell_h), Image.Resampling.LANCZOS)
        cx = (idx % cols) * cell_w + (cell_w - r.width) // 2
        cy = (idx // cols) * cell_h + (cell_h - r.height) // 2
        canvas.paste(r, (cx, cy))
    return canvas


def prepare_uploaded_image_b64(data_url_or_b64: str, max_side: int = VLM_DETAIL_MAX_SIDE) -> str:
    raw_str = (data_url_or_b64 or "").strip()
    if not raw_str:
        raise ValueError("圖片資料為空")
    if "," in raw_str and raw_str[:64].lower().startswith("data:"):
        raw_str = raw_str.split(",", 1)[1].strip()
    try:
        raw_bytes = base64.b64decode(raw_str, validate=False)
    except Exception as exc:
        raise ValueError("無法解析上傳的圖片編碼") from exc
    if not raw_bytes or len(raw_bytes) > 15 * 1024 * 1024:
        raise ValueError("圖片檔案過大（上限 15MB）或格式無效")
    try:
        with Image.open(io.BytesIO(raw_bytes)) as im:
            transposed = ImageOps.exif_transpose(im)
            return encode_jpeg_b64(fit_resize(to_rgb(transposed), max_side))
    except Exception as exc:
        raise ValueError("無法讀取該圖片格式") from exc


def prepare_media_image_b64(
    abs_path: Path,
    kind: str,
    duration: float | None = None,
    max_side: int = VLM_CLASSIFY_MAX_SIDE,
    single_frame_only: bool = False,
) -> tuple[str | None, bool]:
    """回傳 (jpeg_base64, is_grid_collage)。"""
    if not abs_path.is_file():
        return None, False

    if kind == "image":
        try:
            with Image.open(abs_path) as raw:
                n_frames = int(getattr(raw, "n_frames", 1) or 1)
                if not single_frame_only and abs_path.suffix.lower() == ".gif" and n_frames >= 2:
                    indices = sorted({0, n_frames // 3, (2 * n_frames) // 3, n_frames - 1})
                    picked: list[Image.Image] = []
                    for fi in indices[:4]:
                        try:
                            raw.seek(fi)
                            picked.append(to_rgb(raw.copy()))
                        except Exception:
                            continue
                    picked = _select_distinct_clear_frames(picked, limit=4)
                    if len(picked) >= 2:
                        return encode_jpeg_b64(compose_adaptive_grid(picked, max_side)), True
                transposed = ImageOps.exif_transpose(raw)
                return encode_jpeg_b64(fit_resize(to_rgb(transposed), max_side)), False
        except Exception:
            return None, False

    ffmpeg = resolve_ffmpeg_exe()
    if not ffmpeg:
        return None, False

    dur = float(duration) if duration and duration > 0 else probe_video_duration(ffmpeg, abs_path)
    if single_frame_only:
        ts_list = [dur * 0.4] if (dur and dur >= 1.5) else [0.5]
    elif dur and dur >= 5.0:
        # 避開頭尾 5% 黑幕，抽 5 幀後在記憶體中去黑去重挑最佳 4 幀
        ts_list = [dur * 0.10, dur * 0.28, dur * 0.48, dur * 0.68, dur * 0.85]
    elif dur and dur >= 1.5:
        ts_list = [dur * 0.18, dur * 0.50, dur * 0.82]
    else:
        ts_list = [0.0]

    frames: list[Image.Image] = []
    frame_w = max_side if single_frame_only or len(ts_list) == 1 else max(280, max_side // 2)
    for ts in ts_list:
        im, _, _, _ = grab_video_frame_pil(ffmpeg, abs_path, ts, max_width=frame_w)
        if im is not None:
            frames.append(im)
    if not frames and ts_list != [0.0]:
        fallback, _, _, _ = grab_video_frame_pil(ffmpeg, abs_path, 0.0, max_width=max_side)
        if fallback is not None:
            frames.append(fallback)
    if not frames:
        return None, False

    selected = _select_distinct_clear_frames(frames, limit=4)
    return encode_jpeg_b64(compose_adaptive_grid(selected, max_side)), len(selected) > 1


def prepare_sample_collage_b64(records: list[dict[str, Any]], max_side: int = COLLAGE_MAX_SIDE) -> str | None:
    frames: list[Image.Image] = []
    ffmpeg = resolve_ffmpeg_exe()
    cell_max = max(256, max_side // 2)

    for rec in records[:4]:
        abs_path: Path = rec["abs_path"]
        if not abs_path.is_file():
            continue
        if rec["kind"] == "image":
            try:
                with Image.open(abs_path) as raw:
                    im = fit_resize(to_rgb(ImageOps.exif_transpose(raw)), cell_max)
                    frames.append(im)
            except Exception:
                continue
        elif ffmpeg:
            dur = rec.get("duration")
            ts = (float(dur) * 0.4) if (dur and float(dur) >= 1.5) else 1.0
            im, _, _, _ = grab_video_frame_pil(ffmpeg, abs_path, ts, max_width=cell_max)
            if im is None:
                im, _, _, _ = grab_video_frame_pil(ffmpeg, abs_path, 0.0, max_width=cell_max)
            if im is not None:
                frames.append(im)

    if not frames:
        return None
    return encode_jpeg_b64(compose_adaptive_grid(frames, max_side))
