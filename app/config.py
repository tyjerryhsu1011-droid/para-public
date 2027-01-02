from __future__ import annotations

import json
import os
import secrets
import shutil
import threading
from pathlib import Path
from typing import Any

PROJECT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = PROJECT_DIR / "data"
DB_PATH = DATA_DIR / "para.db"
CONFIG_PATH = DATA_DIR / "config.json"
COVERS_DIR = DATA_DIR / "covers"
THUMBS_DIR = DATA_DIR / "thumbs"
TRASH_DIR = DATA_DIR / "trash"
COOKIES_PATH = DATA_DIR / "cookies.txt"
STATIC_DIR = Path(__file__).resolve().parent / "static"

DEFAULT_TAILSCALE_ORIGIN = ""
LOCAL_SELF_IPS = {
    "127.0.0.1",
    "::1",
}
DEFAULT_ALLOWED_IPS = [
    "127.0.0.1",
    "::1",
]
DEFAULT_MEDIA_ROOT = "./library"
DEFAULT_WD_MODEL_DIR = "./models/wd-eva02-large-tagger-v3"

DEFAULT_CONFIG: dict[str, Any] = {
    "app_name": "Para",
    "media_root": DEFAULT_MEDIA_ROOT,
    "host": "127.0.0.1",
    "port": 8788,
    "tailscale_origin": DEFAULT_TAILSCALE_ORIGIN,
    "allowed_ips": list(DEFAULT_ALLOWED_IPS),
    "local_self_ips": sorted(LOCAL_SELF_IPS),
    "idle_lock_seconds": 300,
    "trash_retention_days": 7,
    "download_dedup_enabled": True,
    "serving_paused": False,
    "thumb_preview_mode": "blur",
    "thumb_blur_level": "medium",
    "ai_enabled": False,
    "ai_provider": "ollama",
    "ai_auto_threshold": 40,
    "ai_ollama_url": "http://127.0.0.1:11434",
    "ai_ollama_bin": "",
    "ai_ollama_models_dir": "",
    "ai_model": "",
    "ai_expand_model": "",
    "ai_openai_base_url": "",
    "ai_openai_api_key_env": "",
    "ai_openai_model": "",
    "ai_openai_vision": False,
    "ai_wd_enabled": True,
    "ai_wd_fast_pass": False,
    "ai_wd_model_dir": DEFAULT_WD_MODEL_DIR,
    "ai_wd_threshold": 0.35,
    "ai_wd_noise_filter": {
        "hide_characters": False,
        "hide_ratings": False,
        "hide_censor": False,
        "hide_background": False,
        "hide_hair": False,
        "hide_eyes": False,
        "hide_people": False,
        "ignored_tags": [],
    },
    "ai_chat_system_prompt": "",
    "ai_custom_prompts": {},
    "ai_prompt_presets": [],
    "ai_auto_start_ollama": False,
    "ai_two_stage": True,
    "ai_only_ruled_tags": False,
    "ai_max_tags_per_item": 3,
    "ai_confidence_min": 0.75,
}


def resolve_project_path(raw: str | Path | None, default_rel: str) -> Path:
    """將相對路徑以 PROJECT_DIR 為基準解析，確保跨目錄啟動結果一致。"""
    text = str(raw or "").strip()
    if not text:
        text = default_rel
    p = Path(text).expanduser()
    if not p.is_absolute():
        p = PROJECT_DIR / p
    return p.resolve()


class ConfigManager:
    def __init__(
        self,
        config_path: Path = CONFIG_PATH,
        data_dir: Path = DATA_DIR,
        create_dirs: bool = True,
    ) -> None:
        self.config_path = config_path
        self.data_dir = data_dir
        self._create_dirs = bool(create_dirs)
        self._lock = threading.RLock()
        self._data: dict[str, Any] = {}
        if self._create_dirs:
            self.ensure_dirs()
        self.load()

    def ensure_dirs(self) -> None:
        for d in (
            self.data_dir,
            self.data_dir / "covers",
            self.data_dir / "thumbs",
            self.data_dir / "trash",
        ):
            d.mkdir(parents=True, exist_ok=True)

    def load(self) -> dict[str, Any]:
        with self._lock:
            merged = dict(DEFAULT_CONFIG)
            existed = self.config_path.exists()
            if existed:
                try:
                    raw = json.loads(self.config_path.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        merged.update(raw)
                except Exception:
                    pass
            if not merged.get("secret_key"):
                merged["secret_key"] = secrets.token_urlsafe(48)
                self._data = merged
                if self._create_dirs:
                    self.save()
            else:
                self._data = merged
                if not existed and self._create_dirs:
                    self.save()
            if self._create_dirs:
                try:
                    self.media_root.mkdir(parents=True, exist_ok=True)
                except Exception:
                    pass
            return self._data

    def save(self) -> None:
        with self._lock:
            self.config_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.config_path.with_name(f".{self.config_path.name}.{secrets.token_hex(6)}.tmp")
            try:
                tmp.write_text(
                    json.dumps(self._data, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                os.replace(tmp, self.config_path)
            except Exception:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
                raise

    def get(self, key: str, default: Any = None) -> Any:
        with self._lock:
            return self._data.get(key, default)

    def update(self, patch: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            if not patch:
                return self._data
            changed = any(
                k not in self._data or type(self._data[k]) is not type(v) or self._data[k] != v
                for k, v in patch.items()
            )
            if not changed:
                return self._data
            self._data.update(patch)
            self.save()
            return self._data

    @property
    def media_root(self) -> Path:
        with self._lock:
            return resolve_project_path(self._data.get("media_root"), DEFAULT_MEDIA_ROOT)

    @property
    def covers_dir(self) -> Path:
        return self.data_dir / "covers"

    @property
    def thumbs_dir(self) -> Path:
        return self.data_dir / "thumbs"

    @property
    def trash_dir(self) -> Path:
        return self.data_dir / "trash"

    @property
    def cookies_path(self) -> Path:
        return self.data_dir / "cookies.txt"

    @property
    def allowed_ips(self) -> set[str]:
        with self._lock:
            return {str(ip).strip().lower() for ip in self._data.get("allowed_ips", []) if str(ip).strip()}

    @property
    def local_self_ips(self) -> set[str]:
        with self._lock:
            return {str(ip).strip().lower() for ip in self._data.get("local_self_ips", []) if str(ip).strip()}

    @property
    def serving_paused(self) -> bool:
        with self._lock:
            return bool(self._data.get("serving_paused", False))

    def set_serving_paused(self, paused: bool) -> None:
        with self._lock:
            val = bool(paused)
            if self._data.get("serving_paused") is val:
                return
            self._data["serving_paused"] = val
            self.save()


def resolve_ffmpeg_exe() -> str | None:
    """優先使用 imageio-ffmpeg 自動提供的靜態版，其次查詢系統 PATH。"""
    try:
        import imageio_ffmpeg

        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and Path(exe).exists():
            return str(exe)
    except Exception:
        pass
    return shutil.which("ffmpeg")
