from __future__ import annotations

import threading
from pathlib import Path
from typing import Any, Callable

from app.config import ConfigManager
from app.db import Database
from app.infra.fs_utils import (
    ALL_ID,
    ALL_MEDIA_EXTS,
    AUTO_FORMAT_TAG_NAMES,
    AUTO_GIF_TAG_NAME,
    AUTO_VIDEO_TAG_NAME,
    IMAGE_EXTS,
    VIDEO_EXTS,
    sanitize_filename,
    sanitize_tag_name,
    unique_dest_path,
)
from app.infra.media_codec import parse_ffmpeg_video_meta as _parse_ffmpeg_video_meta
from app.services.media_collections import MediaCollectionService
from app.services.media_dedup import MediaDedupService
from app.services.media_query import MediaQueryService
from app.services.media_sync import MediaSyncService
from app.services.media_tags import MediaTagService
from app.services.media_thumbs import MediaThumbService
from app.services.media_trash import MediaTrashService
from app.services.tag_logic import TagLogicService

__all__ = [
    "ALL_ID",
    "ALL_MEDIA_EXTS",
    "AUTO_FORMAT_TAG_NAMES",
    "AUTO_GIF_TAG_NAME",
    "AUTO_VIDEO_TAG_NAME",
    "IMAGE_EXTS",
    "VIDEO_EXTS",
    "MediaService",
    "_parse_ffmpeg_video_meta",
    "sanitize_filename",
    "sanitize_tag_name",
    "unique_dest_path",
]


class MediaService:
    """媒體領域 Facade：組合同步、標籤、查詢、縮圖/封面與回收區子服務，維持完整向下相容介面。"""

    def __init__(self, config: ConfigManager, db: Database) -> None:
        self.config = config
        self.db = db
        self._sync_lock = threading.RLock()

        self.sync_svc = MediaSyncService(config, db, self._sync_lock)
        self.logic_svc = TagLogicService(db)
        # 用事件分派槽解耦循環依賴，避免 lambda 引用尚未指派的 self.thumb_svc
        evict_listeners: list[Callable[[str], None]] = []
        prewarm_listeners: list[Callable[[list[str]], None]] = []

        def _dispatch_evict(target_id: str) -> None:
            for fn in evict_listeners:
                fn(target_id)

        def _dispatch_prewarm(media_ids: list[str]) -> None:
            for fn in prewarm_listeners:
                fn(media_ids)

        self.tag_svc = MediaTagService(
            config,
            db,
            sync_fn=self.sync_svc.sync_library,
            evict_cover_cache=_dispatch_evict,
            logic_svc=self.logic_svc,
        )
        self.query_svc = MediaQueryService(
            config,
            db,
            self.tag_svc,
            sync_fn=self.sync_svc.sync_library,
            ingest_fn=self.sync_svc.ingest_single_files,
            prewarm_fn=_dispatch_prewarm,
            logic_svc=self.logic_svc,
        )
        self.collection_svc = MediaCollectionService(
            db,
            self.tag_svc,
            config=config,
            evict_cover_cache=_dispatch_evict,
            flush_views_fn=self.query_svc.flush_pending_views,
        )
        self.thumb_svc = MediaThumbService(
            config,
            db,
            get_media_record=self.query_svc.get_media_record,
            get_tag_dict=self.tag_svc.get_tag_dict,
            get_collection_dict=self.collection_svc.get_collection_dict,
            get_collection_auto_media_id=self.collection_svc.get_auto_cover_media_id,
        )
        evict_listeners.append(self.thumb_svc.mem_cache.evict_id)
        prewarm_listeners.append(self.thumb_svc.schedule_prewarm)

        self.trash_svc = MediaTrashService(
            config,
            db,
            self._sync_lock,
            get_media_record=self.query_svc.get_media_record,
            invalidate_sync=self.sync_svc.invalidate_cache,
            ingest_fn=self.sync_svc.ingest_single_files,
            set_item_tags_fn=self.query_svc.set_item_tags,
            unlink_thumb_fn=self.thumb_svc.unlink_thumb_if_unused,
            evict_mem_cache=self.thumb_svc.mem_cache.evict_id,
            clear_pending_views_fn=self.query_svc.clear_pending_views,
            flush_views_fn=self.query_svc.flush_pending_views,
        )
        self.dedup_svc = MediaDedupService(
            config,
            db,
            self._sync_lock,
            trash_items_fn=self.trash_svc.trash_items_detailed,
        )

    def shutdown(self) -> None:
        try:
            self.query_svc.flush_pending_views()
        finally:
            self.thumb_svc.shutdown()

    # ── Sync ──
    def invalidate_sync_cache(self) -> None:
        self.sync_svc.invalidate_cache()

    def sync_library(self, force: bool = True) -> None:
        self.sync_svc.sync_library(force=force)

    def ingest_single_files(self, rel_paths: list[str]) -> list[str]:
        return self.sync_svc.ingest_single_files(rel_paths)

    # ── Tags ──
    def get_tag_dict(self, conn: Any, tag_id: str) -> dict[str, Any]:
        return self.tag_svc.get_tag_dict(conn, tag_id)

    def _get_tag_dict(self, conn: Any, tag_id: str) -> dict[str, Any]:
        return self.tag_svc.get_tag_dict(conn, tag_id)

    def list_tags(self, force_sync: bool = False) -> dict[str, Any]:
        data = self.tag_svc.list_tags(force_sync=force_sync)
        data["collections"] = self.collection_svc.list_collections()
        return data

    # ── Collections ──
    def list_collections(self) -> list[dict[str, Any]]:
        return self.collection_svc.list_collections()

    def create_collection(
        self,
        name: str,
        tag_ids: list[str],
        exclude_tag_ids: list[str] | None = None,
        match_mode: str = "all",
        sort_mode: str = "hot",
        type_filter: str = "all",
    ) -> dict[str, Any]:
        return self.collection_svc.create_collection(
            name=name,
            tag_ids=tag_ids,
            exclude_tag_ids=exclude_tag_ids,
            match_mode=match_mode,
            sort_mode=sort_mode,
            type_filter=type_filter,
        )

    def update_collection(self, col_id: str, **kwargs: Any) -> dict[str, Any]:
        return self.collection_svc.update_collection(col_id, **kwargs)

    def delete_collection(self, col_id: str) -> dict[str, Any]:
        return self.collection_svc.delete_collection(col_id)

    def create_tag(self, name: str) -> dict[str, Any]:
        return self.tag_svc.create_tag(name)

    def rename_tag(self, tag_id: str, new_name: str) -> dict[str, Any]:
        return self.tag_svc.rename_tag(tag_id, new_name)

    def update_tag(self, tag_id: str, **kwargs: Any) -> dict[str, Any]:
        return self.tag_svc.update_tag(tag_id, **kwargs)

    def reorder_tags(self, orders: list[dict[str, Any]]) -> dict[str, Any]:
        return self.tag_svc.reorder_tags(orders)

    def merge_tags(
        self,
        source_tag_ids: list[str],
        target_tag_id: str,
        append_prompt: bool = False,
    ) -> dict[str, Any]:
        return self.tag_svc.merge_tags(source_tag_ids, target_tag_id, append_prompt=append_prompt)

    def clear_tag_ai_links(self, tag_id: str) -> dict[str, Any]:
        return self.tag_svc.clear_tag_ai_links(tag_id)

    def confirm_tag_ai_links(self, tag_id: str) -> dict[str, Any]:
        return self.tag_svc.confirm_tag_ai_links(tag_id)

    def clear_all_ai_links(self, reset_scanned: bool = True) -> dict[str, Any]:
        return self.tag_svc.clear_all_ai_links(reset_scanned=reset_scanned)

    def clear_prompts_batch(
        self,
        tag_ids: list[str] | None = None,
        clear_all: bool = False,
        clear_profiles: bool = True,
    ) -> dict[str, Any]:
        return self.tag_svc.clear_prompts_batch(tag_ids=tag_ids, clear_all=clear_all, clear_profiles=clear_profiles)

    def delete_tag(self, tag_id: str) -> dict[str, Any]:
        return self.tag_svc.delete_tag(tag_id)

    def resolve_valid_tag_ids(self, tag_ids: list[str] | None) -> tuple[list[str], list[str]]:
        return self.tag_svc.resolve_valid_tag_ids(tag_ids)

    # ── Tag Logic Gates ──
    def list_logic_rules(self, only_enabled: bool = False) -> list[dict[str, Any]]:
        return self.logic_svc.list_rules(only_enabled=only_enabled)

    def create_logic_rule(
        self,
        rule_type: str,
        source_tag_ids: list[str] | None,
        target_tag_id: str | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        return self.logic_svc.create_rule(
            rule_type,
            source_tag_ids,
            target_tag_id,
            **kwargs,
        )

    def preview_logic_rule(self, **kwargs: Any) -> dict[str, Any]:
        return self.logic_svc.preview_rule_draft(**kwargs)

    def update_logic_rule(self, rule_id: str, **kwargs: Any) -> dict[str, Any]:
        return self.logic_svc.update_rule(rule_id, **kwargs)

    def delete_logic_rule(self, rule_id: str) -> dict[str, Any]:
        return self.logic_svc.delete_rule(rule_id)

    def apply_logic_rules(
        self,
        dry_run: bool = False,
        rule_ids: list[str] | None = None,
        preview_limit: int = 36,
    ) -> dict[str, Any]:
        return self.logic_svc.apply_rules_to_library(
            dry_run=dry_run,
            rule_ids=rule_ids,
            preview_limit=preview_limit,
        )

    # ── Query & Tagging ──
    def query_media(self, **kwargs: Any) -> dict[str, Any]:
        return self.query_svc.query_media(**kwargs)

    def get_media_record(self, media_id: str) -> dict[str, Any] | None:
        return self.query_svc.get_media_record(media_id)

    def get_items_by_ids(self, media_ids: list[str]) -> list[dict[str, Any]]:
        return self.query_svc.get_items_by_ids(media_ids)

    def record_media_view(self, media_id: str) -> dict[str, Any]:
        return self.query_svc.record_media_view(media_id)

    def update_media_note(self, media_id: str, note: str) -> dict[str, Any]:
        return self.query_svc.tag_ops.update_media_note(media_id, note)

    def set_item_tags(self, media_id: str, tag_ids: list[str], **kwargs: Any) -> dict[str, Any]:
        return self.query_svc.set_item_tags(media_id, tag_ids, **kwargs)

    def patch_item_tags(self, media_id: str, **kwargs: Any) -> dict[str, Any]:
        return self.query_svc.patch_item_tags(media_id, **kwargs)

    def batch_update_tags(self, media_ids: list[str], *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self.query_svc.batch_update_tags(media_ids, *args, **kwargs)

    def batch_restore_tags(self, items: list[dict[str, Any]]) -> dict[str, Any]:
        return self.query_svc.tag_ops.batch_restore_tags(items)

    def save_uploaded_path(
        self,
        filename: str,
        src_path: Path,
        tag_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        return self.query_svc.save_uploaded_path(filename, src_path, tag_ids=tag_ids)

    def save_uploaded_file(
        self,
        filename: str,
        data: bytes,
        tag_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        return self.query_svc.save_uploaded_file(filename, data, tag_ids=tag_ids)

    # ── Thumbs & Covers ──
    def ensure_thumbnail(self, media_id: str) -> Path | None:
        return self.thumb_svc.ensure_thumbnail(media_id)

    def get_thumbnail_bytes(
        self,
        media_id: str,
        mode: str | None = None,
        blur_level: str | None = None,
    ) -> tuple[bytes, str] | None:
        return self.thumb_svc.get_thumbnail_bytes(media_id, mode=mode, blur_level=blur_level)

    def get_thumbnails_batch_bytes(
        self,
        media_ids: list[str],
        mode: str | None = None,
        blur_level: str | None = None,
    ) -> list[tuple[str, bytes]]:
        return self.thumb_svc.get_thumbnails_batch_bytes(media_ids, mode=mode, blur_level=blur_level)

    def get_tag_cover_path(self, tag_id: str) -> Path | None:
        return self.thumb_svc.get_tag_cover_path(tag_id)

    def get_tag_cover_bytes(
        self,
        tag_id: str,
        mode: str | None = None,
        blur_level: str | None = None,
    ) -> tuple[bytes, str] | None:
        return self.thumb_svc.get_tag_cover_bytes(tag_id, mode=mode, blur_level=blur_level)

    def set_tag_cover_from_media(self, tag_id: str, media_id: str, focal_x: float = 50.0, focal_y: float = 50.0) -> dict[str, Any]:
        return self.thumb_svc.set_tag_cover_from_media(tag_id, media_id, focal_x, focal_y)

    def set_tag_cover_from_video_frame(self, tag_id: str, media_id: str, timestamp_sec: float, focal_x: float = 50.0, focal_y: float = 50.0) -> dict[str, Any]:
        return self.thumb_svc.set_tag_cover_from_video_frame(tag_id, media_id, timestamp_sec, focal_x, focal_y)

    def set_tag_cover_from_upload(self, tag_id: str, data: bytes, focal_x: float = 50.0, focal_y: float = 50.0) -> dict[str, Any]:
        return self.thumb_svc.set_tag_cover_from_upload(tag_id, data, focal_x, focal_y)

    def update_tag_cover_focal(self, tag_id: str, focal_x: float, focal_y: float) -> dict[str, Any]:
        return self.thumb_svc.update_tag_cover_focal(tag_id, focal_x, focal_y)

    def reset_tag_cover(self, tag_id: str) -> dict[str, Any]:
        return self.thumb_svc.reset_tag_cover(tag_id)

    def get_collection_cover_bytes(
        self,
        col_id: str,
        mode: str | None = None,
        blur_level: str | None = None,
    ) -> tuple[bytes, str] | None:
        return self.thumb_svc.get_collection_cover_bytes(col_id, mode=mode, blur_level=blur_level)

    def set_collection_cover_from_media(
        self, col_id: str, media_id: str, focal_x: float = 50.0, focal_y: float = 50.0
    ) -> dict[str, Any]:
        return self.thumb_svc.set_collection_cover_from_media(col_id, media_id, focal_x, focal_y)

    def set_collection_cover_from_video_frame(
        self, col_id: str, media_id: str, timestamp_sec: float, focal_x: float = 50.0, focal_y: float = 50.0
    ) -> dict[str, Any]:
        return self.thumb_svc.set_collection_cover_from_video_frame(col_id, media_id, timestamp_sec, focal_x, focal_y)

    def set_collection_cover_from_upload(
        self, col_id: str, data: bytes, focal_x: float = 50.0, focal_y: float = 50.0
    ) -> dict[str, Any]:
        return self.thumb_svc.set_collection_cover_from_upload(col_id, data, focal_x, focal_y)

    def update_collection_cover_focal(self, col_id: str, focal_x: float, focal_y: float) -> dict[str, Any]:
        return self.thumb_svc.update_collection_cover_focal(col_id, focal_x, focal_y)

    def reset_collection_cover(self, col_id: str) -> dict[str, Any]:
        return self.thumb_svc.reset_collection_cover(col_id)

    # ── Trash ──
    def trash_items(self, media_ids: list[str]) -> int:
        return self.trash_svc.trash_items(media_ids)

    def trash_items_detailed(self, media_ids: list[str]) -> tuple[int, list[str]]:
        return self.trash_svc.trash_items_detailed(media_ids)

    def purge_expired_trash(self) -> int:
        return self.trash_svc.purge_expired_trash()

    def list_trash(self) -> list[dict[str, Any]]:
        return self.trash_svc.list_trash()

    def get_trash_thumb_path(self, trash_id: str) -> Path | None:
        return self.trash_svc.get_trash_thumb_path(trash_id)

    def restore_trash(self, trash_ids: list[str]) -> int:
        return self.trash_svc.restore_trash(trash_ids)

    def purge_trash(self, trash_ids: list[str] | None = None, purge_all: bool = False) -> int:
        return self.trash_svc.purge_trash(trash_ids=trash_ids, purge_all=purge_all)

    # ── Exact Deduplication ──
    def find_exact_duplicate_for_path(self, src_path: Path) -> tuple[str | None, str]:
        return self.dedup_svc.find_exact_duplicate_for_path(src_path)

    def scan_exact_duplicates(self) -> dict[str, Any]:
        return self.dedup_svc.scan_exact_duplicates()

    def resolve_duplicates(
        self,
        groups: list[dict[str, Any]],
        *,
        merge_tags: bool = True,
    ) -> dict[str, Any]:
        return self.dedup_svc.resolve_duplicates(groups, merge_tags=merge_tags)
