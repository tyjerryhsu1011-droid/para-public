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
            "tailscale_origin": "https://demo-pc.example.ts.net:8443",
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

    pair_info = client.post("/api/auth/pair/start").json()
    assert len(pair_info["code"]) == 6
    assert pair_info["qr_data_url"].startswith("data:image/png;base64,")

    phone = TestClient(env["app"], client=("127.0.0.1", 50001))
    phone_headers = {"X-Forwarded-For": "100.64.0.20"}
    r_pair = phone.post(
        "/api/auth/pair/complete",
        json={"code": pair_info["code"], "password": "StrongPass123!", "device_name": "Demo Phone"},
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
        "http://192.0.2.1/admin",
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

    pair_info = client.post("/api/auth/pair/start").json()
    phone = TestClient(env["app"], client=("127.0.0.1", 50002))
    phone_ip = {"X-Forwarded-For": "100.64.0.20"}
    r_pair = phone.post(
        "/api/auth/pair/complete",
        json={
            "code": pair_info["code"],
            "password": "StrongPass123!",
            "device_name": "Demo Phone Native",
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


def test_ai_tagger_profiles_whitelist_and_single_item(tmp_path: Path):
    import json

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
            "tailscale_origin": "https://demo-pc.example.ts.net:8443",
            "ai_enabled": True,
            "ai_auto_threshold": 30,
            "ai_model": "demo-vision:9b",
            "ai_two_stage": False,
        }
    )
    db = Database(data_dir / "para.db")

    seen_payloads: list[dict] = []

    def fake_chat(payload: dict) -> dict:
        seen_payloads.append(payload)
        if "format" in payload:
            # 模擬回傳含編號前綴的合法標籤、低把握度標籤與幻覺標籤
            return {
                "message": {
                    "content": json.dumps(
                        {
                            "scene_summary": "角色全身插畫範例",
                            "matched_tags": [
                                {"tag": "1. 黑絲", "confidence": 0.92},
                                {"tag": "雙馬尾", "confidence": 0.30},
                                {"tag": "幻覺自創標籤", "confidence": 0.99},
                            ],
                        },
                        ensure_ascii=False,
                    )
                }
            }
        return {"message": {"content": "二次元插畫，黑色過膝絲襪與高對比光影"}}

    app = create_app(config=cfg, db=db, start_workers=False, ai_chat_fn=fake_chat)
    client = TestClient(app, client=("127.0.0.1", 50010))
    assert client.get("/api/ai/status").status_code == 401
    _setup_and_login(client)

    t1 = client.post("/api/tags", json={"name": "黑絲"}).json()
    t2 = client.post("/api/tags", json={"name": "雙馬尾"}).json()

    # 上傳一張範例圖給 t1，再上傳一張待辨識無標籤圖
    r_up1 = client.post(
        "/api/media/upload",
        files=[("files", ("sample.png", _make_png_bytes((40, 40, 60)), "image/png"))],
        data={"tag_ids": json.dumps([t1["id"]])},
    )
    assert r_up1.status_code == 200

    r_up2 = client.post(
        "/api/media/upload",
        files=[("files", ("target.png", _make_png_bytes((200, 120, 80)), "image/png"))],
        data={"tag_ids": "[]"},
    )
    assert r_up2.status_code == 200
    target_id = r_up2.json()["saved"][0]["id"]

    # 測試學習單一標籤特徵卡
    assert client.post(f"/api/tags/{t1['id']}/ai-profile/learn").status_code == 200
    for _ in range(40):
        st = client.get("/api/ai/status").json()
        if not st["running"]:
            break
        time.sleep(0.05)
    tags_after = client.get("/api/tags").json()["tags"]
    t1_after = next(t for t in tags_after if t["id"] == t1["id"])
    assert "黑色過膝絲襪" in t1_after["ai_profile"]

    # 手動編修特徵卡應上鎖
    r_manual = client.put(f"/api/tags/{t2['id']}/ai-profile", json={"profile": "手動補充：長雙馬尾角色"})
    assert r_manual.status_code == 200
    assert r_manual.json()["ai_profile_locked"] is True

    # 自然語言重點提示詞（獨立欄位，不覆蓋 ai_profile 且會注入最高優先規則）
    r_prompt = client.put(
        f"/api/tags/{t1['id']}/ai-prompt",
        json={"prompt": "只要過膝黑絲就算，不限畫風，短襪排除"},
    )
    assert r_prompt.status_code == 200
    assert "只要過膝黑絲就算" in r_prompt.json()["ai_prompt"]
    assert "黑色過膝絲襪" in r_prompt.json()["ai_profile"]

    # 單項即時 AI 標記：只貼上達標白名單標籤，不亂創標籤
    r_ai = client.post(f"/api/ai/media/{target_id}")
    assert r_ai.status_code == 200
    ai_res = r_ai.json()
    assert ai_res["status"] == "tagged"
    assert ai_res["matched_tag_names"] == ["黑絲"]
    assert t1["id"] in ai_res["tag_ids"]
    assert len(client.get("/api/tags").json()["tags"]) == 2

    # 確認 schema 使用 enum 鎖死既有標籤，且使用者自然語言提示詞作為【重點規則】送給模型
    classify_payload = next(p for p in seen_payloads if "format" in p)
    enum_vals = classify_payload["format"]["properties"]["matched_tags"]["items"]["properties"]["tag"]["enum"]
    assert set(enum_vals) == {"黑絲", "雙馬尾"}
    user_msg_text = classify_payload["messages"][1]["content"]
    assert "【重點規則】只要過膝黑絲就算" in user_msg_text

    # 修改 AI 門檻與已登入遠端手機不可改本機 Ollama URL（403 防護）
    assert client.patch("/api/settings", json={"ai_auto_threshold": 40, "ai_confidence_min": 0.6}).status_code == 200
    assert client.get("/api/settings").json()["ai_auto_threshold"] == 40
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


def test_ai_auto_threshold_and_scanned_dedup(tmp_path: Path):
    import json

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
            "ai_enabled": True,
            "ai_auto_threshold": 5,
            "ai_model": "demo-vision:9b",
            "ai_two_stage": False,
        }
    )
    db = Database(data_dir / "para.db")

    call_idx = {"n": 0}

    def fake_chat(payload: dict) -> dict:
        call_idx["n"] += 1
        # 前 4 張貼標，第 5 張回空（測無符合項目不觸發無限重掃）
        if call_idx["n"] <= 4:
            matches = [{"tag": "精選", "confidence": 0.88}]
        else:
            matches = []
        return {"message": {"content": json.dumps({"scene_summary": "測試", "matched_tags": matches}, ensure_ascii=False)}}

    app = create_app(config=cfg, db=db, start_workers=False, ai_chat_fn=fake_chat)
    client = TestClient(app, client=("127.0.0.1", 50011))
    _setup_and_login(client)
    t1 = client.post("/api/tags", json={"name": "精選"}).json()

    # 上傳 4 張無標籤 -> 未達門檻 5，不觸發
    for i in range(4):
        r = client.post(
            "/api/media/upload",
            files=[("files", (f"u{i}.png", _make_png_bytes((20 * i, 100, 150)), "image/png"))],
            data={"tag_ids": "[]"},
        )
        assert r.status_code == 200
    assert call_idx["n"] == 0

    # 上傳第 5 張 -> 依純碼優先路線，上傳不再自動喚醒 大型視覺模型（等待手動點「分析」）
    r5 = client.post(
        "/api/media/upload",
        files=[("files", ("u4.png", _make_png_bytes((180, 90, 60)), "image/png"))],
        data={"tag_ids": "[]"},
    )
    assert r5.status_code == 200
    assert call_idx["n"] == 0

    # 顯式觸發門檻排程仍正常運作，並對已掃描項目去重不重掃
    assert app.state.ai_tagger.maybe_schedule_auto_run() is True
    for _ in range(60):
        st = client.get("/api/ai/status").json()
        if not st["running"] and st["last_finished_at"]:
            break
        time.sleep(0.05)

    st_done = client.get("/api/ai/status").json()
    assert st_done["pending_untagged"] == 0
    assert st_done["total_untagged"] == 1
    assert st_done["tagged_count"] == 4
    assert st_done["no_match_count"] == 1
    assert len(client.get(f"/api/media?tags={t1['id']}").json()["items"]) == 4

    # 已掃描完畢，不應再次自動觸發
    assert app.state.ai_tagger.maybe_schedule_auto_run() is False


def test_ai_chat_stream_with_media_and_unload(tmp_path: Path):
    import base64
    import json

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
        }
    )
    db = Database(data_dir / "para.db")
    seen_payloads: list[dict] = []

    def fake_chat(payload: dict) -> dict:
        seen_payloads.append(payload)
        has_img = bool(payload["messages"][-1].get("images"))
        return {
            "message": {
                "content": "畫面看到黑色過膝絲襪與仰角構圖（low angle）" if has_img else "這通常稱為仰角鏡頭（low angle / 煽り構図）"
            }
        }

    app = create_app(config=cfg, db=db, start_workers=False, ai_chat_fn=fake_chat)
    client = TestClient(app, client=("127.0.0.1", 50013))

    # 未登入不可呼叫對話或卸載
    assert client.post("/api/ai/chat/stream", json={"messages": [{"role": "user", "content": "hi"}]}).status_code == 401
    assert client.post("/api/ai/unload").status_code == 401

    _setup_and_login(client)
    t1 = client.post("/api/tags", json={"name": "黑絲"}).json()
    client.put(f"/api/tags/{t1['id']}/ai-prompt", json={"prompt": "長筒黑絲，排除短襪"})

    # 1. 純文字解釋名詞（驗證有注入標籤清單作為參考）
    r_text = client.post(
        "/api/ai/chat/stream",
        json={"messages": [{"role": "user", "content": "從下往上拍的視角叫什麼？"}], "include_tags": True},
    )
    assert r_text.status_code == 200
    assert "text/event-stream" in r_text.headers["content-type"]
    events = [
        json.loads(line[5:].strip())
        for line in r_text.text.splitlines()
        if line.startswith("data:")
    ]
    deltas = "".join(e.get("text", "") for e in events if e.get("type") == "delta")
    assert "仰角鏡頭" in deltas
    assert any(e.get("type") == "done" for e in events)
    assert "長筒黑絲，排除短襪" in seen_payloads[-1]["messages"][0]["content"]
    assert "images" not in seen_payloads[-1]["messages"][-1]

    # 2. 帶圖庫現有 media_id 問「你怎麼看這張圖」
    r_up = client.post(
        "/api/media/upload",
        files=[("files", ("sample.png", _make_png_bytes((30, 30, 50)), "image/png"))],
        data={"tag_ids": "[]"},
    )
    mid = r_up.json()["saved"][0]["id"]
    r_media = client.post(
        "/api/ai/chat/stream",
        json={"messages": [{"role": "user", "content": "你怎麼看這張圖？"}], "media_id": mid, "include_tags": False},
    )
    assert r_media.status_code == 200
    assert "黑色過膝絲襪" in r_media.text
    assert len(seen_payloads[-1]["messages"][-1].get("images", [])) == 1

    # 3. 臨時貼上／上傳圖片（不入庫）
    data_url = "data:image/png;base64," + base64.b64encode(_make_png_bytes((220, 80, 120))).decode("ascii")
    r_tmp = client.post(
        "/api/ai/chat/stream",
        json={"messages": [], "image_base64": data_url},
    )
    assert r_tmp.status_code == 200
    assert len(seen_payloads[-1]["messages"][-1].get("images", [])) == 1
    assert len(client.get("/api/media?untagged=true").json()["items"]) == 1  # 確認臨時附圖絕不入庫

    # 4. 手動釋放顯存
    assert client.post("/api/ai/unload").status_code == 200
    assert client.get("/api/ai/status").json()["running"] is False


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
        }
    )
    db = Database(data_dir / "para.db")

    seen_payloads: list[dict] = []

    def fake_chat(payload: dict) -> dict:
        seen_payloads.append(payload)
        props = (payload.get("format") or {}).get("properties", {})
        if "summary_zh" in props:
            return {"message": {"content": json.dumps({"summary_zh": "靜態測試圖"}, ensure_ascii=False)}}
        return {"message": {"content": json.dumps({"scene_summary": "test", "matched_tags": []})}}

    app = create_app(config=cfg, db=db, start_workers=False, ai_chat_fn=fake_chat)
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

    # 確認 AI 待整理佇列刻意排除影片與 GIF，只計入靜態無標籤圖片
    ai_st = client.get("/api/ai/status").json()
    assert ai_st["pending_untagged"] == 1

    # 執行自動無標籤分類：只處理 1 張靜態圖，影片與 GIF 全數跳過不被掃描
    assert client.post("/api/ai/run", json={"mode": "untagged"}).status_code == 200
    for _ in range(60):
        st_now = client.get("/api/ai/status").json()
        if not st_now["running"] and st_now["last_finished_at"]:
            break
        time.sleep(0.05)
    assert st_now["total"] == 1
    assert st_now["pending_untagged"] == 0
    with db.read() as conn:
        vid_scanned = conn.execute("SELECT ai_scanned_at FROM media_items WHERE rel_path = 'clip.mp4'").fetchone()[0]
        gif_scanned = conn.execute("SELECT ai_scanned_at FROM media_items WHERE rel_path = 'anim.gif'").fetchone()[0]
    assert vid_scanned is None
    assert gif_scanned is None

    # 確認 AI 分類白名單自動排除程式管理的「影片」「GIF」
    still_id = client.get("/api/media?untagged=true").json()["items"][0]["id"]
    assert client.post(f"/api/ai/media/{still_id}").status_code == 200
    classify_payload = next(p for p in seen_payloads if "matched_tags" in (p.get("format") or {}).get("properties", {}))
    enum_vals = classify_payload["format"]["properties"]["matched_tags"]["items"]["properties"]["tag"]["enum"]
    assert enum_vals == ["精選"]


def test_two_stage_ai_caching_rejections_and_triage_apis(tmp_path: Path):
    """驗證新一代兩階段分類、觀察卡快取免重看圖、否決黑名單、Triage 增量接口與 Tag Studio 合併/清空。"""
    import json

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
            "ai_two_stage": True,
            "ai_confidence_min": 0.75,
        }
    )
    db = Database(data_dir / "para.db")

    calls = {"stage1": 0, "stage2": 0}

    def fake_chat(payload: dict) -> dict:
        props = (payload.get("format") or {}).get("properties", {})
        if "summary_zh" in props:
            calls["stage1"] += 1
            return {
                "message": {
                    "content": json.dumps(
                        {
                            "style": "二次元插畫",
                            "subjects": "單人女性",
                            "clothing": "黑色過膝絲襪與百褶裙",
                            "pose_action": "站姿回眸",
                            "camera_scene": "室內全身",
                            "tags_en": ["1girl", "black_thighhighs", "pleated_skirt"],
                            "summary_zh": "二次元女性穿著黑色過膝絲襪與百褶裙在室內回眸",
                        },
                        ensure_ascii=False,
                    )
                }
            }
        if "matched_tags" in props:
            calls["stage2"] += 1
            enum_names = props["matched_tags"]["items"]["properties"]["tag"].get("enum", [])
            hits = []
            if "黑絲" in enum_names:
                hits.append({"tag": "黑絲", "evidence": "穿著黑色過膝絲襪", "confidence": 0.91})
            if "水手服" in enum_names:
                hits.append({"tag": "水手服", "evidence": "疑似校園裙", "confidence": 0.80})
            return {"message": {"content": json.dumps({"scene_summary": "ok", "matched_tags": hits}, ensure_ascii=False)}}
        return {"message": {"content": "一段流暢無審查的情境擴寫正文。"}}

    app = create_app(config=cfg, db=db, start_workers=False, ai_chat_fn=fake_chat)
    client = TestClient(app, client=("127.0.0.1", 50020))
    _setup_and_login(client)

    t1 = client.post("/api/tags", json={"name": "黑絲"}).json()
    t2 = client.post("/api/tags", json={"name": "水手服"}).json()
    t3 = client.post("/api/tags", json={"name": "私人最愛"}).json()

    # 設定三欄規則與封鎖 t3 不參與 AI
    assert client.patch(
        f"/api/tags/{t1['id']}",
        json={"pinned": True, "ai_rule_include": "過膝黑色絲襪", "ai_rule_exclude": "短襪與長褲", "ai_rule_notes": "thighhighs"},
    ).status_code == 200
    assert client.patch(
        f"/api/tags/{t2['id']}",
        json={"ai_rule_include": "水手領與百褶裙"},
    ).status_code == 200
    assert client.patch(f"/api/tags/{t3['id']}", json={"ai_enabled": False}).status_code == 200

    r_up = client.post(
        "/api/media/upload",
        files=[("files", ("art.png", _make_png_bytes((40, 30, 60)), "image/png"))],
        data={"tag_ids": "[]"},
    )
    mid = r_up.json()["saved"][0]["id"]

    # 首次兩階段辨識：跑 1 次 Stage 1（看圖）+ 1 次 Stage 2（規則核對）
    r_ai1 = client.post(f"/api/ai/media/{mid}")
    assert r_ai1.status_code == 200
    assert calls == {"stage1": 1, "stage2": 1}
    assert set(r_ai1.json()["matched_tag_names"]) == {"黑絲", "水手服"}

    # 查詢 AI 待審核清單應看到該筆，且 tag_details 標記 source='ai'
    pending = client.get("/api/media?ai_filter=ai_pending").json()["items"]
    assert len(pending) == 1
    assert pending[0]["has_ai_tags"] is True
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

    # 再次執行單張辨識：復用 Stage 1 觀察卡（stage1 不增加！），且已否決的 t2 絕不會被貼回！
    r_ai2 = client.post(f"/api/ai/media/{mid}")
    assert r_ai2.status_code == 200
    assert calls["stage1"] == 1  # 零重複看圖！
    assert calls["stage2"] == 2
    assert t2["id"] not in r_ai2.json()["tag_ids"]
    assert t1["id"] in r_ai2.json()["tag_ids"]

    # 一鍵清空所有提示詞與特徵卡
    r_clr = client.post("/api/tags/ai-prompts/clear-batch", json={"all": True, "clear_profiles": True})
    assert r_clr.status_code == 200
    assert r_clr.json()["cleared"] == 3
    tags_now = client.get("/api/tags").json()["tags"]
    assert all(not t["has_prompt"] and not t["has_profile"] for t in tags_now)

    # 標籤合併（t2 併入 t1，不刪圖）
    r_merge = client.post("/api/tags/merge", json={"source_tag_ids": [t2["id"]], "target_tag_id": t1["id"]})
    assert r_merge.status_code == 200
    assert len(client.get("/api/tags").json()["tags"]) == 2

    # 測試看圖＋關鍵字純文字串流擴寫與可選釘選保存
    r_exp = client.post(
        f"/api/ai/media/{mid}/expand/stream",
        json={"mode": "story_expand", "keywords": "傲嬌、室內黃昏", "length": "short"},
    )
    assert r_exp.status_code == 200
    assert "text/event-stream" in r_exp.headers["content-type"]
    assert "情境擴寫正文" in r_exp.text
    assert client.put(
        f"/api/media/{mid}/expansions",
        json={"mode": "story_expand", "raw_text": "一段流暢無審查的情境擴寫正文。", "keywords": "傲嬌"},
    ).status_code == 200
    saved_exps = client.get(f"/api/media/{mid}/expansions").json()["items"]
    assert len(saved_exps) == 1
    assert client.delete(f"/api/media/{mid}/expansions/story_expand").status_code == 200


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
        "/js/features/expand_sheet.js",
        "/js/features/home_view.js",
        "/js/features/gallery_view.js",
        "/js/features/settings_sheet.js",
        "/js/features/logic_rules_sheet.js",
    ):
        r = client.get(js_path)
        assert r.status_code == 200, js_path
        assert "no-cache" in r.headers.get("cache-control", "")


def test_tag_logic_gates_chain_manual_batch_ai_and_apply(tmp_path: Path):
    """驗證標籤邏輯門（有 A 就有 B、有 B 則無 C、A 與 B 互斥、多條件且）涵蓋手動/批量/AI 與全庫套用。"""
    import json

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
            "ai_model": "demo-vision:9b",
            "ai_two_stage": False,
            "ai_confidence_min": 0.6,
        }
    )
    db = Database(data_dir / "para.db")

    def fake_chat(payload: dict) -> dict:
        # AI 同時回報 A（高分）與 C（低分），驗證邏輯門自動補齊 B 並濾掉 C
        return {
            "message": {
                "content": json.dumps(
                    {
                        "scene_summary": "測試圖",
                        "matched_tags": [
                            {"tag": "過膝黑絲", "confidence": 0.92, "evidence": "過膝黑絲"},
                            {"tag": "短襪", "confidence": 0.78, "evidence": "疑似短襪"},
                        ],
                    },
                    ensure_ascii=False,
                )
            }
        }

    app = create_app(config=cfg, db=db, start_workers=False, ai_chat_fn=fake_chat)
    client = TestClient(app, client=("127.0.0.1", 50025))
    _setup_and_login(client)

    ta = client.post("/api/tags", json={"name": "過膝黑絲"}).json()
    tb = client.post("/api/tags", json={"name": "黑絲"}).json()
    tc = client.post("/api/tags", json={"name": "短襪"}).json()
    td = client.post("/api/tags", json={"name": "二次元"}).json()
    te = client.post("/api/tags", json={"name": "寫實"}).json()
    tf = client.post("/api/tags", json={"name": "精選黑絲"}).json()
    tvid = client.post("/api/tags", json={"name": "影片"}).json()

    # 1. 建立連鎖邏輯門：有 A(過膝黑絲) → 就有 B(黑絲)；有 B(黑絲) → 就無 C(短襪)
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
    # 雙向互斥：D(二次元) ↔ E(寫實)
    r3 = client.post(
        "/api/tags/logic-rules",
        json={"rule_type": "mutex", "source_tag_ids": [td["id"]], "target_tag_id": te["id"]},
    )
    assert r3.status_code == 200
    # 多條件且：有 B(黑絲) 且 D(二次元) → 就有 F(精選黑絲)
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

    # 3. 測試單張連鎖：先設為 [C(短襪), E(寫實)]，再 PATCH 加上 A(過膝黑絲) 與 D(二次元)
    assert client.put(f"/api/media/{mids[0]}/tags", json={"tag_ids": [tc["id"], te["id"]]}).status_code == 200
    r_patch = client.patch(
        f"/api/media/{mids[0]}/tags",
        json={"add_tag_ids": [ta["id"], td["id"]]},
    )
    assert r_patch.status_code == 200
    p_data = r_patch.json()
    # 應該連鎖補上 B(黑絲) 與 F(精選黑絲)，同時移除 C(短襪) 與互斥舊標 E(寫實)！
    assert set(p_data["tag_ids"]) == {ta["id"], tb["id"], td["id"], tf["id"]}
    assert set(p_data["logic_added_names"]) == {"黑絲", "精選黑絲"}
    assert set(p_data["logic_removed_names"]) == {"短襪", "寫實"}

    # 4. 測試批量上標籤聯動 + apply_logic=False 撤銷精準還原
    assert client.put(f"/api/media/{mids[1]}/tags", json={"tag_ids": [tc["id"]]}).status_code == 200
    r_batch = client.post(
        "/api/media/tags/batch",
        json={"media_ids": [mids[1]], "add_tag_ids": [ta["id"]]},
    )
    assert r_batch.status_code == 200
    b_data = r_batch.json()
    assert set(b_data["item_tags_map"][mids[1]]["tag_ids"]) == {ta["id"], tb["id"]}
    assert "黑絲" in b_data["logic_added_names"]
    assert "短襪" in b_data["logic_removed_names"]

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

    # 6. 測試 AI 單張辨識自動套用邏輯門（AI 同時吐出 A 與 C → 自動補 B 並濾掉 C）
    r_ai = client.post(f"/api/ai/media/{mids[2]}")
    assert r_ai.status_code == 200
    assert set(r_ai.json()["tag_ids"]) == {ta["id"], tb["id"]}

    # 7. 刪除標籤時自動清理引用到該標籤的邏輯門
    assert client.delete(f"/api/tags/{tf['id']}").status_code == 200
    assert len(client.get("/api/tags/logic-rules").json()["rules"]) == 3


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
    pair = local.post("/api/auth/pair/start").json()
    remote = TestClient(app, client=("127.0.0.1", 50102))
    r_headers = {"X-Forwarded-For": "100.64.0.20"}
    assert (
        remote.post(
            "/api/auth/pair/complete",
            json={"code": pair["code"], "password": "StrongPass123!", "device_name": "Demo Phone"},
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


def test_wd_tagger_and_dedicated_expand_writer_pipeline(tmp_path: Path):
    import json
    from app.services.wd_tagger import _preprocess_pil_for_wd

    media_root = tmp_path / "media_root"
    data_dir = tmp_path / "data"
    media_root.mkdir()
    data_dir.mkdir()
    (media_root / "anime_sample.png").write_bytes(_make_png_bytes((60, 100, 180), size=(300, 500)))

    # 驗證非正方形 RGBA 預處理結果為 (1, 448, 448, 3) BGR float32 [0,255]
    rgba_img = Image.new("RGBA", (200, 400), (10, 20, 200, 255))
    arr = _preprocess_pil_for_wd(rgba_img)
    assert arr.shape == (1, 448, 448, 3)
    assert str(arr.dtype) == "float32"
    # 中心點應為 BGR=(200, 20, 10)，邊緣補白應為 (255, 255, 255)
    assert tuple(int(x) for x in arr[0, 224, 224]) == (200, 20, 10)
    assert tuple(int(x) for x in arr[0, 10, 10]) == (255, 255, 255)

    cfg = ConfigManager(config_path=data_dir / "config.json", data_dir=data_dir)
    cfg.update(
        {
            "media_root": str(media_root),
            "allowed_ips": ["127.0.0.1", "::1"],
            "local_self_ips": ["127.0.0.1", "::1"],
            "ai_model": "demo-vision:9b",
            "ai_expand_model": "demo-roleplay-writer:q4_k_m",
            "ai_wd_enabled": True,
            "ai_two_stage": True,
        }
    )
    db = Database(data_dir / "para.db")

    seen_payloads: list[dict] = []

    def fake_chat(payload: dict) -> dict:
        seen_payloads.append(payload)
        if "format" in payload:
            props = payload["format"].get("properties") or {}
            if "summary_zh" in props:
                return {
                    "message": {
                        "content": json.dumps(
                            {
                                "style": "日系二次元插畫",
                                "subjects": "單人女性",
                                "clothing": "黑絲過膝襪與水手服",
                                "pose_action": "坐姿回眸",
                                "camera_scene": "室內窗邊",
                                "tags_en": ["1girl", "thighhighs"],
                                "summary_zh": "二次元黑絲水手服插畫",
                            },
                            ensure_ascii=False,
                        )
                    }
                }
            return {
                "message": {
                    "content": json.dumps(
                        {
                            "scene_summary": "命中黑絲",
                            "matched_tags": [{"tag": "黑絲", "evidence": "WD 標出 black thighhighs", "confidence": 0.93}],
                        },
                        ensure_ascii=False,
                    )
                }
            }
        return {"message": {"content": "【Cydonia繁中擴寫測試完成】"}}

    app = create_app(config=cfg, db=db, start_workers=False, ai_chat_fn=fake_chat)
    # 注入 mock WD 標註器（不依賴真實 1.2GB ONNX 檔）
    app.state.ai_tagger.wd_tagger._predict_fn = lambda _img: {
        "rating": "questionable",
        "rating_score": 0.91,
        "characters": ["sample character"],
        "general_tags": ["1girl", "black thighhighs", "sailor collar", "looking back"],
        "scored_tags": [{"tag": "black thighhighs", "score": 0.95}],
    }
    app.state.media.sync_library(force=True)

    client = TestClient(app, client=("127.0.0.1", 50120))
    assert client.post("/api/auth/setup", json={"password": "StrongPass123!"}).status_code == 200
    t1 = client.post("/api/tags", json={"name": "黑絲"}).json()
    assert client.patch(f"/api/tags/{t1['id']}", json={"ai_rule_include": "有黑色過膝襪"}).status_code == 200

    items = client.get("/api/media").json()["items"]
    mid = items[0]["id"]

    # 1. 分類應注入 WD 小抄並將 wd_tags 存進觀察卡，Stage 2 亦應看到 WD-Eva02 專業標註
    r_tag = client.post(f"/api/ai/media/{mid}")
    assert r_tag.status_code == 200
    assert r_tag.json()["matched_tag_names"] == ["黑絲"]
    assert len(seen_payloads) >= 2
    assert "black thighhighs" in seen_payloads[0]["messages"][1]["content"]
    assert "WD-Eva02 專業標註" in seen_payloads[1]["messages"][1]["content"]

    # 2. 視覺對話附圖應帶入 WD 專業術語小抄，並支援自訂／清空系統預填指令與關閉小抄
    seen_payloads.clear()
    r_chat = client.post(
        "/api/ai/chat/stream",
        json={"messages": [{"role": "user", "content": "這是什麼服裝？"}], "media_id": mid, "include_tags": True},
    )
    assert r_chat.status_code == 200
    assert seen_payloads and "black thighhighs" in seen_payloads[0]["messages"][-1]["content"]

    seen_payloads.clear()
    r_chat_clean = client.post(
        "/api/ai/chat/stream",
        json={
            "messages": [{"role": "user", "content": "純淨單句測試"}],
            "media_id": mid,
            "include_tags": False,
            "include_wd_hints": False,
            "system_prompt": "",
        },
    )
    assert r_chat_clean.status_code == 200
    assert seen_payloads and all(m["role"] != "system" for m in seen_payloads[0]["messages"])
    assert "black thighhighs" not in seen_payloads[0]["messages"][-1]["content"]

    seen_payloads.clear()
    r_chat_custom = client.post(
        "/api/ai/chat/stream",
        json={
            "messages": [{"role": "user", "content": "自訂指令測試"}],
            "include_tags": False,
            "system_prompt": "你只用三句話回答",
        },
    )
    assert r_chat_custom.status_code == 200
    assert seen_payloads[0]["messages"][0] == {"role": "system", "content": "你只用三句話回答"}

    assert client.patch("/api/settings", json={"ai_chat_system_prompt": "我的專屬預設指令"}).status_code == 200
    ai_st = client.get("/api/ai/status").json()
    assert ai_st["chat_system_prompt"] == "我的專屬預設指令"
    assert ai_st["chat_default_system_prompt"]

    # 2b. 全站提示詞中心 API：可列出全部 8 份提示詞、修改 observe/expand_story 即時生效、清除舊觀察卡
    r_pm = client.get("/api/ai/prompts")
    assert r_pm.status_code == 200
    pm_list = r_pm.json()["prompts"]
    pm_keys = {p["key"] for p in pm_list}
    assert {"observe", "stage2_match", "direct_classify", "expand_story", "expand_detail", "expand_prompt_pack", "chat", "draft_rule"} <= pm_keys

    custom_obs_guide = "開頭只寫女主角表情與身體狀態，完全忽略背景，男角僅寫大小與相對位置。"
    r_pm_put = client.put(
        "/api/ai/prompts",
        json={"prompts": {"observe": custom_obs_guide, "expand_story": "自訂情境擴寫指引XYZ"}},
    )
    assert r_pm_put.status_code == 200
    assert next(p for p in r_pm_put.json()["prompts"] if p["key"] == "observe")["is_custom"] is True

    # 清除舊觀察卡後重跑分類，應使用新 observe 系統指引
    r_clr = client.post("/api/ai/captions/clear")
    assert r_clr.status_code == 200 and r_clr.json()["cleared"] >= 1
    seen_payloads.clear()
    assert client.post(f"/api/ai/media/{mid}").status_code == 200
    assert seen_payloads[0]["messages"][0]["content"] == custom_obs_guide

    # 重跑擴寫時亦應使用新 expand_story 系統指引
    seen_payloads.clear()
    r_exp_custom = client.post(
        f"/api/ai/media/{mid}/expand/stream",
        json={"mode": "story_expand", "keywords": "測試"},
    )
    assert r_exp_custom.status_code == 200
    assert seen_payloads[0]["messages"][0]["content"] == "自訂情境擴寫指引XYZ"

    # 3. 看圖文字擴寫應自動切交給純文字專精寫手 Cydonia（不傳 images、不傳 think、帶 WD 小抄與觀察卡）
    seen_payloads.clear()
    r_exp = client.post(
        f"/api/ai/media/{mid}/expand/stream",
        json={"mode": "story_expand", "keywords": "第一人稱、微醺", "length": "medium"},
    )
    assert r_exp.status_code == 200
    assert "Cydonia繁中擴寫測試完成" in r_exp.text
    assert len(seen_payloads) == 1
    exp_payload = seen_payloads[0]
    assert exp_payload["model"] == "demo-roleplay-writer:q4_k_m"
    assert "think" not in exp_payload
    assert "images" not in exp_payload["messages"][1]
    assert "black thighhighs" in exp_payload["messages"][1]["content"]
    assert "二次元黑絲水手服插畫" in exp_payload["messages"][1]["content"]

    # 4. 設定 API 切換開關與擴寫模型
    st = client.get("/api/settings").json()
    assert st["ai_wd_enabled"] is True
    assert st["ai_wd_ready"] is True
    assert st["ai_expand_model"] == "demo-roleplay-writer:q4_k_m"
    assert client.patch("/api/settings", json={"ai_wd_enabled": False, "ai_expand_model": ""}).status_code == 200
    st2 = client.get("/api/settings").json()
    assert st2["ai_wd_enabled"] is False
    assert st2["ai_expand_model"] == ""
    db.close()


def test_tag_standard_samples_wd_anchor_and_focus_expand(tmp_path: Path):
    """驗證標準樣本選圖（正反例 WD 指紋提煉）、帶指紋起草、Stage 2 預篩/極速直貼，以及手動焦點局部特寫擴寫。"""
    import json

    media_root = tmp_path / "media_root"
    data_dir = tmp_path / "data"
    media_root.mkdir()
    data_dir.mkdir()

    # 透過不同底色讓 mock WD-Eva02 依實際輸入影像（全圖或局部裁切）回傳對應特徵詞
    (media_root / "pos1.png").write_bytes(_make_png_bytes((200, 30, 30), size=(300, 400)))
    (media_root / "pos2.png").write_bytes(_make_png_bytes((210, 40, 40), size=(300, 400)))
    (media_root / "neg1.png").write_bytes(_make_png_bytes((30, 200, 30), size=(300, 400)))
    (media_root / "new_hit.png").write_bytes(_make_png_bytes((220, 35, 35), size=(400, 500)))
    (media_root / "new_miss.png").write_bytes(_make_png_bytes((30, 30, 210), size=(400, 500)))

    cfg = ConfigManager(config_path=data_dir / "config.json", data_dir=data_dir)
    cfg.update(
        {
            "media_root": str(media_root),
            "allowed_ips": ["127.0.0.1", "::1"],
            "local_self_ips": ["127.0.0.1", "::1"],
            "ai_model": "demo-vision:9b",
            "ai_expand_model": "demo-roleplay-writer:q4_k_m",
            "ai_wd_enabled": True,
            "ai_wd_fast_pass": False,
            "ai_two_stage": True,
        }
    )
    db = Database(data_dir / "para.db")

    seen_payloads: list[dict] = []

    def fake_chat(payload: dict) -> dict:
        seen_payloads.append(payload)
        props = (payload.get("format") or {}).get("properties", {})
        if "include" in props and "exclude" in props:
            return {
                "message": {
                    "content": json.dumps(
                        {
                            "include": "黑色過膝絲襪與吊襪帶",
                            "exclude": "白色短襪",
                            "notes": "black thighhighs, garter straps",
                        },
                        ensure_ascii=False,
                    )
                }
            }
        if "summary_zh" in props:
            return {
                "message": {
                    "content": json.dumps(
                        {
                            "style": "二次元插畫",
                            "subjects": "單人女角",
                            "expression": "微笑",
                            "body_state": "正面立姿",
                            "clothing": "腿部服飾",
                            "pose_action": "站姿",
                            "tags_en": ["1girl"],
                            "summary_zh": "標準測試圖",
                        },
                        ensure_ascii=False,
                    )
                }
            }
        if "matched_tags" in props:
            enum_names = props["matched_tags"]["items"]["properties"]["tag"].get("enum", [])
            hits = [{"tag": "黑絲吊帶", "evidence": "命中標準樣本指紋", "confidence": 0.92}] if "黑絲吊帶" in enum_names else []
            return {"message": {"content": json.dumps({"scene_summary": "ok", "matched_tags": hits}, ensure_ascii=False)}}
        return {"message": {"content": "【焦點細寫擴寫正文】"}}

    app = create_app(config=cfg, db=db, start_workers=False, ai_chat_fn=fake_chat)

    def mock_wd_predict(img: Image.Image) -> dict:
        r, g, b = img.convert("RGB").getpixel((img.width // 2, img.height // 2))
        # 裁切局部特寫圖（尺寸明顯較小）回傳細部特徵詞
        is_crop = img.width < 260 and img.height < 300
        if is_crop:
            return {
                "rating": "questionable",
                "rating_score": 0.9,
                "characters": [],
                "general_tags": ["lace trim", "garter straps", "skin indentation"],
                "scored_tags": [{"tag": "lace trim", "score": 0.92}],
            }
        if r > 180 and g < 80:
            return {
                "rating": "questionable",
                "rating_score": 0.92,
                "characters": [],
                "general_tags": ["1girl", "solo", "black thighhighs", "garter straps", "thigh strap", "pleated skirt", "indoor"],
                "scored_tags": [
                    {"tag": "black thighhighs", "score": 0.96},
                    {"tag": "garter straps", "score": 0.91},
                ],
            }
        if g > 180:
            return {
                "rating": "sensitive",
                "rating_score": 0.85,
                "characters": [],
                "general_tags": ["1girl", "solo", "white socks", "pleated skirt", "sneakers", "school uniform"],
                "scored_tags": [{"tag": "white socks", "score": 0.93}],
            }
        return {
            "rating": "general",
            "rating_score": 0.88,
            "characters": [],
            "general_tags": ["1girl", "solo", "swimsuit", "bikini", "beach", "ocean", "blue sky"],
            "scored_tags": [{"tag": "swimsuit", "score": 0.95}],
        }

    app.state.ai_tagger.wd_tagger._predict_fn = mock_wd_predict
    app.state.media.sync_library(force=True)

    client = TestClient(app, client=("127.0.0.1", 50130))
    assert client.post("/api/auth/setup", json={"password": "StrongPass123!"}).status_code == 200

    items_by_name = {}
    with db.read() as conn:
        for row in conn.execute("SELECT id, rel_path FROM media_items").fetchall():
            items_by_name[row["rel_path"]] = row["id"]

    t = client.post("/api/tags", json={"name": "黑絲吊帶"}).json()

    # 1. 設定標準正反樣本並自動提煉 WD 特徵指紋
    r_samp = client.put(
        f"/api/tags/{t['id']}/ai-samples",
        json={
            "pos_media_ids": [items_by_name["pos1.png"], items_by_name["pos2.png"]],
            "neg_media_ids": [items_by_name["neg1.png"]],
        },
    )
    assert r_samp.status_code == 200
    samp_tag = r_samp.json()
    assert samp_tag["ai_sample_pos_ids"] == [items_by_name["pos1.png"], items_by_name["pos2.png"]]
    assert samp_tag["ai_sample_neg_ids"] == [items_by_name["neg1.png"]]
    anchor = samp_tag["ai_wd_anchor"]
    assert "black thighhighs" in anchor["core_tags"]
    assert "garter straps" in anchor["contrast_tags"]
    assert "white socks" in anchor["neg_tags"]
    assert "1girl" not in anchor["core_tags"]  # 高頻泛用詞必須被去噪

    # 2. 帶標準正反樣本起草規則：prompt 必須注入正反差異指紋
    seen_payloads.clear()
    r_draft = client.post(f"/api/ai/tags/{t['id']}/draft-rule", json={})
    assert r_draft.status_code == 200
    draft_data = r_draft.json()
    assert draft_data["sample_count"] == 2
    assert draft_data["neg_count"] == 1
    assert "black thighhighs" in seen_payloads[0]["messages"][1]["content"]
    assert "white socks" in seen_payloads[0]["messages"][1]["content"]

    assert client.patch(
        f"/api/tags/{t['id']}",
        json={"ai_rule_include": draft_data["include"], "ai_rule_exclude": draft_data["exclude"], "ai_rule_notes": draft_data["notes"]},
    ).status_code == 200

    # 3. 智慧候選預篩提速：與標準指紋 0 重合的新圖直接跳過 Stage 2（僅跑 Stage 1，省掉 Stage 2）
    seen_payloads.clear()
    r_miss = client.post(f"/api/ai/media/{items_by_name['new_miss.png']}")
    assert r_miss.status_code == 200
    assert r_miss.json()["matched_tag_names"] == []
    stage2_calls = [p for p in seen_payloads if "matched_tags" in (p.get("format") or {}).get("properties", {})]
    assert len(stage2_calls) == 0

    # 4. 開啟標準樣本高吻合極速直貼（ai_wd_fast_pass=True）：高吻合新圖免喚醒大模型零 VLM 呼叫直接貼標
    assert client.patch("/api/settings", json={"ai_wd_fast_pass": True}).status_code == 200
    assert client.get("/api/settings").json()["ai_wd_fast_pass"] is True
    seen_payloads.clear()
    r_fast = client.post(f"/api/ai/media/{items_by_name['new_hit.png']}")
    assert r_fast.status_code == 200
    assert r_fast.json()["matched_tag_names"] == ["黑絲吊帶"]
    assert len(seen_payloads) == 0  # 全程零喚醒大模型，毫秒極速直貼！

    # 5. 手動焦點擴寫：純文字寫手模式應裁切局部特寫並注入方位與局部 WD 細部標籤
    seen_payloads.clear()
    r_exp_txt = client.post(
        f"/api/ai/media/{items_by_name['new_hit.png']}/expand/stream",
        json={"mode": "story_expand", "keywords": "緊繃感", "length": "long", "focus_x": 75.0, "focus_y": 25.0},
    )
    assert r_exp_txt.status_code == 200
    assert "焦點細寫擴寫正文" in r_exp_txt.text
    # 最後一次請求為 Cydonia 純文字擴寫（前一次可能是補做觀察卡）
    writer_req = next(p for p in seen_payloads if p.get("model") == "demo-roleplay-writer:q4_k_m")
    assert "上方右側" in writer_req["messages"][1]["content"]
    assert "lace trim" in writer_req["messages"][1]["content"]
    assert "skin indentation" in writer_req["messages"][1]["content"]

    # 6. 手動焦點擴寫：視覺直寫模式（ai_expand_model=""）應同步附送全圖＋局部特寫雙圖
    assert client.patch("/api/settings", json={"ai_expand_model": ""}).status_code == 200
    seen_payloads.clear()
    r_exp_vlm = client.post(
        f"/api/ai/media/{items_by_name['new_hit.png']}/expand/stream",
        json={"mode": "story_expand", "keywords": "細節", "length": "short", "focus_x": 20.0, "focus_y": 80.0},
    )
    assert r_exp_vlm.status_code == 200
    vlm_req = seen_payloads[-1]
    assert len(vlm_req["messages"][1]["images"]) == 2
    assert "下方左側" in vlm_req["messages"][1]["content"]
    db.close()


def test_draft_rule_json_tolerance_and_auto_retry(tmp_path: Path):
    """驗證結構化 JSON 容錯（去 think、換行、尾逗號、thinking 回退、純文字兜底）與首次空回自動熱重試。"""
    import json
    from app.services.ai_prompts import extract_json_object, salvage_draft_rule_fields

    # 1. 雜訊／換行／尾逗號／<think> 大括號干擾均須正確解析
    messy = '<think>考慮 {bad} 狀態</think>\n```json\n{\n  "include": "第一行\n第二行",\n  "exclude": "短襪",\n  "notes": "thighhighs",\n}\n```'
    obj = extract_json_object(messy)
    assert obj is not None
    assert "第一行" in obj["include"] and obj["exclude"] == "短襪"

    # 2. 截斷 JSON 與中文條列兜底搶救
    trunc = '{"include": "雙馬尾女角", "exclude": "單馬尾", "notes": "twintails'
    salv1 = salvage_draft_rule_fields(trunc)
    assert salv1 and salv1["include"] == "雙馬尾女角" and salv1["exclude"] == "單馬尾"
    plain = "看什麼：長髮雙馬尾\n排除什麼：短髮或盤髮\n補充詞彙：twintails"
    salv2 = salvage_draft_rule_fields(plain)
    assert salv2 and salv2["include"] == "長髮雙馬尾" and salv2["notes"] == "twintails"

    # 3. 實測 draft_tag_rule 首次冷啟動回空字串時，自動放寬 format='json' 熱重試一次成功，不再讓使用者按第二次
    media_root = tmp_path / "media_root"
    data_dir = tmp_path / "data"
    media_root.mkdir()
    data_dir.mkdir()
    (media_root / "s1.png").write_bytes(_make_png_bytes((80, 90, 120), size=(300, 300)))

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

    calls: list[dict] = []

    def flaky_chat(payload: dict) -> dict:
        calls.append(payload)
        if len(calls) == 1:
            # 模擬 Qwen3.5 MoE 首次嚴格 Schema 冷啟動空回應
            return {"message": {"content": ""}}
        if len(calls) == 2:
            return {"message": {"content": json.dumps({"include": "測試成功條件", "exclude": "反例", "notes": "tag1"}, ensure_ascii=False)}}
        # 第 3 次：模擬內容誤落入 thinking 欄位
        return {"message": {"content": "", "thinking": '{"include": "由thinking搶救", "exclude": "無", "notes": "ok"}'}}

    app = create_app(config=cfg, db=db, start_workers=False, ai_chat_fn=flaky_chat)
    app.state.media.sync_library(force=True)
    client = TestClient(app, client=("127.0.0.1", 50135))
    assert client.post("/api/auth/setup", json={"password": "StrongPass123!"}).status_code == 200
    t = client.post("/api/tags", json={"name": "重試測試"}).json()
    mid = client.get("/api/media").json()["items"][0]["id"]

    r1 = client.post(f"/api/ai/tags/{t['id']}/draft-rule", json={"media_ids": [mid]})
    assert r1.status_code == 200
    assert r1.json()["include"] == "測試成功條件"
    assert len(calls) == 2
    assert isinstance(calls[0]["format"], dict)
    assert calls[1]["format"] == "json"

    r2 = client.post(f"/api/ai/tags/{t['id']}/draft-rule", json={"media_ids": [mid]})
    assert r2.status_code == 200
    assert r2.json()["include"] == "由thinking搶救"
    db.close()


def test_tag_studio_cancel_aborts_draft_and_dry_run(tmp_path: Path):
    """驗證標籤起草與試測 5 張在呼叫 /api/ai/cancel 後能立即切斷並釋放 running 鎖。"""
    import json
    import threading

    media_root = tmp_path / "media_root"
    data_dir = tmp_path / "data"
    media_root.mkdir()
    data_dir.mkdir()
    for i in range(4):
        (media_root / f"c_{i}.png").write_bytes(_make_png_bytes((50 + i * 30, 80, 120), size=(240, 240)))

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

    entered = threading.Event()
    dry_calls = {"count": 0}
    app_holder: dict = {}

    def cancellable_chat(payload: dict) -> dict:
        props = (payload.get("format") or {}).get("properties", {})
        if "include" in props:
            entered.set()
            # 模擬模型運算中，若 cancel_event 觸發立即結束
            app_holder["app"].state.ai_tagger.runtime.cancel_event.wait(timeout=3.0)
            return {"message": {"content": json.dumps({"include": "x", "exclude": "", "notes": ""})}}
        dry_calls["count"] += 1
        entered.set()
        if dry_calls["count"] == 1:
            time.sleep(0.25)
        if "summary_zh" in props:
            return {"message": {"content": json.dumps({"summary_zh": "圖", "tags_en": []}, ensure_ascii=False)}}
        return {"message": {"content": json.dumps({"scene_summary": "ok", "matched_tags": []})}}

    app = create_app(config=cfg, db=db, start_workers=False, ai_chat_fn=cancellable_chat)
    app_holder["app"] = app
    app.state.media.sync_library(force=True)
    client = TestClient(app, client=("127.0.0.1", 50138))
    assert client.post("/api/auth/setup", json={"password": "StrongPass123!"}).status_code == 200
    t = client.post("/api/tags", json={"name": "切斷測試標"}).json()
    mids = [x["id"] for x in client.get("/api/media").json()["items"]]

    # 1. 起草規則途中呼叫 /api/ai/cancel -> 必須回 409 並立即解鎖 running=False
    draft_res: dict = {}

    def _run_draft():
        draft_res["resp"] = client.post(f"/api/ai/tags/{t['id']}/draft-rule", json={"media_ids": [mids[0]]})

    th = threading.Thread(target=_run_draft)
    th.start()
    assert entered.wait(timeout=3.0)
    r_can = client.post("/api/ai/cancel")
    assert r_can.status_code == 200 and r_can.json()["cancelled"] is True
    th.join(timeout=3.0)
    assert draft_res["resp"].status_code == 409
    assert client.get("/api/ai/status").json()["running"] is False

    # 2. 試測 5 張途中呼叫 /api/ai/cancel -> 必須在中途立刻停下，不跑完 4 張圖
    entered.clear()
    dry_calls["count"] = 0
    dry_res: dict = {}

    def _run_dry():
        dry_res["resp"] = client.post(
            f"/api/ai/tags/{t['id']}/dry-run",
            json={"rule_include": "測試", "limit": 4},
        )

    th2 = threading.Thread(target=_run_dry)
    th2.start()
    assert entered.wait(timeout=3.0)
    assert client.post("/api/ai/cancel").json()["cancelled"] is True
    th2.join(timeout=3.0)
    assert dry_res["resp"].status_code == 409
    assert dry_calls["count"] <= 2
    assert client.get("/api/ai/status").json()["running"] is False
    db.close()


def test_repetition_loop_guard_sampling_and_stream_recovery(tmp_path: Path):
    """驗證防復讀雙重護欄：單字/詞組/整句復讀偵測修剪、正常文句零誤殺、串流開頭復讀自動重寫與尾段煞車修剪。"""
    import json
    from app.services.ai_runtime import RepetitionLoopGuard, apply_anti_repeat_options

    # 1. 正常繁中成人對話、標點、Danbooru 詞與 JSON 絕不誤殺
    for normal in (
        "她輕輕咬住下唇，呼吸變得急促……「嗯……別、別碰那裡……」隨後眼角泛紅微微顫抖。",
        "1girl, solo, black thighhighs, garter straps, pleated skirt, blush, looking at viewer",
        json.dumps({"include": "穿著黑色過膝絲襪與百褶裙", "exclude": "短襪與長褲", "notes": "black thighhighs, skirt"}, ensure_ascii=False),
        "| 項目 | 說明 | 備註 |\n| --- | --- | --- |\n| 畫風 | 二次元 | 清晰 |",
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

    # 5. 端到端驗證：串流擴寫開頭復讀自動加強抑制重寫；尾段復讀送出 replace 修剪事件；JSON 復讀自動重試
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
        props = (payload.get("format") or {}).get("properties", {}) if isinstance(payload.get("format"), dict) else {}
        if "include" in props or payload.get("format") == "json":
            # 第一次 JSON 模擬失控復讀截斷 -> 第二次加強抑制正常回傳
            if len([c for c in seen_calls if "format" in c]) == 1:
                return {"message": {"content": '{"include": "黑絲' + ("黑絲" * 20)}}
            return {"message": {"content": json.dumps({"include": "黑色過膝絲襪", "exclude": "短襪", "notes": "thighhighs"}, ensure_ascii=False)}}
        # 擴寫測試 A：開頭直接復讀 -> 自動重試一次成功
        if mode_seq["step"] == 1:
            return {"message": {"content": "啊" * 25}}
        if mode_seq["step"] == 2:
            return {"message": {"content": "加強防復讀後正常寫出的完整段落內容。"}}
        # 擴寫測試 B：前面寫好一段但尾段復讀 -> 保留前文並以 replace 事件修剪尾段
        return {"message": {"content": "這是一段寫得很好的開場與細膩描寫，節奏流暢自然，接著她低語著" + ("不要停、" * 8)}}

    app = create_app(config=cfg, db=db, start_workers=False, ai_chat_fn=loop_prone_chat)
    app.state.media.sync_library(force=True)
    client = TestClient(app, client=("127.0.0.1", 50140))
    assert client.post("/api/auth/setup", json={"password": "StrongPass123!"}).status_code == 200
    t = client.post("/api/tags", json={"name": "防復讀標"}).json()
    mid = client.get("/api/media").json()["items"][0]["id"]

    # 測試 A：開頭復讀自動加強抑制重寫
    r_a = client.post(f"/api/ai/media/{mid}/expand/stream", json={"mode": "story_expand", "length": "short"})
    assert r_a.status_code == 200
    assert "加強防復讀後正常寫出的完整段落內容" in r_a.text
    assert seen_calls[1]["options"]["repeat_penalty"] > seen_calls[0]["options"]["repeat_penalty"]
    assert seen_calls[0]["options"]["num_predict"] == 650

    # 測試 B：尾段復讀即時煞車修剪並回傳 replace 事件
    r_b = client.post(f"/api/ai/media/{mid}/expand/stream", json={"mode": "story_expand", "length": "medium"})
    assert r_b.status_code == 200
    assert '"type": "replace"' in r_b.text
    assert "這是一段寫得很好的開場與細膩描寫" in r_b.text
    assert ("不要停、" * 3) not in r_b.text

    # 測試 C：起草規則遇到 JSON 復讀自動重試成功
    r_c = client.post(f"/api/ai/tags/{t['id']}/draft-rule", json={"media_ids": [mid]})
    assert r_c.status_code == 200
    assert r_c.json()["include"] == "黑色過膝絲襪"
    db.close()


def test_ai_skip_tag_and_tagged_single_feature_rescan(tmp_path: Path):
    """驗證「AI免辨識」屏蔽標籤完全排除所有 AI 辨識，以及針對手動單特徵標籤圖的補標重辨識保護手動標。"""
    import json

    media_root = tmp_path / "media_root"
    data_dir = tmp_path / "data"
    media_root.mkdir()
    data_dir.mkdir()
    for name, color in [
        ("single_feat.png", (180, 50, 50)),
        ("two_feats.png", (50, 180, 50)),
        ("shielded.png", (50, 50, 180)),
    ]:
        (media_root / name).write_bytes(_make_png_bytes(color, size=(240, 240)))

    cfg = ConfigManager(config_path=data_dir / "config.json", data_dir=data_dir)
    cfg.update(
        {
            "media_root": str(media_root),
            "allowed_ips": ["127.0.0.1", "::1"],
            "local_self_ips": ["127.0.0.1", "::1"],
            "ai_max_tags_per_item": 2,
        }
    )
    db = Database(data_dir / "para.db")

    seen_payloads: list[dict] = []

    def fake_chat(payload: dict) -> dict:
        seen_payloads.append(payload)
        props = (payload.get("format") or {}).get("properties", {})
        if "summary_zh" in props:
            return {
                "message": {
                    "content": json.dumps(
                        {
                            "style": "二次元",
                            "subjects": "單人女性",
                            "expression": "微笑",
                            "body_state": "站姿",
                            "clothing": "黑絲水手服雙馬尾",
                            "pose_action": "正面",
                            "tags_en": ["1girl"],
                            "summary_zh": "黑絲水手服雙馬尾插畫",
                        },
                        ensure_ascii=False,
                    )
                }
            }
        # 故意同時回傳「黑絲」（已手動貼）與「水手服」「雙馬尾」，驗證黑絲不佔新 AI 2 標名額
        return {
            "message": {
                "content": json.dumps(
                    {
                        "scene_summary": "ok",
                        "matched_tags": [
                            {"tag": "黑絲", "evidence": "黑絲", "confidence": 0.99},
                            {"tag": "水手服", "evidence": "水手服", "confidence": 0.92},
                            {"tag": "雙馬尾", "evidence": "雙馬尾", "confidence": 0.88},
                        ],
                    },
                    ensure_ascii=False,
                )
            }
        }

    app = create_app(config=cfg, db=db, start_workers=False, ai_chat_fn=fake_chat)
    app.state.media.sync_library(force=True)
    client = TestClient(app, client=("127.0.0.1", 50145))
    assert client.post("/api/auth/setup", json={"password": "StrongPass123!"}).status_code == 200

    # 建立屏蔽標籤「AI免辨識」與 3 個普通特徵標籤
    t_skip = client.post("/api/tags", json={"name": "AI免辨識"}).json()
    assert t_skip["ai_skip_media"] is True
    assert t_skip["ai_enabled"] is False

    t_silk = client.post("/api/tags", json={"name": "黑絲"}).json()
    t_sailor = client.post("/api/tags", json={"name": "水手服"}).json()
    t_twin = client.post("/api/tags", json={"name": "雙馬尾"}).json()
    for t in (t_silk, t_sailor, t_twin):
        assert client.patch(f"/api/tags/{t['id']}", json={"ai_rule_include": t["name"]}).status_code == 200

    by_file = {}
    with db.read() as conn:
        for row in conn.execute("SELECT id, rel_path FROM media_items").fetchall():
            by_file[row["rel_path"]] = row["id"]

    # 手動分類：single_feat 僅單特徵「黑絲」；two_feats 有 2 個特徵；shielded 掛「黑絲」+「AI免辨識」
    assert client.put(f"/api/media/{by_file['single_feat.png']}/tags", json={"tag_ids": [t_silk["id"]]}).status_code == 200
    assert client.put(f"/api/media/{by_file['two_feats.png']}/tags", json={"tag_ids": [t_silk["id"], t_sailor["id"]]}).status_code == 200
    assert client.put(f"/api/media/{by_file['shielded.png']}/tags", json={"tag_ids": [t_silk["id"], t_skip["id"]]}).status_code == 200

    # 1. 對掛「AI免辨識」的圖按單張貼標：必須直接 skipped 且 0 次呼叫大模型
    seen_payloads.clear()
    r_single_skip = client.post(f"/api/ai/media/{by_file['shielded.png']}")
    assert r_single_skip.status_code == 200
    assert r_single_skip.json()["status"] == "skipped"
    assert len(seen_payloads) == 0

    # 2. 預覽「黑絲」下僅單特徵（max_existing_tags=1）的補標清單：應只有 single_feat，且 excluded_skip_count=1
    r_prev1 = client.post(
        "/api/ai/tagged/preview",
        json={"tag_ids": [t_silk["id"]], "max_existing_tags": 1, "include_reviewed": True},
    )
    assert r_prev1.status_code == 200
    assert r_prev1.json() == {"eligible_count": 1, "excluded_skip_count": 1}

    # 3. 預覽全部不限數量：應為 single_feat + two_feats = 2 張，shielded 被排除
    r_prev_all = client.post(
        "/api/ai/tagged/preview",
        json={"tag_ids": [], "max_existing_tags": 0, "include_reviewed": True},
    )
    assert r_prev_all.status_code == 200
    assert r_prev_all.json() == {"eligible_count": 2, "excluded_skip_count": 1}

    # 4. 啟動單特徵補標作業（mode='tagged', max_existing_tags=1）：只跑 1 張圖，保留手動「黑絲」，補上「水手服」「雙馬尾」
    seen_payloads.clear()
    assert (
        client.post(
            "/api/ai/run",
            json={"mode": "tagged", "tag_ids": [t_silk["id"]], "max_existing_tags": 1, "include_reviewed": True},
        ).status_code
        == 200
    )
    for _ in range(80):
        st = client.get("/api/ai/status").json()
        if not st["running"] and st["last_finished_at"]:
            break
        time.sleep(0.05)
    assert st["total"] == 1
    assert st["tagged_count"] == 1
    # 確認候選清單絕不含「AI免辨識」
    s2 = next(p for p in seen_payloads if "matched_tags" in (p.get("format") or {}).get("properties", {}))
    assert "AI免辨識" not in s2["format"]["properties"]["matched_tags"]["items"]["properties"]["tag"]["enum"]

    # single_feat 應完整保留手動「黑絲」並新補齊「水手服」＋「雙馬尾」（3 個標籤全齊）
    items_now = {x["id"]: x for x in client.get("/api/media").json()["items"]}
    sf = items_now[by_file["single_feat.png"]]
    assert set(sf["tag_ids"]) == {t_silk["id"], t_sailor["id"], t_twin["id"]}
    src_map = {d["tag_id"]: d["source"] for d in sf["tag_details"]}
    assert src_map[t_silk["id"]] == "manual"
    assert src_map[t_sailor["id"]] == "ai"
    assert src_map[t_twin["id"]] == "ai"

    # shielded 與 two_feats 均未被動到
    assert set(items_now[by_file["shielded.png"]]["tag_ids"]) == {t_silk["id"], t_skip["id"]}
    assert set(items_now[by_file["two_feats.png"]]["tag_ids"]) == {t_silk["id"], t_sailor["id"]}
    db.close()


def test_manifests_v2_story_alchemy_few_shot_and_polish(tmp_path: Path):
    """驗證 manifests-v2 寫手偵測、女角三軸擴寫帶入人工標籤＋Few-Shot 範文、詞條劇情煉丹與去味精修。"""
    import json
    from app.services.ai_runtime import OllamaRuntime

    # 1. 驗證 list_installed_models 同步掃描 manifests 與 manifests-v2（純文字寫手不混入視覺清單）
    fake_models_dir = tmp_path / "ollama_models"
    (fake_models_dir / "manifests" / "registry.ollama.ai" / "demo_org" / "qwen3.5-vision").mkdir(parents=True)
    (fake_models_dir / "manifests" / "registry.ollama.ai" / "demo_org" / "qwen3.5-vision" / "9b").write_text("{}", encoding="utf-8")
    (fake_models_dir / "manifests-v2" / "ollama.com" / "library" / "demo-roleplay-writer").mkdir(parents=True)
    (fake_models_dir / "manifests-v2" / "ollama.com" / "library" / "demo-roleplay-writer" / "q4_k_m").write_text("{}", encoding="utf-8")
    (fake_models_dir / "manifests-v2" / "ollama.com" / "library" / "demo-dolphin-writer").mkdir(parents=True)
    (fake_models_dir / "manifests-v2" / "ollama.com" / "library" / "demo-dolphin-writer" / "q4_k_m").write_text("{}", encoding="utf-8")

    rt_cfg = ConfigManager(config_path=tmp_path / "rt_cfg.json", data_dir=tmp_path)
    rt_cfg.update({"ai_ollama_models_dir": str(fake_models_dir)})
    rt = OllamaRuntime(rt_cfg, chat_fn=None)
    all_m = rt.list_installed_models(vision_only=False)
    vis_m = rt.list_installed_models(vision_only=True)
    assert "demo-roleplay-writer:q4_k_m" in all_m
    assert "demo-dolphin-writer:q4_k_m" in all_m
    assert "demo_org/qwen3.5-vision:9b" in vis_m
    assert "demo-roleplay-writer:q4_k_m" not in vis_m
    assert "demo-dolphin-writer:q4_k_m" not in vis_m

    # 2. 端到端測試：Few-Shot 收錄、單圖擴寫注入既有標籤規則、詞條劇情煉丹、獨立去味精修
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
            "ai_model": "demo-vision:9b",
            "ai_expand_model": "demo-roleplay-writer:q4_k_m",
        }
    )
    db = Database(data_dir / "para.db")

    recorded: list[dict] = []

    def fake_writer(payload: dict) -> dict:
        recorded.append(payload)
        sys_txt = (payload.get("messages") or [{}])[0].get("content", "")
        if "改寫" in sys_txt:
            return {"message": {"content": "去味改寫後的直白感官正文，指節發白，喘息卡在喉頭。"}}
        return {"message": {"content": "她肩線猛地繃緊，腿根細微發顫，熱意順著皮膚一路燒進呼吸裡。"}}

    app = create_app(config=cfg, db=db, start_workers=False, ai_chat_fn=fake_writer)
    app.state.media.sync_library(force=True)
    client = TestClient(app, client=("127.0.0.1", 50148))
    assert client.post("/api/auth/setup", json={"password": "StrongPass123!"}).status_code == 200

    # 建立 2 個具備完整規則的標籤並貼 1 個到圖片上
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

    # 預先寫入一張觀察卡讓純文字寫手免重看圖
    with db.session() as conn:
        conn.execute(
            "UPDATE media_items SET ai_caption_json = ? WHERE id = ?",
            (json.dumps({"summary_zh": "特寫神情緊張微喘", "expression": "眉頭微蹙"}, ensure_ascii=False), mid),
        )

    # A. 收錄一段 Few-Shot 文風範文
    sample_a = "指尖死死摳住床單邊緣，呼吸在喉嚨裡碎成短促的氣音，每一寸皮膚都發燙得像要融化。"
    r_fs = client.post("/api/ai/prompts/few-shot/append", json={"sample_text": sample_a})
    assert r_fs.status_code == 200
    assert r_fs.json()["count"] == 1
    st = client.get("/api/ai/status").json()
    assert st["writing_few_shot_count"] == 1
    assert "繁體中文正文" in st["story_default_system_prompt"]
    assert "女主角本人當下的三軸狀態" not in st["story_default_system_prompt"]

    # B. 單圖擴寫應自動走專精寫手 Cydonia、帶入圖片既有標籤「微顫忍耐」規則、注入 Few-Shot 且高溫 Min-P
    recorded.clear()
    r_exp = client.post(f"/api/ai/media/{mid}/expand/stream", json={"mode": "story_expand", "length": "medium"})
    assert r_exp.status_code == 200
    assert len(recorded) == 1
    p_exp = recorded[0]
    assert p_exp["model"] == "demo-roleplay-writer:q4_k_m"
    assert "think" not in p_exp
    assert p_exp["options"]["temperature"] >= 0.88
    assert p_exp["options"]["min_p"] == 0.06
    assert p_exp["options"]["top_p"] == 1.0
    assert any(m["role"] == "assistant" and sample_a in m["content"] for m in p_exp["messages"])
    assert "咬緊下唇與指節蜷縮發白" in p_exp["messages"][-1]["content"]

    # C. 詞條劇情煉丹：即使 messages 為空，只要選了 t1+t2 即可直接煉丹，兩條規則與 Few-Shot 全部注入
    recorded.clear()
    r_alc = client.post(
        "/api/ai/story/stream",
        json={"messages": [], "tag_ids": [t1["id"], t2["id"]], "length": "medium"},
    )
    assert r_alc.status_code == 200
    assert "熱意順著皮膚" in r_alc.text
    assert len(recorded) == 1
    p_alc = recorded[0]
    assert p_alc["model"] == "demo-roleplay-writer:q4_k_m"
    sys_alc = p_alc["messages"][0]["content"]
    assert "【微顫忍耐】" in sys_alc and "咬緊下唇與指節蜷縮發白" in sys_alc
    assert "【濕熱反光】" in sys_alc and "皮膚泛紅佈滿細密汗珠" in sys_alc
    assert any(m["role"] == "assistant" and sample_a in m["content"] for m in p_alc["messages"])
    assert p_alc["options"]["temperature"] >= 0.9

    # D. 獨立去味精修：開乾淨上下文呼叫 polish_deai
    recorded.clear()
    r_pol = client.post(
        "/api/ai/polish/stream",
        json={"text": "她不由得閃過一絲羞恥，空氣中瀰漫著難以察覺的張力，彷彿一切都靜止了。", "tag_ids": [t1["id"]]},
    )
    assert r_pol.status_code == 200
    assert "去味改寫後的直白感官正文" in r_pol.text
    assert len(recorded) == 1
    assert "改寫" in recorded[0]["messages"][0]["content"]
    assert "微顫忍耐" in recorded[0]["messages"][-1]["content"]

    # E. 背景任務中樞（AIStreamHub）：生成結果保留在純記憶體中，解鎖重連可透過 /stream-jobs 與 /attach 完整取回
    jobs = client.get("/api/ai/stream-jobs").json()["jobs"]
    assert len(jobs) >= 3
    story_job = next(j for j in jobs if j["kind"] == "story_alchemy")
    assert story_job["status"] == "done"
    assert "熱意順著皮膚" in story_job["text"]
    r_att = client.get(f"/api/ai/stream-jobs/{story_job['job_id']}/attach")
    assert r_att.status_code == 200
    assert '"type": "replace"' in r_att.text
    assert "熱意順著皮膚" in r_att.text
    db.close()


def test_wd_extract_stats_preview_and_pure_code_classify(tmp_path: Path):
    """驗證 WD-Eva02 全庫特徵萃取、標籤出現率統計、即時試算與排除詞推薦、純程式碼零大模型分類與常規第 0 層直判。"""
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

    t_silk = client.post("/api/tags", json={"name": "黑絲"}).json()
    t_leg = client.post("/api/tags", json={"name": "腿控"}).json()
    t_skip = client.post("/api/tags", json={"name": "AI免辨識"}).json()
    # 建邏輯門：有黑絲 -> 就有腿控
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

    # 手動標記 2 張黑絲樣本 + 1 張屏蔽圖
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
    assert dry["updated_media"] == 1 and dry["added_links"] == 2  # 黑絲 + 邏輯門聯動腿控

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

    # 6. 新增未標圖走常規 /api/ai/media/{id}：因所有啟用規則標籤皆有純碼規則，應於第 0 層直接純碼判定，0 次喚醒大模型
    (media_root / "silk_fresh.png").write_bytes(_make_png_bytes((225, 22, 22), size=(240, 320)))
    app.state.media.sync_library(force=True)
    with db.read() as conn:
        fresh_mid = conn.execute("SELECT id FROM media_items WHERE rel_path = 'silk_fresh.png'").fetchone()["id"]

    # 先將「腿控」停用 AI（保留由邏輯門聯動），讓待評標籤全部具備純碼規則
    assert client.patch(f"/api/tags/{t_leg['id']}", json={"ai_enabled": False}).status_code == 200
    r_single = client.post(f"/api/ai/media/{fresh_mid}")
    assert r_single.status_code == 200
    assert set(r_single.json()["matched_tag_names"]) == {"黑絲", "腿控"}
    assert len(llm_calls) == 0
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
    t_silk = client.post("/api/tags", json={"name": "黑絲"}).json()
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
        json={"name": "黑絲精選", "tag_ids": [t_silk["id"]], "match_mode": "all", "sort_mode": "hot"},
    )
    assert r_col.status_code == 200
    col = r_col.json()
    assert col["name"] == "黑絲精選" and col["count"] == 1 and col["sort_mode"] == "hot"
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
    r_col_up = client.patch(f"/api/tags/collections/{col['id']}", json={"name": "黑絲熱榜"})
    assert r_col_up.status_code == 200 and r_col_up.json()["name"] == "黑絲熱榜"
    assert client.delete(f"/api/tags/collections/{col['id']}").status_code == 200
    assert client.get("/api/tags/collections").json()["collections"] == []
    assert list(cfg.covers_dir.glob(f"{col['id']}_*.webp")) == []

    # 4. 前置提示詞預設組 CRUD（僅留唯一內建工具「提示詞高手」+ 保留 builtin_ 命名保護 + 自訂增刪）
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
    assert [p["id"] for p in r_pre_upd.json()["presets"]] == ["builtin_prompt_master", created_pre["id"]]

    # 不可刪除保留 builtin_ 命名空間
    assert client.delete("/api/ai/presets/builtin_reserved").status_code == 400
    # 可刪除自訂預設
    assert client.delete(f"/api/ai/presets/{created_pre['id']}").status_code == 200
    db.close()















