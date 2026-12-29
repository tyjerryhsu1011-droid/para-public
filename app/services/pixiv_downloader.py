from __future__ import annotations

import asyncio
import io
import re
import shutil
import subprocess
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urlsplit

import httpx
from PIL import Image

from app.config import resolve_ffmpeg_exe
from app.infra.fs_utils import ALL_MEDIA_EXTS, sanitize_filename, unique_dest_path

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_MAX_PIXIV_FILE_BYTES = 512 * 1024 * 1024
_PIXIV_REFERER = "https://www.pixiv.net/"
_PIXIV_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_ARTWORK_PATH_RE = re.compile(r"^/(?:[a-z]{2}(?:-[a-z]{2})?/)?artworks/(\d+)(?:/.*)?$", re.IGNORECASE)
_SHORT_I_PATH_RE = re.compile(r"^/i/(\d+)(?:/.*)?$", re.IGNORECASE)
_PIXIV_HOSTS = {"pixiv.net", "www.pixiv.net", "touch.pixiv.net", "m.pixiv.net"}


class PixivDownloadError(RuntimeError):
    """Pixiv 下載明確錯誤（直接回報給使用者，避免被後備引擎覆蓋為模糊訊息）。"""


def is_pixiv_media_host(hostname: str) -> bool:
    h = (hostname or "").strip().lower().rstrip(".")
    return h == "pixiv.net" or h.endswith(".pixiv.net") or h == "pximg.net" or h.endswith(".pximg.net")


def extract_pixiv_illust_id(url: str) -> str | None:
    """從各類 Pixiv 作品網址擷取數字作品 ID，非作品頁回傳 None。"""
    try:
        parsed = urlsplit(url.strip())
    except Exception:
        return None
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if host not in _PIXIV_HOSTS:
        return None

    m = _ARTWORK_PATH_RE.match(parsed.path or "")
    if m:
        return m.group(1)
    m2 = _SHORT_I_PATH_RE.match(parsed.path or "")
    if m2:
        return m2.group(1)

    if (parsed.path or "").lower().endswith("/member_illust.php"):
        qs = parse_qs(parsed.query or "")
        for raw_id in qs.get("illust_id", []):
            digits = raw_id.strip()
            if digits.isdigit():
                return digits
    return None


def load_netscape_cookies(
    cookies_path: Path | None,
    allowed_suffixes: tuple[str, ...] = ("pixiv.net", "pximg.net"),
) -> dict[str, str]:
    """從 Netscape cookies.txt 僅載入指定網域之未過期 Cookie（相容 #HttpOnly_ 前綴）。"""
    if not cookies_path or not cookies_path.is_file():
        return {}
    now = time.time()
    jar: dict[str, str] = {}
    try:
        raw_lines = cookies_path.read_text(encoding="utf-8", errors="ignore").splitlines()
    except Exception:
        return {}

    for line in raw_lines:
        s = line.strip()
        if not s:
            continue
        if s.startswith("#HttpOnly_"):
            s = s[len("#HttpOnly_") :]
        elif s.startswith("#"):
            continue
        parts = s.split("\t")
        if len(parts) < 7:
            continue
        domain = parts[0].strip().lower().lstrip(".")
        if not any(domain == suf or domain.endswith("." + suf) for suf in allowed_suffixes):
            continue
        try:
            exp = int(parts[4].strip())
        except ValueError:
            exp = 0
        if exp > 0 and exp < now:
            continue
        name = parts[5].strip()
        val = parts[6].strip()
        if name:
            jar[name] = val
    return jar


def _ext_from_url_or_ctype(url: str, content_type: str) -> str:
    url_ext = Path(unquote(urlsplit(url).path)).suffix.lower()
    if url_ext in ALL_MEDIA_EXTS:
        return url_ext
    ct = (content_type or "").split(";")[0].strip().lower()
    return {
        "image/jpeg": ".jpg",
        "image/jpg": ".jpg",
        "image/png": ".png",
        "image/webp": ".webp",
        "image/gif": ".gif",
    }.get(ct, ".jpg")


def _encode_ugoira_zip(
    zip_bytes: bytes,
    frames: list[dict[str, Any]],
    dest_dir: Path,
    illust_id: str,
    ffmpeg_exe: str | None,
) -> Path:
    """安全解壓 Pixiv Ugoira 影格 ZIP 並以 ffmpeg 封裝為高相容 MP4（無 ffmpeg 時退回真動態 GIF）。"""
    if not frames:
        raise PixivDownloadError("Pixiv 動圖缺少影格時間資訊")

    work_dir = Path(tempfile.mkdtemp(prefix=f"pixiv_ug_{illust_id}_", dir=str(dest_dir)))
    try:
        extracted: dict[str, Path] = {}
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                # 防 Zip Slip：只取純檔名
                safe_base = Path(info.filename).name
                if not safe_base or safe_base in (".", ".."):
                    continue
                out_f = work_dir / safe_base
                out_f.write_bytes(zf.read(info))
                extracted[safe_base] = out_f

        ordered: list[tuple[Path, int]] = []
        for fr in frames:
            fname = Path(str(fr.get("file") or "")).name
            delay_ms = max(10, int(fr.get("delay") or 40))
            if fname in extracted:
                ordered.append((extracted[fname], delay_ms))
        if not ordered:
            raise PixivDownloadError("Pixiv 動圖影格檔無法解壓")

        if ffmpeg_exe:
            concat_path = work_dir / "frames.txt"
            lines: list[str] = []
            for fpath, delay_ms in ordered:
                escaped = fpath.as_posix().replace("'", "'\\''")
                lines.append(f"file '{escaped}'")
                lines.append(f"duration {delay_ms / 1000.0:.4f}")
            # ffmpeg concat demuxer 規定結尾須重複最後一幀檔名以免最後一幀被截斷
            last_escaped = ordered[-1][0].as_posix().replace("'", "'\\''")
            lines.append(f"file '{last_escaped}'")
            concat_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

            mp4_dest = unique_dest_path(dest_dir, sanitize_filename(f"pixiv_{illust_id}_ugoira.mp4"))
            cmd = [
                ffmpeg_exe,
                "-y",
                "-loglevel",
                "error",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(concat_path),
                "-vf",
                "pad=ceil(iw/2)*2:ceil(ih/2)*2",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-crf",
                "18",
                "-movflags",
                "+faststart",
                str(mp4_dest),
            ]
            res = subprocess.run(
                cmd,
                capture_output=True,
                timeout=180.0,
                creationflags=_CREATE_NO_WINDOW,
            )
            if res.returncode == 0 and mp4_dest.is_file() and mp4_dest.stat().st_size > 0:
                return mp4_dest
            mp4_dest.unlink(missing_ok=True)

        # Fallback：無 ffmpeg 或轉檔失敗時以 Pillow 合成動態 GIF
        gif_dest = unique_dest_path(dest_dir, sanitize_filename(f"pixiv_{illust_id}_ugoira.gif"))
        pil_frames: list[Image.Image] = []
        durations: list[int] = []
        for fpath, delay_ms in ordered:
            with Image.open(fpath) as im:
                pil_frames.append(im.convert("RGB"))
            durations.append(delay_ms)
        pil_frames[0].save(
            gif_dest,
            format="GIF",
            save_all=True,
            append_images=pil_frames[1:],
            duration=durations,
            loop=0,
        )
        return gif_dest
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


async def _stream_pixiv_asset(
    client: httpx.AsyncClient,
    asset_url: str,
    dest: Path,
    validate_url_fn: Callable[[str], tuple[str, str]] | None,
) -> Path:
    if validate_url_fn is not None:
        asset_url, _ = await asyncio.to_thread(validate_url_fn, asset_url)
    async with client.stream(
        "GET",
        asset_url,
        headers={"Referer": _PIXIV_REFERER, "User-Agent": _PIXIV_UA},
    ) as resp:
        if resp.status_code in (401, 403):
            raise PixivDownloadError("Pixiv 拒絕原圖存取（403），請確認 cookies.txt 內的 PHPSESSID 是否仍有效")
        if resp.status_code != 200:
            raise PixivDownloadError(f"下載 Pixiv 原圖失敗（HTTP {resp.status_code}）")

        ext = _ext_from_url_or_ctype(asset_url, resp.headers.get("content-type", ""))
        if dest.suffix.lower() not in ALL_MEDIA_EXTS:
            dest = dest.with_suffix(ext)

        total = 0
        try:
            with dest.open("wb") as fp:
                async for chunk in resp.aiter_bytes(chunk_size=131072):
                    total += len(chunk)
                    if total > _MAX_PIXIV_FILE_BYTES:
                        raise PixivDownloadError("Pixiv 檔案超過 512 MB 上限")
                    fp.write(chunk)
        except Exception:
            dest.unlink(missing_ok=True)
            raise
        if total == 0:
            dest.unlink(missing_ok=True)
            raise PixivDownloadError("下載到的 Pixiv 檔案為空")
        return dest


async def download_pixiv_artwork(
    url: str,
    staging: Path,
    cookies_path: Path | None,
    *,
    validate_url_fn: Callable[[str], tuple[str, str]] | None = None,
    http_client: httpx.AsyncClient | None = None,
    ffmpeg_exe: str | None = None,
) -> list[Path]:
    """使用網頁版 AJAX API + 使用者匯入的 cookies.txt 下載 Pixiv 單圖／多頁漫畫／動圖 Ugoira。"""
    illust_id = extract_pixiv_illust_id(url)
    if not illust_id:
        return []

    cookies = load_netscape_cookies(cookies_path)
    has_php_sess = bool(cookies.get("PHPSESSID"))
    headers = {
        "User-Agent": _PIXIV_UA,
        "Referer": f"https://www.pixiv.net/artworks/{illust_id}",
        "Accept": "application/json",
        "Accept-Language": "zh-TW,zh;q=0.9,ja;q=0.8,en;q=0.7",
    }

    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(
        timeout=httpx.Timeout(30.0, read=90.0),
        follow_redirects=True,
        cookies=cookies,
        headers=headers,
    )

    try:
        meta_resp = await client.get(
            f"https://www.pixiv.net/ajax/illust/{illust_id}?lang=zh_tw",
            headers=headers,
        )
        if meta_resp.status_code in (401, 403):
            raise PixivDownloadError(
                "Pixiv 拒絕存取（可能受限於年齡驗證或反爬蟲），請重新從瀏覽器匯入最新 cookies.txt"
            )
        if meta_resp.status_code == 404:
            raise PixivDownloadError("找不到這筆 Pixiv 作品（可能已被作者刪除或設為非公開）")
        if meta_resp.status_code != 200:
            raise PixivDownloadError(f"無法讀取 Pixiv 作品資訊（HTTP {meta_resp.status_code}）")

        try:
            meta_json = meta_resp.json()
        except Exception as exc:
            raise PixivDownloadError("Pixiv 回傳異常（可能需要重新匯入最新 cookies.txt）") from exc

        if meta_json.get("error"):
            msg = str(meta_json.get("message") or "").strip()
            if not has_php_sess:
                raise PixivDownloadError("此 Pixiv 作品需要登入或 R-18 權限，請先到設定匯入含 PHPSESSID 的 cookies.txt")
            raise PixivDownloadError(f"Pixiv 回傳錯誤：{msg or '請確認 cookies.txt 的登入狀態是否過期'}")

        body = meta_json.get("body") or {}
        illust_type = int(body.get("illustType") or 0)

        # 動圖 Ugoira（illustType == 2）
        if illust_type == 2:
            ug_resp = await client.get(
                f"https://www.pixiv.net/ajax/illust/{illust_id}/ugoira_meta?lang=zh_tw",
                headers=headers,
            )
            if ug_resp.status_code != 200:
                raise PixivDownloadError(f"無法讀取 Pixiv 動圖資訊（HTTP {ug_resp.status_code}）")
            ug_json = ug_resp.json()
            if ug_json.get("error") or not ug_json.get("body"):
                raise PixivDownloadError("無法取得 Pixiv 動圖影格來源（若為受限作品請更新 cookies.txt）")
            ug_body = ug_json["body"]
            zip_url = str(ug_body.get("originalSrc") or ug_body.get("src") or "").strip()
            frames = ug_body.get("frames") or []
            if not zip_url:
                raise PixivDownloadError("Pixiv 動圖缺少影格封包網址")
            if validate_url_fn is not None:
                zip_url, _ = await asyncio.to_thread(validate_url_fn, zip_url)
            zip_resp = await client.get(
                zip_url,
                headers={"Referer": _PIXIV_REFERER, "User-Agent": _PIXIV_UA},
            )
            if zip_resp.status_code != 200 or not zip_resp.content:
                raise PixivDownloadError(f"下載 Pixiv 動圖影格失敗（HTTP {zip_resp.status_code}）")
            ff = ffmpeg_exe if ffmpeg_exe is not None else resolve_ffmpeg_exe()
            out_path = await asyncio.to_thread(_encode_ugoira_zip, zip_resp.content, frames, staging, illust_id, ff)
            return [out_path]

        # 插畫／多頁漫畫（illustType 0 或 1）
        pages_resp = await client.get(
            f"https://www.pixiv.net/ajax/illust/{illust_id}/pages?lang=zh_tw",
            headers=headers,
        )
        page_urls: list[str] = []
        if pages_resp.status_code == 200:
            p_json = pages_resp.json()
            if not p_json.get("error") and isinstance(p_json.get("body"), list):
                for entry in p_json["body"]:
                    u_obj = (entry or {}).get("urls") or {}
                    best = str(u_obj.get("original") or u_obj.get("regular") or "").strip()
                    if best:
                        page_urls.append(best)

        if not page_urls:
            fallback_urls = body.get("urls") or {}
            best = str(fallback_urls.get("original") or fallback_urls.get("regular") or "").strip()
            if best:
                page_urls.append(best)

        if not page_urls:
            if not has_php_sess:
                raise PixivDownloadError("無法取得原圖連結（R-18 或受限作品需匯入含 PHPSESSID 的 cookies.txt）")
            raise PixivDownloadError("Pixiv 未回傳原圖連結，請確認 cookies.txt 的 PHPSESSID 是否已過期")

        saved: list[Path] = []
        for idx, img_url in enumerate(page_urls):
            url_ext = Path(unquote(urlsplit(img_url).path)).suffix.lower()
            ext = url_ext if url_ext in ALL_MEDIA_EXTS else ".jpg"
            dest = unique_dest_path(staging, sanitize_filename(f"pixiv_{illust_id}_p{idx}{ext}"))
            saved_file = await _stream_pixiv_asset(client, img_url, dest, validate_url_fn)
            saved.append(saved_file)
        return saved
    finally:
        if owns_client:
            await client.aclose()
