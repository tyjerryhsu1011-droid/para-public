from __future__ import annotations

import mimetypes
import re
from pathlib import Path

ALL_ID = "__all__"
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif", ".bmp", ".heic", ".heif"}
VIDEO_EXTS = {".mp4", ".webm", ".mov", ".m4v", ".mkv"}
ALL_MEDIA_EXTS = IMAGE_EXTS | VIDEO_EXTS
AUTO_VIDEO_TAG_NAME = "影片"
AUTO_GIF_TAG_NAME = "GIF"
AUTO_FORMAT_TAG_NAMES = (AUTO_VIDEO_TAG_NAME, AUTO_GIF_TAG_NAME)
AUTO_FORMAT_TAG_NAMES_CF = {n.casefold() for n in AUTO_FORMAT_TAG_NAMES}
AI_SKIP_TAG_NAME = "AI免辨識"
AI_SKIP_TAG_NAMES_CF = {"ai免辨識", "不參與ai辨識", "略過ai", "跳過ai", "免ai"}


def is_ai_skip_tag_name(name: str) -> bool:
    return (name or "").strip().casefold() in AI_SKIP_TAG_NAMES_CF

_WINDOWS_RESERVED_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
_ILLEGAL_WIN_CHARS_RE = re.compile(r'[:*?"<>|/\\\x00-\x1f]')
_RESERVED_TAG_NAMES = {"無標籤", "全部", "未分類"}


def sanitize_tag_name(name: str) -> str:
    cleaned = re.sub(r"\s+", " ", (name or "").strip())
    if not cleaned:
        raise ValueError("標籤名稱不能為空白")
    if len(cleaned) > 60:
        raise ValueError("標籤名稱過長，請縮短至 60 字以內")
    if cleaned in _RESERVED_TAG_NAMES:
        raise ValueError(f"「{cleaned}」為系統保留名稱，請換一個名稱")
    return cleaned


def sanitize_filename(name: str) -> str:
    raw_name = Path(name.replace("\\", "/")).name.strip()
    raw_stem = Path(raw_name).stem
    raw_ext = Path(raw_name).suffix

    clean_stem = _ILLEGAL_WIN_CHARS_RE.sub("_", raw_stem)
    clean_stem = re.sub(r"\s+", " ", clean_stem).strip(" .")
    if not clean_stem:
        clean_stem = "media"
    elif clean_stem.split(".")[0].strip().upper() in _WINDOWS_RESERVED_NAMES:
        clean_stem = f"_{clean_stem}"
    if len(clean_stem) > 160:
        clean_stem = clean_stem[:160].rstrip(" .") or "media"

    clean_ext = ""
    if raw_ext:
        ext_body = _ILLEGAL_WIN_CHARS_RE.sub("", raw_ext.lstrip(".")).strip(" .")
        if ext_body:
            clean_ext = f".{ext_body}"

    return f"{clean_stem}{clean_ext}"


def unique_dest_path(directory: Path, filename: str) -> Path:
    candidate = directory / filename
    if not candidate.exists():
        return candidate
    stem = Path(filename).stem
    suffix = Path(filename).suffix
    index = 1
    while True:
        candidate = directory / f"{stem} ({index}){suffix}"
        if not candidate.exists():
            return candidate
        index += 1


def is_within(child: Path, parent: Path) -> bool:
    try:
        return child.resolve().is_relative_to(parent.resolve())
    except (OSError, ValueError):
        return False


def is_hidden_dir(name: str) -> bool:
    return (
        name.startswith(".")
        or name.startswith("$")
        or name.lower() == "system volume information"
    )


def media_kind(ext: str) -> str | None:
    low = ext.lower()
    if low in IMAGE_EXTS:
        return "image"
    if low in VIDEO_EXTS:
        return "video"
    return None


def is_gif_file(abs_path: Path | None, ext: str) -> bool:
    if (ext or "").lower() == ".gif":
        return True
    if abs_path and abs_path.is_file():
        try:
            with abs_path.open("rb") as f:
                header = f.read(6)
            return header in (b"GIF87a", b"GIF89a")
        except OSError:
            return False
    return False


def detect_auto_format_tag_name(abs_path: Path | None, kind: str, ext: str) -> str | None:
    if kind == "video":
        return AUTO_VIDEO_TAG_NAME
    if is_gif_file(abs_path, ext):
        return AUTO_GIF_TAG_NAME
    return None


def clamp_focal(value: float) -> float:
    return max(0.0, min(100.0, float(value)))


MIME_OVERRIDES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".avif": "image/avif",
    ".bmp": "image/bmp",
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".mkv": "video/x-matroska",
}


def guess_mime(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in MIME_OVERRIDES:
        return MIME_OVERRIDES[ext]
    guessed, _ = mimetypes.guess_type(str(path))
    return guessed or "application/octet-stream"


def safe_unlink(path: Path | None) -> None:
    if not path:
        return
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass
