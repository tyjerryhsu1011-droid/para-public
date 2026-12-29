from __future__ import annotations

from typing import Any, Callable, Iterator

from app.config import ConfigManager
from app.db import Database
from app.infra.media_codec import (
    prepare_media_image_b64,
    prepare_sample_collage_b64,
    prepare_uploaded_image_b64,
)
from app.media import MediaService
from app.services.ai_chat_expand import AIChatAndExpandService
from app.services.ai_classifier import AIClassifierService
from app.services.ai_runtime import OllamaRuntime
from app.services.ai_stream_hub import AIStreamHub
from app.services.wd_rule_engine import WDRuleEngine
from app.services.wd_tagger import WDTaggerService

__all__ = [
    "AITaggerService",
    "prepare_media_image_b64",
    "prepare_sample_collage_b64",
    "prepare_uploaded_image_b64",
]


class AITaggerService:
    """本機無審查 AI 服務 Facade：整合 OllamaRuntime、兩階段分類引擎、視覺對話與文字擴寫。"""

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
        self.classifier = AIClassifierService(
            config, db, media, self.runtime, wd_tagger=self.wd_tagger, wd_engine=self.wd_engine
        )
        self.chat_svc = AIChatAndExpandService(db, media, self.runtime, self.classifier, wd_tagger=self.wd_tagger)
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
    def wd_threshold(self) -> float:
        return self.wd_tagger.threshold

    @property
    def wd_ready(self) -> bool:
        return self.wd_tagger.is_ready()

    @property
    def auto_enabled(self) -> bool:
        return self.classifier.auto_enabled

    @property
    def auto_threshold(self) -> int:
        return self.classifier.auto_threshold

    @property
    def confidence_min(self) -> float:
        return self.classifier.confidence_min

    @property
    def max_tags_per_item(self) -> int:
        return self.classifier.max_tags_per_item

    @property
    def two_stage_enabled(self) -> bool:
        return self.classifier.two_stage_enabled

    @property
    def only_ruled_tags(self) -> bool:
        return self.classifier.only_ruled_tags

    def check_health(self) -> dict[str, Any]:
        return self.runtime.check_health()

    def get_counts(self) -> dict[str, int]:
        return self.classifier.get_counts()

    def get_status(self, include_health: bool = False) -> dict[str, Any]:
        return self.classifier.get_status(include_health=include_health)

    def stop(self) -> None:
        self.classifier.stop()

    def unload_now(self) -> bool:
        return self.runtime.unload_now()

    def cancel_current_job(self) -> bool:
        self.stream_hub.cancel_all_running()
        return self.classifier.cancel_current_job()

    def maybe_schedule_auto_run(self) -> bool:
        return self.classifier.maybe_schedule_auto_run()

    def start_untagged_job(
        self,
        include_scanned: bool = False,
        job_kind: str = "manual_untagged",
        include_reviewed: bool = False,
    ) -> bool:
        return self.classifier.start_untagged_job(
            include_scanned=include_scanned,
            job_kind=job_kind,
            include_reviewed=include_reviewed,
        )

    def start_media_job(self, media_ids: list[str], refresh_caption: bool = False) -> bool:
        return self.classifier.start_media_job(media_ids, refresh_caption=refresh_caption)

    def preview_tagged_rescan(
        self,
        *,
        tag_ids: list[str] | None = None,
        max_existing_tags: int = 0,
        include_reviewed: bool = True,
    ) -> dict[str, int]:
        return self.classifier.preview_tagged_rescan(
            tag_ids=tag_ids,
            max_existing_tags=max_existing_tags,
            include_reviewed=include_reviewed,
        )

    def start_tagged_job(
        self,
        *,
        tag_ids: list[str] | None = None,
        max_existing_tags: int = 0,
        include_reviewed: bool = True,
        refresh_caption: bool = False,
    ) -> bool:
        return self.classifier.start_tagged_job(
            tag_ids=tag_ids,
            max_existing_tags=max_existing_tags,
            include_reviewed=include_reviewed,
            refresh_caption=refresh_caption,
        )

    def start_reclassify_cached_job(self) -> bool:
        return self.classifier.start_reclassify_cached_job()

    def start_learn_profiles_job(self, tag_ids: list[str] | None = None, force: bool = True) -> bool:
        return self.classifier.start_learn_profiles_job(tag_ids=tag_ids, force=force)

    async def tag_single_item_now(self, media_id: str, refresh_caption: bool = False) -> dict[str, Any]:
        return await self.classifier.tag_single_item_now(media_id, refresh_caption=refresh_caption)

    def update_tag_prompt(self, tag_id: str, prompt_text: str) -> dict[str, Any]:
        return self.classifier.update_tag_prompt(tag_id, prompt_text)

    def update_tag_profile_manual(self, tag_id: str, profile_text: str) -> dict[str, Any]:
        return self.classifier.update_tag_profile_manual(tag_id, profile_text)

    def update_tag_samples(
        self,
        tag_id: str,
        pos_media_ids: list[str],
        neg_media_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        return self.classifier.update_tag_samples(tag_id, pos_media_ids, neg_media_ids=neg_media_ids)

    async def draft_tag_rule(
        self,
        tag_id: str,
        media_ids: list[str] | None = None,
        neg_media_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        return await self.classifier.draft_tag_rule(tag_id, media_ids=media_ids, neg_media_ids=neg_media_ids)

    async def dry_run_tag_rule(
        self,
        tag_id: str,
        *,
        rule_include: str = "",
        rule_exclude: str = "",
        rule_notes: str = "",
        limit: int = 5,
    ) -> dict[str, Any]:
        return await self.classifier.dry_run_tag_rule(
            tag_id,
            rule_include=rule_include,
            rule_exclude=rule_exclude,
            rule_notes=rule_notes,
            limit=limit,
        )

    def stream_chat(self, *args: Any, **kwargs: Any) -> Iterator[dict[str, Any]]:
        return self.chat_svc.stream_chat(*args, **kwargs)

    def stream_story_alchemy(self, *args: Any, **kwargs: Any) -> Iterator[dict[str, Any]]:
        return self.chat_svc.stream_story_alchemy(*args, **kwargs)

    def stream_polish_text(self, *args: Any, **kwargs: Any) -> Iterator[dict[str, Any]]:
        return self.chat_svc.stream_polish_text(*args, **kwargs)

    def stream_expand_media(self, *args: Any, **kwargs: Any) -> Iterator[dict[str, Any]]:
        return self.chat_svc.stream_expand_media(*args, **kwargs)

    def list_expansions(self, media_id: str) -> list[dict[str, Any]]:
        return self.chat_svc.list_expansions(media_id)

    def save_expansion(self, media_id: str, mode: str, raw_text: str, keywords: str = "") -> dict[str, Any]:
        return self.chat_svc.save_expansion(media_id, mode, raw_text, keywords=keywords)

    def delete_expansion(self, media_id: str, mode: str) -> bool:
        return self.chat_svc.delete_expansion(media_id, mode)
