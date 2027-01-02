from __future__ import annotations

import asyncio
import ipaddress
import json
import mimetypes
import re
import secrets
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import unquote, urljoin, urlsplit

import httpx

from app.config import ConfigManager, resolve_ffmpeg_exe
from app.db import Database
from app.media import ALL_MEDIA_EXTS, MediaService, sanitize_filename, unique_dest_path
from app.services.pixiv_downloader import (
    PixivDownloadError,
    download_pixiv_artwork,
    extract_pixiv_illust_id,
    is_pixiv_media_host,
    load_netscape_cookies,
)

_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_MAX_DIRECT_BYTES = 2 * 1024 * 1024 * 1024
_MAX_REDIRECTS = 5
_REDIRECT_CODES = {301, 302, 303, 307, 308}
_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_MIME_TO_EXT = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/avif": ".avif",
    "image/bmp": ".bmp",
    "image/x-ms-bmp": ".bmp",
    "video/mp4": ".mp4",
    "video/webm": ".webm",
    "video/quicktime": ".mov",
    "video/x-m4v": ".m4v",
    "video/x-matroska": ".mkv",
}
_AUTH_HINT_RE = re.compile(
    r"(401|403|login|log in|sign in|cookie|nsfw|age|adult|sensitive|protected|private|unauthorized|forbidden|confirm your age|refresh-token|authenticationerror)",
    re.IGNORECASE,
)


def _check_public_ip(raw_ip: str) -> None:
    addr = ipaddress.ip_address(raw_ip)
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    if (
        addr.is_loopback
        or addr.is_private
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
        or (isinstance(addr, ipaddress.IPv4Address) and addr in _CGNAT_NET)
    ):
        raise ValueError("不允許存取本機、區域網路或內網位址")


def validate_download_url(url: str) -> tuple[str, str]:
    clean_url = url.strip()
    if not clean_url:
        raise ValueError("請輸入下載網址")

    parsed = urlsplit(clean_url)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError("僅支援 http:// 或 https:// 網址")

    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("網址埠號格式無效") from exc

    hostname = (parsed.hostname or "").strip().lower()
    if not hostname:
        raise ValueError("網址缺少有效的主機名稱")

    normalized_host = hostname.rstrip(".")
    if (
        normalized_host == "localhost"
        or normalized_host.endswith(".localhost")
        or normalized_host.endswith(".local")
        or normalized_host.endswith(".ts.net")
    ):
        raise ValueError("不允許下載本機或 Tailscale／區網位址")

    # 若為 IP 字面值直接驗證，否則解析所有 DNS 紀錄以防 SSRF
    try:
        _check_public_ip(normalized_host)
        return clean_url, normalized_host
    except ValueError as exc:
        # 區分「合法內網 IP 被擋」與「非 IP 而是網域名稱」
        try:
            ipaddress.ip_address(normalized_host)
        except ValueError:
            pass
        else:
            raise exc

    try:
        infos = socket.getaddrinfo(
            normalized_host,
            port or (443 if scheme == "https" else 80),
            type=socket.SOCK_STREAM,
        )
    except socket.gaierror as exc:
        raise ValueError("無法解析網址主機名稱，請檢查網址是否正確") from exc

    if not infos:
        raise ValueError("無法解析網址主機名稱")

    for info in infos:
        sockaddr = info[4]
        if sockaddr:
            _check_public_ip(str(sockaddr[0]))

    return clean_url, normalized_host


def _extract_filename_from_cd(header_val: str | None) -> str | None:
    if not header_val:
        return None
    star_match = re.search(r"filename\*\s*=\s*(?:UTF-8''|utf-8'')([^;]+)", header_val)
    if star_match:
        return unquote(star_match.group(1).strip().strip('"'))
    plain_match = re.search(r'filename\s*=\s*"?([^";]+)"?', header_val)
    if plain_match:
        return plain_match.group(1).strip()
    return None


def _deduce_direct_ext(content_type: str, url_path: str) -> str | None:
    url_ext = Path(unquote(url_path)).suffix.lower()
    mapped_ext = _MIME_TO_EXT.get(content_type)
    if mapped_ext:
        if url_ext in ALL_MEDIA_EXTS:
            # 保留如 .jpeg 等相容副檔名，但避免偽副檔名跨型別錯置
            same_family = (
                content_type.startswith("image/") and url_ext in {".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif", ".bmp"}
            ) or (
                content_type.startswith("video/") and url_ext in {".mp4", ".webm", ".mov", ".m4v", ".mkv"}
            )
            if same_family:
                return url_ext
        return mapped_ext

    if url_ext in ALL_MEDIA_EXTS:
        return url_ext

    guessed = mimetypes.guess_extension(content_type) or ""
    if guessed.lower() in ALL_MEDIA_EXTS:
        return guessed.lower()
    return None


def _collect_staging_media(staging: Path) -> list[Path]:
    files = [
        p
        for p in staging.rglob("*")
        if p.is_file() and p.suffix.lower() in ALL_MEDIA_EXTS and p.stat().st_size > 0
    ]
    files.sort(key=lambda p: p.name.lower())
    return files


def _format_download_error(stderr_chunks: list[str], timed_out: bool) -> str:
    if timed_out:
        return "下載逾時，請稍後重試"
    combined = "\n".join(stderr_chunks)
    if _AUTH_HINT_RE.search(combined):
        return "此網址可能需要登入或年齡驗證，請到設定匯入 cookies.txt 後重試"
    if "unsupported url" in combined.lower():
        return "不支援此網站或找不到可下載的圖片／影片"
    return "找不到可下載的媒體檔案，若為受限內容請先於設定匯入 cookies.txt"


class DownloadManager:
    def __init__(
        self,
        config: ConfigManager,
        db: Database,
        media: MediaService,
        on_media_saved: Callable[[list[str], list[str]], None] | None = None,
    ) -> None:
        self.config = config
        self.db = db
        self.media = media
        self._on_media_saved = on_media_saved
        self._queue: asyncio.Queue[str] | None = None
        self._worker_task: asyncio.Task[None] | None = None
        self._active_procs: set[asyncio.subprocess.Process] = set()

    def _ensure_queue(self) -> asyncio.Queue[str]:
        if self._queue is None:
            self._queue = asyncio.Queue()
        return self._queue

    def start(self) -> None:
        now = time.time()
        with self.db.session() as conn:
            conn.execute(
                """
                UPDATE download_jobs
                SET status = 'error', error = ?, finished_at = ?
                WHERE status = 'downloading'
                """,
                ("服務重啟中斷，可點選重試", now),
            )
            queued_rows = conn.execute(
                "SELECT id FROM download_jobs WHERE status = 'queued' ORDER BY created_at ASC"
            ).fetchall()

        # 清除前次異常結束遺留的暫存下載目錄（相容舊版 data/_dl_tmp 與新版 media_root/.para_tmp）
        for stale_dir in (self.config.data_dir / "_dl_tmp", self.config.media_root / ".para_tmp"):
            if stale_dir.is_dir():
                shutil.rmtree(stale_dir, ignore_errors=True)

        self._queue = asyncio.Queue()
        for row in queued_rows:
            self._queue.put_nowait(row["id"])

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return

        if self._worker_task is None or self._worker_task.done():
            self._worker_task = asyncio.create_task(self._worker_loop(), name="para-download-worker")

    def stop(self) -> None:
        for proc in list(self._active_procs):
            try:
                proc.kill()
            except Exception:
                pass
        self._active_procs.clear()

        if self._worker_task and not self._worker_task.done():
            self._worker_task.cancel()
        self._worker_task = None

    def _ensure_worker_running(self) -> None:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._worker_task is None or self._worker_task.done():
            self._worker_task = asyncio.create_task(self._worker_loop(), name="para-download-worker")

    def enqueue(self, url: str, tag_ids: list[str] | None = None) -> dict[str, Any]:
        clean_url, url_host = validate_download_url(url)
        valid_ids, valid_names = self.media.resolve_valid_tag_ids(tag_ids or [])
        label = "、".join(valid_names) if valid_names else "無標籤"
        job_id = f"dl_{secrets.token_hex(6)}"
        now = time.time()

        with self.db.session() as conn:
            conn.execute(
                """
                INSERT INTO download_jobs
                    (id, url, url_host, target_category_id, target_category_name,
                     target_tag_ids, target_tag_names,
                     status, engine, saved_count, saved_media_ids, error, created_at, finished_at)
                VALUES (?, ?, ?, '', ?, ?, ?, 'queued', NULL, 0, '[]', NULL, ?, NULL)
                """,
                (
                    job_id,
                    clean_url,
                    url_host,
                    label,
                    json.dumps(valid_ids),
                    json.dumps(valid_names, ensure_ascii=False),
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM download_jobs WHERE id = ?", (job_id,)).fetchone()

        self._ensure_queue().put_nowait(job_id)
        self._ensure_worker_running()
        return self._format_job(row)

    def _format_job(self, row: Any) -> dict[str, Any]:
        d = dict(row)
        try:
            d["target_tag_ids"] = json.loads(d.get("target_tag_ids") or "[]")
        except Exception:
            d["target_tag_ids"] = []
        try:
            d["target_tag_names"] = json.loads(d.get("target_tag_names") or "[]")
        except Exception:
            d["target_tag_names"] = []
        try:
            raw_mids = json.loads(d.get("saved_media_ids") or "[]")
            d["saved_media_ids"] = [str(x) for x in raw_mids if x] if isinstance(raw_mids, list) else []
        except Exception:
            d["saved_media_ids"] = []
        d["target_label"] = "、".join(d["target_tag_names"]) if d["target_tag_names"] else "無標籤"
        d["skipped_duplicates"] = int(d.get("skipped_duplicates") or 0)
        return d

    def query_jobs(
        self,
        *,
        limit: int = 40,
        offset: int = 0,
        q: str = "",
        status: str = "all",
    ) -> dict[str, Any]:
        safe_limit = max(1, min(200, int(limit)))
        safe_offset = max(0, int(offset))
        where: list[str] = []
        params: list[Any] = []

        st = (status or "all").strip().lower()
        if st == "active":
            where.append("status IN ('queued', 'downloading')")
        elif st in ("done", "error", "queued", "downloading"):
            where.append("status = ?")
            params.append(st)

        kw = (q or "").strip()
        if kw:
            like = f"%{kw}%"
            where.append(
                "(url LIKE ? COLLATE NOCASE OR url_host LIKE ? COLLATE NOCASE "
                "OR target_tag_names LIKE ? COLLATE NOCASE OR target_category_name LIKE ? COLLATE NOCASE "
                "OR COALESCE(engine, '') LIKE ? COLLATE NOCASE OR COALESCE(error, '') LIKE ? COLLATE NOCASE)"
            )
            params.extend([like] * 6)

        where_sql = f"WHERE {' AND '.join(where)}" if where else ""
        with self.db.read() as conn:
            total = int(
                conn.execute(f"SELECT COUNT(*) FROM download_jobs {where_sql}", tuple(params)).fetchone()[0]
            )
            rows = conn.execute(
                f"SELECT * FROM download_jobs {where_sql} ORDER BY created_at DESC LIMIT ? OFFSET ?",
                (*params, safe_limit, safe_offset),
            ).fetchall()
        jobs = [self._format_job(r) for r in rows]
        return {
            "jobs": jobs,
            "total": total,
            "has_more": (safe_offset + len(jobs)) < total,
        }

    def list_jobs(self, limit: int = 30) -> list[dict[str, Any]]:
        return self.query_jobs(limit=limit, offset=0)["jobs"]

    def retry_job(self, job_id: str) -> dict[str, Any]:
        with self.db.session() as conn:
            row = conn.execute("SELECT * FROM download_jobs WHERE id = ?", (job_id,)).fetchone()
            if not row:
                raise ValueError("找不到指定的下載任務")
            if row["status"] in ("queued", "downloading"):
                return self._format_job(row)

        validate_download_url(row["url"])
        try:
            old_ids = json.loads(row["target_tag_ids"] or "[]")
        except Exception:
            old_ids = []
        valid_ids, valid_names = self.media.resolve_valid_tag_ids(old_ids)
        label = "、".join(valid_names) if valid_names else "無標籤"

        with self.db.session() as conn:
            conn.execute(
                """
                UPDATE download_jobs
                SET status = 'queued', error = NULL, engine = NULL,
                    saved_count = 0, skipped_duplicates = 0, saved_media_ids = '[]', finished_at = NULL,
                    target_category_name = ?, target_tag_ids = ?, target_tag_names = ?
                WHERE id = ?
                """,
                (label, json.dumps(valid_ids), json.dumps(valid_names, ensure_ascii=False), job_id),
            )
            updated = conn.execute("SELECT * FROM download_jobs WHERE id = ?", (job_id,)).fetchone()

        self._ensure_queue().put_nowait(job_id)
        self._ensure_worker_running()
        return self._format_job(updated)

    def clear_finished(self) -> int:
        with self.db.session() as conn:
            cur = conn.execute("DELETE FROM download_jobs WHERE status IN ('done', 'error')")
            return int(cur.rowcount)

    def retarget_tags(self, job_id: str, tag_ids: list[str]) -> dict[str, Any]:
        """支援盲投送出後再補打標籤：進行中則更新預計標籤，已完成則直接幫已下載檔案打標籤。"""
        valid_ids, valid_names = self.media.resolve_valid_tag_ids(tag_ids)
        label = "、".join(valid_names) if valid_names else "無標籤"
        with self.db.session() as conn:
            row = conn.execute("SELECT * FROM download_jobs WHERE id = ?", (job_id,)).fetchone()
            if not row:
                raise ValueError("找不到指定的下載任務")
            conn.execute(
                """
                UPDATE download_jobs
                SET target_category_name = ?, target_tag_ids = ?, target_tag_names = ?
                WHERE id = ?
                """,
                (label, json.dumps(valid_ids), json.dumps(valid_names, ensure_ascii=False), job_id),
            )
            status = row["status"]
            saved_ids_raw = row["saved_media_ids"] or "[]"

        tagged_count = 0
        if status == "done":
            try:
                saved_ids = json.loads(saved_ids_raw)
            except Exception:
                saved_ids = []
            if isinstance(saved_ids, list) and saved_ids:
                clean_saved = list(dict.fromkeys(str(mid).strip() for mid in saved_ids if str(mid).strip()))
                if valid_ids:
                    # 採累加補標，保留入庫時自動標上的「影片」或「GIF」格式標籤
                    res = self.media.batch_update_tags(clean_saved, add_tag_ids=valid_ids, remove_tag_ids=[])
                    tagged_count = int(res.get("updated", 0))
                elif clean_saved:
                    now = time.time()
                    with self.db.session() as conn:
                        for offset in range(0, len(clean_saved), 400):
                            chunk = clean_saved[offset : offset + 400]
                            ph = ",".join("?" for _ in chunk)
                            existing_ids = [
                                r[0]
                                for r in conn.execute(
                                    f"SELECT id FROM media_items WHERE id IN ({ph})",
                                    tuple(chunk),
                                ).fetchall()
                            ]
                            if not existing_ids:
                                continue
                            ph_ex = ",".join("?" for _ in existing_ids)
                            ai_rows = conn.execute(
                                f"SELECT media_id, tag_id FROM media_tags WHERE media_id IN ({ph_ex}) AND source = 'ai'",
                                tuple(existing_ids),
                            ).fetchall()
                            if ai_rows:
                                conn.executemany(
                                    "INSERT OR REPLACE INTO media_tag_rejections (media_id, tag_id, rejected_at) VALUES (?, ?, ?)",
                                    [(r["media_id"], r["tag_id"], now) for r in ai_rows],
                                )
                            conn.execute(
                                f"DELETE FROM media_tags WHERE media_id IN ({ph_ex})",
                                tuple(existing_ids),
                            )
                            tagged_count += len(existing_ids)

        return {
            "ok": True,
            "job_id": job_id,
            "tag_ids": valid_ids,
            "tag_names": valid_names,
            "target_label": label,
            "tagged": tagged_count,
        }

    async def _worker_loop(self) -> None:
        queue = self._ensure_queue()
        while True:
            job_id = await queue.get()
            try:
                await self._process_job(job_id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._mark_job_error(job_id, str(exc)[:300] or "下載任務發生未預期錯誤")
            finally:
                queue.task_done()

    def _mark_job_error(self, job_id: str, message: str) -> None:
        with self.db.session() as conn:
            conn.execute(
                """
                UPDATE download_jobs
                SET status = 'error', error = ?, finished_at = ?
                WHERE id = ?
                """,
                (message[:300], time.time(), job_id),
            )

    async def _try_direct_download(
        self, url: str, staging: Path, stderr_chunks: list[str]
    ) -> bool:
        current_url = url
        timeout = httpx.Timeout(30.0, read=60.0)
        headers = {"User-Agent": _USER_AGENT}
        cookies: dict[str, str] = {}
        init_host = (urlsplit(current_url).hostname or "").strip().lower()
        if is_pixiv_media_host(init_host):
            # i.pximg.net 強制驗證 Referer，補齊後可直接下載原圖直連
            headers["Referer"] = "https://www.pixiv.net/"
            cookies = load_netscape_cookies(self.config.cookies_path)

        async with httpx.AsyncClient(
            follow_redirects=False,
            timeout=timeout,
            headers=headers,
            cookies=cookies,
        ) as client:
            for _ in range(_MAX_REDIRECTS + 1):
                async with client.stream("GET", current_url) as resp:
                    if resp.status_code in _REDIRECT_CODES:
                        location = resp.headers.get("location")
                        if not location:
                            return False
                        next_url = urljoin(current_url, location)
                        current_url, _ = await asyncio.to_thread(validate_download_url, next_url)
                        continue

                    if resp.status_code in (401, 403):
                        stderr_chunks.append(f"HTTP {resp.status_code}")
                        return False
                    if resp.status_code != 200:
                        return False

                    ctype = resp.headers.get("content-type", "").split(";")[0].strip().lower()
                    if not (ctype.startswith("image/") or ctype.startswith("video/")):
                        return False

                    url_path = urlsplit(current_url).path
                    ext = _deduce_direct_ext(ctype, url_path)
                    if not ext:
                        return False

                    raw_name = (
                        _extract_filename_from_cd(resp.headers.get("content-disposition"))
                        or Path(unquote(url_path)).name
                        or f"media_{secrets.token_hex(4)}{ext}"
                    )
                    safe_name = sanitize_filename(raw_name)
                    if Path(safe_name).suffix.lower() not in ALL_MEDIA_EXTS:
                        safe_name = f"{Path(safe_name).stem}{ext}"

                    dest = unique_dest_path(staging, safe_name)
                    total_bytes = 0
                    try:
                        with dest.open("wb") as fp:
                            async for chunk in resp.aiter_bytes(chunk_size=131072):
                                total_bytes += len(chunk)
                                if total_bytes > _MAX_DIRECT_BYTES:
                                    raise ValueError("直連檔案超過 2 GB 上限")
                                fp.write(chunk)
                    except Exception:
                        dest.unlink(missing_ok=True)
                        raise

                    if total_bytes == 0:
                        dest.unlink(missing_ok=True)
                        return False
                    return True
        return False

    async def _run_subprocess(self, cmd: list[str], timeout: float) -> tuple[int, str, bool]:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            creationflags=_CREATE_NO_WINDOW,
        )
        self._active_procs.add(proc)
        try:
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
            combined = (stderr_b or b"").decode("utf-8", errors="replace")
            if not combined.strip() and stdout_b:
                combined = stdout_b.decode("utf-8", errors="replace")
            return proc.returncode or 0, combined[-4000:], False
        except asyncio.TimeoutError:
            try:
                proc.kill()
                await proc.wait()
            except Exception:
                pass
            return -1, "timeout", True
        except asyncio.CancelledError:
            try:
                proc.kill()
                await proc.wait()
            except Exception:
                pass
            raise
        finally:
            self._active_procs.discard(proc)

    async def _process_job(self, job_id: str) -> None:
        with self.db.session() as conn:
            row = conn.execute("SELECT * FROM download_jobs WHERE id = ?", (job_id,)).fetchone()
            if not row or row["status"] != "queued":
                return
            conn.execute(
                "UPDATE download_jobs SET status = 'downloading', error = NULL, finished_at = NULL WHERE id = ?",
                (job_id,),
            )

        url = row["url"]
        # 暫存目錄放於 media_root 同分割區（.開頭自動被掃描忽略），落盤移動走 O(1) rename 避免跨碟雙倍寫入
        staging = self.config.media_root / ".para_tmp" / job_id
        staging.mkdir(parents=True, exist_ok=True)

        stderr_chunks: list[str] = []
        timed_out = False
        engine: str | None = None

        try:
            clean_url, _ = await asyncio.to_thread(validate_download_url, url)
            media_root = self.config.media_root
            media_root.mkdir(parents=True, exist_ok=True)

            # 1. 直連媒體探測（手動安全重導向）
            try:
                if await self._try_direct_download(clean_url, staging, stderr_chunks):
                    engine = "direct"
            except ValueError:
                raise
            except Exception as exc:
                stderr_chunks.append(str(exc))

            media_files = _collect_staging_media(staging)

            # 1.5 Pixiv 原生網頁端引擎（直接吃 cookies.txt 的 PHPSESSID，免 gallery-dl OAuth refresh-token）
            if not media_files and extract_pixiv_illust_id(clean_url):
                try:
                    pixiv_files = await download_pixiv_artwork(
                        clean_url,
                        staging,
                        self.config.cookies_path,
                        validate_url_fn=validate_download_url,
                    )
                    if pixiv_files:
                        engine = "pixiv-web"
                except PixivDownloadError as exc:
                    raise ValueError(str(exc)) from exc
                media_files = _collect_staging_media(staging)

            # 2. gallery-dl（圖集與社群媒體）
            if not media_files:
                gdl_cmd = [
                    sys.executable,
                    "-m",
                    "gallery_dl",
                    "-D",
                    str(staging),
                    "--no-mtime",
                    "--no-part",
                ]
                if self.config.cookies_path.is_file():
                    gdl_cmd.extend(["--cookies", str(self.config.cookies_path)])
                gdl_cmd.append(clean_url)

                _, gdl_err, gdl_to = await self._run_subprocess(gdl_cmd, timeout=300.0)
                if gdl_err:
                    stderr_chunks.append(gdl_err)
                timed_out = timed_out or gdl_to
                media_files = _collect_staging_media(staging)
                if media_files:
                    engine = "gallery-dl"

            # 3. yt-dlp（影音網站與串流封裝）
            if not media_files:
                yt_cmd = [
                    sys.executable,
                    "-m",
                    "yt_dlp",
                    "-P",
                    str(staging),
                    "--no-playlist",
                    "--no-warnings",
                    "--no-progress",
                    "--restrict-filenames",
                    "-f",
                    "bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo+bestaudio/best[ext=mp4]/best",
                    "--merge-output-format",
                    "mp4",
                ]
                ffmpeg_exe = resolve_ffmpeg_exe()
                if ffmpeg_exe:
                    yt_cmd.extend(["--ffmpeg-location", ffmpeg_exe])
                if self.config.cookies_path.is_file():
                    yt_cmd.extend(["--cookies", str(self.config.cookies_path)])
                yt_cmd.append(clean_url)

                _, yt_err, yt_to = await self._run_subprocess(yt_cmd, timeout=600.0)
                if yt_err:
                    stderr_chunks.append(yt_err)
                timed_out = timed_out or yt_to
                media_files = _collect_staging_media(staging)
                if media_files:
                    engine = "yt-dlp"

            saved_count = 0
            saved_rel_paths: list[str] = []
            saved_hashes_by_rel: dict[str, str] = {}
            dup_existing_ids: list[str] = []
            skipped_duplicates = 0
            dedup_on = bool(self.config.get("download_dedup_enabled", True))
            if media_files:
                def _move_all() -> tuple[list[str], dict[str, str], list[str], int]:
                    rels: list[str] = []
                    hashes_by_rel: dict[str, str] = {}
                    dup_ids: list[str] = []
                    skipped = 0
                    # 同批次下載內若圖集夾帶相同檔案，亦同步去重不重複落盤
                    batch_hashes: dict[tuple[int, str], str] = {}
                    for src_file in media_files:
                        src_hash = ""
                        if dedup_on:
                            dup_id, src_hash = self.media.find_exact_duplicate_for_path(src_file)
                            if dup_id:
                                src_file.unlink(missing_ok=True)
                                if dup_id not in dup_ids:
                                    dup_ids.append(dup_id)
                                skipped += 1
                                continue
                            try:
                                fsize = int(src_file.stat().st_size)
                            except OSError:
                                fsize = 0
                            if fsize > 0 and len(media_files) > 1:
                                if not src_hash:
                                    from app.services.media_dedup import compute_file_sha256

                                    src_hash = compute_file_sha256(src_file)
                                if (fsize, src_hash) in batch_hashes:
                                    src_file.unlink(missing_ok=True)
                                    skipped += 1
                                    continue
                                batch_hashes[(fsize, src_hash)] = src_file.name

                        dest = unique_dest_path(media_root, sanitize_filename(src_file.name))
                        shutil.move(str(src_file), str(dest))
                        rel = dest.resolve().relative_to(media_root).as_posix()
                        rels.append(rel)
                        if src_hash:
                            hashes_by_rel[rel] = src_hash
                    return rels, hashes_by_rel, dup_ids, skipped

                saved_rel_paths, saved_hashes_by_rel, dup_existing_ids, skipped_duplicates = await asyncio.to_thread(
                    _move_all
                )
                saved_count = len(saved_rel_paths)

            if saved_count > 0 or skipped_duplicates > 0:
                saved_ids = (
                    await asyncio.to_thread(self.media.ingest_single_files, saved_rel_paths)
                    if saved_rel_paths
                    else []
                )
                latest_tag_ids: list[str] = []
                with self.db.session() as conn:
                    latest = conn.execute(
                        "SELECT target_tag_ids FROM download_jobs WHERE id = ?",
                        (job_id,),
                    ).fetchone()
                    if latest:
                        try:
                            latest_tag_ids = json.loads(latest["target_tag_ids"] or "[]")
                        except Exception:
                            latest_tag_ids = []
                    if not saved_ids and saved_rel_paths:
                        placeholders = ",".join("?" for _ in saved_rel_paths)
                        id_rows = conn.execute(
                            f"SELECT id FROM media_items WHERE rel_path IN ({placeholders})",
                            tuple(saved_rel_paths),
                        ).fetchall()
                        saved_ids = [r["id"] for r in id_rows]
                    if saved_hashes_by_rel:
                        for rel, digest in saved_hashes_by_rel.items():
                            conn.execute(
                                "UPDATE media_items SET content_hash = ? WHERE rel_path = ?",
                                (digest, rel),
                            )
                    if saved_ids:
                        ph_ids = ",".join("?" for _ in saved_ids)
                        conn.execute(
                            f"UPDATE media_items SET source_url = ? WHERE id IN ({ph_ids})",
                            (clean_url, *saved_ids),
                        )
                    linked_ids = list(dict.fromkeys([*saved_ids, *dup_existing_ids]))
                    conn.execute(
                        """
                        UPDATE download_jobs
                        SET status = 'done', engine = ?, saved_count = ?, skipped_duplicates = ?,
                            saved_media_ids = ?, error = NULL, finished_at = ?
                        WHERE id = ?
                        """,
                        (engine, saved_count, skipped_duplicates, json.dumps(linked_ids), time.time(), job_id),
                    )
                tag_target_ids = list(dict.fromkeys([*saved_ids, *dup_existing_ids]))
                if tag_target_ids and latest_tag_ids:
                    await asyncio.to_thread(self.media.batch_update_tags, tag_target_ids, latest_tag_ids, [])
                if saved_ids and self._on_media_saved is not None:
                    try:
                        self._on_media_saved(saved_ids, latest_tag_ids)
                    except Exception:
                        pass
            else:
                self._mark_job_error(job_id, _format_download_error(stderr_chunks, timed_out))
        except asyncio.CancelledError:
            self._mark_job_error(job_id, "服務重啟中斷，可點選重試")
            raise
        except Exception as exc:
            self._mark_job_error(job_id, str(exc)[:300] or "下載失敗")
        finally:
            shutil.rmtree(staging, ignore_errors=True)
