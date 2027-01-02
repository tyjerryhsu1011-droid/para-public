from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import ValidationError

from urllib.parse import urlparse

from app.config import DEFAULT_WD_MODEL_DIR, PROJECT_DIR, resolve_ffmpeg_exe, resolve_project_path
from app.deps import get_ai_tagger, get_config, get_media, get_security, require_auth
from app.infra.fs_utils import safe_unlink
from app.schemas.models import CookiesContentBody, SettingsPatchBody
from app.services.ai_prompts import update_custom_prompts
from app.services.ai_runtime import normalize_ai_provider, resolve_ollama_bin, resolve_ollama_models_dir
from app.services.wd_tagger import detect_tagger_model_spec

_ENV_NAME_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")

router = APIRouter(tags=["settings"], dependencies=[Depends(require_auth)])


def _find_android_apk() -> Path | None:
    for candidate in (
        PROJECT_DIR / "android" / "build" / "Para.apk",
        PROJECT_DIR / "dist" / "Para.apk",
    ):
        if candidate.is_file():
            return candidate
    return None


def _clean_path_str(raw: str, label: str) -> str:
    val = raw.strip()
    if any(ch in val for ch in ("\x00", "\n", "\r")):
        raise HTTPException(status_code=400, detail=f"{label} 格式無效")
    if len(val) > 500:
        raise HTTPException(status_code=400, detail=f"{label} 路徑過長")
    return val


def _write_cookies_atomic(target: Path, content: str) -> float:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".cookies.txt.{secrets.token_hex(6)}.tmp")
    try:
        tmp.write_text(content + "\n", encoding="utf-8")
        os.replace(tmp, target)
        return target.stat().st_mtime
    finally:
        safe_unlink(tmp)


@router.get("/api/settings")
def get_settings(request: Request):
    cfg = get_config(request)
    security = get_security(request)
    ai_tagger = get_ai_tagger(request)
    cpath = cfg.cookies_path
    has_cookies = cpath.exists() and cpath.stat().st_size > 0
    apk_path = _find_android_apk()
    ollama_bin = resolve_ollama_bin(str(cfg.get("ai_ollama_bin", "") or ""))
    ollama_models_dir = resolve_ollama_models_dir(str(cfg.get("ai_ollama_models_dir", "") or ""))
    wd_ready = ai_tagger.wd_ready
    ffmpeg_ready = resolve_ffmpeg_exe() is not None
    return {
        "media_root": str(cfg.media_root),
        "idle_lock_seconds": int(cfg.get("idle_lock_seconds", 300)),
        "trash_retention_days": int(cfg.get("trash_retention_days", 7)),
        "allowed_ips": sorted(cfg.allowed_ips),
        "local_self_ips": sorted(cfg.local_self_ips),
        "has_cookies": has_cookies,
        "cookies_updated_at": cpath.stat().st_mtime if has_cookies else None,
        "tailscale_origin": cfg.get("tailscale_origin", ""),
        "ffmpeg_ready": ffmpeg_ready,
        "wd_ready": wd_ready,
        "ollama_ready": bool(ollama_bin and ollama_bin.is_file()),
        "ollama_bin_resolved": str(ollama_bin) if ollama_bin else "",
        "ollama_models_dir_resolved": str(ollama_models_dir) if ollama_models_dir else "",
        "ai_wd_model_dir_resolved": str(ai_tagger.wd_tagger.model_dir),
        "is_local": security.is_local_request(request),
        "has_android_apk": apk_path is not None,
        "thumb_preview_mode": str(cfg.get("thumb_preview_mode", "blur")),
        "thumb_blur_level": str(cfg.get("thumb_blur_level", "medium")),
        "download_dedup_enabled": bool(cfg.get("download_dedup_enabled", True)),
        "ai_enabled": bool(cfg.get("ai_enabled", False)),
        "ai_provider": ai_tagger.runtime.provider,
        "ai_auto_threshold": int(cfg.get("ai_auto_threshold", 40)),
        "ai_model": ai_tagger.model_name,
        "ai_expand_model": ai_tagger.expand_model_name,
        "ai_openai_base_url": ai_tagger.runtime.openai_base_url,
        "ai_openai_api_key_env": str(cfg.get("ai_openai_api_key_env", "") or ""),
        "ai_openai_api_key_configured": ai_tagger.runtime.openai_api_key_configured,
        "ai_openai_model": ai_tagger.runtime.openai_model_name,
        "ai_openai_vision": ai_tagger.runtime.openai_vision_enabled,
        "ai_installed_models": ai_tagger.runtime.list_installed_models(vision_only=True),
        "ai_all_installed_models": ai_tagger.runtime.list_installed_models(vision_only=False),
        "ai_backup_download": ai_tagger.runtime.get_backup_download_status(),
        "ai_wd_enabled": ai_tagger.wd_enabled,
        "ai_wd_fast_pass": bool(cfg.get("ai_wd_fast_pass", False)),
        "ai_wd_model_dir": str(cfg.get("ai_wd_model_dir", "") or ""),
        "ai_wd_threshold": float(cfg.get("ai_wd_threshold", 0.35)),
        "ai_wd_ready": wd_ready,
        "ai_wd_engine": ai_tagger.wd_tagger.get_active_engine_info(),
        "ai_wd_engines": ai_tagger.wd_tagger.list_available_engines(),
        "ai_chat_system_prompt": str(cfg.get("ai_chat_system_prompt", "") or ""),
        "ai_ollama_url": ai_tagger.ollama_url,
        "ai_ollama_bin": str(cfg.get("ai_ollama_bin", "") or ""),
        "ai_ollama_models_dir": str(cfg.get("ai_ollama_models_dir", "") or ""),
        "ai_auto_start_ollama": bool(cfg.get("ai_auto_start_ollama", False)),
        "ai_confidence_min": float(cfg.get("ai_confidence_min", 0.75)),
        "ai_max_tags_per_item": int(cfg.get("ai_max_tags_per_item", 3)),
        "ai_two_stage": bool(cfg.get("ai_two_stage", True)),
        "ai_only_ruled_tags": bool(cfg.get("ai_only_ruled_tags", False)),
    }


@router.get("/api/app/android-apk")
def download_android_apk():
    apk_path = _find_android_apk()
    if apk_path is None:
        raise HTTPException(status_code=404, detail="尚未建立 Para.apk")
    return FileResponse(
        apk_path,
        media_type="application/vnd.android.package-archive",
        filename="Para.apk",
    )


@router.patch("/api/settings")
def patch_settings(body: SettingsPatchBody, request: Request):
    cfg = get_config(request)
    security = get_security(request)
    media = get_media(request)
    patch: dict[str, Any] = {}
    if body.idle_lock_seconds is not None:
        patch["idle_lock_seconds"] = max(30, min(3600, int(body.idle_lock_seconds)))
    if body.media_root is not None:
        if not security.is_local_request(request):
            raise HTTPException(status_code=403, detail="更改媒體根目錄僅限本機操作")
        p = Path(body.media_root.strip())
        if not p.is_absolute():
            raise HTTPException(status_code=400, detail="請輸入完整的絕對路徑（例如 C:\\Media\\Para 或 /path/to/library）")
        p.mkdir(parents=True, exist_ok=True)
        patch["media_root"] = str(p.resolve())
    if body.tailscale_origin is not None:
        if not security.is_local_request(request):
            raise HTTPException(status_code=403, detail="更改遠端 HTTPS 網址僅限本機操作")
        origin = body.tailscale_origin.strip().rstrip("/")
        if origin:
            parsed = urlparse(origin)
            if parsed.scheme != "https" or not parsed.hostname:
                raise HTTPException(status_code=400, detail="Tailscale 網址須為有效的 https:// 網址（例如 https://your-pc.tailnet.ts.net:8443）")
        patch["tailscale_origin"] = origin
    if body.allowed_ips is not None:
        if not security.is_local_request(request):
            raise HTTPException(status_code=403, detail="更改 IP 白名單僅限本機操作")
        cleaned = sorted({ip.strip().lower() for ip in body.allowed_ips if ip.strip()} | {"127.0.0.1", "::1"})
        patch["allowed_ips"] = cleaned
    if body.local_self_ips is not None:
        if not security.is_local_request(request):
            raise HTTPException(status_code=403, detail="更改本機 IP 白名單僅限本機操作")
        cleaned_local = sorted({ip.strip().lower() for ip in body.local_self_ips if ip.strip()} | {"127.0.0.1", "::1"})
        patch["local_self_ips"] = cleaned_local
    if body.thumb_preview_mode is not None:
        m = body.thumb_preview_mode.strip().lower()
        if m not in ("blur", "clear"):
            raise HTTPException(status_code=400, detail="預覽模式僅支援 blur 或 clear")
        patch["thumb_preview_mode"] = m
    if body.thumb_blur_level is not None:
        lv = body.thumb_blur_level.strip().lower()
        if lv not in ("light", "medium", "strong"):
            raise HTTPException(status_code=400, detail="霧化強度僅支援 light / medium / strong")
        patch["thumb_blur_level"] = lv
    if body.download_dedup_enabled is not None:
        patch["download_dedup_enabled"] = bool(body.download_dedup_enabled)
    if body.ai_enabled is not None:
        patch["ai_enabled"] = bool(body.ai_enabled)
    if body.ai_provider is not None:
        if not security.is_local_request(request):
            raise HTTPException(status_code=403, detail="切換 AI 模型後端僅限本機操作")
        raw_prov = body.ai_provider.strip().lower()
        if raw_prov not in ("ollama", "openai_compat", "openai-compatible", "openai"):
            raise HTTPException(status_code=400, detail="ai_provider 僅支援 ollama 或 openai_compat")
        patch["ai_provider"] = normalize_ai_provider(raw_prov)
    if body.ai_openai_base_url is not None:
        if not security.is_local_request(request):
            raise HTTPException(status_code=403, detail="更改 OpenAI-compatible 端點僅限本機操作")
        bu = body.ai_openai_base_url.strip().rstrip("/")
        if bu:
            parsed_bu = urlparse(bu)
            if parsed_bu.scheme not in ("http", "https") or not parsed_bu.hostname:
                raise HTTPException(status_code=400, detail="ai_openai_base_url 須為有效的 http:// 或 https:// 網址")
        patch["ai_openai_base_url"] = bu
    if body.ai_openai_api_key_env is not None:
        if not security.is_local_request(request):
            raise HTTPException(status_code=403, detail="更改 API 金鑰環境變數名稱僅限本機操作")
        ek = body.ai_openai_api_key_env.strip()
        if ek and not _ENV_NAME_RE.match(ek):
            raise HTTPException(status_code=400, detail="ai_openai_api_key_env 須為大寫環境變數名稱（如 OPENAI_API_KEY），勿直接填入密鑰")
        patch["ai_openai_api_key_env"] = ek
    if body.ai_openai_model is not None:
        om = body.ai_openai_model.strip()
        if len(om) > 160:
            raise HTTPException(status_code=400, detail="OpenAI-compatible 模型名稱過長")
        patch["ai_openai_model"] = om
    if body.ai_openai_vision is not None:
        patch["ai_openai_vision"] = bool(body.ai_openai_vision)
    if body.ai_auto_threshold is not None:
        val = int(body.ai_auto_threshold)
        patch["ai_auto_threshold"] = 0 if val <= 0 else max(5, min(200, val))
    if body.ai_model is not None:
        m = body.ai_model.strip()
        if len(m) > 120:
            raise HTTPException(status_code=400, detail="AI 模型名稱無效")
        ai_tagger = get_ai_tagger(request)
        if m != ai_tagger.model_name and not ai_tagger.runtime.state.get("running"):
            ai_tagger.runtime.unload_model()
        patch["ai_model"] = m
    if body.ai_expand_model is not None:
        em = body.ai_expand_model.strip()
        if len(em) > 160:
            raise HTTPException(status_code=400, detail="擴寫模型名稱無效")
        ai_tagger = get_ai_tagger(request)
        if em != ai_tagger.expand_model_name and not ai_tagger.runtime.state.get("running"):
            ai_tagger.runtime.unload_model()
        patch["ai_expand_model"] = em
    if body.ai_wd_enabled is not None:
        patch["ai_wd_enabled"] = bool(body.ai_wd_enabled)
        if not body.ai_wd_enabled:
            get_ai_tagger(request).wd_tagger.unload()
    if body.ai_wd_fast_pass is not None:
        patch["ai_wd_fast_pass"] = bool(body.ai_wd_fast_pass)
    if body.ai_wd_threshold is not None:
        patch["ai_wd_threshold"] = round(max(0.15, min(0.85, float(body.ai_wd_threshold))), 2)
    if body.ai_chat_system_prompt is not None:
        update_custom_prompts(cfg, {"chat": body.ai_chat_system_prompt})
    if body.ai_ollama_url is not None:
        if not security.is_local_request(request):
            raise HTTPException(status_code=403, detail="更改本機 Ollama 位址僅限本機操作")
        u = body.ai_ollama_url.strip().rstrip("/")
        if not (u.startswith("http://") or u.startswith("https://")):
            raise HTTPException(status_code=400, detail="Ollama 位址須為 http:// 或 https://")
        patch["ai_ollama_url"] = u
    if body.ai_ollama_bin is not None:
        if not security.is_local_request(request):
            raise HTTPException(status_code=403, detail="更改 Ollama 執行檔路徑僅限本機操作")
        patch["ai_ollama_bin"] = _clean_path_str(body.ai_ollama_bin, "Ollama 執行檔路徑")
    if body.ai_ollama_models_dir is not None:
        if not security.is_local_request(request):
            raise HTTPException(status_code=403, detail="更改 Ollama 模型資料夾僅限本機操作")
        patch["ai_ollama_models_dir"] = _clean_path_str(body.ai_ollama_models_dir, "Ollama 模型資料夾")
    if body.ai_wd_model_dir is not None:
        if not security.is_local_request(request):
            raise HTTPException(status_code=403, detail="更改 WD 模型資料夾僅限本機操作")
        ai_tagger = get_ai_tagger(request)
        if ai_tagger.wd_engine.get_status().get("running"):
            raise HTTPException(status_code=409, detail="詞條萃取進行中，請先停止後再切換引擎")
        cleaned_wd = _clean_path_str(body.ai_wd_model_dir, "WD 模型資料夾")
        if not cleaned_wd:
            patch["ai_wd_model_dir"] = DEFAULT_WD_MODEL_DIR
        else:
            cand = resolve_project_path(cleaned_wd, DEFAULT_WD_MODEL_DIR)
            spec = detect_tagger_model_spec(cand)
            # 若使用者填的是尚待放置模型的白板預設／自訂路徑，仍允許保存但維持未就緒狀態
            patch["ai_wd_model_dir"] = spec["dir"] if spec else cleaned_wd
        ai_tagger.wd_tagger.unload()
    if body.ai_auto_start_ollama is not None:
        if not security.is_local_request(request):
            raise HTTPException(status_code=403, detail="更改自動啟動設定僅限本機操作")
        patch["ai_auto_start_ollama"] = bool(body.ai_auto_start_ollama)
    if body.ai_confidence_min is not None:
        patch["ai_confidence_min"] = round(max(0.2, min(0.95, float(body.ai_confidence_min))), 2)
    if body.ai_max_tags_per_item is not None:
        patch["ai_max_tags_per_item"] = max(1, min(15, int(body.ai_max_tags_per_item)))
    if body.ai_two_stage is not None:
        patch["ai_two_stage"] = bool(body.ai_two_stage)
    if body.ai_only_ruled_tags is not None:
        patch["ai_only_ruled_tags"] = bool(body.ai_only_ruled_tags)

    if patch:
        cfg.update(patch)
        if "media_root" in patch:
            media.invalidate_sync_cache()
    return {"ok": True}


_MAX_COOKIES_BYTES = 5 * 1024 * 1024


@router.post("/api/settings/cookies")
async def post_settings_cookies(request: Request):
    cfg = get_config(request)
    ctype = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
    raw_text = ""
    if ctype == "multipart/form-data":
        form = await request.form()
        upload = form.get("file")
        if upload is not None and hasattr(upload, "read"):
            try:
                raw_bytes = await upload.read(_MAX_COOKIES_BYTES + 1)
            finally:
                if hasattr(upload, "close"):
                    await upload.close()
            if len(raw_bytes) > _MAX_COOKIES_BYTES:
                raise HTTPException(status_code=400, detail="Cookie 檔案過大")
            raw_text = raw_bytes.decode("utf-8", errors="ignore")
    elif ctype == "application/json" or ctype.endswith("+json"):
        try:
            payload = await request.json()
            parsed = CookiesContentBody.model_validate(payload)
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError, ValidationError) as exc:
            raise HTTPException(status_code=422, detail="Cookie JSON 格式或欄位無效") from exc
        raw_text = parsed.content
    else:
        raise HTTPException(status_code=415, detail="不支援的 Content-Type")

    raw_text = raw_text.strip()
    if not raw_text:
        raise HTTPException(status_code=400, detail="Cookie 內容不可為空")
    updated_at = await asyncio.to_thread(_write_cookies_atomic, cfg.cookies_path, raw_text)
    return {"ok": True, "updated_at": updated_at}


@router.delete("/api/settings/cookies")
def delete_settings_cookies(request: Request):
    cfg = get_config(request)
    if cfg.cookies_path.exists():
        cfg.cookies_path.unlink(missing_ok=True)
    return {"ok": True}
