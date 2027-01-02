from __future__ import annotations

import io
import sqlite3
import subprocess
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.config import ConfigManager, resolve_ffmpeg_exe
from app.db import Database
from app.downloader import validate_download_url
from app.main import create_app


def _make_png_bytes(color: tuple[int, int, int] = (200, 80, 120), size: tuple[int, int] = (320, 480)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture()
def env(tmp_path: Path):
    media_root = tmp_path / "media_root"
    data_dir = tmp_path / "data"
    media_root.mkdir()
    data_dir.mkdir()
    cfg = ConfigManager(config_path=data_dir / "config.json", data_dir=data_dir)
    cfg.update(
        {
            "media_root": str(media_root),
            "allowed_ips": ["127.0.0.1", "::1", "100.64.0.10", "100.64.0.20"],
            "local_self_ips": ["127.0.0.1", "::1", "100.64.0.10"],
            "idle_lock_seconds": 300,
        }
    )
    db = Database(data_dir / "para.db")
    app = create_app(config=cfg, db=db, start_workers=False)
    client = TestClient(app, client=("127.0.0.1", 50000))
    return {"client": client, "app": app, "cfg": cfg, "db": db, "media_root": media_root, "data_dir": data_dir}


def _setup_and_login(client: TestClient, password: str = "StrongPass123!") -> None:
    r = client.post("/api/auth/setup", json={"password": password})
    assert r.status_code == 200


def test_network_boundary_and_pause(env):
    client: TestClient = env["client"]
    cfg: ConfigManager = env["cfg"]

    r = client.get("/api/auth/status", headers={"X-Forwarded-For": "100.64.0.99"})
    assert r.status_code == 403
    assert "no-store" in r.headers.get("cache-control", "")

    r = client.get("/api/auth/status", headers={"X-Forwarded-For": "100.64.0.20"})
    assert r.status_code == 200
    assert r.json()["is_local"] is False
    assert r.json()["device_paired"] is False

    cfg.set_serving_paused(True)
    assert client.get("/api/auth/status", headers={"X-Forwarded-For": "100.64.0.20"}).status_code == 503
    assert client.get("/api/auth/status").status_code == 200


def test_auth_lockout_pairing_and_revocation(env):
    client: TestClient = env["client"]

    r = client.post(
        "/api/auth/setup",
        json={"password": "StrongPass123!"},
        headers={"X-Forwarded-For": "100.64.0.20"},
    )
    assert r.status_code == 403
    assert client.post("/api/auth/setup", json={"password": "short"}).status_code == 400

    _setup_and_login(client)
    assert client.get("/api/auth/status").json()["authenticated"] is True

    client.patch("/api/settings", json={"tailscale_origin": "https://demo-pc.example.ts.net:8443"})
    pair_info = client.post("/api/auth/pair/start").json()
    assert len(pair_info["code"]) == 6
    assert pair_info["qr_data_url"].startswith("data:image/png;base64,")

    phone = TestClient(env["app"], client=("127.0.0.1", 50001))
    phone_headers = {"X-Forwarded-For": "100.64.0.20"}
    r_pair = phone.post(
        "/api/auth/pair/complete",
        json={"code": pair_info["code"], "password": "StrongPass123!", "device_name": "Android Device"},
        headers=phone_headers,
    )
    assert r_pair.status_code == 200
    dev_id = r_pair.json()["device_id"]

    assert phone.get("/api/tags", headers=phone_headers).status_code == 200

    assert client.delete(f"/api/auth/devices/{dev_id}").status_code == 200
    assert phone.get("/api/tags", headers=phone_headers).status_code == 401

    assert client.post("/api/auth/lock").status_code == 200
    assert client.get("/api/tags").status_code == 401

    for _ in range(5):
        assert client.post("/api/auth/login", json={"password": "WrongPassword!"}).status_code == 401
    assert client.post("/api/auth/login", json={"password": "StrongPass123!"}).status_code == 429


def test_tags_multitag_search_covers_and_trash_restore(env):
    client: TestClient = env["client"]
    media_root: Path = env["media_root"]
    data_dir: Path = env["data_dir"]
    _setup_and_login(client)

    # 先執行一次初始化同步後，再丟檔案進來（確認之後新檔無論在根目錄或子資料夾都歸「無標籤」）
    assert client.get("/api/tags").json()["total_count"] == 0
    (media_root / "photo_a.png").write_bytes(_make_png_bytes((30, 140, 220)))
    (media_root / "random_sub").mkdir()
    (media_root / "random_sub" / "photo_b.png").write_bytes(_make_png_bytes((220, 80, 40)))

    tags_res = client.get("/api/tags?refresh=true").json()
    assert tags_res["untagged"]["count"] == 2
    assert tags_res["tags"] == []

    # 保留字與空白標籤名被拒
    for bad in ("   ", "無標籤", "全部"):
        assert client.post("/api/tags", json={"name": bad}).status_code == 400

    # 手動新增兩個標籤（不動硬碟資料夾）
    t1 = client.post("/api/tags", json={"name": "畫師A"}).json()
    t2 = client.post("/api/tags", json={"name": "精選"}).json()
    assert not (media_root / "畫師A").exists()

    # 查詢無標籤內容
    untagged_items = client.get("/api/media?untagged=true").json()["items"]
    assert len(untagged_items) == 2
    id_a, id_b = untagged_items[0]["id"], untagged_items[1]["id"]
    assert "photo_" not in untagged_items[0]["stream_url"]

    # photo_a 打雙標籤 (t1 + t2)，photo_b 只打 t1
    assert client.put(f"/api/media/{id_a}/tags", json={"tag_ids": [t1["id"], t2["id"]]}).status_code == 200
    assert client.post(
        "/api/media/tags/batch",
        json={"media_ids": [id_b], "add_tag_ids": [t1["id"]], "remove_tag_ids": []},
    ).status_code == 200

    # 無標籤應歸零
    assert client.get("/api/tags").json()["untagged"]["count"] == 0

    # 多標籤交集搜尋 (match=all)：同時含 t1 與 t2 僅 1 筆
    q_and = client.get(f"/api/media?tags={t1['id']},{t2['id']}&match=all").json()["items"]
    assert [i["id"] for i in q_and] == [id_a]

    # 多標籤聯集搜尋 (match=any)：含 t1 或 t2 共 2 筆
    q_or = client.get(f"/api/media?tags={t1['id']},{t2['id']}&match=any").json()["items"]
    assert len(q_or) == 2

    # 上傳專屬封面給標籤 -> 只存在 data/covers，不污染 media_root
    r_cov = client.post(
        f"/api/tags/{t1['id']}/cover/upload",
        files={"file": ("cover.png", _make_png_bytes((240, 200, 40)), "image/png")},
        data={"focal_x": "30", "focal_y": "70"},
    )
    assert r_cov.status_code == 200
    assert len(list((data_dir / "covers").iterdir())) == 1
    assert client.get(f"/api/tags/{t1['id']}/cover").status_code == 200

    # 刪除標籤 t2：不刪除原檔！id_a 仍保有 t1
    assert client.delete(f"/api/tags/{t2['id']}").status_code == 200
    assert (media_root / "photo_a.png").is_file()
    assert len(client.get(f"/api/media?tags={t1['id']}").json()["items"]) == 2

    # 刪除圖片進私密回收區 -> 復原時自動連同標籤 t1 一起救回！
    assert client.post("/api/media/delete", json={"media_ids": [id_a]}).status_code == 200
    trash_list = client.get("/api/trash").json()["items"]
    assert len(trash_list) == 1
    assert "畫師A" in trash_list[0]["original_tags_label"]
    trash_id = trash_list[0]["id"]

    assert client.post("/api/trash/restore", json={"trash_ids": [trash_id]}).status_code == 200
    restored_items = client.get(f"/api/media?tags={t1['id']}").json()["items"]
    assert len(restored_items) == 2

    # 再刪一次並模擬 7 天過期自動清除
    assert client.post("/api/media/delete", json={"media_ids": [restored_items[0]["id"]]}).status_code == 200
    with env["db"].session() as conn:
        conn.execute("UPDATE trash_items SET expires_at = ?", (time.time() - 10,))
    assert client.get("/api/trash").json()["items"] == []
    assert list((data_dir / "trash").iterdir()) == []


def test_legacy_folder_db_migrates_to_initial_tags(tmp_path: Path):
    """驗證舊版資料夾資料庫升級時，既有分類與自訂封面自動無痛轉為初始標籤。"""
    media_root = tmp_path / "media_root"
    data_dir = tmp_path / "data"
    (media_root / "舊分類").mkdir(parents=True)
    data_dir.mkdir(parents=True)
    (data_dir / "covers").mkdir(parents=True)
    (media_root / "舊分類" / "pic1.png").write_bytes(_make_png_bytes((50, 90, 200)))
    (data_dir / "covers" / "legacy_cov.webp").write_bytes(_make_png_bytes((90, 200, 50)))

    # 建立舊版資料夾架構 SQLite 資料表
    db_path = data_dir / "para.db"
    conn = sqlite3.connect(str(db_path))
    now = time.time()
    conn.executescript(
        """
        CREATE TABLE categories (
            id TEXT PRIMARY KEY,
            folder_name TEXT UNIQUE NOT NULL,
            cover_mode TEXT NOT NULL DEFAULT 'auto',
            cover_media_id TEXT,
            cover_file TEXT,
            focal_x REAL NOT NULL DEFAULT 50.0,
            focal_y REAL NOT NULL DEFAULT 50.0,
            cover_version INTEGER NOT NULL DEFAULT 1,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        );
        CREATE TABLE media_items (
            id TEXT PRIMARY KEY,
            rel_path TEXT UNIQUE NOT NULL,
            category_id TEXT NOT NULL,
            kind TEXT NOT NULL,
            ext TEXT NOT NULL,
            size INTEGER NOT NULL,
            mtime REAL NOT NULL,
            width INTEGER,
            height INTEGER,
            duration REAL,
            thumb_file TEXT,
            created_at REAL NOT NULL
        );
        """
    )
    st = (media_root / "舊分類" / "pic1.png").stat()
    conn.execute(
        "INSERT INTO categories VALUES ('cat_11223344', '舊分類', 'file', NULL, 'legacy_cov.webp', 25.0, 75.0, 3, ?, ?)",
        (now, now),
    )
    conn.execute(
        "INSERT INTO media_items VALUES ('m_old1', '舊分類/pic1.png', 'cat_11223344', 'image', '.png', ?, ?, NULL, NULL, NULL, NULL, ?)",
        (st.st_size, st.st_mtime, now),
    )
    conn.commit()
    conn.close()

    cfg = ConfigManager(config_path=data_dir / "config.json", data_dir=data_dir)
    cfg.update({"media_root": str(media_root)})
    db = Database(db_path)
    app = create_app(config=cfg, db=db, start_workers=False)
    client = TestClient(app, client=("127.0.0.1", 50000))
    _setup_and_login(client)

    tags_res = client.get("/api/tags").json()
    assert len(tags_res["tags"]) == 1
    migrated = tags_res["tags"][0]
    assert migrated["name"] == "舊分類"
    assert migrated["count"] == 1
    assert migrated["has_custom_cover"] is True
    assert migrated["focal_x"] == 25.0
    assert migrated["focal_y"] == 75.0

    # 遷移完成後再新丟資料夾進去 -> 不會自動變成新標籤，而是進「無標籤」
    (media_root / "新丟資料夾").mkdir()
    (media_root / "新丟資料夾" / "pic2.png").write_bytes(_make_png_bytes((180, 180, 180)))
    tags_after = client.get("/api/tags?refresh=true").json()
    assert len(tags_after["tags"]) == 1
    assert tags_after["untagged"]["count"] == 1


def test_video_range_stream_and_cover_frame(env):
    ffmpeg = resolve_ffmpeg_exe()
    if not ffmpeg:
        pytest.skip("ffmpeg not available")

    client: TestClient = env["client"]
    media_root: Path = env["media_root"]
    _setup_and_login(client)

    tag = client.post("/api/tags", json={"name": "Clips"}).json()
    mp4_path = media_root / "private_clip.mp4"
    subprocess.run(
        [
            ffmpeg,
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=blue:s=320x240:d=2",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(mp4_path),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    # 影片入庫後會由程式碼自動標上「影片」標籤
    tags_after = client.get("/api/tags?refresh=true").json()["tags"]
    video_tag = next(t for t in tags_after if t["name"] == "影片")
    items = client.get(f"/api/media?tags={video_tag['id']}").json()["items"]
    assert len(items) == 1
    vid = items[0]
    assert vid["kind"] == "video"
    assert video_tag["id"] in vid["tag_ids"]

    r_th = client.get(vid["thumb_url"])
    assert r_th.status_code == 200
    assert r_th.headers["content-type"] == "image/webp"

    r_part = client.get(vid["stream_url"], headers={"Range": "bytes=0-1023"})
    assert r_part.status_code == 206
    assert r_part.headers["content-range"].startswith("bytes 0-1023/")
    assert len(r_part.content) == 1024
    assert "private_clip" not in r_part.headers.get("content-disposition", "")

    r_frame = client.post(
        f"/api/tags/{tag['id']}/cover/from-video",
        json={"media_id": vid["id"], "timestamp_sec": 0.5, "focal_x": 45, "focal_y": 55},
    )
    assert r_frame.status_code == 200
    assert client.get(f"/api/tags/{tag['id']}/cover").status_code == 200


def test_ssrf_url_validation_and_cookies(env):
    client: TestClient = env["client"]
    _setup_and_login(client)

    for bad_url in (
        "http://127.0.0.1:8788/api/auth/status",
        "http://localhost:8788/",
        "https://100.64.0.10:8443/",
        "http://192.168.0.1/admin",
        "file:///C:/Windows/win.ini",
        "https://demo-pc.example.ts.net:8443/",
    ):
        with pytest.raises(ValueError):
            validate_download_url(bad_url)

    r_up = client.post(
        "/api/settings/cookies",
        json={"content": "# Netscape HTTP Cookie File\n.x.com\tTRUE\t/\tTRUE\t0\tauth_token\tSECRET_VAL"},
    )
    assert r_up.status_code == 200
    s = client.get("/api/settings").json()
    assert s["has_cookies"] is True
    assert "SECRET_VAL" not in str(s)
    assert client.delete("/api/settings/cookies").status_code == 200
    assert client.get("/api/settings").json()["has_cookies"] is False


def test_pwa_static_routes_and_share_target(env):
    client: TestClient = env["client"]
    for path, expected_ctype in (
        ("/", "text/html"),
        ("/share?text=https://example.com/pic.jpg", "text/html"),
        ("/manifest.webmanifest", "application/manifest+json"),
        ("/sw.js", "application/javascript"),
        ("/css/app.css", "text/css"),
        ("/js/api.js", "application/javascript"),
        ("/js/cover.js", "application/javascript"),
        ("/js/viewer.js", "application/javascript"),
        ("/js/ai_chat.js", "application/javascript"),
        ("/js/app.js", "application/javascript"),
        ("/icons/icon-192.png", "image/png"),
        ("/icons/icon-512.png", "image/png"),
        ("/icons/icon-maskable-512.png", "image/png"),
        ("/icons/tray.ico", "image/"),
        ("/favicon.ico", "image/"),
    ):
        r = client.get(path)
        assert r.status_code == 200, f"{path} returned {r.status_code}"
        assert expected_ctype in r.headers.get("content-type", ""), f"{path}: {r.headers.get('content-type')}"
        if path.startswith("/js/") or path.startswith("/css/"):
            assert "no-cache" in r.headers.get("cache-control", "")

    assert "/js/app.js?v=" in client.get("/").text
    assert "/css/app.css?v=" in client.get("/").text

    assert client.get("/", headers={"X-Forwarded-For": "100.64.0.99"}).status_code == 403


def test_native_biometric_unlock_and_blind_drop_tags(env, monkeypatch):
    import app.downloader as dl_mod

    monkeypatch.setattr(dl_mod, "validate_download_url", lambda u: (u.strip(), "x.com"))

    client: TestClient = env["client"]
    media_root: Path = env["media_root"]
    _setup_and_login(client)
    t1 = client.post("/api/tags", json={"name": "畫師收藏"}).json()
    t2 = client.post("/api/tags", json={"name": "最愛"}).json()

    client.patch("/api/settings", json={"tailscale_origin": "https://demo-pc.example.ts.net:8443"})
    pair_info = client.post("/api/auth/pair/start").json()
    phone = TestClient(env["app"], client=("127.0.0.1", 50002))
    phone_ip = {"X-Forwarded-For": "100.64.0.20"}
    r_pair = phone.post(
        "/api/auth/pair/complete",
        json={
            "code": pair_info["code"],
            "password": "StrongPass123!",
            "device_name": "Android Native",
            "native_client": True,
        },
        headers=phone_ip,
    )
    assert r_pair.status_code == 200
    pdata = r_pair.json()
    dev_id = pdata["device_id"]
    dev_token = pdata["device_token"]
    bio_token = pdata["biometric_token"]

    anon_native = TestClient(env["app"], client=("127.0.0.1", 50003))
    dev_headers = {"X-Forwarded-For": "100.64.0.20", "X-Para-Device": dev_token}

    assert anon_native.get("/api/tags", headers=dev_headers).status_code == 401

    # 未解鎖盲投即使帶 tag_ids，一律強制進「無標籤」
    r_drop = anon_native.post(
        "/api/drop",
        json={"url": "https://x.com/user/status/123456", "tag_ids": [t1["id"]]},
        headers=dev_headers,
    )
    assert r_drop.status_code == 200
    drop_data = r_drop.json()
    assert drop_data["target_label"] == "無標籤"
    job_id = drop_data["job_id"]

    # 硬體指紋解鎖 -> 事後補打多標籤（即使已下載完成也能自動補打！）
    r_unlock = anon_native.post(
        "/api/auth/native/unlock",
        json={"biometric_token": bio_token},
        headers=dev_headers,
    )
    assert r_unlock.status_code == 200

    (media_root / "downloaded_art.png").write_bytes(_make_png_bytes((12, 220, 180)))
    env["app"].state.media.sync_library(force=True)
    untagged_items = anon_native.get("/api/media?untagged=true", headers=dev_headers).json()["items"]
    saved_id = untagged_items[0]["id"]
    with env["db"].session() as conn:
        conn.execute(
            "UPDATE download_jobs SET status = 'done', saved_count = 1, saved_media_ids = ? WHERE id = ?",
            (f'["{saved_id}"]', job_id),
        )

    r_retag = anon_native.patch(
        f"/api/downloads/{job_id}/tags",
        json={"tag_ids": [t1["id"], t2["id"]]},
        headers=dev_headers,
    )
    assert r_retag.status_code == 200
    assert r_retag.json()["tagged"] == 1
    found = anon_native.get(f"/api/media?tags={t1['id']},{t2['id']}&match=all", headers=dev_headers).json()["items"]
    assert [i["id"] for i in found] == [saved_id]

    assert client.delete(f"/api/auth/devices/{dev_id}").status_code == 200
    assert anon_native.post("/api/drop", json={"url": "https://x.com/a/status/1"}, headers=dev_headers).status_code == 403
    assert anon_native.post("/api/auth/native/unlock", json={"biometric_token": bio_token}, headers=dev_headers).status_code == 403


def test_auto_format_tags_video_and_gif(tmp_path: Path):
    import json
    from PIL import Image

    media_root = tmp_path / "media_root"
    data_dir = tmp_path / "data"
    media_root.mkdir()
    data_dir.mkdir()
    cfg = ConfigManager(config_path=data_dir / "config.json", data_dir=data_dir)
    cfg.update(
        {
            "media_root": str(media_root),
            "allowed_ips": ["127.0.0.1", "::1"],
            "local_self_ips": ["127.0.0.1", "::1"],
            "ai_wd_enabled": True,
        }
    )
    db = Database(data_dir / "para.db")
    app = create_app(config=cfg, db=db, start_workers=False)
    app.state.ai_tagger.wd_tagger._predict_fn = lambda _img: {
        "rating": "general",
        "rating_score": 0.9,
        "characters": [],
        "general_tags": ["1girl", "solo"],
        "scored_tags": [{"tag": "1girl", "score": 0.95}],
    }
    client = TestClient(app, client=("127.0.0.1", 50014))
    _setup_and_login(client)

    # 先手動建既有「影片」「GIF」與一般標籤，確認程式自動複用不重複建立
    t_vid = client.post("/api/tags", json={"name": "影片"}).json()
    t_gif = client.post("/api/tags", json={"name": "GIF"}).json()
    t_custom = client.post("/api/tags", json={"name": "精選"}).json()

    # 準備真 GIF 位元組與假 mp4（僅測掃描格式識別）與靜態 PNG
    gif_buf = io.BytesIO()
    Image.new("RGB", (16, 16), (120, 40, 200)).save(gif_buf, format="GIF")
    gif_bytes = gif_buf.getvalue()

    (media_root / "clip.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42")
    (media_root / "anim.gif").write_bytes(gif_bytes)
    (media_root / "still.png").write_bytes(_make_png_bytes((90, 140, 200)))

    tags_res = client.get("/api/tags?refresh=true").json()
    by_name = {t["name"]: t for t in tags_res["tags"]}
    assert len(tags_res["tags"]) == 3  # 不重複建「影片」「GIF」
    assert by_name["影片"]["id"] == t_vid["id"]
    assert by_name["影片"]["count"] == 1
    assert by_name["GIF"]["id"] == t_gif["id"]
    assert by_name["GIF"]["count"] == 1
    assert tags_res["untagged"]["count"] == 1  # 僅靜態 PNG 留於無標籤

    # 上傳 GIF 同時帶「精選」標籤：必須同時保留「GIF」與「精選」
    r_up = client.post(
        "/api/media/upload",
        files=[("files", ("upload_anim.gif", gif_bytes, "image/gif"))],
        data={"tag_ids": json.dumps([t_custom["id"]])},
    )
    assert r_up.status_code == 200
    up_tags = set(r_up.json()["saved"][0]["tag_ids"])
    assert {t_gif["id"], t_custom["id"]}.issubset(up_tags)

    # 確認 WD 純碼萃取刻意排除影片與 GIF，只計入 1 張靜態圖片
    wd_st = client.get("/api/ai/wd/status").json()
    assert wd_st["total_images"] == 1
    assert wd_st["unscanned_images"] == 1

    assert client.post("/api/ai/wd/extract", json={"force": False, "auto_apply_rules": False}).status_code == 200
    for _ in range(60):
        st_now = client.get("/api/ai/wd/status").json()
        if not st_now["running"] and st_now["last_finished_at"]:
            break
        time.sleep(0.03)
    assert st_now["scanned_images"] == 1
    assert st_now["unscanned_images"] == 0
    with db.read() as conn:
        vid_scanned = conn.execute("SELECT wd_scanned_at FROM media_items WHERE rel_path = 'clip.mp4'").fetchone()[0]
        gif_scanned = conn.execute("SELECT wd_scanned_at FROM media_items WHERE rel_path = 'anim.gif'").fetchone()[0]
    assert vid_scanned is None
    assert gif_scanned is None
    db.close()


def test_triage_patch_tag_merge_and_remote_ollama_guard(tmp_path: Path):
    """驗證 Triage 增量轉人工／否決黑名單擋重貼、標籤合併、三欄描寫設定與遠端不可改本機 Ollama URL 防護。"""
    media_root = tmp_path / "media_root"
    data_dir = tmp_path / "data"
    media_root.mkdir()
    data_dir.mkdir()
    cfg = ConfigManager(config_path=data_dir / "config.json", data_dir=data_dir)
    cfg.update(
        {
            "media_root": str(media_root),
            "allowed_ips": ["127.0.0.1", "::1", "100.64.0.20"],
            "local_self_ips": ["127.0.0.1", "::1"],
            "ai_wd_enabled": True,
        }
    )
    db = Database(data_dir / "para.db")
    app = create_app(config=cfg, db=db, start_workers=False)
    app.state.ai_tagger.wd_tagger._predict_fn = lambda _img: {
        "rating": "questionable",
        "rating_score": 0.9,
        "characters": [],
        "general_tags": ["1girl", "black thighhighs", "pleated skirt"],
        "scored_tags": [
            {"tag": "black thighhighs", "score": 0.95},
            {"tag": "pleated skirt", "score": 0.88},
        ],
    }
    client = TestClient(app, client=("127.0.0.1", 50020))
    assert client.get("/api/ai/status").status_code == 401
    _setup_and_login(client)

    t1 = client.post("/api/tags", json={"name": "海景"}).json()
    t2 = client.post("/api/tags", json={"name": "水手服"}).json()
    t3 = client.post("/api/tags", json={"name": "私人最愛"}).json()

    # 設定三欄描寫規則、WD 純碼規則與停用 t3
    assert client.patch(
        f"/api/tags/{t1['id']}",
        json={"pinned": True, "ai_rule_include": "過膝黑色絲襪", "ai_rule_exclude": "室內與長褲", "ai_rule_notes": "thighhighs"},
    ).status_code == 200
    assert client.patch(f"/api/tags/{t3['id']}", json={"ai_enabled": False}).status_code == 200
    assert client.put(
        f"/api/ai/wd/tags/{t1['id']}/rule",
        json={"must": ["black thighhighs"], "any": [], "not_tags": [], "min_score": 0.35, "enabled": True},
    ).status_code == 200
    assert client.put(
        f"/api/ai/wd/tags/{t2['id']}/rule",
        json={"must": ["pleated skirt"], "any": [], "not_tags": [], "min_score": 0.35, "enabled": True},
    ).status_code == 200

    r_up = client.post(
        "/api/media/upload",
        files=[("files", ("art.png", _make_png_bytes((40, 30, 60)), "image/png"))],
        data={"tag_ids": "[]"},
    )
    mid = r_up.json()["saved"][0]["id"]

    # WD 萃取＋純碼分類貼上兩個 source='ai' 標籤
    assert client.post("/api/ai/wd/analyze", json={"only_untagged": True}).status_code == 200
    for _ in range(60):
        st = client.get("/api/ai/wd/status").json()
        if not st["running"] and st["last_finished_at"]:
            break
        time.sleep(0.03)

    # 查詢 AI 待審核清單應看到該筆，且 tag_details 標記 source='ai'
    pending = client.get("/api/media?ai_filter=ai_pending").json()["items"]
    assert len(pending) == 1
    assert pending[0]["has_ai_tags"] is True
    assert set(pending[0]["tag_ids"]) == {t1["id"], t2["id"]}
    assert all(d["source"] == "ai" for d in pending[0]["tag_details"])

    # Triage 增量操作：拔掉錯標 t2（自動寫入否決黑名單）並確認 t1 轉為手動標
    r_patch = client.patch(
        f"/api/media/{mid}/tags",
        json={"remove_tag_ids": [t2["id"]], "confirm_ai_tag_ids": [t1["id"]], "mark_reviewed": True},
    )
    assert r_patch.status_code == 200
    assert r_patch.json()["tag_ids"] == [t1["id"]]
    assert r_patch.json()["tag_details"][0]["source"] == "manual"
    assert r_patch.json()["reviewed_at"] is not None

    # 再次執行全庫純碼分類：已否決的 t2 絕不會被貼回
    assert client.post("/api/ai/wd/classify", json={"dry_run": False}).status_code == 200
    item_after = next(x for x in client.get("/api/media").json()["items"] if x["id"] == mid)
    assert item_after["tag_ids"] == [t1["id"]]

    # 標籤合併（t2 併入 t1，不刪圖）
    r_merge = client.post("/api/tags/merge", json={"source_tag_ids": [t2["id"]], "target_tag_id": t1["id"]})
    assert r_merge.status_code == 200
    assert len(client.get("/api/tags").json()["tags"]) == 2

    # 已登入遠端手機不可改本機 Ollama URL（403 防護）
    client.patch("/api/settings", json={"tailscale_origin": "https://demo-pc.example.ts.net:8443"})
    pair = client.post("/api/auth/pair/start").json()
    remote = TestClient(app, client=("127.0.0.1", 50012))
    remote_headers = {"X-Forwarded-For": "100.64.0.20"}
    assert (
        remote.post(
            "/api/auth/pair/complete",
            json={"code": pair["code"], "password": "StrongPass123!", "device_name": "Phone"},
            headers=remote_headers,
        ).status_code
        == 200
    )
    assert (
        remote.patch(
            "/api/settings",
            json={"ai_ollama_url": "http://evil.example:11434"},
            headers=remote_headers,
        ).status_code
        == 403
    )
    db.close()


def test_blur_preview_batch_thumbs_and_undo_trash(env):
    """驗證預覽圖霧化降解析（比原圖小很多）、批次二進位縮圖與刪除回傳 trash_ids。"""
    import struct

    client: TestClient = env["client"]
    _setup_and_login(client)

    # 造一張含漸層細節的高解析合成圖測壓縮比
    img = Image.new("RGB", (800, 1000))
    px = img.load()
    for y in range(0, 1000, 2):
        for x in range(0, 800, 2):
            v = ((x * 7 + y * 13) % 255, (x * 3 + y * 5) % 255, (x + y) % 255)
            px[x, y] = v
            px[x + 1, y] = v
            px[x, y + 1] = v
            px[x + 1, y + 1] = v
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    r_up = client.post(
        "/api/media/upload",
        files=[("files", ("detail.png", buf.getvalue(), "image/png"))],
        data={"tag_ids": "[]"},
    )
    mid = r_up.json()["saved"][0]["id"]

    r_clear = client.get(f"/api/media/{mid}/thumb?mode=clear")
    r_blur = client.get(f"/api/media/{mid}/thumb?mode=blur&blur_level=medium")
    assert r_clear.status_code == 200 and r_blur.status_code == 200
    assert r_blur.headers["content-type"] == "image/webp"
    assert len(r_blur.content) < len(r_clear.content)

    # 測試批次二進位縮圖端點
    r_batch = client.post("/api/media/thumbs/batch", json={"media_ids": [mid], "mode": "blur"})
    assert r_batch.status_code == 200
    raw = r_batch.content
    id_len = struct.unpack(">I", raw[:4])[0]
    got_id = raw[4 : 4 + id_len].decode("utf-8")
    img_len = struct.unpack(">I", raw[4 + id_len : 8 + id_len])[0]
    got_img = raw[8 + id_len : 8 + id_len + img_len]
    assert got_id == mid
    assert got_img == r_blur.content

    # 測試刪除回傳 trash_ids 供 1 鍵撤銷還原
    r_del = client.post("/api/media/delete", json={"media_ids": [mid]})
    assert r_del.status_code == 200
    trash_ids = r_del.json()["trash_ids"]
    assert len(trash_ids) == 1
    assert client.post("/api/trash/restore", json={"trash_ids": trash_ids}).status_code == 200
    assert len(client.get("/api/media?untagged=true").json()["items"]) == 1


def test_ssd_session_throttle_and_modular_assets(env):
    """驗證 Session 寫入節流（防 SSD 寫入放大）與合併 CSS / 模組化 ESM 路由正常回應。"""
    client: TestClient = env["client"]
    _setup_and_login(client)

    with env["db"].read() as conn:
        t0 = conn.execute("SELECT last_active_at FROM sessions LIMIT 1").fetchone()[0]

    # 連續發 15 次請求，Session 活躍時間留在 RAM，不應反覆落盤寫 SQLite
    for _ in range(15):
        assert client.get("/api/tags").status_code == 200

    with env["db"].read() as conn:
        t1 = conn.execute("SELECT last_active_at FROM sessions LIMIT 1").fetchone()[0]
    assert t1 == t0

    # 驗證單請求合併 CSS 包含新版模組樣式
    css_resp = client.get("/css/app.css")
    assert css_resp.status_code == 200
    assert ".ts-sheet" in css_resp.text
    assert ".tr-shell" in css_resp.text
    assert "content-visibility: auto" in css_resp.text

    # 驗證所有拆出的關鍵前端 ESM 子模組可正常提供且帶 no-cache
    for js_path in (
        "/js/core/dom.js",
        "/js/core/store.js",
        "/js/core/thumb_cache.js",
        "/js/core/modal_manager.js",
        "/js/core/undo_stack.js",
        "/js/ui/icons.js",
        "/js/ui/toast.js",
        "/js/ui/tag_chip_picker.js",
        "/js/features/tag_studio.js",
        "/js/features/triage.js",
        "/js/features/home_view.js",
        "/js/features/gallery_view.js",
        "/js/features/settings_sheet.js",
        "/js/features/logic_rules_sheet.js",
    ):
        r = client.get(js_path)
        assert r.status_code == 200, js_path
        assert "no-cache" in r.headers.get("cache-control", "")


def test_tag_logic_gates_chain_manual_batch_ai_and_apply(tmp_path: Path):
    """驗證標籤邏輯門（有 A 就有 B、有 B 則無 C、A 與 B 互斥、多條件且）涵蓋手動/批量/WD 與全庫套用。"""
    media_root = tmp_path / "media_root"
    data_dir = tmp_path / "data"
    media_root.mkdir()
    data_dir.mkdir()
    cfg = ConfigManager(config_path=data_dir / "config.json", data_dir=data_dir)
    cfg.update(
        {
            "media_root": str(media_root),
            "allowed_ips": ["127.0.0.1", "::1"],
            "local_self_ips": ["127.0.0.1", "::1"],
            "ai_wd_enabled": True,
        }
    )
    db = Database(data_dir / "para.db")

    app = create_app(config=cfg, db=db, start_workers=False)
    # Mock WD 同時對測試圖命中「夕陽海景」高分與「室內」低分，驗證邏輯門自動補齊 B 並濾掉 C
    app.state.ai_tagger.wd_tagger._predict_fn = lambda _img: {
        "rating": "questionable",
        "rating_score": 0.9,
        "characters": [],
        "general_tags": ["1girl", "black thighhighs", "socks"],
        "scored_tags": [
            {"tag": "black thighhighs", "score": 0.92},
            {"tag": "socks", "score": 0.78},
        ],
    }
    client = TestClient(app, client=("127.0.0.1", 50025))
    _setup_and_login(client)

    ta = client.post("/api/tags", json={"name": "夕陽海景"}).json()
    tb = client.post("/api/tags", json={"name": "海景"}).json()
    tc = client.post("/api/tags", json={"name": "室內"}).json()
    td = client.post("/api/tags", json={"name": "插畫"}).json()
    te = client.post("/api/tags", json={"name": "黑白"}).json()
    tf = client.post("/api/tags", json={"name": "精選風景"}).json()
    tvid = client.post("/api/tags", json={"name": "影片"}).json()

    # 1. 建立連鎖邏輯門：有 A(夕陽海景) → 就有 B(海景)；有 B(海景) → 就無 C(室內)
    r1 = client.post(
        "/api/tags/logic-rules",
        json={"rule_type": "implies", "source_tag_ids": [ta["id"]], "target_tag_id": tb["id"]},
    )
    assert r1.status_code == 200
    r2 = client.post(
        "/api/tags/logic-rules",
        json={"rule_type": "excludes", "source_tag_ids": [tb["id"]], "target_tag_id": tc["id"]},
    )
    assert r2.status_code == 200
    # 雙向互斥：D(插畫) ↔ E(黑白)
    r3 = client.post(
        "/api/tags/logic-rules",
        json={"rule_type": "mutex", "source_tag_ids": [td["id"]], "target_tag_id": te["id"]},
    )
    assert r3.status_code == 200
    # 多條件且：有 B(海景) 且 D(插畫) → 就有 F(精選風景)
    r4 = client.post(
        "/api/tags/logic-rules",
        json={"rule_type": "implies", "source_tag_ids": [tb["id"], td["id"]], "target_tag_id": tf["id"]},
    )
    assert r4.status_code == 200

    # 防呆驗證：禁止自指、重複、直接矛盾、系統格式標籤當目標
    assert client.post("/api/tags/logic-rules", json={"rule_type": "implies", "source_tag_ids": [ta["id"]], "target_tag_id": ta["id"]}).status_code == 400
    assert client.post("/api/tags/logic-rules", json={"rule_type": "excludes", "source_tag_ids": [ta["id"]], "target_tag_id": tb["id"]}).status_code == 400
    assert client.post("/api/tags/logic-rules", json={"rule_type": "mutex", "source_tag_ids": [te["id"]], "target_tag_id": td["id"]}).status_code == 400
    assert client.post("/api/tags/logic-rules", json={"rule_type": "excludes", "source_tag_ids": [ta["id"]], "target_tag_id": tvid["id"]}).status_code == 400

    assert client.get("/api/tags").json()["logic_rules_count"] == 4

    # 2. 上傳 3 張測試圖
    mids = []
    for i in range(3):
        up = client.post(
            "/api/media/upload",
            files=[("files", (f"lg{i}.png", _make_png_bytes((30 + i * 40, 80, 120)), "image/png"))],
            data={"tag_ids": "[]"},
        )
        assert up.status_code == 200
        mids.append(up.json()["saved"][0]["id"])

    # 3. 測試單張連鎖：先設為 [C(室內), E(黑白)]，再 PATCH 加上 A(夕陽海景) 與 D(插畫)
    assert client.put(f"/api/media/{mids[0]}/tags", json={"tag_ids": [tc["id"], te["id"]]}).status_code == 200
    r_patch = client.patch(
        f"/api/media/{mids[0]}/tags",
        json={"add_tag_ids": [ta["id"], td["id"]]},
    )
    assert r_patch.status_code == 200
    p_data = r_patch.json()
    # 應該連鎖補上 B(海景) 與 F(精選風景)，同時移除 C(室內) 與互斥舊標 E(黑白)！
    assert set(p_data["tag_ids"]) == {ta["id"], tb["id"], td["id"], tf["id"]}
    assert set(p_data["logic_added_names"]) == {"海景", "精選風景"}
    assert set(p_data["logic_removed_names"]) == {"室內", "黑白"}

    # 4. 測試批量上標籤聯動 + apply_logic=False 撤銷精準還原
    assert client.put(f"/api/media/{mids[1]}/tags", json={"tag_ids": [tc["id"]]}).status_code == 200
    r_batch = client.post(
        "/api/media/tags/batch",
        json={"media_ids": [mids[1]], "add_tag_ids": [ta["id"]]},
    )
    assert r_batch.status_code == 200
    b_data = r_batch.json()
    assert set(b_data["item_tags_map"][mids[1]]["tag_ids"]) == {ta["id"], tb["id"]}
    assert "海景" in b_data["logic_added_names"]
    assert "室內" in b_data["logic_removed_names"]

    # apply_logic=False 模擬 Undo 還原回 [A, C] 不應觸發邏輯門
    r_undo = client.put(
        f"/api/media/{mids[1]}/tags",
        json={"tag_ids": [ta["id"], tc["id"]], "apply_logic": False},
    )
    assert set(r_undo.json()["tag_ids"]) == {ta["id"], tc["id"]}

    # 5. 測試全庫乾跑預覽與套用：mids[1] 目前處於違規態 [A, C]，應預覽出影響 1 項 (+B, -C)
    r_prev = client.post("/api/tags/logic-rules/apply", json={"dry_run": True})
    assert r_prev.status_code == 200
    assert r_prev.json()["affected_media"] == 1
    assert r_prev.json()["total_added"] == 1
    assert r_prev.json()["total_removed"] == 1

    r_apply = client.post("/api/tags/logic-rules/apply", json={"dry_run": False})
    assert r_apply.status_code == 200
    assert r_apply.json()["affected_media"] == 1
    assert client.post("/api/tags/logic-rules/apply", json={"dry_run": True}).json()["affected_media"] == 0

    # 6. 測試 WD 純碼分類自動套用邏輯門（WD 同時命中 A 與 C → 自動補 B 並濾掉 C）
    assert client.put(
        f"/api/ai/wd/tags/{ta['id']}/rule",
        json={"must": ["black thighhighs"], "any": [], "not_tags": [], "min_score": 0.35, "enabled": True},
    ).status_code == 200
    assert client.put(
        f"/api/ai/wd/tags/{tc['id']}/rule",
        json={"must": ["socks"], "any": [], "not_tags": [], "min_score": 0.35, "enabled": True},
    ).status_code == 200
    assert client.post("/api/ai/wd/analyze", json={"only_untagged": True}).status_code == 200
    for _ in range(60):
        st = client.get("/api/ai/wd/status").json()
        if not st["running"] and st["last_finished_at"]:
            break
        time.sleep(0.03)
    m2_item = next(x for x in client.get("/api/media").json()["items"] if x["id"] == mids[2])
    assert set(m2_item["tag_ids"]) == {ta["id"], tb["id"]}

    # 7. 刪除標籤時自動清理引用到該標籤的邏輯門
    assert client.delete(f"/api/tags/{tf['id']}").status_code == 200
    assert len(client.get("/api/tags/logic-rules").json()["rules"]) == 3
    db.close()


def test_pixiv_web_downloader_single_manga_ugoira_and_auth(tmp_path: Path):
    """驗證 Pixiv 網頁原生下載器（支援多頁原圖、動圖 Ugoira 轉檔、#HttpOnly_ Cookie 與明確登入錯誤）。"""
    import asyncio
    import json
    import zipfile
    import httpx
    from app.services.pixiv_downloader import (
        PixivDownloadError,
        download_pixiv_artwork,
        extract_pixiv_illust_id,
        load_netscape_cookies,
    )

    # 1. 各類 Pixiv 網址 ID 擷取
    assert extract_pixiv_illust_id("https://www.pixiv.net/artworks/123456789") == "123456789"
    assert extract_pixiv_illust_id("https://www.pixiv.net/en/artworks/987654321#big_0") == "987654321"
    assert extract_pixiv_illust_id("https://www.pixiv.net/member_illust.php?mode=medium&illust_id=555666") == "555666"
    assert extract_pixiv_illust_id("https://www.pixiv.net/i/777888") == "777888"
    assert extract_pixiv_illust_id("https://example.com/artworks/123") is None

    # 2. Netscape cookies.txt 解析（相容 #HttpOnly_ 並隔離非 Pixiv 網域）
    ck_path = tmp_path / "cookies.txt"
    ck_path.write_text(
        "# Netscape HTTP Cookie File\n"
        "#HttpOnly_.pixiv.net\tTRUE\t/\tTRUE\t0\tPHPSESSID\t12345_secret_token\n"
        ".pixiv.net\tTRUE\t/\tFALSE\t0\tdevice_token\tabcdef\n"
        ".other-site.com\tTRUE\t/\tTRUE\t0\tleak_me\tNOPE\n",
        encoding="utf-8",
    )
    loaded = load_netscape_cookies(ck_path)
    assert loaded == {"PHPSESSID": "12345_secret_token", "device_token": "abcdef"}

    # 準備合成圖片與 Ugoira ZIP
    p0_bytes = _make_png_bytes((20, 120, 200))
    p1_bytes = _make_png_bytes((200, 60, 80))
    ug_buf = io.BytesIO()
    with zipfile.ZipFile(ug_buf, "w") as zf:
        zf.writestr("000000.png", p0_bytes)
        zf.writestr("000001.png", p1_bytes)
    ug_zip_bytes = ug_buf.getvalue()

    seen_referers: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        u = str(request.url)
        if "i.pximg.net" in u:
            seen_referers.append(request.headers.get("referer", ""))
            if u.endswith("p0.png"):
                return httpx.Response(200, content=p0_bytes, headers={"content-type": "image/png"})
            if u.endswith("p1.png"):
                return httpx.Response(200, content=p1_bytes, headers={"content-type": "image/png"})
            if u.endswith("ugoira.zip"):
                return httpx.Response(200, content=ug_zip_bytes, headers={"content-type": "application/zip"})
        if "/ajax/illust/111/pages" in u:
            return httpx.Response(
                200,
                json={
                    "error": False,
                    "body": [
                        {"urls": {"original": "https://i.pximg.net/img-original/img/111_p0.png"}},
                        {"urls": {"original": "https://i.pximg.net/img-original/img/111_p1.png"}},
                    ],
                },
            )
        if "/ajax/illust/111" in u:
            return httpx.Response(200, json={"error": False, "body": {"illustType": 1, "pageCount": 2}})
        if "/ajax/illust/222/ugoira_meta" in u:
            return httpx.Response(
                200,
                json={
                    "error": False,
                    "body": {
                        "originalSrc": "https://i.pximg.net/img-zip-ugoira/img/222_ugoira.zip",
                        "frames": [{"file": "000000.png", "delay": 80}, {"file": "000001.png", "delay": 80}],
                    },
                },
            )
        if "/ajax/illust/222" in u:
            return httpx.Response(200, json={"error": False, "body": {"illustType": 2, "pageCount": 1}})
        if "/ajax/illust/333" in u:
            return httpx.Response(200, json={"error": True, "message": "Login required"})
        return httpx.Response(404)

    async def _run_cases():
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            # 3. 多頁圖集下載（驗證 Referer 必帶與兩頁原圖皆落地）
            st1 = tmp_path / "st1"
            st1.mkdir()
            files1 = await download_pixiv_artwork(
                "https://www.pixiv.net/artworks/111",
                st1,
                ck_path,
                http_client=client,
            )
            assert len(files1) == 2
            assert all(f.is_file() and f.stat().st_size > 0 for f in files1)
            assert seen_referers and all(r == "https://www.pixiv.net/" for r in seen_referers)

            # 4. 動圖 Ugoira 下載與轉檔（測 ffmpeg 與無 ffmpeg GIF fallback）
            st2 = tmp_path / "st2"
            st2.mkdir()
            files2 = await download_pixiv_artwork(
                "https://www.pixiv.net/artworks/222",
                st2,
                ck_path,
                http_client=client,
                ffmpeg_exe="",
            )
            assert len(files2) == 1
            assert files2[0].suffix.lower() == ".gif"
            assert files2[0].stat().st_size > 0

            # 5. 未登入錯誤需回報明確 PHPSESSID 提示
            st3 = tmp_path / "st3"
            st3.mkdir()
            with pytest.raises(PixivDownloadError) as exc_info:
                await download_pixiv_artwork(
                    "https://www.pixiv.net/artworks/333",
                    st3,
                    None,
                    http_client=client,
                )
            assert "PHPSESSID" in str(exc_info.value)

    asyncio.run(_run_cases())


def test_download_history_search_pagination_and_source_url_backfill(tmp_path: Path):
    import json

    media_root = tmp_path / "media_root"
    data_dir = tmp_path / "data"
    media_root.mkdir()
    data_dir.mkdir()
    (media_root / "img_a.png").write_bytes(_make_png_bytes((30, 80, 120)))
    (media_root / "img_b.png").write_bytes(_make_png_bytes((120, 60, 40)))

    cfg = ConfigManager(config_path=data_dir / "config.json", data_dir=data_dir)
    cfg.update(
        {
            "media_root": str(media_root),
            "allowed_ips": ["127.0.0.1", "::1"],
            "local_self_ips": ["127.0.0.1", "::1"],
        }
    )
    db = Database(data_dir / "para.db")
    app = create_app(config=cfg, db=db, start_workers=False)
    app.state.media.sync_library(force=True)
    items = app.state.media.query_media()["items"]
    assert len(items) == 2
    mid_a, mid_b = items[0]["id"], items[1]["id"]

    # 插入 3 筆模擬歷史下載紀錄（2 筆 done、1 筆 error），並重置 backfill 標記測試啟動回填
    now = time.time()
    with db.session() as conn:
        conn.execute(
            """
            INSERT INTO download_jobs
                (id, url, url_host, target_category_id, target_category_name, target_tag_ids, target_tag_names,
                 status, engine, saved_count, saved_media_ids, error, created_at, finished_at)
            VALUES
                ('job_1', 'https://www.pixiv.net/artworks/123456', 'www.pixiv.net', '', '插畫', '[]', '["插畫"]',
                 'done', 'pixiv-web', 1, ?, NULL, ?, ?),
                ('job_2', 'https://x.com/artist_demo/status/98765', 'x.com', '', '無標籤', '[]', '[]',
                 'done', 'gallery-dl', 1, ?, NULL, ?, ?),
                ('job_3', 'https://example.org/broken/item', 'example.org', '', '無標籤', '[]', '[]',
                 'error', NULL, 0, '[]', '連線逾時', ?, ?)
            """,
            (
                json.dumps([mid_a]), now - 30, now - 25,
                json.dumps([mid_b]), now - 20, now - 15,
                now - 10, now - 9,
            ),
        )
        conn.execute("DELETE FROM schema_meta WHERE key = 'source_url_backfill_v1'")
    db.close()

    # 重新開啟 Database 觸發一次性 source_url 回填
    db2 = Database(data_dir / "para.db")
    app2 = create_app(config=cfg, db=db2, start_workers=False)
    client = TestClient(app2, client=("127.0.0.1", 50099))
    assert client.post("/api/auth/setup", json={"password": "StrongPass123!"}).status_code == 200

    # 1. 關鍵字搜尋（作品 ID、標籤名、錯誤訊息）與狀態篩選與分頁
    r_all = client.get("/api/downloads?limit=2&offset=0").json()
    assert r_all["total"] == 3
    assert len(r_all["jobs"]) == 2
    assert r_all["has_more"] is True
    r_page2 = client.get("/api/downloads?limit=2&offset=2").json()
    assert len(r_page2["jobs"]) == 1
    assert r_page2["has_more"] is False

    r_q_id = client.get("/api/downloads?q=123456").json()
    assert r_q_id["total"] == 1
    assert r_q_id["jobs"][0]["id"] == "job_1"
    assert r_q_id["jobs"][0]["saved_media_ids"] == [mid_a]

    r_q_tag = client.get("/api/downloads?q=插畫").json()
    assert r_q_tag["total"] == 1 and r_q_tag["jobs"][0]["id"] == "job_1"

    r_err = client.get("/api/downloads?status=error").json()
    assert r_err["total"] == 1 and r_err["jobs"][0]["id"] == "job_3"

    # 2. by-ids 反查與 source_url 回填驗證
    r_by = client.get(f"/api/media/by-ids?ids={mid_b},{mid_a}").json()["items"]
    assert [x["id"] for x in r_by] == [mid_b, mid_a]
    assert r_by[0]["source_url"] == "https://x.com/artist_demo/status/98765"
    assert r_by[1]["source_url"] == "https://www.pixiv.net/artworks/123456"

    # 3. 清除下載紀錄後，圖庫項目本體上的 source_url 仍必須完整保留
    assert client.delete("/api/downloads").status_code == 200
    assert client.get("/api/downloads").json()["total"] == 0
    r_after = client.get(f"/api/media/by-ids?ids={mid_a}").json()["items"]
    assert len(r_after) == 1
    assert r_after[0]["source_url"] == "https://www.pixiv.net/artworks/123456"
    db2.close()


def test_local_manual_lock_only_vs_remote_strict_idle_lock(env):
    """驗證電腦本機端放寬為僅手動上鎖（長效 session），遠端手機端維持嚴格閒置過期。"""
    app = env["app"]
    db = env["db"]
    local = TestClient(app, client=("127.0.0.1", 50101))
    assert local.post("/api/auth/setup", json={"password": "StrongPass123!"}).status_code == 200
    assert local.patch("/api/settings", json={"idle_lock_seconds": 60}).status_code == 200

    st_local = local.get("/api/auth/status").json()
    assert st_local["is_local"] is True
    assert st_local["manual_lock_only"] is True
    assert st_local["authenticated"] is True

    # 電腦本機端 Session 應為長效（>> 60s），模擬閒置 10 分鐘後仍有效，且呼叫手動上鎖會立即失效
    now = time.time()
    with db.read() as conn:
        local_rows = conn.execute("SELECT expires_at FROM sessions WHERE ip = '127.0.0.1'").fetchall()
    assert local_rows and all((r["expires_at"] - now) > 86400 for r in local_rows)

    # 配對遠端手機裝置（100.64.0.20）
    local.patch("/api/settings", json={"tailscale_origin": "https://demo-pc.example.ts.net:8443"})
    pair = local.post("/api/auth/pair/start").json()
    remote = TestClient(app, client=("127.0.0.1", 50102))
    r_headers = {"X-Forwarded-For": "100.64.0.20"}
    assert (
        remote.post(
            "/api/auth/pair/complete",
            json={"code": pair["code"], "password": "StrongPass123!", "device_name": "Android Device"},
            headers=r_headers,
        ).status_code
        == 200
    )

    st_remote = remote.get("/api/auth/status", headers=r_headers).json()
    assert st_remote["is_local"] is False
    assert st_remote["manual_lock_only"] is False
    assert st_remote["authenticated"] is True

    with db.read() as conn:
        remote_rows = conn.execute("SELECT expires_at FROM sessions WHERE ip = '100.64.0.20'").fetchall()
    assert remote_rows and all(10 <= (r["expires_at"] - now) <= 120 for r in remote_rows)

    # 手動上鎖在電腦端依然立即生效
    assert local.post("/api/auth/lock").status_code == 200
    assert local.get("/api/auth/status").json()["authenticated"] is False
    assert local.get("/api/tags").status_code == 401


def test_repetition_loop_guard_sampling_and_stream_recovery(tmp_path: Path):
    """驗證防復讀雙重護欄：單字/詞組/整句復讀偵測修剪、正常文句零誤殺、JSON 容錯與串流復讀重寫／煞車修剪。"""
    import json
    from app.services.ai_game_engine import extract_json_object
    from app.services.ai_runtime import RepetitionLoopGuard, apply_anti_repeat_options

    # 0. 互動引擎 JSON 容錯萃取（去 <think>、換行與尾逗號）
    messy = '<think>考慮 {bad} 狀態</think>\n```json\n{\n  "patience_delta": -20,\n  "status": "NEGOTIATING",\n}\n```'
    parsed_obj = extract_json_object(messy)
    assert parsed_obj == {"patience_delta": -20, "status": "NEGOTIATING"}

    # 1. 正常繁中成人對話、標點、Danbooru 詞與 JSON 絕不誤殺
    for normal in (
        "她輕輕咬住下唇，呼吸變得急促……「嗯……別、別碰那裡……」隨後眼角泛紅微微顫抖。",
        "1girl, solo, black thighhighs, garter straps, pleated skirt, blush, looking at viewer",
        json.dumps({"include": "穿著黑色過膝絲襪與百褶裙", "exclude": "室內與長褲", "notes": "black thighhighs, skirt"}, ensure_ascii=False),
        "| 項目 | 說明 | 備註 |\n| --- | --- | --- |\n| 畫風 | 插畫 | 清晰 |",
    ):
        g = RepetitionLoopGuard()
        for ch in normal:
            assert g.feed(ch) is False, f"正常內容遭誤判：{normal[:40]}"

    # 2. 單字元洗版即時煞車並修剪
    g1 = RepetitionLoopGuard()
    hit1 = False
    for ch in "她微微喘息著，好燙" + ("啊" * 20):
        if g1.feed(ch):
            hit1 = True
            break
    assert hit1 is True
    assert g1.clean_text() == "她微微喘息著，好燙啊"

    # 3. 詞組與整句循環復讀即時煞車並只留 1 份正常內容
    g2 = RepetitionLoopGuard()
    assert g2.feed("前文鋪陳。" + ("輕輕顫抖著，" * 6)) is True
    assert g2.clean_text() == "前文鋪陳。輕輕顫抖著，"

    g3 = RepetitionLoopGuard()
    sent = "她的眼神迷離而濕潤，雙唇微張著低聲喘息。"
    assert g3.feed("開場。" + (sent * 3)) is True
    assert g3.clean_text() == f"開場。{sent}"

    # 4. 採樣護欄自動補齊 repeat_penalty / repeat_last_n / presence_penalty / min_p / num_predict
    p_text = apply_anti_repeat_options({"model": "x", "options": {"temperature": 0.6}})
    assert p_text["options"]["repeat_penalty"] >= 1.1
    assert p_text["options"]["repeat_last_n"] >= 128
    assert p_text["options"]["presence_penalty"] > 0
    assert p_text["options"]["num_predict"] > 0
    p_strong = apply_anti_repeat_options(p_text, strong=True)
    assert p_strong["options"]["repeat_penalty"] >= 1.2

    # 5. 端到端驗證：主頁 AI 串流開頭復讀自動加強抑制重寫；尾段復讀送出 replace 修剪事件
    media_root = tmp_path / "media_root"
    data_dir = tmp_path / "data"
    media_root.mkdir()
    data_dir.mkdir()
    (media_root / "rep.png").write_bytes(_make_png_bytes((90, 60, 120), size=(300, 300)))

    cfg = ConfigManager(config_path=data_dir / "config.json", data_dir=data_dir)
    cfg.update(
        {
            "media_root": str(media_root),
            "allowed_ips": ["127.0.0.1", "::1"],
            "local_self_ips": ["127.0.0.1", "::1"],
            "ai_expand_model": "",
        }
    )
    db = Database(data_dir / "para.db")

    seen_calls: list[dict] = []
    mode_seq = {"step": 0}

    def loop_prone_chat(payload: dict) -> dict:
        seen_calls.append(payload)
        mode_seq["step"] += 1
        # 測試 A：開頭直接復讀 -> 自動重試一次成功
        if mode_seq["step"] == 1:
            return {"message": {"content": "啊" * 25}}
        if mode_seq["step"] == 2:
            return {"message": {"content": "加強防復讀後正常寫出的完整段落內容。"}}
        # 測試 B：前面寫好一段但尾段復讀 -> 保留前文並以 replace 事件修剪尾段
        return {"message": {"content": "這是一段寫得很好的開場與細膩描寫，節奏流暢自然，接著她低語著" + ("不要停、" * 8)}}

    app = create_app(config=cfg, db=db, start_workers=False, ai_chat_fn=loop_prone_chat)
    app.state.media.sync_library(force=True)
    client = TestClient(app, client=("127.0.0.1", 50140))
    assert client.post("/api/auth/setup", json={"password": "StrongPass123!"}).status_code == 200
    mid = client.get("/api/media").json()["items"][0]["id"]

    # 測試 A：開頭復讀自動加強抑制重寫
    r_a = client.post(
        "/api/ai/story/stream",
        json={"media_id": mid, "messages": [{"role": "user", "content": "寫開場"}], "length": "short"},
    )
    assert r_a.status_code == 200
    assert "加強防復讀後正常寫出的完整段落內容" in r_a.text
    assert seen_calls[1]["options"]["repeat_penalty"] > seen_calls[0]["options"]["repeat_penalty"]
    assert seen_calls[0]["options"]["num_predict"] == 750

    # 測試 B：尾段復讀即時煞車修剪並回傳 replace 事件
    r_b = client.post(
        "/api/ai/story/stream",
        json={"media_id": mid, "messages": [{"role": "user", "content": "繼續寫"}], "length": "medium"},
    )
    assert r_b.status_code == 200
    assert '"type": "replace"' in r_b.text
    assert "這是一段寫得很好的開場與細膩描寫" in r_b.text
    assert ("不要停、" * 3) not in r_b.text
    db.close()


def test_manifests_v2_story_alchemy_and_stream_hub(tmp_path: Path):
    """驗證 manifests-v2 模型偵測、主頁 AI 詞條與附圖注入及 AIStreamHub 斷線續跑回放。"""
    from app.services.ai_runtime import OllamaRuntime

    # 1. 驗證 list_installed_models 同步掃描 manifests 與 manifests-v2（純文字寫手不混入視覺清單）
    fake_models_dir = tmp_path / "ollama_models"
    (fake_models_dir / "manifests" / "registry.ollama.ai" / "huihui_ai" / "qwen3.5-abliterated").mkdir(parents=True)
    (fake_models_dir / "manifests" / "registry.ollama.ai" / "huihui_ai" / "qwen3.5-abliterated" / "35b-a3b").write_text("{}", encoding="utf-8")
    (fake_models_dir / "manifests-v2" / "ollama.com" / "library" / "cydonia-magnum-22b").mkdir(parents=True)
    (fake_models_dir / "manifests-v2" / "ollama.com" / "library" / "cydonia-magnum-22b" / "q4_k_m").write_text("{}", encoding="utf-8")
    (fake_models_dir / "manifests-v2" / "ollama.com" / "library" / "eva-qwen25-32b").mkdir(parents=True)
    (fake_models_dir / "manifests-v2" / "ollama.com" / "library" / "eva-qwen25-32b" / "q4_k_m").write_text("{}", encoding="utf-8")

    rt_cfg = ConfigManager(config_path=tmp_path / "rt_cfg.json", data_dir=tmp_path)
    rt_cfg.update({"ai_ollama_models_dir": str(fake_models_dir)})
    rt = OllamaRuntime(rt_cfg, chat_fn=None)
    all_m = rt.list_installed_models(vision_only=False)
    vis_m = rt.list_installed_models(vision_only=True)
    assert "cydonia-magnum-22b:q4_k_m" in all_m
    assert "eva-qwen25-32b:q4_k_m" in all_m
    assert "huihui_ai/qwen3.5-abliterated:35b-a3b" in vis_m
    assert "cydonia-magnum-22b:q4_k_m" not in vis_m
    assert "eva-qwen25-32b:q4_k_m" not in vis_m

    # 2. 端到端測試：主頁 AI 詞條注入、附圖看點與既有標籤注入、AIStreamHub 續跑回放
    media_root = tmp_path / "media_root"
    data_dir = tmp_path / "data"
    media_root.mkdir()
    data_dir.mkdir()
    (media_root / "scene.png").write_bytes(_make_png_bytes((180, 110, 140), size=(320, 320)))

    cfg = ConfigManager(config_path=data_dir / "config.json", data_dir=data_dir)
    cfg.update(
        {
            "media_root": str(media_root),
            "allowed_ips": ["127.0.0.1", "::1"],
            "local_self_ips": ["127.0.0.1", "::1"],
            "ai_model": "huihui_ai/qwen3.5-abliterated:35b-a3b",
            "ai_expand_model": "cydonia-magnum-22b:q4_k_m",
        }
    )
    db = Database(data_dir / "para.db")

    recorded: list[dict] = []

    def fake_writer(payload: dict) -> dict:
        recorded.append(payload)
        return {"message": {"content": "她肩線猛地繃緊，腿根細微發顫，熱意順著皮膚一路燒進呼吸裡。"}}

    app = create_app(config=cfg, db=db, start_workers=False, ai_chat_fn=fake_writer)
    app.state.media.sync_library(force=True)
    client = TestClient(app, client=("127.0.0.1", 50148))
    assert client.post("/api/auth/setup", json={"password": "StrongPass123!"}).status_code == 200

    t1 = client.post("/api/tags", json={"name": "微顫忍耐"}).json()
    t2 = client.post("/api/tags", json={"name": "濕熱反光"}).json()
    assert client.patch(
        f"/api/tags/{t1['id']}",
        json={"ai_rule_include": "咬緊下唇與指節蜷縮發白", "ai_rule_notes": "trembling, biting lip", "ai_rule_exclude": "大笑"},
    ).status_code == 200
    assert client.patch(
        f"/api/tags/{t2['id']}",
        json={"ai_rule_include": "皮膚泛紅佈滿細密汗珠", "ai_rule_notes": "sweat, flushed"},
    ).status_code == 200

    mid = client.get("/api/media").json()["items"][0]["id"]
    assert client.put(f"/api/media/{mid}/tags", json={"tag_ids": [t1["id"]]}).status_code == 200
    assert client.patch(f"/api/media/{mid}/note", json={"note": "微抬下巴與眼神交會"}).status_code == 200

    st = client.get("/api/ai/status").json()
    assert "繁體中文正文" in st["story_default_system_prompt"]
    assert "女主角本人當下的三軸狀態" not in st["story_default_system_prompt"]
    assert [p["key"] for p in client.get("/api/ai/prompts").json()["prompts"]] == ["story_alchemy"]

    # A. 詞條＋附圖生成：即使 messages 為空，只要選了 t2 與附圖即可直接生成，並注入詞條規則＋附圖既有標籤＋人工看點備註
    recorded.clear()
    r_alc = client.post(
        "/api/ai/story/stream",
        json={"messages": [], "tag_ids": [t2["id"]], "media_id": mid, "length": "medium"},
    )
    assert r_alc.status_code == 200
    assert "熱意順著皮膚" in r_alc.text
    assert len(recorded) == 1
    p_alc = recorded[0]
    assert p_alc["model"] == "cydonia-magnum-22b:q4_k_m"
    assert "think" not in p_alc
    assert "images" not in p_alc["messages"][-1]
    assert p_alc["options"]["temperature"] >= 0.9
    assert p_alc["options"]["min_p"] == 0.06
    assert p_alc["options"]["top_p"] == 1.0
    sys_alc = p_alc["messages"][0]["content"]
    user_alc = p_alc["messages"][-1]["content"]
    assert "【濕熱反光】" in sys_alc and "皮膚泛紅佈滿細密汗珠" in sys_alc
    assert "微抬下巴與眼神交會" in user_alc
    assert "咬緊下唇與指節蜷縮發白" in user_alc

    # B. 背景任務中樞（AIStreamHub）：生成結果保留在純記憶體中，解鎖重連可透過 /stream-jobs 與 /attach 完整取回
    jobs = client.get("/api/ai/stream-jobs").json()["jobs"]
    assert len(jobs) >= 1
    story_job = next(j for j in jobs if j["kind"] == "story_alchemy")
    assert story_job["status"] == "done"
    assert "熱意順著皮膚" in story_job["text"]
    r_att = client.get(f"/api/ai/stream-jobs/{story_job['job_id']}/attach")
    assert r_att.status_code == 200
    assert '"type": "replace"' in r_att.text
    assert "熱意順著皮膚" in r_att.text
    db.close()


def test_wd_extract_stats_preview_and_pure_code_classify(tmp_path: Path):
    """驗證 WD-Eva02 影像預處理、全庫特徵萃取、標籤出現率統計、即時試算與排除詞推薦及純程式碼零大模型分類。"""
    from app.services.wd_tagger import _preprocess_pil_for_wd

    # 驗證非正方形 RGBA 預處理結果為 (1, 448, 448, 3) BGR float32 [0,255]
    rgba_img = Image.new("RGBA", (200, 400), (10, 20, 200, 255))
    arr = _preprocess_pil_for_wd(rgba_img)
    assert arr.shape == (1, 448, 448, 3)
    assert str(arr.dtype) == "float32"
    assert tuple(int(x) for x in arr[0, 224, 224]) == (200, 20, 10)
    assert tuple(int(x) for x in arr[0, 10, 10]) == (255, 255, 255)

    media_root = tmp_path / "media_root"
    data_dir = tmp_path / "data"
    media_root.mkdir()
    data_dir.mkdir()

    # 用不同 RGB 顏色對應 mock WD-Eva02 輸出，確保全程隔離零真實圖片
    samples = [
        ("silk_1.png", (200, 20, 20)),
        ("silk_2.png", (210, 25, 25)),
        ("silk_new.png", (220, 30, 30)),
        ("silk_fp.png", (200, 200, 20)),
        ("silk_shield.png", (230, 35, 35)),
        ("beach.png", (20, 80, 220)),
    ]
    for name, color in samples:
        (media_root / name).write_bytes(_make_png_bytes(color, size=(240, 320)))

    cfg = ConfigManager(config_path=data_dir / "config.json", data_dir=data_dir)
    cfg.update(
        {
            "media_root": str(media_root),
            "allowed_ips": ["127.0.0.1", "::1"],
            "local_self_ips": ["127.0.0.1", "::1"],
            "ai_wd_enabled": False,  # 驗證主動啟動萃取會自動啟用 WD 外掛
            "ai_two_stage": True,
        }
    )
    db = Database(data_dir / "para.db")

    llm_calls: list[dict] = []

    def fail_if_llm_called(payload: dict) -> dict:
        llm_calls.append(payload)
        return {"message": {"content": '{"summary_zh":"unexpected","matched_tags":[]}'}}

    app = create_app(config=cfg, db=db, start_workers=False, ai_chat_fn=fail_if_llm_called)

    def mock_wd(img: Image.Image) -> dict:
        r, g, b = img.convert("RGB").getpixel((img.width // 2, img.height // 2))
        if r > 180 and g > 180:
            return {
                "rating": "sensitive",
                "rating_score": 0.86,
                "characters": [],
                "general_tags": ["1girl", "solo", "black thighhighs", "white socks"],
                "scored_tags": [
                    {"tag": "1girl", "score": 0.98},
                    {"tag": "solo", "score": 0.92},
                    {"tag": "white socks", "score": 0.93},
                    {"tag": "black thighhighs", "score": 0.62},
                ],
            }
        if r > 180:
            return {
                "rating": "questionable",
                "rating_score": 0.91,
                "characters": [],
                "general_tags": ["1girl", "solo", "black thighhighs", "pleated skirt"],
                "scored_tags": [
                    {"tag": "1girl", "score": 0.99},
                    {"tag": "solo", "score": 0.95},
                    {"tag": "black thighhighs", "score": 0.94},
                    {"tag": "pleated skirt", "score": 0.81},
                ],
            }
        return {
            "rating": "general",
            "rating_score": 0.9,
            "characters": [],
            "general_tags": ["1girl", "solo", "swimsuit", "beach"],
            "scored_tags": [
                {"tag": "1girl", "score": 0.99},
                {"tag": "solo", "score": 0.91},
                {"tag": "swimsuit", "score": 0.95},
                {"tag": "beach", "score": 0.89},
            ],
        }

    app.state.ai_tagger.wd_tagger._predict_fn = mock_wd
    app.state.media.sync_library(force=True)

    client = TestClient(app, client=("127.0.0.1", 50152))
    assert client.post("/api/auth/setup", json={"password": "StrongPass123!"}).status_code == 200

    t_silk = client.post("/api/tags", json={"name": "海景"}).json()
    t_leg = client.post("/api/tags", json={"name": "腿控"}).json()
    t_skip = client.post("/api/tags", json={"name": "AI免辨識"}).json()
    # 建邏輯門：有海景 -> 就有腿控
    assert (
        client.post(
            "/api/tags/logic-rules",
            json={"rule_type": "implies", "source_tag_ids": [t_silk["id"]], "target_tag_id": t_leg["id"]},
        ).status_code
        == 200
    )

    by_file = {}
    with db.read() as conn:
        for row in conn.execute("SELECT id, rel_path FROM media_items").fetchall():
            by_file[row["rel_path"]] = row["id"]

    # 手動標記 2 張海景樣本 + 1 張屏蔽圖
    assert client.put(f"/api/media/{by_file['silk_1.png']}/tags", json={"tag_ids": [t_silk["id"]]}).status_code == 200
    assert client.put(f"/api/media/{by_file['silk_2.png']}/tags", json={"tag_ids": [t_silk["id"]]}).status_code == 200
    assert client.put(f"/api/media/{by_file['silk_shield.png']}/tags", json={"tag_ids": [t_skip["id"]]}).status_code == 200

    # 1. 狀態初檢與背景 CPU 全庫萃取
    st0 = client.get("/api/ai/wd/status").json()
    assert st0["total_images"] == 6 and st0["scanned_images"] == 0 and st0["unscanned_images"] == 6

    r_ext = client.post("/api/ai/wd/extract", json={"force": False, "auto_apply_rules": False})
    assert r_ext.status_code == 200
    for _ in range(80):
        st = client.get("/api/ai/wd/status").json()
        if not st["running"] and st["last_finished_at"]:
            break
        time.sleep(0.03)
    assert st["scanned_images"] == 6 and st["unscanned_images"] == 0
    assert st["wd_enabled"] is True

    # 2. 單圖 WD 詞條查詢
    m_wd = client.get(f"/api/ai/wd/media/{by_file['silk_new.png']}").json()
    assert m_wd["scanned"] is True
    assert any(x["tag"] == "black thighhighs" for x in m_wd["tags"])

    # 3. 標籤特徵統計排行：black thighhighs 區分度必須高於泛用詞 1girl
    stats = client.get(f"/api/ai/wd/tags/{t_silk['id']}/stats?min_score=0.35").json()
    assert stats["tag_scanned_images"] == 2 and stats["out_scanned_images"] == 4
    feat_map = {f["tag"]: f for f in stats["features"]}
    assert feat_map["black thighhighs"]["in_rate"] == 1.0
    assert feat_map["black thighhighs"]["diff"] > feat_map["1girl"]["diff"]

    # 4. 即時純碼試算：僅設 must=[black thighhighs] 時命中 silk_new 與 silk_fp（屏蔽圖自動跳過），並推薦排除 white socks
    prev1 = client.post(
        f"/api/ai/wd/tags/{t_silk['id']}/preview",
        json={"must": ["black thighhighs"], "any": [], "not_tags": [], "min_score": 0.35},
    ).json()
    assert prev1["in_tag_recall"] == 1.0
    assert prev1["new_match_count"] == 2
    assert prev1["skipped_shield_count"] == 1
    assert any(h["tag"] == "white socks" for h in prev1["exclude_hints"])

    # 加上排除 white socks 後精準只命中 silk_new
    prev2 = client.post(
        f"/api/ai/wd/tags/{t_silk['id']}/preview",
        json={"must": ["black thighhighs"], "any": [], "not_tags": ["white socks"], "min_score": 0.35},
    ).json()
    assert prev2["in_tag_recall"] == 1.0
    assert prev2["new_match_count"] == 1
    assert prev2["new_match_samples"][0]["media_id"] == by_file["silk_new.png"]

    # 5. 儲存純碼規則並執行全庫純程式碼分類（先 dry_run 再實跑，全程 0 次呼叫大模型）
    saved = client.put(
        f"/api/ai/wd/tags/{t_silk['id']}/rule",
        json={"must": ["black thighhighs"], "any": [], "not_tags": ["white socks"], "min_score": 0.35, "enabled": True},
    ).json()
    assert saved["has_wd_rule"] is True
    assert saved["wd_rule"]["must"] == ["black thighhighs"]
    assert saved["wd_rule"]["not"] == ["white socks"]

    dry = client.post("/api/ai/wd/classify", json={"dry_run": True}).json()
    assert dry["updated_media"] == 1 and dry["added_links"] == 2  # 海景 + 邏輯門聯動腿控

    applied = client.post("/api/ai/wd/classify", json={"dry_run": False}).json()
    assert applied["updated_media"] == 1 and applied["added_links"] == 2
    assert len(llm_calls) == 0

    items_now = {x["id"]: x for x in client.get("/api/media").json()["items"]}
    assert set(items_now[by_file["silk_new.png"]]["tag_ids"]) == {t_silk["id"], t_leg["id"]}
    assert set(items_now[by_file["silk_fp.png"]]["tag_ids"]) == set()
    assert set(items_now[by_file["silk_shield.png"]]["tag_ids"]) == {t_skip["id"]}
    assert set(items_now[by_file["beach.png"]]["tag_ids"]) == set()
    # 原手動標籤 source 必須仍為 manual
    s1_src = {d["tag_id"]: d["source"] for d in items_now[by_file["silk_1.png"]]["tag_details"]}
    assert s1_src[t_silk["id"]] == "manual"

    # 6. 新增未標圖走 /api/ai/wd/analyze：背景自動補萃取＋純碼判定＋邏輯門，0 次喚醒大模型
    (media_root / "silk_fresh.png").write_bytes(_make_png_bytes((225, 22, 22), size=(240, 320)))
    app.state.media.sync_library(force=True)
    with db.read() as conn:
        fresh_mid = conn.execute("SELECT id FROM media_items WHERE rel_path = 'silk_fresh.png'").fetchone()["id"]

    r_ana_new = client.post("/api/ai/wd/analyze", json={"only_untagged": True})
    assert r_ana_new.status_code == 200
    assert r_ana_new.json()["mode"] == "async"
    for _ in range(80):
        st_f = client.get("/api/ai/wd/status").json()
        if not st_f["running"] and st_f["last_finished_at"]:
            break
        time.sleep(0.03)
    fresh_item = next(x for x in client.get("/api/media").json()["items"] if x["id"] == fresh_mid)
    assert set(fresh_item["tag_ids"]) == {t_silk["id"], t_leg["id"]}
    assert len(llm_calls) == 0

    # 7. 模擬人工誤標 beach.png 為「海景」：試算應回傳完整 missed_media_ids，透過批量移標拔除後召回率回到 100% 且原圖保留
    beach_id = by_file["beach.png"]
    assert client.post("/api/media/tags/batch", json={"media_ids": [beach_id], "add_tag_ids": [t_silk["id"]]}).status_code == 200
    prev_missed = client.post(
        f"/api/ai/wd/tags/{t_silk['id']}/preview",
        json={"must": ["black thighhighs"], "any": [], "not_tags": ["white socks"], "min_score": 0.35},
    ).json()
    assert prev_missed["missed_media_ids"] == [beach_id]
    assert [s["media_id"] for s in prev_missed["missed_samples"]] == [beach_id]
    assert client.post(
        "/api/media/tags/batch",
        json={"media_ids": prev_missed["missed_media_ids"], "remove_tag_ids": [t_silk["id"]]},
    ).status_code == 200
    prev_fixed = client.post(
        f"/api/ai/wd/tags/{t_silk['id']}/preview",
        json={"must": ["black thighhighs"], "any": [], "not_tags": ["white socks"], "min_score": 0.35},
    ).json()
    assert prev_fixed["missed_media_ids"] == []
    assert prev_fixed["in_tag_recall"] == 1.0
    assert (media_root / "beach.png").is_file()
    db.close()


def test_heat_collections_wd_analyze_and_prompt_presets(tmp_path: Path):
    """驗證熱力規則（view_count 與 sort=hot）、主頁快捷標籤集合、WD 手動分析（sync/async 零大模型）與前置提示詞預設組 CRUD。"""
    media_root = tmp_path / "media_root"
    data_dir = tmp_path / "data"
    media_root.mkdir()
    data_dir.mkdir()

    for name, color in [
        ("a_old.png", (200, 40, 40)),
        ("b_mid.png", (40, 200, 40)),
        ("c_new.png", (40, 40, 200)),
    ]:
        (media_root / name).write_bytes(_make_png_bytes(color, size=(240, 320)))

    cfg = ConfigManager(config_path=data_dir / "config.json", data_dir=data_dir)
    cfg.update(
        {
            "media_root": str(media_root),
            "allowed_ips": ["127.0.0.1", "::1"],
            "local_self_ips": ["127.0.0.1", "::1"],
            "ai_wd_enabled": True,
        }
    )
    db = Database(data_dir / "para.db")

    llm_calls: list[dict] = []

    def fail_llm(payload: dict) -> dict:
        llm_calls.append(payload)
        return {"message": {"content": "{}"}}

    app = create_app(config=cfg, db=db, start_workers=False, ai_chat_fn=fail_llm)
    app.state.ai_tagger.wd_tagger._predict_fn = lambda img: (
        {
            "rating": "questionable",
            "rating_score": 0.9,
            "characters": [],
            "general_tags": ["1girl", "black thighhighs"],
            "scored_tags": [
                {"tag": "1girl", "score": 0.98},
                {"tag": "black thighhighs", "score": 0.94},
            ],
        }
        if img.convert("RGB").getpixel((img.width // 2, img.height // 2))[0] > 150
        else {
            "rating": "general",
            "rating_score": 0.9,
            "characters": [],
            "general_tags": ["1girl", "swimsuit"],
            "scored_tags": [
                {"tag": "1girl", "score": 0.98},
                {"tag": "swimsuit", "score": 0.95},
            ],
        }
    )
    app.state.media.sync_library(force=True)

    client = TestClient(app, client=("127.0.0.1", 50155))
    assert client.post("/api/auth/setup", json={"password": "StrongPass123!"}).status_code == 200

    by_file = {}
    with db.read() as conn:
        for row in conn.execute("SELECT id, rel_path FROM media_items").fetchall():
            by_file[row["rel_path"]] = row["id"]

    # 1. 熱力規則：瀏覽 a_old 後，sort=hot 必須把常看的 a_old 排最前
    r_v = client.post(f"/api/media/{by_file['a_old.png']}/view")
    assert r_v.status_code == 200 and r_v.json()["view_count"] == 1
    hot_items = client.get("/api/media?sort=hot").json()["items"]
    assert hot_items[0]["id"] == by_file["a_old.png"]
    assert hot_items[0]["view_count"] == 1

    # 2. WD 手動「分析」端點：針對無標籤圖一次完成 CPU 萃取 + 純碼規則 + 邏輯門，零大模型
    t_silk = client.post("/api/tags", json={"name": "海景"}).json()
    t_leg = client.post("/api/tags", json={"name": "腿控"}).json()
    assert (
        client.post(
            "/api/tags/logic-rules",
            json={"rule_type": "implies", "source_tag_ids": [t_silk["id"]], "target_tag_id": t_leg["id"]},
        ).status_code
        == 200
    )
    assert (
        client.put(
            f"/api/ai/wd/tags/{t_silk['id']}/rule",
            json={"must": ["black thighhighs"], "any": [], "not_tags": [], "min_score": 0.35, "enabled": True},
        ).status_code
        == 200
    )

    r_ana1 = client.post("/api/ai/wd/analyze", json={"only_untagged": True})
    assert r_ana1.status_code == 200
    assert r_ana1.json()["mode"] == "async"
    for _ in range(80):
        st = client.get("/api/ai/wd/status").json()
        if not st["running"] and st["last_finished_at"]:
            break
        time.sleep(0.03)
    assert st["scanned_images"] == 3
    assert len(llm_calls) == 0

    items_map = {x["id"]: x for x in client.get("/api/media").json()["items"]}
    assert set(items_map[by_file["a_old.png"]]["tag_ids"]) == {t_silk["id"], t_leg["id"]}
    assert set(items_map[by_file["b_mid.png"]]["tag_ids"]) == set()

    # 全部已萃取後再按分析：應即時同步回傳 mode="sync"
    r_ana2 = client.post("/api/ai/wd/analyze", json={"only_untagged": True})
    assert r_ana2.status_code == 200
    assert r_ana2.json()["mode"] == "sync"
    assert len(llm_calls) == 0

    # 3. 快捷標籤集合 CRUD、自訂封面／焦點／重設與整合進 /api/tags
    r_col = client.post(
        "/api/tags/collections",
        json={"name": "海景精選", "tag_ids": [t_silk["id"]], "match_mode": "all", "sort_mode": "hot"},
    )
    assert r_col.status_code == 200
    col = r_col.json()
    assert col["name"] == "海景精選" and col["count"] == 1 and col["sort_mode"] == "hot"
    assert col["is_collection"] is True and col["has_custom_cover"] is False
    assert col["focal_x"] == 50.0 and col["focal_y"] == 50.0
    assert col["cover_url"]

    # 自動封面端點可直出 WebP（含霧化與清晰模式）
    r_col_auto_cov = client.get(f"/api/tags/collections/{col['id']}/cover?mode=clear")
    assert r_col_auto_cov.status_code == 200 and r_col_auto_cov.headers["content-type"] == "image/webp"

    # 指定庫內圖片作為集合封面與焦點
    r_col_m = client.put(
        f"/api/tags/collections/{col['id']}/cover/media",
        json={"media_id": by_file["b_mid.png"], "focal_x": 25.0, "focal_y": 75.0},
    )
    assert r_col_m.status_code == 200
    col_m = r_col_m.json()
    assert col_m["has_custom_cover"] is True
    assert col_m["focal_x"] == 25.0 and col_m["focal_y"] == 75.0
    assert col_m["cover_url"].startswith(f"/api/tags/collections/{col['id']}/cover?v=")

    # 僅調整構圖焦點
    r_col_f = client.patch(
        f"/api/tags/collections/{col['id']}/cover/focal",
        json={"focal_x": 60.0, "focal_y": 30.0},
    )
    assert r_col_f.status_code == 200
    assert r_col_f.json()["focal_x"] == 60.0 and r_col_f.json()["focal_y"] == 30.0

    # 上傳專屬封面並驗證檔案寫入與霧化輸出
    r_col_up_cov = client.post(
        f"/api/tags/collections/{col['id']}/cover/upload",
        files={"file": ("col_cover.png", _make_png_bytes((220, 120, 60)), "image/png")},
        data={"focal_x": "40", "focal_y": "60"},
    )
    assert r_col_up_cov.status_code == 200
    assert r_col_up_cov.json()["has_custom_cover"] is True
    assert len(list(cfg.covers_dir.glob(f"{col['id']}_*.webp"))) == 1
    r_col_blur = client.get(f"/api/tags/collections/{col['id']}/cover?mode=blur&blur_level=medium")
    assert r_col_blur.status_code == 200 and r_col_blur.headers["content-type"] == "image/webp"

    # 重設自動封面應清理舊自訂封面檔並恢復預設焦點
    r_col_rst = client.delete(f"/api/tags/collections/{col['id']}/cover")
    assert r_col_rst.status_code == 200
    assert r_col_rst.json()["has_custom_cover"] is False
    assert r_col_rst.json()["focal_x"] == 50.0 and r_col_rst.json()["focal_y"] == 50.0
    assert list(cfg.covers_dir.glob(f"{col['id']}_*.webp")) == []

    tags_payload = client.get("/api/tags").json()
    assert any(c["id"] == col["id"] and c["is_collection"] is True for c in tags_payload["collections"])

    # 再傳一次封面後刪除整個集合，應連同清理封面檔
    assert (
        client.post(
            f"/api/tags/collections/{col['id']}/cover/upload",
            files={"file": ("col_cover2.png", _make_png_bytes((90, 180, 140)), "image/png")},
        ).status_code
        == 200
    )
    r_col_up = client.patch(f"/api/tags/collections/{col['id']}", json={"name": "海景熱榜"})
    assert r_col_up.status_code == 200 and r_col_up.json()["name"] == "海景熱榜"
    assert client.delete(f"/api/tags/collections/{col['id']}").status_code == 200
    assert client.get("/api/tags").json()["collections"] == []
    assert list(cfg.covers_dir.glob(f"{col['id']}_*.webp")) == []

    # 4. 前置提示詞預設組 CRUD（僅含內建工具「提示詞高手」+ 保留 builtin_ 命名保護 + 自訂增改刪）
    r_pre0 = client.get("/api/ai/presets")
    assert r_pre0.status_code == 200
    assert [p["id"] for p in r_pre0.json()["presets"]] == ["builtin_prompt_master"]

    r_pre_add = client.post(
        "/api/ai/presets",
        json={"name": "自訂評論家", "role": "毒舌影評人", "focus": "構圖張力與光影節奏", "prompt": ""},
    )
    assert r_pre_add.status_code == 200
    created_pre = r_pre_add.json()["preset"]
    assert "毒舌影評人" in created_pre["prompt"] and "構圖張力" in created_pre["prompt"]

    # 帶原 id 可原地覆寫更新（不重複新建）
    r_pre_upd = client.post(
        "/api/ai/presets",
        json={
            "id": created_pre["id"],
            "name": "自訂評論家v2",
            "role": "銳利評論人",
            "focus": "鏡頭節奏",
            "prompt": "只輸出三點構圖分析",
        },
    )
    assert r_pre_upd.status_code == 200
    assert r_pre_upd.json()["preset"]["id"] == created_pre["id"]
    assert r_pre_upd.json()["preset"]["name"] == "自訂評論家v2"
    assert r_pre_upd.json()["preset"]["prompt"] == "只輸出三點構圖分析"
    assert len(r_pre_upd.json()["presets"]) == 2

    # 不可刪除內建工具或保留 builtin_ 命名空間
    assert client.delete("/api/ai/presets/builtin_prompt_master").status_code == 400
    assert client.delete("/api/ai/presets/builtin_reserved").status_code == 400
    # 可刪除自訂預設
    assert client.delete(f"/api/ai/presets/{created_pre['id']}").status_code == 200
    db.close()















