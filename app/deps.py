from __future__ import annotations

from typing import Any

from fastapi import Request

from app.config import ConfigManager
from app.security import SecurityManager


def get_config(request: Request) -> ConfigManager:
    return request.app.state.config


def get_security(request: Request) -> SecurityManager:
    return request.app.state.security


def get_media(request: Request) -> Any:
    return request.app.state.media


def get_downloader(request: Request) -> Any:
    return request.app.state.downloader


def get_ai_tagger(request: Request) -> Any:
    return request.app.state.ai_tagger


def require_auth(request: Request) -> dict[str, Any]:
    return request.app.state.security.require_authenticated(request)
