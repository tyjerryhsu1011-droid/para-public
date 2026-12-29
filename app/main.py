from __future__ import annotations

import asyncio
import gzip
import logging
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse

from app.ai_tagger import AITaggerService
from app.config import ConfigManager
from app.db import Database
from app.downloader import DownloadManager
from app.media import MediaService
from app.routers import ai as ai_router
from app.routers import auth as auth_router
from app.routers import downloads as downloads_router
from app.routers import media as media_router
from app.routers import settings as settings_router
from app.routers import spa as spa_router
from app.routers import tags as tags_router
from app.routers import trash as trash_router
from app.security import SecurityManager, apply_no_store_headers

_COMPRESSIBLE_TYPES = (
    "application/json",
    "text/html",
    "text/css",
    "application/javascript",
    "text/javascript",
)
_GZIP_MIN_BYTES = 1024


def create_app(
    config: ConfigManager | None = None,
    db: Database | None = None,
    start_workers: bool = True,
    ai_chat_fn: Any = None,
) -> FastAPI:
    cfg = config or ConfigManager()
    database = db or Database(cfg.data_dir / "para.db")
    security = SecurityManager(cfg, database)
    media = MediaService(cfg, database)
    ai_tagger = AITaggerService(cfg, database, media, chat_fn=ai_chat_fn)

    def _on_download_saved(_saved_ids: list[str], _applied_tags: list[str]) -> None:
        # 下載後由使用者手動刪差分再按「分析」，不再背景自動觸發 WD 或喚醒大模型
        return

    downloader = DownloadManager(cfg, database, media, on_media_saved=_on_download_saved)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        trash_task: asyncio.Task[None] | None = None
        ai_poll_task: asyncio.Task[None] | None = None
        if start_workers:
            media.purge_expired_trash()
            downloader.start()

            _logger = logging.getLogger("para")

            async def _trash_loop() -> None:
                while True:
                    await asyncio.sleep(3600)
                    try:
                        await asyncio.to_thread(media.purge_expired_trash)
                    except Exception as exc:
                        _logger.warning("背景清理過期回收區失敗: %s", exc)

            async def _ai_auto_loop() -> None:
                await asyncio.sleep(30)
                while True:
                    try:
                        await asyncio.to_thread(media.sync_library, False)
                    except Exception as exc:
                        _logger.warning("背景媒體庫同步檢查失敗: %s", exc)
                    await asyncio.sleep(300)

            trash_task = asyncio.create_task(_trash_loop())
            ai_poll_task = asyncio.create_task(_ai_auto_loop())
        try:
            yield
        finally:
            for t in (trash_task, ai_poll_task):
                if t:
                    t.cancel()
                    try:
                        await t
                    except asyncio.CancelledError:
                        pass
            if start_workers:
                downloader.stop()
            ai_tagger.stop()
            media.shutdown()
            if db is None:
                database.close()

    app = FastAPI(title="Para", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.config = cfg
    app.state.db = database
    app.state.security = security
    app.state.media = media
    app.state.downloader = downloader
    app.state.ai_tagger = ai_tagger

    @app.middleware("http")
    async def boundary_headers_and_gzip_middleware(request: Request, call_next):
        try:
            security.enforce_network_boundary(request)
        except HTTPException as exc:
            resp = JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
            apply_no_store_headers(resp)
            return resp

        response = await call_next(request)
        path = request.url.path
        if path.startswith("/api/"):
            apply_no_store_headers(response)
        else:
            response.headers.setdefault("X-Content-Type-Options", "nosniff")
            response.headers.setdefault("X-Frame-Options", "DENY")
            response.headers.setdefault("Referrer-Policy", "no-referrer")
            if (
                path in ("/sw.js", "/manifest.webmanifest", "/", "/share")
                or path.startswith("/js/")
                or path.startswith("/css/")
            ):
                response.headers["Cache-Control"] = "no-cache, must-revalidate"

        # 僅對非串流純文字/JSON 回應做輕量 GZip（嚴格避開 SSE text/event-stream 與二進位圖影）
        accept_enc = request.headers.get("accept-encoding", "")
        ctype = (response.headers.get("content-type") or "").split(";")[0].strip().lower()
        body = getattr(response, "body", None)
        if (
            "gzip" in accept_enc
            and "content-encoding" not in response.headers
            and ctype in _COMPRESSIBLE_TYPES
            and isinstance(body, (bytes, bytearray))
            and len(body) >= _GZIP_MIN_BYTES
        ):
            gz_bytes = gzip.compress(body, compresslevel=5)
            if len(gz_bytes) < len(body):
                headers = dict(response.headers)
                headers["content-encoding"] = "gzip"
                headers["content-length"] = str(len(gz_bytes))
                headers["vary"] = "Accept-Encoding"
                return Response(
                    content=gz_bytes,
                    status_code=response.status_code,
                    headers=headers,
                    media_type=response.media_type,
                )
        return response

    app.include_router(auth_router.router)
    app.include_router(tags_router.router)
    app.include_router(media_router.router)
    app.include_router(downloads_router.router)
    app.include_router(trash_router.router)
    app.include_router(ai_router.router)
    app.include_router(settings_router.router)
    app.include_router(spa_router.router)
    return app


_lazy_app: FastAPI | None = None


def __getattr__(name: str) -> Any:
    """避免 import app.main 時產生啟動副作用，同時維持 uvicorn app.main:app 相容。"""
    global _lazy_app
    if name == "app":
        if _lazy_app is None:
            _lazy_app = create_app()
        return _lazy_app
    raise AttributeError(name)
