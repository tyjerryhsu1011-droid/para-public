from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from app.deps import get_ai_tagger, get_config, get_media, require_auth
from app.schemas.models import (
    AIChatStreamBody,
    AIExpandStreamBody,
    AIPolishStreamBody,
    AIPromptsUpdateBody,
    AIRunBody,
    AIStoryAlchemyStreamBody,
    AITaggedPreviewBody,
    AppendFewShotBody,
    ClearAllAILinksBody,
    PromptPresetBody,
    SaveExpansionBody,
    TagAIProfileBody,
    TagAIPromptBody,
    TagAISamplesBody,
    TagDraftRuleBody,
    TagDryRunBody,
    WDAnalyzeBody,
    WDClassifyBody,
    WDExtractBody,
    WDPreviewBody,
    WDRuleBody,
)
from app.services.ai_prompts import (
    append_writing_few_shot,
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


@router.post("/api/ai/prompts/few-shot/append")
def post_append_few_shot(body: AppendFewShotBody, request: Request):
    try:
        count, merged = append_writing_few_shot(get_config(request), body.sample_text)
        return {"ok": True, "count": count, "length": len(merged)}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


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


@router.post("/api/ai/captions/clear")
def post_clear_cached_captions(request: Request):
    cleared = get_ai_tagger(request).classifier.clear_cached_captions()
    return {"ok": True, "cleared": cleared}


@router.post("/api/ai/tagged/preview")
async def post_ai_tagged_preview(body: AITaggedPreviewBody, request: Request):
    return await asyncio.to_thread(
        get_ai_tagger(request).preview_tagged_rescan,
        tag_ids=body.tag_ids or None,
        max_existing_tags=int(body.max_existing_tags or 0),
        include_reviewed=bool(body.include_reviewed),
    )


@router.post("/api/ai/run")
def post_ai_run(body: AIRunBody, request: Request):
    ai_tagger = get_ai_tagger(request)
    mode = (body.mode or "untagged").strip().lower()
    try:
        if mode == "untagged":
            started = ai_tagger.start_untagged_job(
                include_scanned=bool(body.include_scanned),
                job_kind="manual_untagged",
                include_reviewed=bool(body.include_reviewed),
            )
        elif mode == "tagged":
            started = ai_tagger.start_tagged_job(
                tag_ids=body.tag_ids or None,
                max_existing_tags=int(body.max_existing_tags or 0),
                include_reviewed=bool(body.include_reviewed),
                refresh_caption=bool(body.refresh_caption),
            )
        elif mode == "media":
            started = ai_tagger.start_media_job(body.media_ids, refresh_caption=bool(body.refresh_caption))
        elif mode == "reclassify_cached":
            started = ai_tagger.start_reclassify_cached_job()
        elif mode == "profiles":
            started = ai_tagger.start_learn_profiles_job(
                tag_ids=body.tag_ids or None,
                force=bool(body.force),
            )
        else:
            raise ValueError(f"不支援的 AI 模式：{mode}")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not started:
        raise HTTPException(status_code=409, detail="目前已有 AI 作業執行中，請稍候或先停止")
    return {"ok": True, "status": ai_tagger.get_status(False)}


@router.post("/api/ai/cancel")
def post_ai_cancel(request: Request):
    ai_tagger = get_ai_tagger(request)
    cancelled = ai_tagger.cancel_current_job()
    return {"ok": True, "cancelled": cancelled, "status": ai_tagger.get_status(False)}


@router.post("/api/ai/tags/clear-all")
def post_ai_clear_all_links(body: ClearAllAILinksBody, request: Request):
    return get_media(request).clear_all_ai_links(reset_scanned=body.reset_scanned)


@router.post("/api/ai/media/{media_id}")
async def post_ai_tag_single_media(media_id: str, request: Request, refresh_caption: bool = Query(False)):
    rec = await asyncio.to_thread(get_media(request).get_media_record, media_id)
    if not rec:
        raise HTTPException(status_code=404, detail="找不到指定的媒體檔案")
    try:
        res = await get_ai_tagger(request).tag_single_item_now(media_id, refresh_caption=refresh_caption)
        return {"ok": True, **res}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"AI 辨識失敗：{str(exc)[:200]}") from exc


@router.put("/api/tags/{tag_id}/ai-prompt")
def put_tag_ai_prompt(tag_id: str, body: TagAIPromptBody, request: Request):
    try:
        return get_ai_tagger(request).update_tag_prompt(tag_id, body.prompt)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.put("/api/tags/{tag_id}/ai-profile")
def put_tag_ai_profile(tag_id: str, body: TagAIProfileBody, request: Request):
    try:
        return get_ai_tagger(request).update_tag_profile_manual(tag_id, body.profile)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/api/tags/{tag_id}/ai-profile/learn")
def post_tag_ai_profile_learn(tag_id: str, request: Request):
    ai_tagger = get_ai_tagger(request)
    started = ai_tagger.start_learn_profiles_job(tag_ids=[tag_id], force=True)
    if not started:
        raise HTTPException(status_code=409, detail="目前已有 AI 作業執行中，請稍候或先停止")
    return {"ok": True, "status": ai_tagger.get_status(False)}


@router.put("/api/tags/{tag_id}/ai-samples")
async def put_tag_ai_samples(tag_id: str, body: TagAISamplesBody, request: Request):
    try:
        return await asyncio.to_thread(
            get_ai_tagger(request).update_tag_samples,
            tag_id,
            body.pos_media_ids,
            body.neg_media_ids,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


async def _run_with_disconnect_cancel(request: Request, ai_tagger: Any, coro: Any) -> Any:
    """監聽用戶端實際斷線（如關分頁或前端主動 abort），立即切斷本機 Ollama 模型推論，避免空跑顯存。"""
    task = asyncio.create_task(coro)
    # 僅在真實連線模式監聽斷線；in-process TestClient(chat_fn!=None) 不誤觸
    if getattr(ai_tagger.runtime, "chat_fn", None) is not None:
        return await task

    async def _watch_disconnect() -> None:
        while not task.done():
            try:
                if await request.is_disconnected():
                    ai_tagger.cancel_current_job()
                    return
            except Exception:
                return
            await asyncio.sleep(0.35)

    watcher = asyncio.create_task(_watch_disconnect())
    try:
        return await task
    finally:
        watcher.cancel()
        try:
            await watcher
        except asyncio.CancelledError:
            pass


@router.post("/api/ai/tags/{tag_id}/draft-rule")
async def post_ai_draft_rule(tag_id: str, body: TagDraftRuleBody, request: Request):
    ai_tagger = get_ai_tagger(request)
    try:
        return await _run_with_disconnect_cancel(
            request,
            ai_tagger,
            ai_tagger.draft_tag_rule(
                tag_id,
                media_ids=body.media_ids or None,
                neg_media_ids=body.neg_media_ids if body.neg_media_ids else None,
            ),
        )
    except InterruptedError as exc:
        raise HTTPException(status_code=409, detail="已手動停止起草規則") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/api/ai/tags/{tag_id}/dry-run")
async def post_ai_dry_run_rule(tag_id: str, body: TagDryRunBody, request: Request):
    ai_tagger = get_ai_tagger(request)
    try:
        return await _run_with_disconnect_cancel(
            request,
            ai_tagger,
            ai_tagger.dry_run_tag_rule(
                tag_id,
                rule_include=body.rule_include,
                rule_exclude=body.rule_exclude,
                rule_notes=body.rule_notes,
                limit=body.limit,
            ),
        )
    except InterruptedError as exc:
        raise HTTPException(status_code=409, detail="已手動停止規則試測") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/api/ai/unload")
async def post_ai_unload(request: Request):
    try:
        await asyncio.to_thread(get_ai_tagger(request).unload_now)
        return {"ok": True}
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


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


@router.post("/api/ai/chat/stream")
async def post_ai_chat_stream(body: AIChatStreamBody, request: Request):
    ai_tagger = get_ai_tagger(request)
    raw_messages = [{"role": m.role, "content": m.content} for m in body.messages]
    scope_key = f"chat:media:{body.media_id}" if body.media_id else "chat:general"
    return _sse_stream_from_hub(
        ai_tagger,
        kind="chat",
        scope_key=scope_key,
        producer_fn=lambda stop_ev: ai_tagger.stream_chat(
            messages=raw_messages,
            media_id=body.media_id,
            image_base64=body.image_base64,
            include_tags=bool(body.include_tags),
            include_wd_hints=bool(body.include_wd_hints),
            system_prompt=body.system_prompt,
            stop_event=stop_ev,
        ),
    )


@router.post("/api/ai/story/stream")
async def post_ai_story_alchemy_stream(body: AIStoryAlchemyStreamBody, request: Request):
    """詞條注入劇情煉丹：將人工定稿標籤特徵＋Few-Shot 範文送交專精寫手多輪串流生成。"""
    ai_tagger = get_ai_tagger(request)
    raw_messages = [{"role": m.role, "content": m.content} for m in body.messages]
    scope_key = f"story:media:{body.media_id}" if body.media_id else "story:general"
    return _sse_stream_from_hub(
        ai_tagger,
        kind="story_alchemy",
        scope_key=scope_key,
        producer_fn=lambda stop_ev: ai_tagger.stream_story_alchemy(
            messages=raw_messages,
            tag_ids=body.tag_ids,
            length=body.length,
            media_id=body.media_id,
            image_base64=body.image_base64,
            include_wd_hints=bool(body.include_wd_hints),
            system_prompt=body.system_prompt,
            model_override=body.model,
            engine=body.engine,
            engine_state=body.engine_state,
            stop_event=stop_ev,
        ),
    )


@router.post("/api/ai/polish/stream")
async def post_ai_polish_stream(body: AIPolishStreamBody, request: Request):
    """獨立乾淨上下文去味精修：清除 AI 罐頭詞、排比與總結收尾。"""
    ai_tagger = get_ai_tagger(request)
    return _sse_stream_from_hub(
        ai_tagger,
        kind="polish_deai",
        scope_key="polish",
        producer_fn=lambda stop_ev: ai_tagger.stream_polish_text(
            text=body.text,
            tag_ids=body.tag_ids,
            model_override=body.model,
            stop_event=stop_ev,
        ),
    )


@router.post("/api/ai/media/{media_id}/expand/stream")
async def post_ai_expand_stream(media_id: str, body: AIExpandStreamBody, request: Request):
    """看圖＋關鍵字即時串流純文字擴寫（不生圖）。"""
    ai_tagger = get_ai_tagger(request)
    return _sse_stream_from_hub(
        ai_tagger,
        kind="expand",
        scope_key=f"expand:{media_id}",
        producer_fn=lambda stop_ev: ai_tagger.stream_expand_media(
            media_id,
            mode=body.mode,
            keywords=body.keywords,
            length=body.length,
            prev_text=body.prev_text,
            focus_x=body.focus_x,
            focus_y=body.focus_y,
            stop_event=stop_ev,
        ),
    )


@router.get("/api/media/{media_id}/expansions")
def get_media_expansions(media_id: str, request: Request):
    return {"items": get_ai_tagger(request).list_expansions(media_id)}


@router.put("/api/media/{media_id}/expansions")
def put_media_expansion(media_id: str, body: SaveExpansionBody, request: Request):
    try:
        return get_ai_tagger(request).save_expansion(media_id, body.mode, body.raw_text, keywords=body.keywords)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/api/media/{media_id}/expansions/{mode}")
def delete_media_expansion(media_id: str, mode: str, request: Request):
    deleted = get_ai_tagger(request).delete_expansion(media_id, mode)
    return {"ok": True, "deleted": deleted}


# ── WD-Eva02 全庫特徵詞條萃取、統計與純程式碼秒級分類 ──────────────────

@router.get("/api/ai/wd/status")
async def get_wd_engine_status(request: Request):
    return await asyncio.to_thread(get_ai_tagger(request).wd_engine.get_status)


@router.post("/api/ai/wd/extract")
def post_wd_extract(body: WDExtractBody, request: Request):
    eng = get_ai_tagger(request).wd_engine
    try:
        started = eng.start_extract_job(
            force=bool(body.force),
            media_ids=body.media_ids or None,
            auto_apply_rules=bool(body.auto_apply_rules),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not started:
        raise HTTPException(status_code=409, detail="WD-Eva02 詞條萃取作業正在執行中")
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
