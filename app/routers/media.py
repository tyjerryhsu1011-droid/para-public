from __future__ import annotations

import asyncio
import json
import re
import secrets
import struct
from pathlib import Path
from typing import Any, AsyncIterator

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import StreamingResponse

from app.deps import get_media, require_auth
from app.infra.fs_utils import MIME_OVERRIDES, guess_mime, safe_unlink, sanitize_filename
from app.schemas.models import (
    BatchRestoreTagsBody,
    BatchTagsBody,
    BatchThumbsBody,
    DeleteMediaBody,
    ItemTagsBody,
    MediaNoteBody,
    PatchItemTagsBody,
    ResolveDuplicatesBody,
)

router = APIRouter(prefix="/api/media", tags=["media"], dependencies=[Depends(require_auth)])

RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")
_STREAM_CHUNK_BYTES = 512 * 1024
_UPLOAD_CHUNK_BYTES = 1024 * 1024
_MAX_UPLOAD_BYTES = 512 * 1024 * 1024


async def _range_file_response(file_path: Path, request: Request) -> Response:
    """非阻塞 206 Range 串流（512KB chunk + to_thread），影片拖曳不卡事件迴圈且滿載頻寬。"""
    file_size = (await asyncio.to_thread(file_path.stat)).st_size
    content_type = guess_mime(file_path)
    ext = file_path.suffix.lower() or ".bin"
    base_headers = {
        "Accept-Ranges": "bytes",
        "Content-Disposition": f'inline; filename="item{ext}"',
        "Cache-Control": "no-store, no-cache, must-revalidate, private, max-age=0",
        "Pragma": "no-cache",
        "Expires": "0",
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Referrer-Policy": "no-referrer",
    }

    range_header = request.headers.get("range", "").strip()
    if not range_header:
        async def full_iter() -> AsyncIterator[bytes]:
            f = await asyncio.to_thread(file_path.open, "rb")
            try:
                while True:
                    chunk = await asyncio.to_thread(f.read, _STREAM_CHUNK_BYTES)
                    if not chunk:
                        break
                    yield chunk
            finally:
                await asyncio.to_thread(f.close)

        headers = dict(base_headers)
        headers["Content-Length"] = str(file_size)
        return StreamingResponse(full_iter(), status_code=200, media_type=content_type, headers=headers)

    m = RANGE_RE.match(range_header)
    if not m or file_size == 0:
        raise HTTPException(status_code=416, detail="Invalid Range")

    start_s, end_s = m.group(1), m.group(2)
    if start_s == "" and end_s == "":
        raise HTTPException(status_code=416, detail="Invalid Range")
    if start_s == "":
        suffix = int(end_s)
        start = max(0, file_size - suffix)
        end = file_size - 1
    else:
        start = int(start_s)
        end = int(end_s) if end_s else file_size - 1
        end = min(end, file_size - 1)

    if start > end or start >= file_size:
        raise HTTPException(status_code=416, detail="Range Not Satisfiable")

    length = end - start + 1

    async def range_iter() -> AsyncIterator[bytes]:
        remaining = length

        def _open_and_seek():
            fh = file_path.open("rb")
            try:
                fh.seek(start)
            except Exception:
                fh.close()
                raise
            return fh

        f = await asyncio.to_thread(_open_and_seek)
        try:
            while remaining > 0:
                chunk = await asyncio.to_thread(f.read, min(_STREAM_CHUNK_BYTES, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                yield chunk
        finally:
            await asyncio.to_thread(f.close)

    headers = dict(base_headers)
    headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"
    headers["Content-Length"] = str(length)
    return StreamingResponse(range_iter(), status_code=206, media_type=content_type, headers=headers)


@router.get("")
async def query_media(
    request: Request,
    tags: str = Query(""),
    untagged: bool = Query(False),
    match: str = Query("all"),
    sort: str = Query("newest"),
    type: str = Query("all"),
    ai_filter: str = Query("all"),
    exclude_tags: str = Query(""),
    wd_tags: str = Query(""),
    wd_min_score: float | None = Query(None),
    seed: int | None = Query(None),
    refresh: bool = Query(False),
):
    tag_ids = [t.strip() for t in tags.split(",") if t.strip()] if tags else []
    ex_ids = [t.strip() for t in exclude_tags.split(",") if t.strip()] if exclude_tags else []
    wd_list = [t.strip() for t in wd_tags.split(",") if t.strip()] if wd_tags else []
    return await asyncio.to_thread(
        get_media(request).query_media,
        tag_ids=tag_ids,
        untagged=untagged,
        match=match,
        sort=sort,
        media_type=type,
        ai_filter=ai_filter,
        exclude_tag_ids=ex_ids,
        wd_tags=wd_list,
        wd_min_score=wd_min_score,
        seed=seed,
        force_sync=refresh,
    )


@router.get("/by-ids")
async def get_media_by_ids(request: Request, ids: str = Query("")):
    media_ids = [x.strip() for x in ids.split(",") if x.strip()][:100]
    items = await asyncio.to_thread(get_media(request).get_items_by_ids, media_ids)
    return {"items": items}


@router.get("/duplicates")
async def get_exact_duplicates(request: Request):
    return await asyncio.to_thread(get_media(request).scan_exact_duplicates)


@router.post("/duplicates/resolve")
async def post_resolve_duplicates(body: ResolveDuplicatesBody, request: Request):
    groups_payload = [g.model_dump() for g in body.groups]
    return await asyncio.to_thread(
        get_media(request).resolve_duplicates,
        groups_payload,
        merge_tags=body.merge_tags,
    )


@router.put("/{media_id}/tags")
def put_media_tags(media_id: str, body: ItemTagsBody, request: Request):
    try:
        return get_media(request).set_item_tags(
            media_id,
            body.tag_ids,
            tag_entries=body.tag_entries,
            reviewed_at=body.reviewed_at,
            update_reviewed=body.update_reviewed,
            apply_logic=body.apply_logic,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.patch("/{media_id}/tags")
def patch_media_tags(media_id: str, body: PatchItemTagsBody, request: Request):
    try:
        return get_media(request).patch_item_tags(
            media_id,
            add_tag_ids=body.add_tag_ids,
            remove_tag_ids=body.remove_tag_ids,
            confirm_ai_tag_ids=body.confirm_ai_tag_ids,
            confirm_all_ai=body.confirm_all_ai,
            strip_all_ai=body.strip_all_ai,
            mark_reviewed=body.mark_reviewed,
            apply_logic=body.apply_logic,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/tags/batch")
def post_batch_media_tags(body: BatchTagsBody, request: Request):
    try:
        return get_media(request).batch_update_tags(
            body.media_ids,
            body.add_tag_ids,
            body.remove_tag_ids,
            strip_all_ai=body.strip_all_ai,
            strip_ai_tag_ids=body.strip_ai_tag_ids,
            confirm_all_ai=body.confirm_all_ai,
            mark_reviewed=body.mark_reviewed,
            apply_logic=body.apply_logic,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/tags/batch-restore")
def post_batch_restore_media_tags(body: BatchRestoreTagsBody, request: Request):
    try:
        items_payload = [it.model_dump() for it in body.items]
        return get_media(request).batch_restore_tags(items_payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/thumbs/batch")
async def post_batch_thumbs(body: BatchThumbsBody, request: Request):
    """單 RTT 二進位批次縮圖端點：[4B id_len][id][4B img_len][webp_bytes]...（滿屏 20 張霧化圖約 80KB 秒傳）。"""
    items = await asyncio.to_thread(
        get_media(request).get_thumbnails_batch_bytes,
        body.media_ids,
        body.mode,
        body.blur_level,
    )
    buf = bytearray()
    for mid, data in items:
        id_bytes = mid.encode("utf-8")
        buf.extend(struct.pack(">I", len(id_bytes)))
        buf.extend(id_bytes)
        buf.extend(struct.pack(">I", len(data)))
        buf.extend(data)
    return Response(content=bytes(buf), media_type="application/octet-stream")


@router.get("/{media_id}/thumb")
async def get_media_thumb(
    media_id: str,
    request: Request,
    mode: str | None = Query(None),
    blur_level: str | None = Query(None),
):
    res = await asyncio.to_thread(get_media(request).get_thumbnail_bytes, media_id, mode, blur_level)
    if not res:
        raise HTTPException(status_code=404, detail="Thumbnail unavailable")
    data, media_type = res
    return Response(content=data, media_type=media_type)


@router.get("/{media_id}/file")
async def get_media_file(media_id: str, request: Request):
    rec = await asyncio.to_thread(get_media(request).get_media_record, media_id)
    if not rec:
        raise HTTPException(status_code=404, detail="Not found")
    return await _range_file_response(rec["abs_path"], request)


@router.patch("/{media_id}/note")
def patch_media_note(media_id: str, body: MediaNoteBody, request: Request):
    try:
        return get_media(request).update_media_note(media_id, body.note)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/{media_id}/view")
def post_media_view(media_id: str, request: Request):
    try:
        return get_media(request).record_media_view(media_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/upload")
async def post_upload_media(
    request: Request,
    files: list[UploadFile] = File(...),
    tag_ids: str = Form("[]"),
):
    media = get_media(request)
    try:
        parsed_tags = json.loads(tag_ids) if tag_ids else []
        if not isinstance(parsed_tags, list):
            parsed_tags = []
    except Exception:
        parsed_tags = []
    saved: list[dict[str, Any]] = []
    errors: list[str] = []
    tmp_dir = media.config.media_root / ".para_tmp"
    await asyncio.to_thread(tmp_dir.mkdir, parents=True, exist_ok=True)
    for f in files:
        orig_name = f.filename or "upload.bin"
        ext = Path(sanitize_filename(orig_name)).suffix.lower() or ".bin"
        tmp_path = tmp_dir / f"up_{secrets.token_hex(6)}{ext}"
        total_bytes = 0
        fh = None
        try:
            fh = await asyncio.to_thread(tmp_path.open, "wb")
            while True:
                chunk = await f.read(_UPLOAD_CHUNK_BYTES)
                if not chunk:
                    break
                total_bytes += len(chunk)
                if total_bytes > _MAX_UPLOAD_BYTES:
                    await asyncio.to_thread(fh.close)
                    fh = None
                    await asyncio.to_thread(safe_unlink, tmp_path)
                    raise HTTPException(status_code=413, detail="單檔大小超過 512MB 上限")
                await asyncio.to_thread(fh.write, chunk)
            await asyncio.to_thread(fh.close)
            fh = None
            try:
                item = await asyncio.to_thread(media.save_uploaded_path, orig_name, tmp_path, parsed_tags)
                saved.append(item)
            except ValueError as exc:
                errors.append(f"{f.filename}: {exc}")
        finally:
            if fh is not None:
                await asyncio.to_thread(fh.close)
            await asyncio.to_thread(safe_unlink, tmp_path)
            await f.close()
    return {"saved": saved, "count": len(saved), "errors": errors}


@router.post("/delete")
async def post_delete_media(body: DeleteMediaBody, request: Request):
    count, trash_ids = await asyncio.to_thread(get_media(request).trash_items_detailed, body.media_ids)
    return {"ok": True, "trashed": count, "trash_ids": trash_ids}
