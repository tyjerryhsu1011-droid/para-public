from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from app.deps import get_ai_tagger, get_config, get_media, require_auth
from app.schemas.models import (
    AIPromptsUpdateBody,
    AIStoryAlchemyStreamBody,
    ClearAllAILinksBody,
    PromptPresetBody,
    WDAnalyzeBody,
    WDClassifyBody,
    WDExtractBody,
    WDNoiseFilterPatchBody,
    WDPreviewBody,
    WDRuleBody,
)
from app.services.ai_prompts import (
    delete_prompt_preset,
    list_prompt_items,
    list_prompt_presets,
    save_prompt_preset,
    update_custom_prompts,
)

router = APIRouter(tags=["ai"], dependencies=[Depends(require_auth)])


_SSE_HEADERS = {
    "Cache-Control": "no-store, no-cache, must-revalidate, private, max-age=0",
    "Pragma": "no-cache",
    "X-Accel-Buffering": "no",
}


def _sse_stream_from_hub(
    ai_tagger: Any,
    *,
    kind: str,
    scope_key: str,
    producer_fn: Any,
) -> StreamingResponse:
    """透過純記憶體 AIStreamHub 啟動串流：用戶端關螢幕斷線不中止生成，解鎖後可由 job_id 接回。"""
    job = ai_tagger.stream_hub.start_job(kind=kind, scope_key=scope_key, producer_fn=producer_fn)
    return StreamingResponse(
        ai_tagger.stream_hub.subscribe_sse(job, include_snapshot=True),
        media_type="text/event-stream; charset=utf-8",
        headers=_SSE_HEADERS,
    )


@router.get("/api/ai/status")
async def get_ai_status(request: Request, health: bool = Query(False)):
    return await asyncio.to_thread(get_ai_tagger(request).get_status, health)


@router.get("/api/ai/prompts")
def get_ai_prompts(request: Request):
    return {"prompts": list_prompt_items(get_config(request))}


@router.put("/api/ai/prompts")
def put_ai_prompts(body: AIPromptsUpdateBody, request: Request):
    items = update_custom_prompts(get_config(request), body.prompts)
    return {"ok": True, "prompts": items}


@router.get("/api/ai/presets")
def get_ai_presets(request: Request):
    return {"presets": list_prompt_presets(get_config(request))}


@router.post("/api/ai/presets")
def post_ai_preset(body: PromptPresetBody, request: Request):
    try:
        preset = save_prompt_preset(
            get_config(request),
            {
                "id": body.id,
                "name": body.name,
                "role": body.role,
                "focus": body.focus,
                "prompt": body.prompt,
                "engine": body.engine,
            },
        )
        return {"ok": True, "preset": preset, "presets": list_prompt_presets(get_config(request))}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/api/ai/presets/{preset_id}")
def delete_ai_preset(preset_id: str, request: Request):
    try:
        res = delete_prompt_preset(get_config(request), preset_id)
        return {**res, "presets": list_prompt_presets(get_config(request))}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/api/ai/cancel")
def post_ai_cancel(request: Request):
    ai_tagger = get_ai_tagger(request)
    cancelled = ai_tagger.cancel_current_job()
    return {"ok": True, "cancelled": cancelled, "status": ai_tagger.get_status(False)}


@router.post("/api/ai/tags/clear-all")
def post_ai_clear_all_links(body: ClearAllAILinksBody, request: Request):
    return get_media(request).clear_all_ai_links(reset_scanned=body.reset_scanned)


@router.get("/api/ai/stream-jobs")
def get_ai_stream_jobs(request: Request, scope_key: str | None = Query(None), limit: int = Query(12)):
    return {"jobs": get_ai_tagger(request).stream_hub.list_jobs(scope_key=scope_key, limit=limit)}


@router.delete("/api/ai/stream-jobs")
def delete_ai_stream_jobs(
    request: Request,
    scope_key: str | None = Query(None),
    kind: str | None = Query(None),
):
    ai_tagger = get_ai_tagger(request)
    kinds = {k.strip() for k in (kind or "").split(",") if k.strip()} or None
    removed, cancelled = ai_tagger.stream_hub.clear_jobs(scope_key=scope_key, kinds=kinds)
    if cancelled > 0:
        ai_tagger.runtime.request_cancel()
    return {"ok": True, "removed": removed, "cancelled": cancelled}


@router.get("/api/ai/stream-jobs/{job_id}/attach")
async def attach_ai_stream_job(job_id: str, request: Request):
    hub = get_ai_tagger(request).stream_hub
    job = hub.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="找不到指定的背景 AI 任務或已過期")
    return StreamingResponse(
        hub.subscribe_sse(job, include_snapshot=True),
        media_type="text/event-stream; charset=utf-8",
        headers=_SSE_HEADERS,
    )


@router.post("/api/ai/stream-jobs/{job_id}/cancel")
def cancel_ai_stream_job(job_id: str, request: Request):
    ai_tagger = get_ai_tagger(request)
    cancelled = ai_tagger.stream_hub.cancel_job(job_id)
    if cancelled:
        ai_tagger.runtime.request_cancel()
    return {"ok": True, "cancelled": cancelled}


@router.post("/api/ai/story/stream")
async def post_ai_story_alchemy_stream(body: AIStoryAlchemyStreamBody, request: Request):
    """主頁 AI 串流：指定圖片＋人工詞條＋手動輸入＋互動變數引擎。"""
    ai_tagger = get_ai_tagger(request)
    raw_messages = [{"role": m.role, "content": m.content} for m in body.messages]
    scope_key = f"story:media:{body.media_id}" if body.media_id else "story:general"
    engine_kwargs = {"engine": body.engine, "engine_state": body.engine_state} if body.engine else {}
    return _sse_stream_from_hub(
        ai_tagger,
        kind="story_alchemy",
        scope_key=scope_key,
        producer_fn=lambda stop_ev: ai_tagger.stream_story_alchemy(
            messages=raw_messages,
            tag_ids=body.tag_ids,
            length=body.length,
            word_limit=body.word_limit,
            media_id=body.media_id,
            image_base64=body.image_base64,
            include_wd_hints=bool(body.include_wd_hints),
            system_prompt=body.system_prompt,
            model_override=body.model,
            stop_event=stop_ev,
            **engine_kwargs,
        ),
    )


# ── WD-Eva02 / Camie 全庫特徵詞條萃取、統計與純程式碼秒級分類 ──────────

@router.get("/api/ai/wd/status")
async def get_wd_engine_status(request: Request):
    return await asyncio.to_thread(get_ai_tagger(request).wd_engine.get_status)


@router.get("/api/ai/wd/library-tags")
async def get_wd_library_tags(
    request: Request,
    min_score: float | None = Query(None),
    limit: int = Query(600),
):
    return await asyncio.to_thread(
        get_ai_tagger(request).wd_engine.list_library_wd_tags,
        min_score=min_score,
        limit=limit,
    )


@router.patch("/api/ai/wd/noise-filter")
def patch_wd_noise_filter(body: WDNoiseFilterPatchBody, request: Request):
    patch = body.model_dump(exclude_none=True)
    return get_ai_tagger(request).wd_engine.update_noise_filter(patch)


@router.post("/api/ai/wd/extract")
def post_wd_extract(body: WDExtractBody, request: Request):
    eng = get_ai_tagger(request).wd_engine
    try:
        started = eng.start_extract_job(
            force=bool(body.force),
            media_ids=body.media_ids or None,
            tag_id=(body.tag_id or "").strip() or None,
            auto_apply_rules=bool(body.auto_apply_rules),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not started:
        raise HTTPException(status_code=409, detail="WD/Camie 詞條萃取作業正在執行中")
    return {"ok": True, "status": eng.get_status()}


@router.post("/api/ai/wd/extract/cancel")
def post_wd_extract_cancel(request: Request):
    eng = get_ai_tagger(request).wd_engine
    cancelled = eng.cancel_extract_job()
    return {"ok": True, "cancelled": cancelled, "status": eng.get_status()}


@router.get("/api/ai/wd/media/{media_id}")
async def get_media_wd_tags(media_id: str, request: Request):
    try:
        return await asyncio.to_thread(get_ai_tagger(request).wd_engine.get_media_wd_tags, media_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/api/ai/wd/tags/{tag_id}/stats")
async def get_tag_wd_stats(tag_id: str, request: Request, min_score: float | None = Query(None), limit: int = Query(160)):
    try:
        return await asyncio.to_thread(
            get_ai_tagger(request).wd_engine.get_tag_wd_stats,
            tag_id,
            min_score=min_score,
            limit=max(20, min(300, int(limit))),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.put("/api/ai/wd/tags/{tag_id}/rule")
async def put_tag_wd_rule(tag_id: str, body: WDRuleBody, request: Request):
    try:
        return await asyncio.to_thread(
            get_ai_tagger(request).wd_engine.update_tag_wd_rule,
            tag_id,
            body.to_rule_dict(),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/api/ai/wd/tags/{tag_id}/preview")
async def post_tag_wd_preview(tag_id: str, body: WDPreviewBody, request: Request):
    try:
        return await asyncio.to_thread(
            get_ai_tagger(request).wd_engine.preview_wd_rule,
            tag_id,
            body.to_rule_dict(),
            preview_limit=body.preview_limit,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/api/ai/wd/classify")
async def post_wd_classify(body: WDClassifyBody, request: Request):
    return await asyncio.to_thread(
        get_ai_tagger(request).wd_engine.apply_wd_rules,
        tag_ids=body.tag_ids or None,
        media_ids=body.media_ids or None,
        only_untagged=bool(body.only_untagged),
        dry_run=bool(body.dry_run),
    )


@router.post("/api/ai/wd/analyze")
async def post_wd_analyze(body: WDAnalyzeBody, request: Request):
    try:
        return await asyncio.to_thread(
            get_ai_tagger(request).wd_engine.analyze_media,
            media_ids=body.media_ids or None,
            only_untagged=bool(body.only_untagged),
            tag_ids=body.tag_ids or None,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
