from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, Response, UploadFile

from app.deps import get_media, require_auth
from app.schemas.models import (
    ClearPromptsBatchBody,
    CollectionCreateBody,
    CollectionPatchBody,
    CoverFocalBody,
    CoverMediaBody,
    CoverVideoFrameBody,
    TagLogicApplyBody,
    TagLogicPreviewBody,
    TagLogicRuleCreateBody,
    TagLogicRulePatchBody,
    TagMergeBody,
    TagNameBody,
    TagPatchBody,
    TagReorderBody,
)

router = APIRouter(prefix="/api/tags", tags=["tags"], dependencies=[Depends(require_auth)])


@router.get("")
async def get_tags(request: Request, refresh: bool = Query(False)):
    return await asyncio.to_thread(get_media(request).list_tags, refresh)


@router.post("")
def post_tag(body: TagNameBody, request: Request):
    try:
        return get_media(request).create_tag(body.name)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.put("/reorder")
def put_tags_reorder(body: TagReorderBody, request: Request):
    return get_media(request).reorder_tags(body.orders)


@router.post("/merge")
def post_tags_merge(body: TagMergeBody, request: Request):
    try:
        return get_media(request).merge_tags(
            body.source_tag_ids,
            body.target_tag_id,
            append_prompt=body.append_prompt,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/ai-prompts/clear-batch")
def post_clear_prompts_batch(body: ClearPromptsBatchBody, request: Request):
    return get_media(request).clear_prompts_batch(
        tag_ids=body.tag_ids,
        clear_all=body.all,
        clear_profiles=body.clear_profiles,
    )


@router.get("/logic-rules")
def get_logic_rules(request: Request):
    return {"rules": get_media(request).list_logic_rules()}


@router.post("/logic-rules")
def post_logic_rule(body: TagLogicRuleCreateBody, request: Request):
    try:
        return get_media(request).create_logic_rule(
            body.rule_type,
            body.source_tag_ids,
            body.target_tag_id,
            target_tag_ids=body.target_tag_ids,
            any_tag_ids=body.any_tag_ids,
            any_min_count=body.any_min_count,
            not_tag_ids=body.not_tag_ids,
            wd_must=body.wd_must,
            wd_any=body.wd_any,
            wd_not=body.wd_not,
            wd_min_score=body.wd_min_score,
            name=body.name,
            enabled=body.enabled,
            apply_to_manual=body.apply_to_manual,
            apply_to_ai=body.apply_to_ai,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/logic-rules/preview")
async def post_preview_logic_rule(body: TagLogicPreviewBody, request: Request):
    try:
        return await asyncio.to_thread(
            get_media(request).preview_logic_rule,
            rule_type=body.rule_type,
            source_tag_ids=body.source_tag_ids,
            target_tag_id=body.target_tag_id,
            target_tag_ids=body.target_tag_ids,
            any_tag_ids=body.any_tag_ids,
            any_min_count=body.any_min_count,
            not_tag_ids=body.not_tag_ids,
            wd_must=body.wd_must,
            wd_any=body.wd_any,
            wd_not=body.wd_not,
            wd_min_score=body.wd_min_score,
            name=body.name,
            preview_limit=body.preview_limit,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.patch("/logic-rules/{rule_id}")
def patch_logic_rule(rule_id: str, body: TagLogicRulePatchBody, request: Request):
    try:
        return get_media(request).update_logic_rule(
            rule_id,
            enabled=body.enabled,
            apply_to_manual=body.apply_to_manual,
            apply_to_ai=body.apply_to_ai,
            rule_type=body.rule_type,
            name=body.name,
            source_tag_ids=body.source_tag_ids,
            any_tag_ids=body.any_tag_ids,
            any_min_count=body.any_min_count,
            not_tag_ids=body.not_tag_ids,
            wd_must=body.wd_must,
            wd_any=body.wd_any,
            wd_not=body.wd_not,
            wd_min_score=body.wd_min_score,
            target_tag_id=body.target_tag_id,
            target_tag_ids=body.target_tag_ids,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/logic-rules/{rule_id}")
def delete_logic_rule(rule_id: str, request: Request):
    try:
        return get_media(request).delete_logic_rule(rule_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/logic-rules/apply")
async def post_apply_logic_rules(body: TagLogicApplyBody, request: Request):
    return await asyncio.to_thread(
        get_media(request).apply_logic_rules,
        body.dry_run,
        body.rule_ids or None,
        body.preview_limit,
    )


# 必須置於 /{tag_id} 之前，避免路徑參數吃掉 collections
@router.get("/collections")
async def get_collections(request: Request):
    return {"collections": await asyncio.to_thread(get_media(request).list_collections)}


@router.post("/collections")
def post_collection(body: CollectionCreateBody, request: Request):
    try:
        return get_media(request).create_collection(
            name=body.name,
            tag_ids=body.tag_ids,
            exclude_tag_ids=body.exclude_tag_ids,
            match_mode=body.match_mode,
            sort_mode=body.sort_mode,
            type_filter=body.type_filter,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.patch("/collections/{col_id}")
def patch_collection(col_id: str, body: CollectionPatchBody, request: Request):
    try:
        return get_media(request).update_collection(
            col_id,
            name=body.name,
            tag_ids=body.tag_ids,
            exclude_tag_ids=body.exclude_tag_ids,
            match_mode=body.match_mode,
            sort_mode=body.sort_mode,
            type_filter=body.type_filter,
            sort_order=body.sort_order,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/collections/{col_id}")
def del_collection(col_id: str, request: Request):
    try:
        return get_media(request).delete_collection(col_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/collections/{col_id}/cover")
async def get_collection_cover(
    col_id: str,
    request: Request,
    mode: str | None = Query(None),
    blur_level: str | None = Query(None),
):
    res = await asyncio.to_thread(get_media(request).get_collection_cover_bytes, col_id, mode, blur_level)
    if not res:
        raise HTTPException(status_code=404, detail="No cover")
    data, media_type = res
    return Response(content=data, media_type=media_type)


@router.put("/collections/{col_id}/cover/media")
def put_collection_cover_media(col_id: str, body: CoverMediaBody, request: Request):
    try:
        return get_media(request).set_collection_cover_from_media(col_id, body.media_id, body.focal_x, body.focal_y)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/collections/{col_id}/cover/from-video")
async def post_collection_cover_video_frame(col_id: str, body: CoverVideoFrameBody, request: Request):
    try:
        return await asyncio.to_thread(
            get_media(request).set_collection_cover_from_video_frame,
            col_id,
            body.media_id,
            body.timestamp_sec,
            body.focal_x,
            body.focal_y,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


_MAX_COVER_BYTES = 25 * 1024 * 1024
_UPLOAD_CHUNK_BYTES = 1024 * 1024


async def _read_bounded_cover(file: UploadFile) -> bytes:
    buf = bytearray()
    try:
        while True:
            chunk = await file.read(_UPLOAD_CHUNK_BYTES)
            if not chunk:
                break
            if len(buf) + len(chunk) > _MAX_COVER_BYTES:
                raise HTTPException(status_code=400, detail="封面圖檔過大（上限 25MB）")
            buf.extend(chunk)
    finally:
        await file.close()
    return bytes(buf)


@router.post("/collections/{col_id}/cover/upload")
async def post_collection_cover_upload(
    col_id: str,
    request: Request,
    file: UploadFile = File(...),
    focal_x: float = Form(50.0),
    focal_y: float = Form(50.0),
):
    data = await _read_bounded_cover(file)
    try:
        return await asyncio.to_thread(
            get_media(request).set_collection_cover_from_upload,
            col_id,
            data,
            focal_x,
            focal_y,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.patch("/collections/{col_id}/cover/focal")
def patch_collection_cover_focal(col_id: str, body: CoverFocalBody, request: Request):
    try:
        return get_media(request).update_collection_cover_focal(col_id, body.focal_x, body.focal_y)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/collections/{col_id}/cover")
def delete_collection_cover(col_id: str, request: Request):
    try:
        return get_media(request).reset_collection_cover(col_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.patch("/{tag_id}")
def patch_tag(tag_id: str, body: TagPatchBody, request: Request):
    try:
        return get_media(request).update_tag(
            tag_id,
            name=body.name,
            pinned=body.pinned,
            sort_order=body.sort_order,
            ai_enabled=body.ai_enabled,
            ai_skip_media=body.ai_skip_media,
            ai_prompt=body.ai_prompt,
            ai_rule_include=body.ai_rule_include,
            ai_rule_exclude=body.ai_rule_exclude,
            ai_rule_notes=body.ai_rule_notes,
            ai_group=body.ai_group,
            ai_mutually_exclusive=body.ai_mutually_exclusive,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/{tag_id}")
def del_tag(tag_id: str, request: Request):
    try:
        return get_media(request).delete_tag(tag_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/{tag_id}/ai-tags/clear")
def post_clear_tag_ai_links(tag_id: str, request: Request):
    try:
        return get_media(request).clear_tag_ai_links(tag_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/{tag_id}/ai-tags/confirm")
def post_confirm_tag_ai_links(tag_id: str, request: Request):
    try:
        return get_media(request).confirm_tag_ai_links(tag_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/{tag_id}/cover")
async def get_tag_cover(
    tag_id: str,
    request: Request,
    mode: str | None = Query(None),
    blur_level: str | None = Query(None),
):
    res = await asyncio.to_thread(get_media(request).get_tag_cover_bytes, tag_id, mode, blur_level)
    if not res:
        raise HTTPException(status_code=404, detail="No cover")
    data, media_type = res
    return Response(content=data, media_type=media_type)


@router.put("/{tag_id}/cover/media")
def put_tag_cover_media(tag_id: str, body: CoverMediaBody, request: Request):
    try:
        return get_media(request).set_tag_cover_from_media(tag_id, body.media_id, body.focal_x, body.focal_y)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/{tag_id}/cover/from-video")
async def post_tag_cover_video_frame(tag_id: str, body: CoverVideoFrameBody, request: Request):
    try:
        return await asyncio.to_thread(
            get_media(request).set_tag_cover_from_video_frame,
            tag_id,
            body.media_id,
            body.timestamp_sec,
            body.focal_x,
            body.focal_y,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@router.post("/{tag_id}/cover/upload")
async def post_tag_cover_upload(
    tag_id: str,
    request: Request,
    file: UploadFile = File(...),
    focal_x: float = Form(50.0),
    focal_y: float = Form(50.0),
):
    data = await _read_bounded_cover(file)
    try:
        return await asyncio.to_thread(
            get_media(request).set_tag_cover_from_upload,
            tag_id,
            data,
            focal_x,
            focal_y,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.patch("/{tag_id}/cover/focal")
def patch_tag_cover_focal(tag_id: str, body: CoverFocalBody, request: Request):
    try:
        return get_media(request).update_tag_cover_focal(tag_id, body.focal_x, body.focal_y)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/{tag_id}/cover")
def delete_tag_cover(tag_id: str, request: Request):
    try:
        return get_media(request).reset_tag_cover(tag_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
