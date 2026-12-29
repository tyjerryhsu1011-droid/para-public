from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from app.deps import get_downloader, get_security, require_auth
from app.schemas.models import DownloadRequestBody, RetargetDownloadTagsBody

router = APIRouter(tags=["downloads"])


@router.post("/api/drop")
async def post_blind_drop(body: DownloadRequestBody, request: Request):
    """只寫不讀盲投接口：已配對手機免解鎖一鍵丟網址進無標籤，絕不回傳任何圖庫資料。"""
    security = get_security(request)
    if not await asyncio.to_thread(security.is_device_trusted, request):
        raise HTTPException(status_code=403, detail="裝置尚未配對")
    sess = await asyncio.to_thread(security.get_active_session, request, False)
    req_tags = body.tag_ids if sess else []
    try:
        job = await asyncio.to_thread(get_downloader(request).enqueue, body.url, req_tags)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "ok": True,
        "job_id": job["id"],
        "url_host": job["url_host"],
        "target_label": job["target_label"],
    }


@router.post("/api/downloads", dependencies=[Depends(require_auth)])
async def post_download(body: DownloadRequestBody, request: Request):
    try:
        return await asyncio.to_thread(get_downloader(request).enqueue, body.url, body.tag_ids)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.patch("/api/downloads/{job_id}/tags", dependencies=[Depends(require_auth)])
async def patch_download_tags(job_id: str, body: RetargetDownloadTagsBody, request: Request):
    try:
        return await asyncio.to_thread(get_downloader(request).retarget_tags, job_id, body.tag_ids)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/api/downloads", dependencies=[Depends(require_auth)])
def get_downloads(
    request: Request,
    q: str = Query(""),
    status: str = Query("all"),
    limit: int = Query(40, ge=1, le=200),
    offset: int = Query(0, ge=0),
):
    return get_downloader(request).query_jobs(limit=limit, offset=offset, q=q, status=status)


@router.post("/api/downloads/{job_id}/retry", dependencies=[Depends(require_auth)])
async def post_download_retry(job_id: str, request: Request):
    try:
        return await asyncio.to_thread(get_downloader(request).retry_job, job_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.delete("/api/downloads", dependencies=[Depends(require_auth)])
def delete_downloads(request: Request):
    cleared = get_downloader(request).clear_finished()
    return {"ok": True, "cleared": cleared}
