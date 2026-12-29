from __future__ import annotations

import threading
import time

from fastapi import APIRouter, HTTPException, Response
from fastapi.responses import FileResponse, HTMLResponse

from app.config import STATIC_DIR
from app.infra.fs_utils import guess_mime

router = APIRouter(tags=["spa"])

_ver_lock = threading.Lock()
_bundle_lock = threading.Lock()
_ver_cache: tuple[float, str] = (0.0, "1")
_css_bundle_cache: tuple[str, str] = ("", "")


def static_asset_version() -> str:
    global _ver_cache
    now = time.monotonic()
    with _ver_lock:
        if (now - _ver_cache[0]) < 2.0:
            return _ver_cache[1]
    latest = 0
    for sub in ("css", "js"):
        base = STATIC_DIR / sub
        if not base.is_dir():
            continue
        for p in base.rglob("*"):
            if p.is_file():
                try:
                    latest = max(latest, p.stat().st_mtime_ns)
                except OSError:
                    pass
    ver = str(latest or 1)
    with _ver_lock:
        _ver_cache = (time.monotonic(), ver)
    return ver


def _build_css_bundle() -> str:
    """將 css/app.css 與依序排列的 css/modules/*.css 單請求合併輸出，零建置且確保層疊優先序。"""
    global _css_bundle_cache
    ver = static_asset_version()
    with _bundle_lock:
        if _css_bundle_cache[0] == ver and _css_bundle_cache[1]:
            return _css_bundle_cache[1]

        css_dir = STATIC_DIR / "css"
        parts: list[str] = []
        app_css = css_dir / "app.css"
        if app_css.is_file():
            parts.append(app_css.read_text(encoding="utf-8"))
        extra_dir = css_dir / "modules"
        if extra_dir.is_dir():
            for p in sorted(extra_dir.glob("*.css")):
                if p.is_file():
                    parts.append(p.read_text(encoding="utf-8"))
        combined = "\n\n".join(parts)

        _css_bundle_cache = (ver, combined)
        return combined


@router.get("/")
@router.get("/share")
def serve_spa():
    ver = static_asset_version()
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    html = html.replace('href="/css/app.css"', f'href="/css/app.css?v={ver}"')
    html = html.replace('src="/js/app.js"', f'src="/js/app.js?v={ver}"')
    return HTMLResponse(content=html, media_type="text/html; charset=utf-8")


@router.get("/manifest.webmanifest")
def serve_manifest():
    return FileResponse(STATIC_DIR / "manifest.webmanifest", media_type="application/manifest+json")


@router.get("/sw.js")
def serve_sw():
    ver = static_asset_version()
    raw = (STATIC_DIR / "sw.js").read_text(encoding="utf-8")
    return Response(content=f"{raw}\n// rev:{ver}\n", media_type="application/javascript; charset=utf-8")


@router.get("/favicon.ico")
def serve_favicon():
    ico = STATIC_DIR / "icons" / "favicon.ico"
    if ico.exists():
        return FileResponse(ico, media_type="image/x-icon")
    raise HTTPException(status_code=404)


@router.get("/css/{filename:path}")
def serve_css(filename: str):
    if filename == "app.css":
        return Response(content=_build_css_bundle(), media_type="text/css; charset=utf-8")
    target = (STATIC_DIR / "css" / filename).resolve()
    if not target.is_relative_to((STATIC_DIR / "css").resolve()) or not target.is_file():
        raise HTTPException(status_code=404)
    return FileResponse(target, media_type="text/css; charset=utf-8")


@router.get("/js/{filename:path}")
def serve_js(filename: str):
    target = (STATIC_DIR / "js" / filename).resolve()
    if not target.is_relative_to((STATIC_DIR / "js").resolve()) or not target.is_file():
        raise HTTPException(status_code=404)
    return FileResponse(target, media_type="application/javascript; charset=utf-8")


@router.get("/icons/{filename:path}")
def serve_icons(filename: str):
    target = (STATIC_DIR / "icons" / filename).resolve()
    if not target.is_relative_to((STATIC_DIR / "icons").resolve()) or not target.is_file():
        raise HTTPException(status_code=404)
    return FileResponse(target, media_type=guess_mime(target))
