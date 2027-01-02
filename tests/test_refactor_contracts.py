"""M5 黑盒契約與 SSD / 效能回歸測試。

嚴格使用 tmp_path 與記憶體合成測試素材，絕不觸碰真實媒體庫或專案 data/。
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import io
import json
import socket
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient
from PIL import Image

from app.config import ConfigManager
from app.db import Database
from app.main import create_app


def _make_png_bytes(
    color: tuple[int, int, int] = (90, 140, 210),
    size: tuple[int, int] = (160, 240),
) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


def _build_env(tmp_path: Path, *, ai_chat_fn=None) -> dict:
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
    app = create_app(config=cfg, db=db, start_workers=False, ai_chat_fn=ai_chat_fn)
    client = TestClient(app, client=("127.0.0.1", 50200))
    assert client.post("/api/auth/setup", json={"password": "ContractPass123!"}).status_code == 200
    return {
        "client": client,
        "app": app,
        "cfg": cfg,
        "db": db,
        "media_root": media_root,
        "data_dir": data_dir,
    }


def test_s1_config_manager_ssd_guard_and_concurrency(tmp_path: Path):
    # 1. create_dirs=False 供純讀取啟動參數使用，未建檔前不應主動寫盤或建目錄
    ro_data = tmp_path / "ro_data"
    ro_cfg = ro_data / "config.json"
    cfg_ro = ConfigManager(config_path=ro_cfg, data_dir=ro_data, create_dirs=False)
    assert not ro_data.exists()
    assert not ro_cfg.exists()
    assert cfg_ro.get("port") == 8788

    # 2. 值未變更時 update / set_serving_paused 應跳過寫盤，避免無意義磨損 SSD
    data_dir = tmp_path / "cfg_data"
    media_root = tmp_path / "cfg_media"
    media_root.mkdir()
    cfg_path = data_dir / "config.json"
    cfg = ConfigManager(config_path=cfg_path, data_dir=data_dir)
    cfg.update({"media_root": str(media_root), "idle_lock_seconds": 300, "serving_paused": False})

    mtime_before = cfg_path.stat().st_mtime_ns
    raw_before = cfg_path.read_text(encoding="utf-8")
    time.sleep(0.02)

    cfg.update({})
    cfg.update({"idle_lock_seconds": 300})
    cfg.set_serving_paused(False)
    assert cfg_path.stat().st_mtime_ns == mtime_before
    assert cfg_path.read_text(encoding="utf-8") == raw_before

    # 值確實異動時仍必須正常落盤
    cfg.update({"idle_lock_seconds": 360})
    assert json.loads(cfg_path.read_text(encoding="utf-8"))["idle_lock_seconds"] == 360

    # 3. 多執行緒併發寫入不可互撞覆寫或遺留 .tmp 暫存檔
    barrier = threading.Barrier(8)

    def _worker(idx: int) -> None:
        barrier.wait(timeout=5.0)
        for step in range(12):
            cfg.update({"idle_lock_seconds": 300 + idx * 20 + step, f"k_{idx}": step})

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        futs = [pool.submit(_worker, i) for i in range(8)]
        for f in futs:
            f.result(timeout=10.0)

    assert list(data_dir.glob("*.tmp")) == []
    final_data = json.loads(cfg_path.read_text(encoding="utf-8"))
    for i in range(8):
        assert final_data[f"k_{i}"] == 11


def test_s7_database_read_conn_pruning_and_safe_close(tmp_path: Path):
    db = Database(tmp_path / "s7.db")
    barrier = threading.Barrier(8)

    def _short_reader() -> None:
        with db.read() as conn:
            assert conn.execute("SELECT 1").fetchone()[0] == 1
        # 等待全部短命執行緒皆取得連線後才同時退出，確保皆曾進駐 _read_conns
        barrier.wait(timeout=5.0)

    threads = [threading.Thread(target=_short_reader) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)

    assert len(db._read_conns) == 8

    # 下一次寫入或新讀取後應自動回收已死亡執行緒的唯讀連線，防止長期累積洩漏
    with db.session() as conn:
        conn.execute(
            "INSERT INTO tags (id, name, created_at, updated_at) VALUES ('t1', '測試', 1.0, 1.0)"
        )
    assert len(db._read_conns) == 0

    with db.read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM tags WHERE id = 't1'").fetchone()[0] == 1
    assert len(db._read_conns) == 1

    # close() 必須依序關閉唯讀連線、執行 WAL checkpoint 再關閉寫入連線
    db.close()
    assert db._closed is True
    assert db._read_conns == []
    assert db._write_conn is None


def test_s4_view_count_ram_buffering_consistency_and_trash_cleanup(tmp_path: Path):
    env = _build_env(tmp_path)
    client: TestClient = env["client"]
    db: Database = env["db"]
    media_root: Path = env["media_root"]

    for i in range(5):
        (media_root / f"v_{i}.png").write_bytes(_make_png_bytes((20 + i * 35, 90, 150)))
    env["app"].state.media.sync_library(force=True)
    items = client.get("/api/media").json()["items"]
    mids = [x["id"] for x in items]

    # 建 1 個集合供測試 /api/tags/collections 觸發前導 view flush
    t = client.post("/api/tags", json={"name": "熱門"}).json()
    client.put(f"/api/media/{mids[2]}/tags", json={"tag_ids": [t["id"]]})
    assert client.post(
        "/api/tags/collections",
        json={"name": "熱榜集合", "tag_ids": [t["id"]], "match_mode": "all", "sort_mode": "hot"},
    ).status_code == 200

    # 1. 未滿 10 筆且未逾 20s 時僅留於 RAM 緩衝，API 仍須即時反映最新累計次數
    for mid in (mids[0], mids[1]):
        r = client.post(f"/api/media/{mid}/view")
        assert r.status_code == 200
        assert r.json()["view_count"] == 1
    with db.read() as conn:
        for mid in (mids[0], mids[1]):
            assert conn.execute("SELECT view_count FROM media_items WHERE id = ?", (mid,)).fetchone()[0] == 0

    # 2. 查詢熱門列表會強制同步 flush 並以一致視圖排序回傳
    hot = client.get("/api/media?sort=hot").json()["items"]
    assert {x["id"] for x in hot[:2]} == {mids[0], mids[1]}
    with db.read() as conn:
        for mid in (mids[0], mids[1]):
            assert conn.execute("SELECT view_count FROM media_items WHERE id = ?", (mid,)).fetchone()[0] == 1

    # 3. /api/tags（內嵌集合列表與動態封面計算）亦須 flush 待寫瀏覽數
    assert client.post(f"/api/media/{mids[2]}/view").json()["view_count"] == 1
    with db.read() as conn:
        assert conn.execute("SELECT view_count FROM media_items WHERE id = ?", (mids[2],)).fetchone()[0] == 0
    r_tags = client.get("/api/tags")
    assert r_tags.status_code == 200 and len(r_tags.json()["collections"]) == 1
    with db.read() as conn:
        assert conn.execute("SELECT view_count FROM media_items WHERE id = ?", (mids[2],)).fetchone()[0] == 1

    # 4. MediaService.shutdown() 關閉時強制把剩餘緩衝落盤
    assert client.post(f"/api/media/{mids[3]}/view").json()["view_count"] == 1
    with db.read() as conn:
        assert conn.execute("SELECT view_count FROM media_items WHERE id = ?", (mids[3],)).fetchone()[0] == 0
    env["app"].state.media.shutdown()
    with db.read() as conn:
        assert conn.execute("SELECT view_count FROM media_items WHERE id = ?", (mids[3],)).fetchone()[0] == 1

    # 5. 項目移入回收區時須清除該項未落盤的 pending view 緩衝
    assert client.post(f"/api/media/{mids[4]}/view").json()["view_count"] == 1
    assert mids[4] in env["app"].state.media.query_svc.tag_ops._pending_views
    assert client.post("/api/media/delete", json={"media_ids": [mids[4]]}).status_code == 200
    assert mids[4] not in env["app"].state.media.query_svc.tag_ops._pending_views
    db.close()


def test_s3_thumb_negative_cache_and_prewarm_batch_metadata(tmp_path: Path, monkeypatch):
    import app.services.media_thumbs as thumbs_mod

    env = _build_env(tmp_path)
    client: TestClient = env["client"]
    db: Database = env["db"]
    media_root: Path = env["media_root"]

    (media_root / "corrupt.png").write_bytes(b"not-a-valid-png-payload")
    for i in range(4):
        (media_root / f"good_{i}.png").write_bytes(_make_png_bytes((40 * i + 20, 120, 190), size=(120, 180)))
    env["app"].state.media.sync_library(force=True)

    items = client.get("/api/media").json()["items"]
    by_id = {x["id"]: x for x in items}
    with db.read() as conn:
        corrupt_id = conn.execute("SELECT id FROM media_items WHERE rel_path = 'corrupt.png'").fetchone()[0]
        good_ids = [r[0] for r in conn.execute("SELECT id FROM media_items WHERE rel_path LIKE 'good_%'").fetchall()]
        # 確認剛同步完畢時尚未產生縮圖與寫入 thumb_file
        for gid in good_ids:
            assert conn.execute("SELECT thumb_file FROM media_items WHERE id = ?", (gid,)).fetchone()[0] is None
    assert corrupt_id in by_id

    # 1. 損毀檔案 120 秒負快取：連打 3 次縮圖端點只應解碼失敗 1 次，後續直接命中負快取
    orig_open = thumbs_mod.Image.open
    decode_calls = {"n": 0}

    def _spy_open(fp, *args, **kwargs):
        if Path(str(fp)).name == "corrupt.png":
            decode_calls["n"] += 1
        return orig_open(fp, *args, **kwargs)

    monkeypatch.setattr(thumbs_mod.Image, "open", _spy_open)
    for _ in range(3):
        assert client.get(f"/api/media/{corrupt_id}/thumb").status_code == 404
    assert decode_calls["n"] == 1

    # 2. 預熱微批完成後，4 筆縮圖與中繼資料應批次落盤至 DB 與 thumbs/
    env["app"].state.media.thumb_svc.schedule_prewarm(good_ids)
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        with db.read() as conn:
            ready = conn.execute(
                "SELECT COUNT(*) FROM media_items WHERE thumb_file IS NOT NULL AND width = 120 AND height = 180"
            ).fetchone()[0]
        if ready == 4:
            break
        time.sleep(0.05)

    with db.read() as conn:
        rows = conn.execute(
            "SELECT width, height, thumb_file FROM media_items WHERE rel_path LIKE 'good_%'"
        ).fetchall()
    assert len(rows) == 4
    for r in rows:
        assert r["width"] == 120 and r["height"] == 180
        assert r["thumb_file"] and (env["data_dir"] / "thumbs" / r["thumb_file"]).is_file()
    db.close()


def test_removed_legacy_endpoints_return_404_or_405(tmp_path: Path):
    """確認已清除的舊版 VLM 分類、擴寫、去味、Few-Shot、Passkey 與死端點不再暴露。"""
    env = _build_env(tmp_path)
    client: TestClient = env["client"]
    try:
        removed_checks = [
            ("POST", "/api/ai/run"),
            ("POST", "/api/ai/chat/stream"),
            ("POST", "/api/ai/polish/stream"),
            ("POST", "/api/ai/unload"),
            ("POST", "/api/ai/captions/clear"),
            ("POST", "/api/ai/tagged/preview"),
            ("POST", "/api/ai/prompts/few-shot/append"),
            ("POST", "/api/ai/media/fake_mid"),
            ("POST", "/api/ai/media/fake_mid/expand/stream"),
            ("GET", "/api/media/fake_mid/expansions"),
            ("PUT", "/api/tags/fake_tid/ai-prompt"),
            ("PUT", "/api/tags/fake_tid/ai-profile"),
            ("POST", "/api/tags/fake_tid/ai-profile/learn"),
            ("PUT", "/api/tags/fake_tid/ai-samples"),
            ("POST", "/api/ai/tags/fake_tid/draft-rule"),
            ("POST", "/api/ai/tags/fake_tid/dry-run"),
            ("GET", "/api/ai/wd/noise-filter"),
            ("GET", "/api/auth/passkeys"),
            ("POST", "/api/auth/passkey/register/options"),
            ("POST", "/api/auth/passkey/login/options"),
        ]
        for method, path in removed_checks:
            r = client.request(method, path)
            assert r.status_code in (404, 405), f"{method} {path} unexpectedly returned {r.status_code}"

        # 認證狀態不再回傳 Passkey 欄位；Para Public 保留設定端點的相容零預設欄位
        auth_st = client.get("/api/auth/status").json()
        assert "has_passkey" not in auth_st and "can_use_passkey" not in auth_st
        settings = client.get("/api/settings").json()
        assert settings["ai_enabled"] is False
        assert "ai_wd_engine" in settings and "download_dedup_enabled" in settings
    finally:
        env["db"].close()


def test_s8_m3_upload_size_limit_and_public_module_contracts(tmp_path: Path, monkeypatch):
    import app.ai_tagger as ai_tagger_mod
    import app.infra.fs_utils as fs_utils_mod
    import app.media as media_mod
    import app.routers.media as media_router_mod
    import app.services.ai_prompts as ai_prompts_mod
    import app.services.wd_rule_engine as wd_rule_engine_mod

    env = _build_env(tmp_path)
    client: TestClient = env["client"]
    media_root: Path = env["media_root"]

    # 1. 上傳單檔超過上限必須回傳 413 並清理 .para_tmp 暫存檔（以小上限測免寫 512MB 真實大檔）
    monkeypatch.setattr(media_router_mod, "_MAX_UPLOAD_BYTES", 1024)
    r_too_big = client.post(
        "/api/media/upload",
        files=[("files", ("oversized.png", b"X" * 2048, "image/png"))],
        data={"tag_ids": "[]"},
    )
    assert r_too_big.status_code == 413
    tmp_dir = media_root / ".para_tmp"
    assert tmp_dir.is_dir() and list(tmp_dir.iterdir()) == []

    small_png = _make_png_bytes((150, 90, 200), size=(32, 32))
    assert len(small_png) < 1024
    r_ok = client.post(
        "/api/media/upload",
        files=[("files", ("small.png", small_png, "image/png"))],
        data={"tag_ids": "[]"},
    )
    assert r_ok.status_code == 200
    assert r_ok.json()["count"] == 1
    assert list(tmp_dir.iterdir()) == []

    # 2. 公開模組 re-export 與基礎設施函式契約
    for sym in (
        "ALL_ID",
        "ALL_MEDIA_EXTS",
        "MediaService",
        "_parse_ffmpeg_video_meta",
        "sanitize_filename",
        "sanitize_tag_name",
        "unique_dest_path",
    ):
        assert hasattr(media_mod, sym)

    for sym in (
        "AITaggerService",
        "prepare_media_image_b64",
        "prepare_uploaded_image_b64",
    ):
        assert hasattr(ai_tagger_mod, sym)

    for sym in (
        "PROMPT_SPECS",
        "resolve_prompt",
        "list_prompt_presets",
        "format_injected_tag_features",
        "build_story_alchemy_turn",
    ):
        assert hasattr(ai_prompts_mod, sym)

    for sym in (
        "WDRuleEngine",
        "evaluate_wd_rule",
        "extract_tag_scores_map",
        "is_active_wd_rule",
        "normalize_wd_rule",
    ):
        assert hasattr(wd_rule_engine_mod, sym)

    assert media_router_mod.guess_mime is fs_utils_mod.guess_mime

    # 3. 精簡後所有現行靜態模組路由皆須正常回應 200 + no-cache，且已刪舊檔回 404
    active_paths = (
        "/css/app.css",
        "/js/app.js",
        "/js/ai_chat.js",
        "/js/core/sse_stream.js",
        "/js/ui/hold_gesture.js",
        "/js/features/app_shell/nav_history.js",
        "/js/features/app_shell/privacy_lock.js",
        "/js/features/app_shell/topbar_dock.js",
        "/js/features/tag_studio/studio_detail.js",
        "/js/features/tag_studio/studio_list.js",
        "/js/features/tag_studio/studio_state.js",
        "/js/features/wd_stats/wd_inspector.js",
        "/js/features/wd_stats/wd_rule_preview.js",
    )
    for asset_path in active_paths:
        resp = client.get(asset_path)
        assert resp.status_code == 200, f"{asset_path} returned {resp.status_code}"
        assert "no-cache" in resp.headers.get("cache-control", "")

    for removed_asset in (
        "/js/features/expand_sheet.js",
        "/js/features/ai_prompts_sheet.js",
        "/js/features/ai_rescan_sheet.js",
        "/js/features/tag_studio/studio_ai_draft.js",
    ):
        assert client.get(removed_asset).status_code == 404
    env["db"].close()


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_m3_nonblocking_range_and_sse_under_slow_sync_route(tmp_path: Path, monkeypatch):
    def quick_chat(_payload: dict) -> dict:
        return {"message": {"content": "非阻塞串流首包OK"}}

    media_root = tmp_path / "media_root"
    data_dir = tmp_path / "data"
    media_root.mkdir()
    data_dir.mkdir()
    # 寫入大於 10 bytes 的合法合成圖供 206 Range 測試
    (media_root / "stream_sample.png").write_bytes(_make_png_bytes((60, 120, 180), size=(200, 200)))

    port = _pick_free_port()
    cfg = ConfigManager(config_path=data_dir / "config.json", data_dir=data_dir)
    cfg.update(
        {
            "media_root": str(media_root),
            "host": "127.0.0.1",
            "port": port,
            "allowed_ips": ["127.0.0.1", "::1"],
            "local_self_ips": ["127.0.0.1", "::1"],
                    }
    )
    db = Database(data_dir / "para.db")
    app = create_app(config=cfg, db=db, start_workers=False, ai_chat_fn=quick_chat)
    app.state.media.sync_library(force=True)

    with db.read() as conn:
        mid = conn.execute("SELECT id FROM media_items LIMIT 1").fetchone()[0]

    slow_entered = threading.Event()

    def _slow_logic_rules():
        slow_entered.set()
        time.sleep(0.6)
        return []

    monkeypatch.setattr(app.state.media, "list_logic_rules", _slow_logic_rules)

    uv_cfg = uvicorn.Config(app, host="127.0.0.1", port=port, log_config=None, access_log=False)
    server = uvicorn.Server(uv_cfg)
    sv_thread = threading.Thread(target=server.run, daemon=True)
    sv_thread.start()

    base_url = f"http://127.0.0.1:{port}"
    try:
        with httpx.Client(base_url=base_url, timeout=10.0) as http:
            for _ in range(50):
                try:
                    if http.get("/api/auth/status").status_code == 200:
                        break
                except Exception:
                    time.sleep(0.05)

            assert http.post("/api/auth/setup", json={"password": "ContractPass123!"}).status_code == 200

            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                slow_fut = pool.submit(lambda: httpx.get(f"{base_url}/api/tags/logic-rules", cookies=http.cookies, timeout=10.0))
                assert slow_entered.wait(timeout=3.0)

                t0 = time.perf_counter()
                r_auth = http.get("/api/auth/status")
                dt_auth = time.perf_counter() - t0
                assert r_auth.status_code == 200
                assert dt_auth < 0.35

                t1 = time.perf_counter()
                r_range = http.get(f"/api/media/{mid}/file", headers={"Range": "bytes=0-9"})
                dt_range = time.perf_counter() - t1
                assert r_range.status_code == 206
                assert len(r_range.content) == 10
                assert dt_range < 0.35

                t2 = time.perf_counter()
                first_line_dt = None
                lines: list[str] = []
                with http.stream(
                    "POST",
                    "/api/ai/story/stream",
                    json={"messages": [{"role": "user", "content": "hi"}], "include_wd_hints": False},
                ) as s_resp:
                    assert s_resp.status_code == 200
                    for line in s_resp.iter_lines():
                        if line.startswith("data:"):
                            if first_line_dt is None:
                                first_line_dt = time.perf_counter() - t2
                            lines.append(line)
                assert first_line_dt is not None and first_line_dt < 0.35
                assert any("非阻塞串流首包OK" in ln for ln in lines)

                r_slow = slow_fut.result(timeout=5.0)
                assert r_slow.status_code == 200
    finally:
        server.should_exit = True
        sv_thread.join(timeout=5.0)
        db.close()


@pytest.mark.parametrize(
    "req_kwargs",
    [
        {"content": b"{invalid json", "headers": {"Content-Type": "application/json"}},
        {"content": b"null", "headers": {"Content-Type": "application/json"}},
        {"json": {"content": 123}},
        {"data": {"other": "1"}},
    ],
)
def test_bug1_cookies_invalid_payload_boundaries(tmp_path: Path, req_kwargs: dict):
    env = _build_env(tmp_path)
    try:
        r = env["client"].post("/api/settings/cookies", **req_kwargs)
        assert r.status_code in (400, 415, 422)
        assert not env["cfg"].cookies_path.exists()
    finally:
        env["db"].close()


def test_sse_fast_completion_never_drops_stream_output(tmp_path: Path):
    seq = {"n": 0}

    def instant_chat(payload: dict) -> dict:
        props = (payload.get("format") or {}).get("properties", {}) if isinstance(payload.get("format"), dict) else {}
        if "summary_zh" in props:
            return {"message": {"content": json.dumps({"summary_zh": "極速串流測試圖"}, ensure_ascii=False)}}
        seq["n"] += 1
        return {"message": {"content": f"極速完成段落_{seq['n']}"}}

    env = _build_env(tmp_path, ai_chat_fn=instant_chat)
    client: TestClient = env["client"]
    try:
        # 預寫擴寫模型為空走快速 mock，並先準備 1 張合成圖
        assert client.patch("/api/settings", json={"ai_expand_model": ""}).status_code == 200
        up = client.post(
            "/api/media/upload",
            files=[("files", ("fast.png", _make_png_bytes((110, 70, 150)), "image/png"))],
            data={"tag_ids": "[]"},
        ).json()
        mid = up["saved"][0]["id"]

        for idx in range(1, 7):
            r = client.post(
                "/api/ai/story/stream",
                json={"media_id": mid, "messages": [{"role": "user", "content": f"測試_{idx}"}], "length": "short"},
            )
            assert r.status_code == 200
            events = [
                json.loads(line[5:].strip())
                for line in r.text.splitlines()
                if line.startswith("data:")
            ]
            assert any(e.get("type") == "done" for e in events)
            rendered = ""
            for e in events:
                if e.get("type") == "delta":
                    rendered += str(e.get("text") or "")
                elif e.get("type") == "replace":
                    rendered = str(e.get("text") or "")
            assert f"極速完成段落_{idx}" in rendered
    finally:
        env["db"].close()


def test_q1_q5_and_android_structured_rules_contract(tmp_path: Path, monkeypatch):
    import app.routers.tags as tags_router_mod
    from app.services.media_tag_ops import MediaTagOpsService
    from app.services.tag_logic import TagLogicService

    fake_models = tmp_path / "models"
    fake_models.mkdir()
    (fake_models / "eva_download_status.txt").write_text("DOWNLOADING:fake", encoding="utf-8")

    env = _build_env(tmp_path)
    client: TestClient = env["client"]
    try:
        # 公開方法契約與封面分塊上限防呆
        assert hasattr(TagLogicService, "load_tag_lookup")
        assert hasattr(MediaTagOpsService, "apply_logic_in_tx")

        tag = client.post("/api/tags", json={"name": "規則測試標"}).json()
        tid = tag["id"]
        monkeypatch.setattr(tags_router_mod, "_MAX_COVER_BYTES", 512)
        r_big = client.post(
            f"/api/tags/{tid}/cover/upload",
            files={"file": ("big.png", b"X" * 1024, "image/png")},
        )
        assert r_big.status_code == 400
        assert "上限 25MB" in r_big.json()["detail"]

        # Q4 Android PATCH 三欄結構化規則契約（同步 ai_prompt 且不覆蓋他欄）
        r_rule = client.patch(
            f"/api/tags/{tid}",
            json={
                "ai_rule_include": "海景、廣角",
                "ai_rule_exclude": "室內",
                "ai_rule_notes": "優先看光線層次",
            },
        )
        assert r_rule.status_code == 200
        body = r_rule.json()
        assert body["ai_rule_include"] == "海景、廣角"
        assert body["ai_rule_exclude"] == "室內"
        assert body["ai_rule_notes"] == "優先看光線層次"
        assert "海景" in body["ai_prompt"] and "室內" in body["ai_prompt"]

        r_partial = client.patch(f"/api/tags/{tid}", json={"ai_rule_notes": "更新備註"})
        assert r_partial.status_code == 200
        pbody = r_partial.json()
        assert pbody["ai_rule_include"] == "海景、廣角"
        assert pbody["ai_rule_exclude"] == "室內"
        assert pbody["ai_rule_notes"] == "更新備註"
    finally:
        env["db"].close()


def test_minimal_pipeline_prompts_and_no_builtin_presets_contract(tmp_path: Path):
    from app.services.ai_presets import DEFAULT_PROMPT_PRESETS
    from app.services.ai_prompts import (
        build_story_alchemy_turn,
        format_injected_tag_features,
    )

    env = _build_env(tmp_path)
    client: TestClient = env["client"]
    forbidden_terms = (
        "官能寫手",
        "影評／構圖評論家",
        "角色第一人稱演繹",
        "純情境白描",
        "女角三軸",
        "女主角本人當下的三軸狀態",
        "感官特寫",
        "強忍到潰堤",
    )
    try:
        assert [p["id"] for p in DEFAULT_PROMPT_PRESETS] == ["builtin_prompt_master"]
        r_pre = client.get("/api/ai/presets")
        assert r_pre.status_code == 200
        pre_list = r_pre.json()["presets"]
        assert len(pre_list) == 1 and pre_list[0]["name"] == "提示詞高手"
        pm_txt = pre_list[0]["prompt"]
        assert "<thought>" in pm_txt and "<state>" in pm_txt and "<reply>" in pm_txt and "規則 0" in pm_txt and "_delta" in pm_txt and "```json" in pm_txt and "```text" in pm_txt
        assert pre_list[0]["engine"]["enabled"] is False
        for bad in forbidden_terms:
            assert bad not in pre_list[0]["name"] and bad not in pm_txt

        # 精簡後僅保留唯一活躍系統契約 story_alchemy
        r_pm = client.get("/api/ai/prompts")
        assert r_pm.status_code == 200
        prompts = r_pm.json()["prompts"]
        assert [item["key"] for item in prompts] == ["story_alchemy"]
        for bad in forbidden_terms:
            assert bad not in prompts[0]["default"]

        # 管線組裝函式僅保留結構／格式說明，不偷偷注入風格導向
        injected = format_injected_tag_features([{"name": "海景", "ai_rule_include": "廣角"}])
        assert "女主角" not in injected and "感官" not in injected

        turn_first = build_story_alchemy_turn(user_instruction="", injected_tags_block=injected, is_first_turn=True)
        turn_next = build_story_alchemy_turn(user_instruction="", injected_tags_block="", is_first_turn=False)
        for bad in ("女主角", "感官", "肢體", "心理"):
            assert bad not in turn_first and bad not in turn_next

        # 舊設定殘留 builtin_* 項目亦應被防呆過濾，不影響使用者自訂預設
        env["cfg"].update(
            {
                "ai_prompt_presets": [
                    {"id": "builtin_heroine", "name": "舊內建", "prompt": "old"},
                    {"id": "preset_user1", "name": "我的自訂", "prompt": "custom"},
                ]
            }
        )
        r_filtered = client.get("/api/ai/presets")
        assert r_filtered.status_code == 200
        assert [p["id"] for p in r_filtered.json()["presets"]] == ["builtin_prompt_master", "preset_user1"]

        # DELETE /api/ai/stream-jobs 可依 kind / scope_key 精準清除，避免清空後重開復活舊輸出
        hub = env["app"].state.ai_tagger.stream_hub
        j_story = hub.start_job(
            kind="story_alchemy",
            scope_key="story:general",
            producer_fn=lambda _ev: iter([{"type": "delta", "text": "舊對話輸出"}, {"type": "done"}]),
        )
        j_media = hub.start_job(
            kind="story_alchemy",
            scope_key="story:media:m1",
            producer_fn=lambda _ev: iter([{"type": "delta", "text": "舊附圖對話輸出"}, {"type": "done"}]),
        )
        for _ in range(40):
            if j_story.status == "done" and j_media.status == "done":
                break
            time.sleep(0.02)
        r_del = client.delete("/api/ai/stream-jobs", params={"scope_key": "story:general", "kind": "story_alchemy"})
        assert r_del.status_code == 200 and r_del.json()["removed"] == 1
        rem_jobs = client.get("/api/ai/stream-jobs").json()["jobs"]
        assert [j["scope_key"] for j in rem_jobs] == ["story:media:m1"]

        r_del_all = client.delete("/api/ai/stream-jobs", params={"kind": "story_alchemy"})
        assert r_del_all.status_code == 200 and r_del_all.json()["removed"] == 1
        assert client.get("/api/ai/stream-jobs").json()["jobs"] == []
    finally:
        env["db"].close()


def test_interactive_game_engine_blackboard_and_tagged_stream_contract(tmp_path: Path):
    from app.services.ai_game_engine import (
        TaggedStreamParser,
        build_engine_system_prompt,
        normalize_engine_config,
        roll_initial_state,
    )

    raw_engine = {
        "enabled": True,
        "enable_thought": True,
        "auto_format_prompt": True,
        "end_statuses": ["DEAL", "KICK_OUT"],
        "vars": [
            {"key": "floor_price", "label": "真實底價", "type": "number", "initial": 400, "random_min": 300, "random_max": 500, "secret": True},
            {"key": "current_offer", "label": "老闆報價", "type": "number", "initial": 800, "min": 0, "max": 9999},
            {"key": "patience", "label": "耐心", "type": "meter", "initial": 100, "min": 0, "max": 100},
            {"key": "status", "label": "狀態", "type": "text", "initial": "NEGOTIATING"},
        ],
    }
    norm = normalize_engine_config(raw_engine)
    rolled = roll_initial_state(norm)
    assert 300 <= rolled["floor_price"] <= 500
    assert rolled["patience"] == 100

    # 1. 佔位符代入、絕密標註、格式契約自動附加（含自動附加開關關閉驗證）
    sys_txt, live = build_engine_system_prompt("底價 {floor_price}，保留 {unknown_brace}", norm, {"floor_price": 380, "patience": 90})
    assert "底價 380，保留 {unknown_brace}" in sys_txt
    assert "絕密" in sys_txt
    assert "<thought>" in sys_txt and "<state>" in sys_txt and "<reply>" in sys_txt
    assert live["patience"] == 90

    no_fmt = normalize_engine_config({**raw_engine, "auto_format_prompt": False})
    sys_no_fmt, _ = build_engine_system_prompt("手寫規則", no_fmt, live)
    assert "<reply>" not in sys_no_fmt and "【當前系統狀態" in sys_no_fmt

    # 2. 分段串流解析（含跨 chunk 切割標籤 + delta 計算與夾限）
    parser = TaggedStreamParser(norm, {"floor_price": 400, "current_offer": 800, "patience": 100, "status": "NEGOTIATING"})
    chunks = [
        "<th", "ought>顧客出 200 < 280，大幅扣耐心</th", "ought>\n",
        "<sta", 'te>{"patience_delta": -30, "current_offer": 760, "status": "NEGOTIATING"}</state>\n',
        "<rep", "ly>這價格太誇張了，", "最少 760！</rep", "ly>",
    ]
    evs: list[dict] = []
    for c in chunks:
        evs.extend(parser.feed(c))
    evs.extend(parser.flush())

    thought_ev = next(e for e in evs if e["type"] == "thought")
    state_ev = next(e for e in evs if e["type"] == "state")
    reply_txt = "".join(e["text"] for e in evs if e["type"] == "delta")
    assert "200 < 280" in thought_ev["text"]
    assert state_ev["state"]["patience"] == 70
    assert state_ev["changes"]["patience"]["delta"] == -30
    assert state_ev["state"]["current_offer"] == 760
    assert state_ev["ended"] is False
    assert reply_txt == "這價格太誇張了，最少 760！"

    # 3. 純 JSON 容錯降級（手寫 JSON 輸出規則亦自動相容）＋ 命中結算狀態
    p_json = TaggedStreamParser(norm, {"floor_price": 400, "current_offer": 760, "patience": 70, "status": "NEGOTIATING"})
    jevs = p_json.feed('{"thought":"高於底價成交","current_offer":420,"patience_delta":5,"status":"DEAL","reply":"成交！"}')
    jevs.extend(p_json.flush())
    j_state = next(e for e in jevs if e["type"] == "state")
    assert j_state["state"]["status"] == "DEAL" and j_state["ended"] is True and j_state["state"]["patience"] == 75
    assert "".join(e["text"] for e in jevs if e["type"] == "delta") == "成交！"

    # 4. 純文字無標籤降級不吞字
    p_plain = TaggedStreamParser(norm, live)
    pevs = p_plain.feed("這是一段完全沒寫 XML 標籤的自然回覆文字。")
    pevs.extend(p_plain.flush())
    assert "".join(e["text"] for e in pevs if e["type"] == "delta") == "這是一段完全沒寫 XML 標籤的自然回覆文字。"

    # 5. API 端到端：預設組持久化 engine + /api/ai/story/stream 串流分離事件 + 新增前端模組路由 200
    seen_sys: list[str] = []

    def engine_chat(payload: dict) -> dict:
        seen_sys.append(payload["messages"][0]["content"])
        return {
            "message": {
                "content": (
                    "<thought>計算：出價 250 低於 280</thought>\n"
                    '<state>{"patience_delta": -30, "current_offer": 780}</state>\n'
                    "<reply>別開玩笑了，最低 780！</reply>"
                )
            }
        }

    env = _build_env(tmp_path, ai_chat_fn=engine_chat)
    client: TestClient = env["client"]
    try:
        r_save = client.post(
            "/api/ai/presets",
            json={"name": "拍賣測試組", "prompt": "底價 {floor_price}", "engine": raw_engine},
        )
        assert r_save.status_code == 200
        assert r_save.json()["preset"]["engine"]["enabled"] is True
        assert len(r_save.json()["preset"]["engine"]["vars"]) == 4

        r_stream = client.post(
            "/api/ai/story/stream",
            json={
                "messages": [{"role": "user", "content": "我出 250"}],
                "system_prompt": "底價 {floor_price}",
                "engine": raw_engine,
                "engine_state": {"floor_price": 400, "current_offer": 800, "patience": 100, "status": "NEGOTIATING"},
            },
        )
        assert r_stream.status_code == 200
        assert seen_sys and "底價 400" in seen_sys[0]
        assert '"type": "thought"' in r_stream.text
        assert '"type": "state"' in r_stream.text
        assert "別開玩笑了，最低 780！" in r_stream.text
        assert "<thought>" not in "".join(
            json.loads(line[5:].strip()).get("text", "")
            for line in r_stream.text.splitlines()
            if line.startswith("data:") and '"type": "delta"' in line
        )
        assert client.get("/js/features/ai_engine/engine_core.js").status_code == 200
        assert client.get("/js/features/ai_engine/engine_parser.js").status_code == 200
        assert client.get("/js/features/ai_engine/engine_editor.js").status_code == 200
        assert client.get("/js/features/ai_engine/engine_guide_modal.js").status_code == 200
        assert client.get("/js/features/wd_stats/wd_i18n.js").status_code == 200
        r_dict = client.get("/js/features/wd_stats/wd_zh_dict.js")
        assert r_dict.status_code == 200 and '"blue sky":"藍天"' in r_dict.text and '"rating:general":"全齡"' in r_dict.text
        assert client.get("/js/ui/markdown.js").status_code == 200
    finally:
        env["db"].close()


def test_repetition_loop_guard_allows_wide_markdown_tables():
    from app.services.ai_runtime import RepetitionLoopGuard

    wide_tables = (
        "| 鍵名 | 顯示名 | 型別 | 初始值 | 上下限 / 隨機 | 絕密 | 用途 | 備註 |\n"
        "| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |\n"
        "| floor_price | 真實底價 | number | 400 | 300~500 | 是 | 底線 | - |",
        "| a | b | c | d | e | f | g | h | i | j |\n"
        "| :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |\n"
        "| 1 | 2 | 3 | 4 | 5 | 6 | 7 | 8 | 9 | 10 |",
        "標題\n" + ("-" * 42) + "\n正文內容正常接續。",
    )
    for sample in wide_tables:
        g = RepetitionLoopGuard()
        for ch in sample:
            assert g.feed(ch) is False, f"多欄 Markdown 表格或分隔線遭誤殺：{sample[:50]}"

    # 真正的失控表格符號死循環仍應被煞車攔截
    g_runaway = RepetitionLoopGuard()
    assert g_runaway.feed("| 欄 |\n|" + (" :--- |" * 35)) is True


def test_camie_v2_dual_engine_preprocess_and_switch_contract(tmp_path: Path):
    from PIL import Image
    from app.services.wd_tagger import _preprocess_pil_for_camie, detect_tagger_model_spec

    # 1. 驗證 Camie v2 官方前處理輸出為 (1, 3, 512, 512) NCHW float32 且補邊為 ImageNet 均值 (≈0)
    im = Image.new("RGBA", (200, 400), (255, 0, 0, 255))
    arr = _preprocess_pil_for_camie(im, target_size=512)
    assert arr.shape == (1, 3, 512, 512)
    assert str(arr.dtype) == "float32"
    # 左邊補邊區域 RGB=(124,116,104) 正規化後接近 0.0
    assert abs(float(arr[0, 0, 256, 5])) < 0.03
    assert abs(float(arr[0, 1, 256, 5])) < 0.03
    assert abs(float(arr[0, 2, 256, 5])) < 0.03
    # 中央紅色區域 R ≈ (1 - 0.485)/0.229 ≈ 2.25
    assert float(arr[0, 0, 256, 256]) > 2.0

    # 2. 在隔離 tmp_path 建立假 WD v3 與假 Camie v2 目錄，驗證雙引擎探索與 PATCH /api/settings 切換
    models_root = tmp_path / "wd_models"
    wd_dir = models_root / "wd-eva02-large-tagger-v3"
    camie_dir = models_root / "camie-tagger-v2"
    wd_dir.mkdir(parents=True)
    camie_dir.mkdir(parents=True)
    (wd_dir / "model.onnx").write_bytes(b"fake")
    (wd_dir / "selected_tags.csv").write_text("tag_id,name,category,count\n1,1girl,0,100\n", encoding="utf-8")
    (camie_dir / "camie-tagger-v2.onnx").write_bytes(b"fake")
    (camie_dir / "camie-tagger-v2-metadata.json").write_text(
        json.dumps(
            {
                "model_info": {"img_size": 512},
                "dataset_info": {
                    "total_tags": 2,
                    "tag_mapping": {
                        "idx_to_tag": {"0": "sunset_glow", "1": "rating_general"},
                        "tag_to_category": {"sunset_glow": "general", "rating_general": "rating"},
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    spec_wd = detect_tagger_model_spec(wd_dir)
    spec_camie = detect_tagger_model_spec(camie_dir)
    assert spec_wd is not None and spec_wd["arch"] == "wd_v3"
    assert spec_camie is not None and spec_camie["arch"] == "camie_v2" and spec_camie["img_size"] == 512

    env = _build_env(tmp_path)
    client: TestClient = env["client"]
    try:
        env["cfg"].update({"ai_wd_model_dir": str(wd_dir)})
        env["app"].state.ai_tagger.wd_tagger._allow_disk_model = True
        env["app"].state.ai_tagger.wd_tagger._predict_fn = None

        s1 = client.get("/api/settings").json()
        assert s1["ai_wd_engine"]["arch"] == "wd_v3"
        assert {e["arch"] for e in s1["ai_wd_engines"]} == {"wd_v3", "camie_v2"}

        r_sw = client.patch("/api/settings", json={"ai_wd_model_dir": str(camie_dir)})
        assert r_sw.status_code == 200
        s2 = client.get("/api/settings").json()
        assert s2["ai_wd_engine"]["arch"] == "camie_v2"
        assert s2["ai_wd_engine"]["name"] == "Camie v2"

        # 聯合繁中詞典須涵蓋常見風景與攝影核心詞
        r_dict = client.get("/js/features/wd_stats/wd_zh_dict.js")
        assert r_dict.status_code == 200
        assert '"sunset":"落日"' in r_dict.text
        assert '"mountain":"山"' in r_dict.text

        # 驗證單標籤 tag_id 重掃僅處理該標籤下的圖片（不浪費時間掃其他標籤）
        media_root = env["cfg"].media_root
        Image.new("RGB", (64, 64), (200, 40, 40)).save(media_root / "sunset_target.png")
        Image.new("RGB", (64, 64), (40, 40, 200)).save(media_root / "other_img.png")
        env["app"].state.media.sync_library(force=True)
        env["app"].state.ai_tagger.wd_tagger._predict_fn = lambda _img: {
            "engine": "camie_v2",
            "rating": "general",
            "rating_score": 0.91,
            "characters": [],
            "general_tags": ["sunset glow"],
            "scored_tags": [{"tag": "sunset glow", "score": 0.62}],
        }
        t_sunset = client.post("/api/tags", json={"name": "日落測"}).json()
        m_all = client.get("/api/media").json()["items"]
        assert len(m_all) == 2
        target_mid = m_all[0]["id"]
        other_mid = m_all[1]["id"]
        assert client.post("/api/media/tags/batch", json={"media_ids": [target_mid], "add_tag_ids": [t_sunset["id"]]}).status_code == 200
        r_ext = client.post("/api/ai/wd/extract", json={"force": True, "tag_id": t_sunset["id"]})
        assert r_ext.status_code == 200
        for _ in range(50):
            st = client.get("/api/ai/wd/status").json()
            if not st["running"]:
                break
            time.sleep(0.03)
        m_info = client.get(f"/api/ai/wd/media/{target_mid}").json()
        o_info = client.get(f"/api/ai/wd/media/{other_mid}").json()
        assert m_info["engine"] == "camie_v2"
        assert any(x["tag"] == "sunset glow" for x in m_info["tags"])
        assert o_info["scanned"] is False

        # 驗證全域降噪：7 個分類開關預設皆關閉且彼此獨立（角色／分級／馬賽克／背景／髮色／瞳色／人數）＋手動屏蔽詞皆在統計前過濾
        init_nf = client.get("/api/ai/wd/status").json()["noise_filter"]
        for k in ("hide_characters", "hide_ratings", "hide_censor", "hide_background", "hide_hair", "hide_eyes", "hide_people"):
            assert init_nf[k] is False

        env["app"].state.ai_tagger.wd_tagger._predict_fn = lambda _img: {
            "engine": "camie_v2",
            "rating": "general",
            "rating_score": 0.91,
            "characters": ["hatsune miku"],
            "general_tags": [
                "1girl",
                "blonde hair",
                "blue eyes",
                "mosaic censoring",
                "white background",
                "white gloves",
                "sunset glow",
            ],
            "scored_tags": [
                {"tag": "1girl", "score": 0.95},
                {"tag": "blonde hair", "score": 0.90},
                {"tag": "blue eyes", "score": 0.88},
                {"tag": "mosaic censoring", "score": 0.85},
                {"tag": "white background", "score": 0.84},
                {"tag": "white gloves", "score": 0.82},
                {"tag": "sunset glow", "score": 0.62},
            ],
        }
        assert client.post("/api/ai/wd/extract", json={"force": True, "tag_id": t_sunset["id"]}).status_code == 200
        for _ in range(50):
            if not client.get("/api/ai/wd/status").json()["running"]:
                break
            time.sleep(0.03)

        # 單獨開馬賽克與髮色：只濾對應兩類，背景／瞳色／人數維持可見
        r_partial = client.patch("/api/ai/wd/noise-filter", json={"hide_censor": True, "hide_hair": True})
        assert r_partial.status_code == 200
        st_partial = client.get(f"/api/ai/wd/tags/{t_sunset['id']}/stats?min_score=0.35").json()
        partial_names = {f["tag"] for f in st_partial["features"]}
        assert "mosaic censoring" not in partial_names
        assert "blonde hair" not in partial_names
        assert {"white background", "blue eyes", "1girl", "sunset glow"}.issubset(partial_names)

        # 全開 7 類＋手動屏蔽
        r_nf = client.patch(
            "/api/ai/wd/noise-filter",
            json={
                "hide_characters": True,
                "hide_ratings": True,
                "hide_censor": True,
                "hide_background": True,
                "hide_hair": True,
                "hide_eyes": True,
                "hide_people": True,
                "add_tags": ["white gloves"],
            },
        )
        assert r_nf.status_code == 200
        st_clean = client.get(f"/api/ai/wd/tags/{t_sunset['id']}/stats?min_score=0.35").json()
        feat_names = [f["tag"] for f in st_clean["features"]]
        assert feat_names == ["sunset glow"]
        assert st_clean["filtered_out_count"] == 8

        m_after = client.get(f"/api/ai/wd/media/{target_mid}").json()
        ig_map = {x["tag"]: x["ignored"] for x in m_after["tags"]}
        assert ig_map["sunset glow"] is False
        assert ig_map["white gloves"] is True
        assert ig_map["char:hatsune miku"] is True
        assert ig_map["rating:general"] is True
        assert ig_map["mosaic censoring"] is True
        assert ig_map["white background"] is True
        assert ig_map["blonde hair"] is True
        assert ig_map["blue eyes"] is True
        assert ig_map["1girl"] is True

        # 解除手動屏蔽後 white gloves 立即回復（免重掃）
        assert client.patch("/api/ai/wd/noise-filter", json={"remove_tags": ["white gloves"]}).status_code == 200
        st_restored = client.get(f"/api/ai/wd/tags/{t_sunset['id']}/stats?min_score=0.35").json()
        assert set(f["tag"] for f in st_restored["features"]) == {"sunset glow", "white gloves"}
    finally:
        env["db"].close()


def test_tag_logic_v2_compound_wd_multitarget_preview_and_edit_contract(tmp_path: Path):
    from PIL import Image

    env = _build_env(tmp_path)
    client: TestClient = env["client"]
    try:
        media_root = env["cfg"].media_root
        for idx in range(5):
            Image.new("RGB", (64, 64), (30 + idx * 40, 80, 140)).save(media_root / f"lg_{idx}.png")
        env["app"].state.media.sync_library(force=True)
        items = client.get("/api/media").json()["items"]
        assert len(items) == 5
        m0, m1, m2, m3, m4 = [it["id"] for it in items]

        # 建立多組標籤：條件、目標（多目標）、排除、免AI、3 標籤互斥群組
        t_tat = client.post("/api/tags", json={"name": "夕陽"}).json()["id"]
        t_acc = client.post("/api/tags", json={"name": "飾品"}).json()["id"]
        t_ban = client.post("/api/tags", json={"name": "禁標"}).json()["id"]
        t_sunset = client.post("/api/tags", json={"name": "日落"}).json()["id"]
        t_fav = client.post("/api/tags", json={"name": "重點收藏"}).json()["id"]
        t_skip = client.post("/api/tags", json={"name": "免AI保護"}).json()["id"]
        assert client.patch(f"/api/tags/{t_skip}", json={"ai_skip_media": True}).status_code == 200
        t_mx1 = client.post("/api/tags", json={"name": "互斥甲"}).json()["id"]
        t_mx2 = client.post("/api/tags", json={"name": "互斥乙"}).json()["id"]
        t_mx3 = client.post("/api/tags", json={"name": "互斥丙"}).json()["id"]

        # 注入各圖的 WD/Camie 萃取詞條分數
        wd_map = {
            m0: {"engine": "camie_v2", "scored_tags": [{"tag": "golden hour light", "score": 0.72}]},
            m1: {"engine": "camie_v2", "scored_tags": [{"tag": "sunset glow", "score": 0.42}]},
            m2: {"engine": "camie_v2", "scored_tags": [{"tag": "golden hour light", "score": 0.85}]},
            m3: {"engine": "camie_v2", "scored_tags": [{"tag": "golden hour light", "score": 0.80}]},
            m4: {"engine": "camie_v2", "scored_tags": [{"tag": "lens flare", "score": 0.90}]},
        }
        with env["db"].session() as conn:
            for mid, obj in wd_map.items():
                conn.execute(
                    "UPDATE media_items SET wd_tags_json = ?, wd_scanned_at = ? WHERE id = ?",
                    (json.dumps(obj, ensure_ascii=False), time.time(), mid),
                )

        # m0: 有「夕陽」＋ WD golden hour light(0.72)
        # m1: 無任何 Para 標籤，但 WD sunset glow(0.42)
        # m2: 有「夕陽」＋「禁標」（應被排除條件擋住）
        # m3: 有「免AI保護」＋ WD golden hour light(0.80)（含 WD 條件時應受免AI保護跳過）
        # m4: 有「飾品」但只有 lens flare
        assert client.post("/api/media/tags/batch", json={"media_ids": [m0], "add_tag_ids": [t_tat]}).status_code == 200
        assert client.post("/api/media/tags/batch", json={"media_ids": [m2], "add_tag_ids": [t_tat, t_ban]}).status_code == 200
        assert client.post("/api/media/tags/batch", json={"media_ids": [m3], "add_tag_ids": [t_skip]}).status_code == 200
        assert client.post("/api/media/tags/batch", json={"media_ids": [m4], "add_tag_ids": [t_acc]}).status_code == 200

        # 1. 草稿即時試算（純 WD 任一 + 排除「禁標」 → 多目標 [日落, 重點收藏]）
        #    應命中 m0(0.72) 與 無標籤的 m1(0.42)；跳過 m2(有禁標) 與 m3(有免AI保護) 與 m4(不中詞條)
        r_pv = client.post(
            "/api/tags/logic-rules/preview",
            json={
                "rule_type": "implies",
                "name": "日落複合草稿",
                "not_tag_ids": [t_ban],
                "wd_any": ["golden hour light", "sunset glow"],
                "wd_min_score": 0.35,
                "target_tag_ids": [t_sunset, t_fav],
                "preview_limit": 12,
            },
        )
        assert r_pv.status_code == 200
        pv = r_pv.json()
        assert pv["affected_media"] == 2
        assert pv["total_added"] == 4
        assert pv["added_media_count"] == 2
        assert {s["media_id"] for s in pv["added_samples"]} == {m0, m1}
        assert set(pv["added_samples"][0]["added_names"]) == {"日落", "重點收藏"}

        # 2. 建立規則並測試 PATCH 原地編輯（提高 wd_min_score 到 0.50，改只命中 m0，且新增 any_tag_ids=[飾品] 命中 m4）
        r_cr = client.post(
            "/api/tags/logic-rules",
            json={
                "rule_type": "implies",
                "name": "日落規則一",
                "not_tag_ids": [t_ban],
                "wd_any": ["golden hour light", "sunset glow"],
                "wd_min_score": 0.35,
                "target_tag_ids": [t_sunset, t_fav],
            },
        )
        assert r_cr.status_code == 200
        rule1 = r_cr.json()
        assert rule1["name"] == "日落規則一"
        assert rule1["uses_wd"] is True
        assert rule1["target_tag_ids"] == [t_sunset, t_fav]

        r_ed = client.patch(
            f"/api/tags/logic-rules/{rule1['id']}",
            json={
                "name": "日落規則一(已編)",
                "any_tag_ids": [t_acc],
                "wd_min_score": 0.50,
            },
        )
        assert r_ed.status_code == 200
        ed = r_ed.json()
        assert ed["name"] == "日落規則一(已編)"
        assert ed["any_tag_ids"] == [t_acc]
        assert ed["wd_min_score"] == 0.50

        # 建立第 2 條規則（供單條 rule_ids 隔離套用測試：有「飾品」→ 補標「互斥甲」）
        r_cr2 = client.post(
            "/api/tags/logic-rules",
            json={
                "rule_type": "implies",
                "source_tag_ids": [t_acc],
                "target_tag_ids": [t_mx1],
            },
        )
        assert r_cr2.status_code == 200
        rule2 = r_cr2.json()

        # 3. 單條獨立套用 rule1：只命中 m0(WD 0.72) 與 m4(有飾品)，m1(0.42 < 0.50) 不中，且 rule2 不得觸發
        r_ap1 = client.post(
            "/api/tags/logic-rules/apply",
            json={"dry_run": False, "rule_ids": [rule1["id"]]},
        )
        assert r_ap1.status_code == 200
        ap1 = r_ap1.json()
        assert ap1["affected_media"] == 2
        assert ap1["total_added"] == 4
        by_id = {it["id"]: set(it["tag_ids"]) for it in client.get("/api/media").json()["items"]}
        assert {t_sunset, t_fav}.issubset(by_id[m0])
        assert {t_sunset, t_fav}.issubset(by_id[m4])
        assert t_sunset not in by_id[m1]
        assert t_sunset not in by_id[m2]
        assert t_sunset not in by_id[m3]
        assert t_mx1 not in by_id[m4]  # rule2 未被執行

        # 4. 手動貼標即時聯動（含 WD 條件）：建一條「必備『夕陽』+ WD sunset glow(≥0.35) → 補標『互斥乙』」
        r_cr3 = client.post(
            "/api/tags/logic-rules",
            json={
                "rule_type": "implies",
                "source_tag_ids": [t_tat],
                "wd_must": ["sunset glow"],
                "wd_min_score": 0.35,
                "target_tag_ids": [t_mx2],
            },
        )
        assert r_cr3.status_code == 200
        # 對 m1 手動貼「夕陽」，因 m1 已有 sunset glow(0.42)，應即時聯動補上「互斥乙」
        r_man = client.post("/api/media/tags/batch", json={"media_ids": [m1], "add_tag_ids": [t_tat]})
        assert r_man.status_code == 200
        assert "互斥乙" in r_man.json().get("logic_added_names", [])

        # 5. 3 標籤互斥群組：對 m1 先有 互斥乙，手動貼 互斥丙 會擠掉 互斥乙
        r_mx = client.post(
            "/api/tags/logic-rules",
            json={
                "rule_type": "mutex",
                "source_tag_ids": [t_mx1],
                "target_tag_ids": [t_mx2, t_mx3],
            },
        )
        assert r_mx.status_code == 200
        mx_rule = r_mx.json()
        assert len(mx_rule["source_tag_ids"]) + len(mx_rule["target_tag_ids"]) == 3

        r_mx_hit = client.post("/api/media/tags/batch", json={"media_ids": [m1], "add_tag_ids": [t_mx3]})
        assert r_mx_hit.status_code == 200
        assert "互斥乙" in r_mx_hit.json().get("logic_removed_names", [])
        m1_tags = next(it["tag_ids"] for it in client.get("/api/media").json()["items"] if it["id"] == m1)
        assert t_mx3 in m1_tags and t_mx2 not in m1_tags

        # 6. 刪除第二目標標籤（重點收藏）應自動清理 spec_json 引用到它的規則
        assert client.delete(f"/api/tags/{t_fav}").status_code == 200
        rem_ids = {r["id"] for r in client.get("/api/tags/logic-rules").json()["rules"]}
        assert rule1["id"] not in rem_ids
        assert rule2["id"] in rem_ids
    finally:
        env["db"].close()


def test_exact_duplicate_scan_resolve_and_download_dedup_contract(tmp_path: Path, monkeypatch):
    import asyncio
    from PIL import Image
    import app.downloader as dl_mod

    env = _build_env(tmp_path)
    client: TestClient = env["client"]
    try:
        media_root = env["cfg"].media_root
        buf_a = io.BytesIO()
        Image.new("RGB", (96, 96), (180, 40, 90)).save(buf_a, format="PNG")
        bytes_a = buf_a.getvalue()
        buf_b = io.BytesIO()
        Image.new("RGB", (120, 80), (40, 140, 180)).save(buf_b, format="PNG")
        bytes_b = buf_b.getvalue()

        (media_root / "art.png").write_bytes(bytes_a)
        (media_root / "art_1.png").write_bytes(bytes_a)
        (media_root / "art_2.png").write_bytes(bytes_a)
        (media_root / "other.png").write_bytes(bytes_b)
        env["app"].state.media.sync_library(force=True)

        items = client.get("/api/media").json()["items"]
        id_by_name: dict[str, str] = {}
        with env["db"].read() as conn:
            for r in conn.execute("SELECT id, rel_path FROM media_items").fetchall():
                id_by_name[Path(r["rel_path"]).name] = r["id"]

        t_tat = client.post("/api/tags", json={"name": "夕陽"}).json()["id"]
        t_sunset = client.post("/api/tags", json={"name": "日落"}).json()["id"]
        t_new = client.post("/api/tags", json={"name": "補標測"}).json()["id"]
        assert client.post("/api/media/tags/batch", json={"media_ids": [id_by_name["art.png"]], "add_tag_ids": [t_tat]}).status_code == 200
        assert client.post("/api/media/tags/batch", json={"media_ids": [id_by_name["art_1.png"]], "add_tag_ids": [t_sunset]}).status_code == 200

        # 1. 首次掃描僅計算同大小 3 張 SHA-256（other.png 大小不同不讀檔）
        sc1 = client.get("/api/media/duplicates").json()
        assert sc1["group_count"] == 1
        assert sc1["redundant_count"] == 2
        assert sc1["hashed_now"] == 3
        grp = sc1["groups"][0]
        assert grp["has_numbered_copy"] is True
        assert grp["items"][0]["filename"] == "art.png"
        assert grp["items"][0]["recommended_keep"] is True
        assert grp["items"][0]["is_numbered_copy"] is False
        assert {it["filename"] for it in grp["items"][1:]} == {"art_1.png", "art_2.png"}
        assert all(it["recommended_delete"] and it["is_numbered_copy"] for it in grp["items"][1:])

        # 2. 第二次掃描完全命中 content_hash 快取（hashed_now == 0）
        sc2 = client.get("/api/media/duplicates").json()
        assert sc2["hashed_now"] == 0
        assert sc2["group_count"] == 1

        # 3. 清理勾選副本：故意夾帶不同內容的 other.png 測防呆，驗證不會誤刪且標籤合併並進回收區
        r_res = client.post(
            "/api/media/duplicates/resolve",
            json={
                "merge_tags": True,
                "groups": [
                    {
                        "keep_id": id_by_name["art.png"],
                        "delete_ids": [id_by_name["art_1.png"], id_by_name["art_2.png"], id_by_name["other.png"]],
                    }
                ],
            },
        )
        assert r_res.status_code == 200
        res = r_res.json()
        assert res["deleted"] == 2
        assert res["merged_tags"] == 1

        after_items = {it["id"]: it for it in client.get("/api/media").json()["items"]}
        assert id_by_name["art.png"] in after_items
        assert id_by_name["other.png"] in after_items
        assert id_by_name["art_1.png"] not in after_items
        assert id_by_name["art_2.png"] not in after_items
        assert {t_tat, t_sunset}.issubset(set(after_items[id_by_name["art.png"]]["tag_ids"]))
        assert len(client.get("/api/trash").json()["items"]) == 2
        assert client.get("/api/media/duplicates").json()["group_count"] == 0

        # 4. 下載器自動查重去重：再次下載與 art.png 位元組 100% 相同檔案，不生 _1 副本且補貼新標籤到原圖
        dl = env["app"].state.downloader
        monkeypatch.setattr(dl_mod, "validate_download_url", lambda u: (u.strip(), "example.com"))

        async def _fake_direct(_url: str, staging: Path, _errs: list[str]) -> bool:
            (staging / "art.png").write_bytes(bytes_a)
            return True

        monkeypatch.setattr(dl, "_try_direct_download", _fake_direct)
        job = dl.enqueue("https://example.com/art.png", [t_new])
        asyncio.run(dl._process_job(job["id"]))

        jobs = client.get("/api/downloads").json()["jobs"]
        j_done = next(j for j in jobs if j["id"] == job["id"])
        assert j_done["status"] == "done"
        assert j_done["saved_count"] == 0
        assert j_done["skipped_duplicates"] == 1
        assert j_done["saved_media_ids"] == [id_by_name["art.png"]]
        assert not (media_root / "art_1.png").exists()

        art_after = next(it for it in client.get("/api/media").json()["items"] if it["id"] == id_by_name["art.png"])
        assert t_new in art_after["tag_ids"]

        # 5. 設定開關可正確切換
        assert client.get("/api/settings").json()["download_dedup_enabled"] is True
        assert client.patch("/api/settings", json={"download_dedup_enabled": False}).status_code == 200
        assert client.get("/api/settings").json()["download_dedup_enabled"] is False
    finally:
        env["db"].close()


def test_logic_k_of_n_user_note_and_soft_word_limit_contract(tmp_path: Path):
    from PIL import Image
    from app.services.ai_prompts import build_story_alchemy_turn

    env = _build_env(tmp_path)
    client: TestClient = env["client"]
    try:
        media_root = env["cfg"].media_root
        Image.new("RGB", (64, 64), (100, 120, 200)).save(media_root / "note_img.png")
        Image.new("RGB", (64, 64), (200, 120, 100)).save(media_root / "note_img2.png")
        env["app"].state.media.sync_library(force=True)
        items = client.get("/api/media").json()["items"]
        m0, m1 = items[0]["id"], items[1]["id"]

        # 1. 邏輯門 K-of-N 門檻：4 個任一條件至少命中 2 個才成立
        t1 = client.post("/api/tags", json={"name": "條A"}).json()["id"]
        t2 = client.post("/api/tags", json={"name": "條B"}).json()["id"]
        t3 = client.post("/api/tags", json={"name": "條C"}).json()["id"]
        t4 = client.post("/api/tags", json={"name": "條D"}).json()["id"]
        tgt = client.post("/api/tags", json={"name": "達標"}).json()["id"]

        assert client.post("/api/media/tags/batch", json={"media_ids": [m0], "add_tag_ids": [t1]}).status_code == 200
        assert client.post("/api/media/tags/batch", json={"media_ids": [m1], "add_tag_ids": [t1, t3]}).status_code == 200

        r_rule = client.post(
            "/api/tags/logic-rules",
            json={
                "rule_type": "implies",
                "any_tag_ids": [t1, t2, t3, t4],
                "any_min_count": 2,
                "target_tag_ids": [tgt],
            },
        )
        assert r_rule.status_code == 200
        assert r_rule.json()["any_min_count"] == 2

        r_pv = client.post(
            "/api/tags/logic-rules/apply",
            json={"dry_run": True, "rule_ids": [r_rule.json()["id"]]},
        )
        assert r_pv.status_code == 200
        pv = r_pv.json()
        assert pv["affected_media"] == 1
        assert [s["media_id"] for s in pv["added_samples"]] == [m1]

        # 2. 單張圖片人類看點備註 API 與回傳欄位
        r_note = client.patch(f"/api/media/{m0}/note", json={"note": "地平線水平、逆光柔和、雲層有層次"})
        assert r_note.status_code == 200
        assert r_note.json()["user_note"] == "地平線水平、逆光柔和、雲層有層次"
        got = next(it for it in client.get("/api/media").json()["items"] if it["id"] == m0)
        assert got["user_note"] == "地平線水平、逆光柔和、雲層有層次"

        # 3. 軟性字數限制引導寫入 prompt
        turn_soft = build_story_alchemy_turn(
            user_instruction="寫一段開場",
            injected_tags_block="",
            length="medium",
            word_limit=300,
            is_first_turn=True,
        )
        assert "300 字" in turn_soft and "軟性" in turn_soft

        # 4. 強霧化預覽正常輸出 WebP 且體積精簡
        r_blur = client.get(f"/api/media/{m0}/thumb?mode=blur&blur_level=strong")
        assert r_blur.status_code == 200 and r_blur.headers.get("content-type", "").startswith("image/")
        assert len(r_blur.content) > 0
    finally:
        env["db"].close()


def test_wd_watch_tags_and_low_threshold_contract(tmp_path: Path):
    from app.services.wd_rules_core import normalize_wd_rule

    # 規則門檻下限放寬至 0.05，供長尾小眾詞以低分相對區分度篩選
    assert normalize_wd_rule({"must": ["golden hour light"], "min_score": 0.10})["min_score"] == 0.10
    assert normalize_wd_rule({"must": ["golden hour light"], "min_score": 0.01})["min_score"] == 0.05

    env = _build_env(tmp_path)
    client: TestClient = env["client"]
    try:
        t_sunset = client.post("/api/tags", json={"name": "日落"}).json()["id"]
        t_tgt = client.post("/api/tags", json={"name": "目標"}).json()["id"]

        r_wd = client.put(
            f"/api/ai/wd/tags/{t_sunset}/rule",
            json={
                "must": ["golden hour light"],
                "any": ["sunset glow", "char:ignored_char"],
                "not_tags": ["rating:general"],
                "min_score": 0.12,
                "enabled": True,
            },
        )
        assert r_wd.status_code == 200
        assert r_wd.json()["wd_rule"]["min_score"] == 0.12

        r_lg = client.post(
            "/api/tags/logic-rules",
            json={
                "rule_type": "implies",
                "wd_must": ["golden hour"],
                "wd_min_score": 0.10,
                "target_tag_ids": [t_tgt],
                "enabled": True,
            },
        )
        assert r_lg.status_code == 200
        assert r_lg.json()["wd_min_score"] == 0.10

        r_lg_off = client.post(
            "/api/tags/logic-rules",
            json={
                "rule_type": "implies",
                "wd_must": ["disabled niche tag"],
                "wd_min_score": 0.10,
                "target_tag_ids": [t_tgt],
                "enabled": False,
            },
        )
        assert r_lg_off.status_code == 200

        watch = env["app"].state.ai_tagger.wd_engine._collect_watch_tags()
        assert watch == {"golden hour light", "sunset glow", "golden hour"}
    finally:
        env["db"].close()


def test_wd_extract_skips_deleted_media_cleanly(tmp_path: Path):
    from PIL import Image

    env = _build_env(tmp_path)
    client: TestClient = env["client"]
    try:
        media_root = env["cfg"].media_root
        del_path = media_root / "gone.png"
        Image.new("RGB", (64, 64), (140, 100, 120)).save(del_path)
        time.sleep(0.05)
        Image.new("RGB", (64, 64), (100, 120, 140)).save(media_root / "keep.png")
        env["app"].state.media.sync_library(force=True)

        with env["db"].read() as conn:
            gone_id = str(conn.execute("SELECT id FROM media_items WHERE rel_path LIKE '%gone.png'").fetchone()[0])

        def _predict_and_delete(_img):
            # 模擬萃取第一張途中刪除另一張圖
            if del_path.exists():
                del_path.unlink()
                with env["db"].session() as conn:
                    conn.execute("DELETE FROM media_items WHERE id = ?", (gone_id,))
            return {
                "engine": "camie_v2",
                "rating": "general",
                "rating_score": 0.9,
                "characters": [],
                "general_tags": ["solo"],
                "scored_tags": [{"tag": "solo", "score": 0.8}],
            }

        env["app"].state.ai_tagger.wd_tagger._predict_fn = _predict_and_delete
        r_ext = client.post("/api/ai/wd/extract", json={"force": True})
        assert r_ext.status_code == 200
        st = None
        for _ in range(80):
            st = client.get("/api/ai/wd/status").json()
            if not st["running"]:
                break
            time.sleep(0.03)
        assert st is not None
        assert st["running"] is False
        assert st["current"] == st["total"] == 2
        assert st["error_count"] == 0
        assert "略過已刪 1" in (st["last_summary"] or "")
    finally:
        env["db"].close()


def test_wd_library_tags_and_media_query_wd_tags_contract(tmp_path: Path):
    """驗證全庫 WD 標籤統計端點與 GET /api/media?wd_tags=...（單詞／多詞 all/any／char:／與 Para 標籤交集）。"""
    import json
    from PIL import Image

    env = _build_env(tmp_path)
    client: TestClient = env["client"]
    try:
        media_root = env["cfg"].media_root
        for idx in range(3):
            Image.new("RGB", (64, 64), (40 + idx * 60, 90, 150)).save(media_root / f"wds_{idx}.png")
        env["app"].state.media.sync_library(force=True)
        items = client.get("/api/media").json()["items"]
        assert len(items) == 3
        m0, m1, m2 = [it["id"] for it in items]

        t_fav = client.post("/api/tags", json={"name": "精選"}).json()
        assert client.put(f"/api/media/{m0}/tags", json={"tag_ids": [t_fav["id"]]}).status_code == 200

        now = time.time()
        wd_payloads = {
            m0: {
                "engine": "camie_v2",
                "rating": "general",
                "rating_score": 0.9,
                "characters": ["hatsune miku"],
                "scored_tags": [
                    {"tag": "twintails", "score": 0.92},
                    {"tag": "blue eyes", "score": 0.85},
                    {"tag": "white background", "score": 0.80},
                ],
            },
            m1: {
                "engine": "camie_v2",
                "rating": "general",
                "rating_score": 0.9,
                "characters": [],
                "scored_tags": [
                    {"tag": "twintails", "score": 0.78},
                    {"tag": "red eyes", "score": 0.81},
                ],
            },
            m2: {
                "engine": "camie_v2",
                "rating": "general",
                "rating_score": 0.9,
                "characters": [],
                "scored_tags": [
                    {"tag": "blue eyes", "score": 0.25},  # 低於 0.35 門檻不應命中
                ],
            },
        }
        with env["db"].session() as conn:
            for mid, payload in wd_payloads.items():
                conn.execute(
                    "UPDATE media_items SET wd_tags_json = ?, wd_scanned_at = ? WHERE id = ?",
                    (json.dumps(payload, ensure_ascii=False), now, mid),
                )

        # 開啟隱藏背景降噪：library-tags 仍回傳該詞但標記 ignored=True
        assert client.patch("/api/ai/wd/noise-filter", json={"hide_background": True}).status_code == 200
        lib = client.get("/api/ai/wd/library-tags").json()
        assert lib["scanned_images"] == 3
        by_tag = {x["tag"]: x for x in lib["tags"]}
        assert by_tag["twintails"]["count"] == 2
        assert by_tag["twintails"]["ignored"] is False
        assert by_tag["white background"]["count"] == 1
        assert by_tag["white background"]["ignored"] is True
        assert by_tag["blue eyes"]["count"] == 1  # m2 分數 0.25 低於 0.35

        # 單詞查詢
        r_one = client.get("/api/media?wd_tags=twintails").json()
        assert {x["id"] for x in r_one["items"]} == {m0, m1}

        # 多詞 match=all / match=any
        r_all = client.get("/api/media?wd_tags=twintails,blue eyes&match=all").json()
        assert [x["id"] for x in r_all["items"]] == [m0]
        r_any = client.get("/api/media?wd_tags=blue eyes,red eyes&match=any").json()
        assert {x["id"] for x in r_any["items"]} == {m0, m1}

        # 角色詞條與 Para 標籤混用交集
        r_char = client.get("/api/media?wd_tags=char:hatsune miku").json()
        assert [x["id"] for x in r_char["items"]] == [m0]
        r_mix = client.get(f"/api/media?tags={t_fav['id']}&wd_tags=twintails").json()
        assert [x["id"] for x in r_mix["items"]] == [m0]
    finally:
        env["db"].close()
