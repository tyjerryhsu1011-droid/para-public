from __future__ import annotations

from typing import Any, Callable, Iterator

from app.config import ConfigManager
from app.db import Database
from app.infra.media_codec import (
    prepare_media_image_b64,
    prepare_uploaded_image_b64,
)
from app.media import MediaService
from app.services.ai_chat_expand import AIChatAndExpandService
from app.services.ai_prompts import SYSTEM_STORY_ALCHEMY_PROMPT, resolve_prompt
from app.services.ai_runtime import OllamaRuntime
from app.services.ai_stream_hub import AIStreamHub
from app.services.wd_rule_engine import WDRuleEngine
from app.services.wd_tagger import WDTaggerService

__all__ = [
    "AITaggerService",
    "prepare_media_image_b64",
    "prepare_uploaded_image_b64",
]


class AITaggerService:
    """本機 AI 服務 Facade：整合 OllamaRuntime、主頁 AI 互動串流與純 CPU WD/Camie 分類引擎。"""

    def __init__(
        self,
        config: ConfigManager,
        db: Database,
        media: MediaService,
        chat_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    ) -> None:
        self.config = config
        self.db = db
        self.media = media
        self.runtime = OllamaRuntime(config, chat_fn=chat_fn)
        self.wd_tagger = WDTaggerService(config, allow_disk_model=(chat_fn is None))
        self.wd_engine = WDRuleEngine(
            config,
            db,
            media,
            self.wd_tagger,
            logic_svc=getattr(media, "logic_svc", None),
        )
        self.chat_svc = AIChatAndExpandService(config, db, media, self.runtime, wd_tagger=self.wd_tagger)
        self.stream_hub = AIStreamHub(max_jobs=16)

    @property
    def ollama_url(self) -> str:
        return self.runtime.ollama_url

    @property
    def model_name(self) -> str:
        return self.runtime.model_name

    @property
    def expand_model_name(self) -> str:
        return self.runtime.expand_model_name

    @property
    def wd_enabled(self) -> bool:
        return self.wd_tagger.enabled

    @property
    def wd_ready(self) -> bool:
        return self.wd_tagger.is_ready()

    def get_status(self, include_health: bool = False) -> dict[str, Any]:
        snap = self.runtime.snapshot_state()
        out: dict[str, Any] = {
            **snap,
            "provider": self.runtime.provider,
            "openai_base_url": self.runtime.openai_base_url,
            "openai_model": self.runtime.openai_model_name,
            "openai_vision": self.runtime.openai_vision_enabled,
            "openai_api_key_configured": self.runtime.openai_api_key_configured,
            "model": self.model_name,
            "expand_model": self.expand_model_name,
            "installed_models": self.runtime.list_installed_models(vision_only=True),
            "all_installed_models": self.runtime.list_installed_models(vision_only=False),
            "story_default_system_prompt": SYSTEM_STORY_ALCHEMY_PROMPT,
            "story_system_prompt": resolve_prompt(self.config, "story_alchemy"),
            "wd_enabled": self.wd_enabled,
            "wd_ready": self.wd_ready,
            "wd_status": self.wd_engine.get_status(),
        }
        if include_health:
            out["health"] = self.runtime.check_health()
        return out

    def stop(self) -> None:
        self.stream_hub.cancel_all_running()
        self.wd_engine.cancel_extract_job()
        self.wd_tagger.unload()
        self.runtime.stop()

    def cancel_current_job(self) -> bool:
        cancelled_streams = self.stream_hub.cancel_all_running()
        was_running = bool(self.runtime.snapshot_state().get("running"))
        self.runtime.request_cancel()
        return bool(was_running or cancelled_streams > 0)

    def stream_story_alchemy(self, *args: Any, **kwargs: Any) -> Iterator[dict[str, Any]]:
        return self.chat_svc.stream_story_alchemy(*args, **kwargs)
