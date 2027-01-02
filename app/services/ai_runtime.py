from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

import httpx

from app.config import ConfigManager, resolve_project_path

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_SOFT_REPEAT_CHARS = frozenset(" \t\r\n-=_*.…~～")
# Markdown 表格分隔列（| :--- |）、水平線、縮排等結構性字元，避免寬表格誤觸復讀煞車
_STRUCTURAL_MARKUP_CHARS = frozenset(" \t\r\n|-:=+_*~`")


class RepetitionLoopGuard:
    """即時串流復讀偵測與煞車修剪器（O(1) 掃描尾段，零誤殺正常中英文與 JSON）。"""

    def __init__(self, *, window_chars: int = 720) -> None:
        self._window = max(240, int(window_chars))
        self._full_parts: list[str] = []
        self._tail: str = ""
        self.triggered: bool = False
        self.reason: str = ""
        self._matched_unit_len: int = 0
        self._matched_repeats: int = 0

    @property
    def full_text(self) -> str:
        return "".join(self._full_parts)

    def feed(self, chunk: str) -> bool:
        """輸入新收到的文字片段；若偵測到失控連續復讀回傳 True。"""
        if not chunk:
            return False
        self._full_parts.append(chunk)
        self._tail = (self._tail + chunk)[-self._window :]
        hit = self._detect_tail_loop(self._tail)
        if hit is not None:
            unit_len, repeats, reason = hit
            self.triggered = True
            self._matched_unit_len = unit_len
            self._matched_repeats = repeats
            self.reason = reason
            return True
        return False

    @staticmethod
    def _detect_tail_loop(tail: str) -> tuple[int, int, str] | None:
        n = len(tail)
        if n < 12:
            return None

        # 1. 單字元連續洗版（如 啊啊啊啊... / ，，，，... / 換行洗版）
        last_ch = tail[-1]
        run = 1
        while run < n and tail[n - 1 - run] == last_ch:
            run += 1
        single_limit = 80 if last_ch in _SOFT_REPEAT_CHARS else 12
        if run >= single_limit:
            return (1, run, f"single_char_x{run}")

        # 2. 週期性詞組／整句連續復讀（週期 2 ~ 160 字元）
        max_period = min(160, n // 3)
        for period in range(2, max_period + 1):
            if period <= 3:
                need = 7
            elif period <= 10:
                need = 5
            elif period <= 15:
                need = 4
            else:
                need = 3
            if n < period * need:
                continue
            unit = tail[n - period :]
            # 純空白片段已由上方單字元規則處理，避免誤判正常縮排
            if not unit.strip():
                continue
            reps = 1
            pos = n - period
            while pos >= period and tail[pos - period : pos] == unit:
                reps += 1
                pos -= period
            if reps >= need:
                # 寬版 Markdown 表格分隔列（如 8 欄 | :--- |）在正常長度內不算復讀，超過 240 字元才視為失控
                if all(ch in _STRUCTURAL_MARKUP_CHARS for ch in unit) and (period * reps) < 240:
                    continue
                return (period, reps, f"ngram_{period}x{reps}")
        return None

    def clean_text(self) -> str:
        """剝除尾端失控復讀片段，只保留自然結尾（1 份有效內容）。"""
        text = self.full_text
        if not self.triggered or self._matched_unit_len <= 0 or self._matched_repeats <= 1:
            return text
        unit_len = self._matched_unit_len
        if unit_len == 1:
            ch = text[-1]
            # 往前吃掉全部連續重複字元，一般字留 1 個、空白／標點全清
            i = len(text)
            while i > 0 and text[i - 1] == ch:
                i -= 1
            keep = "" if (ch in _SOFT_REPEAT_CHARS or ch in ',，、:："\'{}[]') else ch
            return (text[:i] + keep).rstrip()

        unit = text[-unit_len:]
        pos = len(text)
        while pos >= unit_len and text[pos - unit_len : pos] == unit:
            pos -= unit_len
        # 保留第一份正常內容，剃掉後面所有重複迴圈
        return (text[:pos] + unit).rstrip()


def apply_anti_repeat_options(payload: dict[str, Any], *, strong: bool = False) -> dict[str, Any]:
    """統一補齊 Ollama 防復讀採樣護欄與輸出上限（尊重呼叫端已顯式設定的數值）。"""
    out = dict(payload)
    opts = dict(payload.get("options") or {})
    is_json = "format" in payload and payload["format"] is not None

    if strong:
        opts["repeat_penalty"] = max(float(opts.get("repeat_penalty") or 0.0), 1.18 if is_json else 1.22)
        opts["presence_penalty"] = max(float(opts.get("presence_penalty") or 0.0), 0.35 if is_json else 0.45)
        opts["repeat_last_n"] = max(int(opts.get("repeat_last_n") or 0), 192)
    else:
        opts.setdefault("repeat_penalty", 1.08 if is_json else 1.12)
        opts.setdefault("presence_penalty", 0.12 if is_json else 0.28)
        opts.setdefault("repeat_last_n", 128 if is_json else 160)
    opts.setdefault("min_p", 0.05 if is_json else 0.06)
    if not is_json:
        opts.setdefault("top_p", 1.0)
    opts.setdefault("num_predict", 896 if is_json else 1400)
    out["options"] = opts
    return out


def resolve_ollama_bin(configured: str = "") -> Path | None:
    """依序從設定值、系統 PATH 與常見安裝目錄偵測 Ollama 執行檔。"""
    raw = str(configured or "").strip()
    if raw:
        return Path(raw).expanduser()
    found = shutil.which("ollama")
    if found:
        return Path(found)
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA", "")
        if local_app:
            candidate = Path(local_app) / "Programs" / "Ollama" / "ollama.exe"
            if candidate.is_file():
                return candidate
    else:
        for candidate in (
            Path("/usr/local/bin/ollama"),
            Path("/opt/homebrew/bin/ollama"),
            Path("/Applications/Ollama.app/Contents/Resources/ollama"),
        ):
            if candidate.is_file():
                return candidate
    return None


def resolve_ollama_models_dir(configured: str = "") -> Path | None:
    """依序從設定值、OLLAMA_MODELS 環境變數與使用者預設目錄解析 Ollama 模型資料夾。"""
    raw = str(configured or "").strip()
    if raw:
        return resolve_project_path(raw, ".")
    env_dir = str(os.environ.get("OLLAMA_MODELS") or "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    return Path.home() / ".ollama" / "models"


def is_local_ollama_url(url: str) -> bool:
    try:
        host = (urlsplit(url).hostname or "").strip().lower()
        return host in ("127.0.0.1", "localhost", "::1")
    except Exception:
        return False


def normalize_ai_provider(raw: str | None) -> str:
    val = str(raw or "").strip().lower()
    if val in ("openai_compat", "openai-compatible", "openai"):
        return "openai_compat"
    return "ollama"


def resolve_openai_base_url(configured: str | None) -> str:
    return str(configured or "").strip().rstrip("/")


def resolve_openai_api_key(config: ConfigManager) -> str:
    """優先從 ai_openai_api_key_env 指定的環境變數讀取金鑰，避免金鑰硬編碼進 config.json。"""
    env_name = str(config.get("ai_openai_api_key_env", "") or "").strip()
    if env_name:
        val = str(os.environ.get(env_name) or "").strip()
        if val:
            return val
    return str(config.get("ai_openai_api_key", "") or "").strip()


def convert_messages_to_openai(
    messages: list[dict[str, Any]],
    *,
    allow_images: bool = True,
) -> list[dict[str, Any]]:
    """將 Ollama 訊息格式轉為標準 OpenAI chat/completions 格式（相容純文字與 data URI 圖片）。"""
    out: list[dict[str, Any]] = []
    for msg in messages or []:
        role = str(msg.get("role") or "user").strip().lower()
        content = str(msg.get("content") or "")
        images = msg.get("images") if allow_images else None
        if isinstance(images, list) and images:
            parts: list[dict[str, Any]] = []
            if content:
                parts.append({"type": "text", "text": content})
            for b64 in images:
                raw_b64 = str(b64 or "").strip()
                if not raw_b64:
                    continue
                if raw_b64.startswith("data:image/"):
                    url = raw_b64
                else:
                    url = f"data:image/jpeg;base64,{raw_b64}"
                parts.append({"type": "image_url", "image_url": {"url": url}})
            out.append({"role": role, "content": parts})
        else:
            out.append({"role": role, "content": content})
    return out


class OllamaRuntime:
    """管理本機 Ollama 行程、記憶體環形日誌（平時 0 寫盤保護 SSD）、共享連線池與 GPU 執行鎖。"""

    def __init__(
        self,
        config: ConfigManager,
        chat_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    ) -> None:
        self.config = config
        self.chat_fn = chat_fn
        self.lock = threading.RLock()
        self.cancel_event = threading.Event()
        self._stream_lock = threading.Lock()
        self._active_stream_client: httpx.Client | None = None
        self._ollama_proc: subprocess.Popen[Any] | None = None
        self._log_ring: deque[str] = deque(maxlen=250)
        self._http_client: httpx.Client | None = None
        self._models_cache: dict[tuple[str, bool], tuple[float, list[str]]] = {}

        self.state: dict[str, Any] = {
            "running": False,
            "phase": "idle",
            "job_kind": None,
            "current": 0,
            "total": 0,
            "tagged_count": 0,
            "no_match_count": 0,
            "error_count": 0,
            "current_label": "",
            "last_error": None,
            "last_started_at": None,
            "last_finished_at": None,
            "last_summary": "",
        }

    @property
    def provider(self) -> str:
        return normalize_ai_provider(str(self.config.get("ai_provider", "ollama") or "ollama"))

    @property
    def openai_base_url(self) -> str:
        return resolve_openai_base_url(str(self.config.get("ai_openai_base_url", "") or ""))

    @property
    def openai_model_name(self) -> str:
        return str(self.config.get("ai_openai_model", "") or "").strip()

    @property
    def openai_vision_enabled(self) -> bool:
        return bool(self.config.get("ai_openai_vision", False))

    @property
    def openai_api_key_configured(self) -> bool:
        return bool(resolve_openai_api_key(self.config))

    def openai_headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        key = resolve_openai_api_key(self.config)
        if key:
            headers["Authorization"] = f"Bearer {key}"
        return headers

    @property
    def ollama_url(self) -> str:
        return str(self.config.get("ai_ollama_url", "http://127.0.0.1:11434")).rstrip("/")

    @property
    def model_name(self) -> str:
        if self.provider == "openai_compat":
            return self.openai_model_name
        return str(self.config.get("ai_model", "") or "").strip()

    @property
    def expand_model_name(self) -> str:
        if self.provider == "openai_compat":
            return self.openai_model_name
        return str(self.config.get("ai_expand_model", "") or "").strip()

    def set_state(self, **patch: Any) -> None:
        with self.lock:
            self.state.update(patch)

    def snapshot_state(self) -> dict[str, Any]:
        with self.lock:
            return dict(self.state)

    def register_active_stream(self, client: httpx.Client) -> None:
        with self._stream_lock:
            self._active_stream_client = client

    def unregister_active_stream(self, client: httpx.Client) -> None:
        with self._stream_lock:
            if self._active_stream_client is client:
                self._active_stream_client = None

    def _get_http_client(self) -> httpx.Client:
        with self.lock:
            if self._http_client is None or self._http_client.is_closed:
                self._http_client = httpx.Client(
                    timeout=httpx.Timeout(360.0, connect=10.0),
                    limits=httpx.Limits(max_connections=4, max_keepalive_connections=2),
                )
            return self._http_client

    def _drain_proc_output(self, proc: subprocess.Popen[Any]) -> None:
        stream = proc.stdout
        if not stream:
            return
        try:
            for raw_line in stream:
                line = raw_line.decode("utf-8", errors="replace").rstrip()
                if line:
                    self._log_ring.append(line)
        except Exception:
            pass

    def _dump_ring_on_error(self) -> None:
        """僅在 Ollama 啟動逾時或崩潰時才寫入最近 250 行診斷，平時 0 SSD 寫入。"""
        if not self._log_ring:
            return
        try:
            log_path = self.config.data_dir / "ollama_runtime.log"
            log_path.write_text("\n".join(self._log_ring) + "\n", encoding="utf-8")
        except Exception:
            pass

    @staticmethod
    def is_vision_model(name: str, manifest_path: Path | None = None) -> bool:
        low = name.lower()
        # 純文字寫作／對話微調家族明確標記為非視覺，防止誤設為看圖主模型
        if any(
            k in low
            for k in (
                "cydonia",
                "magnum",
                "big-tiger",
                "rocinante",
                "wayfarer",
                "fallen",
                "eva-qwen",
                "roleplay",
                "dolphin",
            )
        ):
            return False
        if manifest_path and manifest_path.is_file():
            try:
                raw = json.loads(manifest_path.read_text(encoding="utf-8", errors="ignore"))
                for layer in raw.get("layers") or []:
                    if "projector" in str(layer.get("mediaType") or "").lower():
                        return True
            except Exception:
                pass
        return any(
            k in low
            for k in (
                "qwen3.5",
                "qwen3.8",
                "qwen4",
                "qwen2.5vl",
                "qwen2-vl",
                "gemma-4",
                "gemma4",
                "gemma3",
                "llava",
                "vision",
                "minicpm-v",
                "internvl",
                "joycaption",
                "toriigate",
            )
        )

    _is_vision_model = is_vision_model

    def list_installed_models(self, vision_only: bool = False) -> list[str]:
        """免喚醒 Ollama，直接讀取 manifests 與 manifests-v2 列出全部已安裝模型（含 5s 目錄快取）。"""
        if self.provider == "openai_compat":
            m = self.openai_model_name
            if not m:
                return []
            if vision_only and not self.openai_vision_enabled:
                return []
            return [m]
        if self.chat_fn is not None:
            models = [self.model_name] if self.model_name else []
            if not vision_only and self.expand_model_name and self.expand_model_name not in models:
                models.append(self.expand_model_name)
            return models
        models_dir = resolve_ollama_models_dir(str(self.config.get("ai_ollama_models_dir", "") or ""))
        if models_dir is None:
            return []
        models_dir_str = str(models_dir)
        cache_key = (models_dir_str, bool(vision_only))
        now = time.monotonic()
        with self.lock:
            cached = self._models_cache.get(cache_key)
            if cached is not None and (now - cached[0]) < 5.0:
                return list(cached[1])

        # Ollama 0.40+ 透過 ollama create 建立的本地模型寫入 manifests-v2/ollama.com，須一併掃描
        mf_roots = [models_dir / "manifests", models_dir / "manifests-v2"]
        found: list[str] = []
        seen: set[str] = set()
        for mf_root in mf_roots:
            if not mf_root.is_dir():
                continue
            try:
                for mf in mf_root.rglob("*"):
                    if not mf.is_file():
                        continue
                    rel = mf.relative_to(mf_root).parts
                    if len(rel) != 4:
                        continue
                    host, ns, repo, tag = rel
                    if host in ("registry.ollama.ai", "ollama.com"):
                        name = f"{repo}:{tag}" if ns == "library" else f"{ns}/{repo}:{tag}"
                    else:
                        name = f"{host}/{ns}/{repo}:{tag}"
                    if name in seen:
                        continue
                    if vision_only and not self.is_vision_model(name, mf):
                        continue
                    seen.add(name)
                    found.append(name)
            except Exception:
                continue
        found.sort(key=lambda s: s.lower())
        with self.lock:
            # 目錄設定切換時僅保留當前設定路徑快取，避免測試切換暫存目錄累積舊鍵
            self._models_cache = {
                k: v for k, v in self._models_cache.items() if k[0] == models_dir_str and (now - v[0]) < 5.0
            }
            self._models_cache[cache_key] = (now, list(found))
        return found

    def get_backup_download_status(self) -> dict[str, Any] | None:
        # 已停止硬編碼輪詢本機特定下載暫存檔，保留回傳鍵以維持設定頁 API 相容
        return None

    def is_model_installed(self, name: str) -> bool:
        target = (name or "").strip()
        if not target:
            return False
        if self.chat_fn is not None:
            return True
        avail = self.list_installed_models(vision_only=False)
        return any(m == target or m.split(":")[0] == target for m in avail)

    def check_health(self) -> dict[str, Any]:
        if self.provider == "openai_compat":
            base_url = self.openai_base_url
            model = self.openai_model_name
            key_ok = self.openai_api_key_configured
            if self.chat_fn is not None:
                return {
                    "provider": "openai_compat",
                    "endpoint": base_url,
                    "api_key_configured": key_ok,
                    "reachable": True,
                    "ollama_reachable": True,
                    "ollama_version": "openai-compat",
                    "bin_exists": True,
                    "bin_path": "",
                    "model": model,
                    "model_installed": bool(model),
                    "available_models": [model] if model else [],
                    "ollama_url": base_url,
                    "models_dir": "",
                }
            reachable = False
            available: list[str] = []
            if base_url:
                try:
                    with httpx.Client(timeout=3.0) as client:
                        mr = client.get(f"{base_url}/models", headers=self.openai_headers())
                        if mr.status_code == 200:
                            reachable = True
                            data = mr.json().get("data") or []
                            if isinstance(data, list):
                                available = [str(m.get("id", "")) for m in data if isinstance(m, dict) and m.get("id")]
                except Exception:
                    pass
            model_installed = bool(model) and (not available or model in available)
            return {
                "provider": "openai_compat",
                "endpoint": base_url,
                "api_key_configured": key_ok,
                "reachable": reachable,
                "ollama_reachable": reachable,
                "ollama_version": "openai-compat" if reachable else None,
                "bin_exists": bool(base_url),
                "bin_path": "",
                "model": model,
                "model_installed": model_installed,
                "available_models": available or ([model] if model else []),
                "ollama_url": base_url,
                "models_dir": "",
            }

        bin_path = resolve_ollama_bin(str(self.config.get("ai_ollama_bin", "") or ""))
        models_dir_path = resolve_ollama_models_dir(str(self.config.get("ai_ollama_models_dir", "") or ""))
        models_dir = str(models_dir_path) if models_dir_path is not None else ""
        url = self.ollama_url
        model = self.model_name

        if self.chat_fn is not None:
            return {
                "provider": "ollama",
                "endpoint": url,
                "api_key_configured": False,
                "reachable": True,
                "ollama_reachable": True,
                "ollama_version": "mock",
                "bin_exists": True,
                "bin_path": str(bin_path) if bin_path else "",
                "model": model,
                "model_installed": bool(model),
                "available_models": [model] if model else [],
                "ollama_url": url,
                "models_dir": models_dir,
            }

        reachable = False
        version = None
        available = []
        try:
            with httpx.Client(timeout=2.5) as client:
                vr = client.get(f"{url}/api/version")
                if vr.status_code == 200:
                    reachable = True
                    version = vr.json().get("version")
                    tr = client.get(f"{url}/api/tags")
                    if tr.status_code == 200:
                        available = [
                            str(m.get("name", ""))
                            for m in tr.json().get("models", [])
                            if m.get("name")
                        ]
        except Exception:
            pass

        if not available:
            available = self.list_installed_models()
        model_installed = bool(model) and any(m == model or m.split(":")[0] == model for m in available)
        return {
            "provider": "ollama",
            "endpoint": url,
            "api_key_configured": False,
            "reachable": reachable,
            "ollama_reachable": reachable,
            "ollama_version": version,
            "bin_exists": bool(bin_path and bin_path.is_file()),
            "bin_path": str(bin_path) if bin_path else "",
            "model": model,
            "model_installed": model_installed,
            "available_models": available,
            "ollama_url": url,
            "models_dir": models_dir,
        }

    def is_reachable_fast(self) -> bool:
        if self.chat_fn is not None:
            return True
        if self.provider == "openai_compat":
            return bool(self.openai_base_url)
        try:
            r = httpx.get(f"{self.ollama_url}/api/version", timeout=1.5)
            return r.status_code == 200
        except Exception:
            return False

    def ensure_ready(self) -> None:
        if self.chat_fn is not None:
            return
        if self.provider == "openai_compat":
            if not self.openai_base_url:
                raise RuntimeError("尚未設定 ai_openai_base_url，請於設定或 data/config.json 填入 OpenAI-compatible 端點")
            if not self.openai_model_name:
                raise RuntimeError("尚未設定 ai_openai_model，請指定要呼叫的模型名稱")
            return
        url = self.ollama_url
        if self.is_reachable_fast():
            return

        if not bool(self.config.get("ai_auto_start_ollama", False)) or not is_local_ollama_url(url):
            raise RuntimeError(f"無法連線至本機 Ollama（{url}），請確認服務已啟動")

        bin_path = resolve_ollama_bin(str(self.config.get("ai_ollama_bin", "") or ""))
        if bin_path is None or not bin_path.is_file():
            raise RuntimeError("找不到 Ollama 執行檔，請安裝 Ollama 或於設定填入 ai_ollama_bin 路徑")

        models_dir_path = resolve_ollama_models_dir(str(self.config.get("ai_ollama_models_dir", "") or ""))
        if models_dir_path is not None:
            models_dir_path.mkdir(parents=True, exist_ok=True)
        parsed = urlsplit(url)
        host_port = f"{parsed.hostname or '127.0.0.1'}:{parsed.port or 11434}"

        env = os.environ.copy()
        if models_dir_path is not None:
            env["OLLAMA_MODELS"] = str(models_dir_path)
        env["OLLAMA_HOST"] = host_port
        env["OLLAMA_FLASH_ATTENTION"] = "1"
        env["OLLAMA_KV_CACHE_TYPE"] = "q8_0"
        # 預設單模型單並行，避免消費級 GPU VRAM 溢出降速
        env["OLLAMA_MAX_LOADED_MODELS"] = "1"
        env["OLLAMA_NUM_PARALLEL"] = "1"

        with self.lock:
            if self._ollama_proc is None or self._ollama_proc.poll() is not None:
                self._log_ring.clear()
                proc = subprocess.Popen(
                    [str(bin_path), "serve"],
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    creationflags=_CREATE_NO_WINDOW,
                )
                self._ollama_proc = proc
                threading.Thread(target=self._drain_proc_output, args=(proc,), daemon=True).start()

        deadline = time.monotonic() + 25.0
        while time.monotonic() < deadline:
            if self.cancel_event.is_set():
                raise InterruptedError("使用者已取消")
            if self.is_reachable_fast():
                return
            time.sleep(0.4)

        self._dump_ring_on_error()
        raise RuntimeError("啟動本機 Ollama 逾時，請查看 data/ollama_runtime.log")

    def request_cancel(self) -> None:
        """立即立起取消旗標並關閉進行中的 Ollama HTTP 串流連線，讓 GPU 推論當下中止。"""
        self.cancel_event.set()
        with self._stream_lock:
            active = self._active_stream_client
            self._active_stream_client = None
        if active is not None:
            try:
                active.close()
            except Exception:
                pass

    def _chat_openai_compat(self, payload: dict[str, Any], timeout: float = 360.0) -> dict[str, Any]:
        self.ensure_ready()
        opts = payload.get("options") or {}
        req_body: dict[str, Any] = {
            "model": str(payload.get("model") or self.openai_model_name).strip(),
            "messages": convert_messages_to_openai(
                list(payload.get("messages") or []),
                allow_images=self.openai_vision_enabled,
            ),
            "stream": False,
        }
        if opts.get("temperature") is not None:
            req_body["temperature"] = float(opts["temperature"])
        if opts.get("num_predict") is not None:
            req_body["max_tokens"] = int(opts["num_predict"])
        if opts.get("top_p") is not None:
            req_body["top_p"] = float(opts["top_p"])
        if opts.get("presence_penalty") is not None:
            req_body["presence_penalty"] = float(opts["presence_penalty"])

        with httpx.Client(timeout=httpx.Timeout(timeout, connect=10.0)) as client:
            resp = client.post(
                f"{self.openai_base_url}/chat/completions",
                headers=self.openai_headers(),
                json=req_body,
            )
            if resp.status_code != 200:
                raise RuntimeError(f"OpenAI-compatible 回應錯誤 ({resp.status_code})：{resp.text[:300]}")
            data = resp.json()
        choices = data.get("choices") or []
        raw_content = ""
        if choices and isinstance(choices[0], dict):
            raw_content = str((choices[0].get("message") or {}).get("content") or "")
        guard = RepetitionLoopGuard()
        aborted = bool(raw_content and guard.feed(raw_content))
        out: dict[str, Any] = {
            "message": {
                "role": "assistant",
                "content": guard.clean_text() if aborted else raw_content,
                "thinking": "",
            },
            "done": True,
        }
        if aborted:
            out["repetition_aborted"] = True
            out["repetition_reason"] = guard.reason
        return out

    def chat(self, payload: dict[str, Any], timeout: float = 360.0) -> dict[str, Any]:
        if self.cancel_event.is_set():
            raise InterruptedError("使用者已取消")
        if self.chat_fn is None and not str(payload.get("model") or "").strip():
            raise RuntimeError("尚未設定 AI 模型，請先於「AI 中心」選擇模型或設定 OpenAI-compatible 端點")
        if self.chat_fn is None and self.provider == "openai_compat":
            return self._chat_openai_compat(apply_anti_repeat_options(payload), timeout=timeout)
        guarded_payload = apply_anti_repeat_options(payload)
        if self.chat_fn is not None:
            res = self.chat_fn(guarded_payload)
            if self.cancel_event.is_set():
                raise InterruptedError("使用者已取消")
            # 測試環境同樣經過復讀偵測與修剪，確保保護邏輯可驗證
            msg = res.get("message") if isinstance(res, dict) else None
            if isinstance(msg, dict):
                raw_c = str(msg.get("content") or "")
                guard = RepetitionLoopGuard()
                if raw_c and guard.feed(raw_c):
                    out = dict(res)
                    out_msg = dict(msg)
                    out_msg["content"] = guard.clean_text()
                    out["message"] = out_msg
                    out["repetition_aborted"] = True
                    out["repetition_reason"] = guard.reason
                    return out
            return res

        # 改走底層 stream=True 彙整，確保 request_cancel() 或復讀煞車觸發時 Ollama 立刻中止 GPU 推論
        stream_payload = dict(guarded_payload)
        stream_payload["stream"] = True
        stream_client = httpx.Client(
            timeout=httpx.Timeout(timeout, connect=10.0),
            limits=httpx.Limits(max_connections=2, max_keepalive_connections=0),
        )
        with self._stream_lock:
            if self.cancel_event.is_set():
                stream_client.close()
                raise InterruptedError("使用者已取消")
            self._active_stream_client = stream_client

        content_guard = RepetitionLoopGuard()
        thinking_guard = RepetitionLoopGuard()
        last_meta: dict[str, Any] = {}
        loop_aborted = False
        loop_reason = ""
        try:
            with stream_client.stream("POST", f"{self.ollama_url}/api/chat", json=stream_payload) as resp:
                if resp.status_code != 200:
                    err_body = resp.read().decode("utf-8", errors="replace")[:300]
                    raise RuntimeError(f"Ollama 回應錯誤 ({resp.status_code})：{err_body}")
                for line in resp.iter_lines():
                    if self.cancel_event.is_set():
                        raise InterruptedError("使用者已取消")
                    if not line:
                        continue
                    try:
                        chunk = json.loads(line)
                    except Exception:
                        continue
                    if chunk.get("error"):
                        raise RuntimeError(f"Ollama 回應錯誤：{str(chunk.get('error'))[:300]}")
                    msg = chunk.get("message") or {}
                    c = msg.get("content")
                    if c and content_guard.feed(str(c)):
                        loop_aborted = True
                        loop_reason = content_guard.reason
                        break
                    th = msg.get("thinking")
                    if th and thinking_guard.feed(str(th)):
                        loop_aborted = True
                        loop_reason = f"thinking:{thinking_guard.reason}"
                        break
                    if chunk.get("done"):
                        last_meta = chunk
                        break
        except InterruptedError:
            raise
        except Exception as exc:
            if self.cancel_event.is_set():
                raise InterruptedError("使用者已取消") from exc
            raise
        finally:
            with self._stream_lock:
                if self._active_stream_client is stream_client:
                    self._active_stream_client = None
            try:
                stream_client.close()
            except Exception:
                pass

        if self.cancel_event.is_set():
            raise InterruptedError("使用者已取消")
        result: dict[str, Any] = dict(last_meta)
        result["message"] = {
            "role": "assistant",
            "content": content_guard.clean_text(),
            "thinking": thinking_guard.clean_text(),
        }
        if loop_aborted:
            result["repetition_aborted"] = True
            result["repetition_reason"] = loop_reason
        return result

    def unload_model(self, model_name: str | None = None) -> None:
        if self.chat_fn is not None or self.provider == "openai_compat":
            return
        targets = [model_name] if model_name else [self.model_name, self.expand_model_name]
        seen: set[str] = set()
        for m in targets:
            mm = (m or "").strip()
            if not mm or mm in seen:
                continue
            seen.add(mm)
            try:
                with httpx.Client(timeout=15.0) as client:
                    client.post(
                        f"{self.ollama_url}/api/generate",
                        json={"model": mm, "keep_alive": 0},
                    )
            except Exception:
                pass

    def unload_now(self) -> bool:
        with self.lock:
            if self.state["running"]:
                raise RuntimeError("目前有 AI 作業正在執行，請稍候完成或先停止")
        self.unload_model()
        return True

    def stop(self) -> None:
        self.request_cancel()
        self.unload_model()
        with self.lock:
            if self._http_client is not None:
                try:
                    self._http_client.close()
                except Exception:
                    pass
                self._http_client = None
            if self._ollama_proc and self._ollama_proc.poll() is None:
                try:
                    self._ollama_proc.terminate()
                    self._ollama_proc.wait(timeout=5.0)
                except Exception:
                    try:
                        self._ollama_proc.kill()
                    except Exception:
                        pass
            self._ollama_proc = None
