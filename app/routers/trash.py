from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse

from app.deps import get_media, require_auth
from app.infra.fs_utils import guess_mime
from app.schemas.models import TrashIdsBody

router = APIRouter(prefix="/api/trash", tags=["trash"], dependencies=[Depends(require_auth)])


@router.get("")
async def get_trash(request: Request):
    items = await asyncio.to_thread(get_media(request).list_trash)
    return {"items": items}


@router.get("/{trash_id}/thumb")
async def get_trash_thumb(trash_id: str, request: Request):
    path = await asyncio.to_thread(get_media(request).get_trash_thumb_path, trash_id)
    if not path or not path.exists():
        raise HTTPException(status_code=404, detail="No thumbnail")
    return FileResponse(path, media_type=guess_mime(path))


@router.post("/restore")
async def post_trash_restore(body: TrashIdsBody, request: Request):
    restored = await asyncio.to_thread(get_media(request).restore_trash, body.trash_ids)
    return {"ok": True, "restored": restored}


@router.post("/purge")
async def post_trash_purge(body: TrashIdsBody, request: Request):
    purged = await asyncio.to_thread(get_media(request).purge_trash, body.trash_ids, body.all)
    return {"ok": True, "purged": purged}
