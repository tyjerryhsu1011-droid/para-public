from __future__ import annotations

from typing import Any

from pydantic import BaseModel


# ── Auth ──
class PasswordBody(BaseModel):
    password: str


class ChangePasswordBody(BaseModel):
    current_password: str
    new_password: str


class PairCompleteBody(BaseModel):
    code: str
    password: str
    device_name: str = "Android Device"
    native_client: bool = False


class NativeUnlockBody(BaseModel):
    biometric_token: str


# ── Tags & Covers ──
class TagNameBody(BaseModel):
    name: str


class TagPatchBody(BaseModel):
    name: str | None = None
    pinned: bool | None = None
    sort_order: int | None = None
    ai_enabled: bool | None = None
    ai_skip_media: bool | None = None
    ai_prompt: str | None = None
    ai_rule_include: str | None = None
    ai_rule_exclude: str | None = None
    ai_rule_notes: str | None = None
    ai_group: str | None = None
    ai_mutually_exclusive: bool | None = None


class TagReorderBody(BaseModel):
    orders: list[dict[str, Any]] = []


class CollectionCreateBody(BaseModel):
    name: str
    tag_ids: list[str] = []
    exclude_tag_ids: list[str] = []
    match_mode: str = "all"
    sort_mode: str = "hot"
    type_filter: str = "all"


class CollectionPatchBody(BaseModel):
    name: str | None = None
    tag_ids: list[str] | None = None
    exclude_tag_ids: list[str] | None = None
    match_mode: str | None = None
    sort_mode: str | None = None
    type_filter: str | None = None
    sort_order: int | None = None


class TagMergeBody(BaseModel):
    source_tag_ids: list[str]
    target_tag_id: str
    append_prompt: bool = False


class ClearPromptsBatchBody(BaseModel):
    tag_ids: list[str] = []
    all: bool = False
    clear_profiles: bool = True


class TagLogicRuleCreateBody(BaseModel):
    rule_type: str  # 'implies' | 'excludes' | 'mutex'
    name: str = ""
    source_tag_ids: list[str] = []
    any_tag_ids: list[str] = []
    any_min_count: int = 1
    not_tag_ids: list[str] = []
    wd_must: list[str] = []
    wd_any: list[str] = []
    wd_not: list[str] = []
    wd_min_score: float = 0.35
    target_tag_id: str | None = None
    target_tag_ids: list[str] = []
    enabled: bool = True
    apply_to_manual: bool = True
    apply_to_ai: bool = True


class TagLogicRulePatchBody(BaseModel):
    enabled: bool | None = None
    apply_to_manual: bool | None = None
    apply_to_ai: bool | None = None
    rule_type: str | None = None
    name: str | None = None
    source_tag_ids: list[str] | None = None
    any_tag_ids: list[str] | None = None
    any_min_count: int | None = None
    not_tag_ids: list[str] | None = None
    wd_must: list[str] | None = None
    wd_any: list[str] | None = None
    wd_not: list[str] | None = None
    wd_min_score: float | None = None
    target_tag_id: str | None = None
    target_tag_ids: list[str] | None = None


class TagLogicPreviewBody(BaseModel):
    rule_type: str
    name: str = ""
    source_tag_ids: list[str] = []
    any_tag_ids: list[str] = []
    any_min_count: int = 1
    not_tag_ids: list[str] = []
    wd_must: list[str] = []
    wd_any: list[str] = []
    wd_not: list[str] = []
    wd_min_score: float = 0.35
    target_tag_id: str | None = None
    target_tag_ids: list[str] = []
    preview_limit: int = 36


class TagLogicApplyBody(BaseModel):
    dry_run: bool = False
    rule_ids: list[str] = []
    preview_limit: int = 36


class ClearAllAILinksBody(BaseModel):
    reset_scanned: bool = True


class CoverMediaBody(BaseModel):
    media_id: str
    focal_x: float = 50.0
    focal_y: float = 50.0


class CoverVideoFrameBody(BaseModel):
    media_id: str
    timestamp_sec: float = 0.0
    focal_x: float = 50.0
    focal_y: float = 50.0


class CoverFocalBody(BaseModel):
    focal_x: float
    focal_y: float


# ── Media & Triage ──
class ItemTagsBody(BaseModel):
    tag_ids: list[str] = []
    tag_entries: list[dict[str, Any]] | None = None
    reviewed_at: float | None = None
    update_reviewed: bool = False
    apply_logic: bool = True


class PatchItemTagsBody(BaseModel):
    add_tag_ids: list[str] = []
    remove_tag_ids: list[str] = []
    confirm_ai_tag_ids: list[str] = []
    confirm_all_ai: bool = False
    strip_all_ai: bool = False
    mark_reviewed: bool | None = None
    apply_logic: bool = True


class BatchTagsBody(BaseModel):
    media_ids: list[str]
    add_tag_ids: list[str] = []
    remove_tag_ids: list[str] = []
    strip_all_ai: bool = False
    strip_ai_tag_ids: list[str] = []
    confirm_all_ai: bool = False
    mark_reviewed: bool | None = None
    apply_logic: bool = True


class BatchRestoreItem(BaseModel):
    id: str
    tag_ids: list[str] = []
    tag_details: list[dict[str, Any]] | None = None
    reviewed_at: float | None = None


class BatchRestoreTagsBody(BaseModel):
    items: list[BatchRestoreItem] = []


class BatchThumbsBody(BaseModel):
    media_ids: list[str]
    mode: str | None = None
    blur_level: str | None = None


class DeleteMediaBody(BaseModel):
    media_ids: list[str]


class MediaNoteBody(BaseModel):
    note: str = ""


class DuplicateResolveGroup(BaseModel):
    keep_id: str
    delete_ids: list[str] = []


class ResolveDuplicatesBody(BaseModel):
    groups: list[DuplicateResolveGroup] = []
    merge_tags: bool = True


# ── Downloads & Trash ──
class DownloadRequestBody(BaseModel):
    url: str
    tag_ids: list[str] = []


class RetargetDownloadTagsBody(BaseModel):
    tag_ids: list[str] = []


class TrashIdsBody(BaseModel):
    trash_ids: list[str] = []
    all: bool = False


# ── Settings ──
class CookiesContentBody(BaseModel):
    content: str = ""


class SettingsPatchBody(BaseModel):
    idle_lock_seconds: int | None = None
    media_root: str | None = None
    tailscale_origin: str | None = None
    allowed_ips: list[str] | None = None
    local_self_ips: list[str] | None = None
    thumb_preview_mode: str | None = None
    thumb_blur_level: str | None = None
    download_dedup_enabled: bool | None = None
    ai_enabled: bool | None = None
    ai_provider: str | None = None
    ai_auto_threshold: int | None = None
    ai_model: str | None = None
    ai_expand_model: str | None = None
    ai_openai_base_url: str | None = None
    ai_openai_api_key_env: str | None = None
    ai_openai_model: str | None = None
    ai_openai_vision: bool | None = None
    ai_wd_enabled: bool | None = None
    ai_wd_fast_pass: bool | None = None
    ai_wd_model_dir: str | None = None
    ai_wd_threshold: float | None = None
    ai_chat_system_prompt: str | None = None
    ai_ollama_url: str | None = None
    ai_ollama_bin: str | None = None
    ai_ollama_models_dir: str | None = None
    ai_auto_start_ollama: bool | None = None
    ai_confidence_min: float | None = None
    ai_max_tags_per_item: int | None = None
    ai_two_stage: bool | None = None
    ai_only_ruled_tags: bool | None = None


# ── AI & Text Expansion ──
class TagAIProfileBody(BaseModel):
    profile: str = ""


class TagAIPromptBody(BaseModel):
    prompt: str = ""


class TagDraftRuleBody(BaseModel):
    media_ids: list[str] = []
    neg_media_ids: list[str] = []


class TagAISamplesBody(BaseModel):
    pos_media_ids: list[str] = []
    neg_media_ids: list[str] = []


class TagDryRunBody(BaseModel):
    rule_include: str = ""
    rule_exclude: str = ""
    rule_notes: str = ""
    limit: int = 5


class AIRunBody(BaseModel):
    mode: str = "untagged"  # 'untagged' | 'tagged' | 'media' | 'profiles' | 'reclassify_cached'
    media_ids: list[str] = []
    tag_ids: list[str] = []
    max_existing_tags: int = 0
    include_scanned: bool = False
    include_reviewed: bool = False
    refresh_caption: bool = False
    force: bool = True


class AITaggedPreviewBody(BaseModel):
    tag_ids: list[str] = []
    max_existing_tags: int = 0
    include_reviewed: bool = True


class AIChatMessage(BaseModel):
    role: str
    content: str = ""


class AIChatStreamBody(BaseModel):
    messages: list[AIChatMessage] = []
    media_id: str | None = None
    image_base64: str | None = None
    include_tags: bool = False
    include_wd_hints: bool = True
    system_prompt: str | None = None


class AIStoryAlchemyStreamBody(BaseModel):
    messages: list[AIChatMessage] = []
    tag_ids: list[str] = []
    length: str = "medium"  # 'short' | 'medium' | 'long'
    word_limit: int | None = None
    media_id: str | None = None
    image_base64: str | None = None
    include_wd_hints: bool = True
    system_prompt: str | None = None
    model: str | None = None
    engine: dict[str, Any] | None = None
    engine_state: dict[str, Any] | None = None


class AIPolishStreamBody(BaseModel):
    text: str
    tag_ids: list[str] = []
    model: str | None = None


class AppendFewShotBody(BaseModel):
    sample_text: str


class AIExpandStreamBody(BaseModel):
    mode: str = "story_expand"  # 'story_expand' | 'detail_zh' | 'prompt_pack'
    keywords: str = ""
    length: str = "medium"  # 'short' | 'medium' | 'long'
    prev_text: str = ""
    focus_x: float | None = None
    focus_y: float | None = None


class SaveExpansionBody(BaseModel):
    mode: str = "story_expand"
    raw_text: str
    keywords: str = ""


class AIPromptsUpdateBody(BaseModel):
    prompts: dict[str, str | None] = {}


class PromptPresetBody(BaseModel):
    id: str | None = None
    name: str
    role: str = ""
    focus: str = ""
    prompt: str = ""
    engine: dict[str, Any] | None = None


# ── WD-Eva02 / Camie Pure-Code Feature Rules ──
class WDExtractBody(BaseModel):
    force: bool = False
    media_ids: list[str] = []
    tag_id: str | None = None
    auto_apply_rules: bool = False


class WDNoiseFilterPatchBody(BaseModel):
    hide_characters: bool | None = None
    hide_ratings: bool | None = None
    hide_censor: bool | None = None
    hide_background: bool | None = None
    hide_hair: bool | None = None
    hide_eyes: bool | None = None
    hide_people: bool | None = None
    hide_censor_meta: bool | None = None
    hide_appearance: bool | None = None
    ignored_tags: list[str] | None = None
    add_tags: list[str] = []
    remove_tags: list[str] = []


class WDRuleBody(BaseModel):
    must: list[str] = []
    any: list[str] = []
    not_: list[str] = []
    not_tags: list[str] = []
    min_score: float = 0.35
    enabled: bool = True

    def to_rule_dict(self) -> dict[str, Any]:
        return {
            "must": self.must,
            "any": self.any,
            "not": self.not_tags or self.not_,
            "min_score": self.min_score,
            "enabled": self.enabled,
        }


class WDPreviewBody(BaseModel):
    must: list[str] = []
    any: list[str] = []
    not_tags: list[str] = []
    min_score: float = 0.35
    enabled: bool = True
    preview_limit: int = 24

    def to_rule_dict(self) -> dict[str, Any]:
        return {
            "must": self.must,
            "any": self.any,
            "not": self.not_tags,
            "min_score": self.min_score,
            "enabled": self.enabled,
        }


class WDClassifyBody(BaseModel):
    tag_ids: list[str] = []
    media_ids: list[str] = []
    only_untagged: bool = False
    dry_run: bool = False


class WDAnalyzeBody(BaseModel):
    media_ids: list[str] = []
    only_untagged: bool = False
    tag_ids: list[str] = []
