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
            "ai_two_stage": True,
            "ai_wd_enabled": False,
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

    # 3. /api/tags/collections（集合列表與動態封面計算）亦須 flush 待寫瀏覽數
    assert client.post(f"/api/media/{mids[2]}/view").json()["view_count"] == 1
    with db.read() as conn:
        assert conn.execute("SELECT view_count FROM media_items WHERE id = ?", (mids[2],)).fetchone()[0] == 0
    assert client.get("/api/tags/collections").status_code == 200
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


@pytest.mark.parametrize("stage2_exc", [InterruptedError("模擬手動停止"), RuntimeError("模擬 Stage2 異常")])
def test_s2_ai_classifier_single_tx_and_interrupt_observation_recovery(tmp_path: Path, stage2_exc: BaseException):
    mode = {"fail_stage2": False}

    def fake_chat(payload: dict) -> dict:
        props = (payload.get("format") or {}).get("properties", {})
        if "summary_zh" in props:
            return {
                "message": {
                    "content": json.dumps(
                        {
                            "style": "二次元插畫",
                            "subjects": "單人女性",
                            "clothing": "黑色過膝絲襪",
                            "pose_action": "正面站姿",
                            "tags_en": ["1girl", "black_thighhighs"],
                            "summary_zh": "觀察卡保護測試摘要",
                        },
                        ensure_ascii=False,
                    )
                }
            }
        if mode["fail_stage2"]:
            raise stage2_exc
        return {
            "message": {
                "content": json.dumps(
                    {
                        "scene_summary": "命中黑絲",
                        "matched_tags": [{"tag": "黑絲", "evidence": "過膝黑絲", "confidence": 0.93}],
                    },
                    ensure_ascii=False,
                )
            }
        }

    env = _build_env(tmp_path, ai_chat_fn=fake_chat)
    client: TestClient = env["client"]
    db: Database = env["db"]

    t = client.post("/api/tags", json={"name": "黑絲"}).json()
    assert client.patch(f"/api/tags/{t['id']}", json={"ai_rule_include": "黑色過膝絲襪"}).status_code == 200

    up1 = client.post(
        "/api/media/upload",
        files=[("files", ("ok.png", _make_png_bytes((40, 40, 90)), "image/png"))],
        data={"tag_ids": "[]"},
    ).json()
    mid1 = up1["saved"][0]["id"]

    up2 = client.post(
        "/api/media/upload",
        files=[("files", ("abort.png", _make_png_bytes((90, 40, 40)), "image/png"))],
        data={"tag_ids": "[]"},
    ).json()
    mid2 = up2["saved"][0]["id"]

    # 包裝 db.session 計算正常兩階段單張分類實際開了幾次寫入交易
    orig_session = db.session
    tx_count = {"n": 0}

    @contextmanager
    def _counting_session():
        tx_count["n"] += 1
        with orig_session() as conn:
            yield conn

    db.session = _counting_session  # type: ignore[method-assign]
    try:
        r_ok = client.post(f"/api/ai/media/{mid1}")
        assert r_ok.status_code == 200
        assert r_ok.json()["matched_tag_names"] == ["黑絲"]
        assert tx_count["n"] == 1
    finally:
        db.session = orig_session  # type: ignore[method-assign]

    with db.read() as conn:
        row1 = conn.execute(
            "SELECT ai_caption_json, ai_scanned_at, ai_last_status FROM media_items WHERE id = ?",
            (mid1,),
        ).fetchone()
        tag_rows = conn.execute("SELECT tag_id, source FROM media_tags WHERE media_id = ?", (mid1,)).fetchall()
    assert row1["ai_caption_json"] and "觀察卡保護測試摘要" in row1["ai_caption_json"]
    assert row1["ai_scanned_at"] is not None and row1["ai_last_status"] == "tagged"
    assert [(r["tag_id"], r["source"]) for r in tag_rows] == [(t["id"], "ai")]

    # Stage 2 遭中斷或拋錯時，仍須把剛產出的 Stage 1 觀察卡補存進 DB，避免白算 VLM
    mode["fail_stage2"] = True
    with pytest.raises(type(stage2_exc)):
        asyncio.run(env["app"].state.ai_tagger.tag_single_item_now(mid2))

    with db.read() as conn:
        row2 = conn.execute(
            "SELECT ai_caption_json, ai_scanned_at FROM media_items WHERE id = ?",
            (mid2,),
        ).fetchone()
    assert row2["ai_caption_json"] and "觀察卡保護測試摘要" in row2["ai_caption_json"]
    assert row2["ai_scanned_at"] is None
    db.close()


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
        "prepare_sample_collage_b64",
        "prepare_uploaded_image_b64",
    ):
        assert hasattr(ai_tagger_mod, sym)

    for sym in (
        "PROMPT_SPECS",
        "resolve_prompt",
        "extract_json_object",
        "salvage_draft_rule_fields",
        "list_prompt_presets",
        "append_writing_few_shot",
        "build_expand_messages",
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

    # 3. M4 拆分後所有新增與既有核心靜態路由皆須正常回應 200 + no-cache
    m4_paths = (
        "/css/app.css",
        "/js/app.js",
        "/js/core/sse_stream.js",
        "/js/ui/hold_gesture.js",
        "/js/features/app_shell/nav_history.js",
        "/js/features/app_shell/privacy_lock.js",
        "/js/features/app_shell/topbar_dock.js",
        "/js/features/expand_sheet/expand_focus_picker.js",
        "/js/features/expand_sheet/expand_inline_view.js",
        "/js/features/expand_sheet/expand_state.js",
        "/js/features/tag_studio/studio_ai_draft.js",
        "/js/features/tag_studio/studio_detail.js",
        "/js/features/tag_studio/studio_list.js",
        "/js/features/tag_studio/studio_state.js",
        "/js/features/wd_stats/wd_inspector.js",
        "/js/features/wd_stats/wd_rule_preview.js",
    )
    for asset_path in m4_paths:
        resp = client.get(asset_path)
        assert resp.status_code == 200, f"{asset_path} returned {resp.status_code}"
        assert "no-cache" in resp.headers.get("cache-control", "")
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
            "ai_wd_enabled": False,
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
                    "/api/ai/chat/stream",
                    json={"messages": [{"role": "user", "content": "hi"}], "include_tags": False},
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
                f"/api/ai/media/{mid}/expand/stream",
                json={"mode": "story_expand", "length": "short"},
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
        # Q1: 不再輪詢特定備援下載狀態檔，但保留 API 相容鍵為 None
        env["cfg"].update({"ai_ollama_models_dir": str(fake_models)})
        assert env["app"].state.ai_tagger.runtime.get_backup_download_status() is None
        s_resp = client.get("/api/settings")
        assert s_resp.status_code == 200
        assert "ai_backup_download" in s_resp.json()
        assert s_resp.json()["ai_backup_download"] is None

        # Q5: 公開方法契約與封面分塊上限防呆
        assert hasattr(TagLogicService, "load_tag_lookup")
        assert hasattr(TagLogicService, "_load_tag_lookup")
        assert hasattr(MediaTagOpsService, "apply_logic_in_tx")
        assert hasattr(MediaTagOpsService, "_apply_logic_in_tx")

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
                "ai_rule_include": "黑絲、過膝",
                "ai_rule_exclude": "裸足",
                "ai_rule_notes": "優先看腿部細節",
            },
        )
        assert r_rule.status_code == 200
        body = r_rule.json()
        assert body["ai_rule_include"] == "黑絲、過膝"
        assert body["ai_rule_exclude"] == "裸足"
        assert body["ai_rule_notes"] == "優先看腿部細節"
        assert "黑絲" in body["ai_prompt"] and "裸足" in body["ai_prompt"]

        r_partial = client.patch(f"/api/tags/{tid}", json={"ai_rule_notes": "更新備註"})
        assert r_partial.status_code == 200
        pbody = r_partial.json()
        assert pbody["ai_rule_include"] == "黑絲、過膝"
        assert pbody["ai_rule_exclude"] == "裸足"
        assert pbody["ai_rule_notes"] == "更新備註"
    finally:
        env["db"].close()


def test_minimal_pipeline_prompts_and_no_builtin_presets_contract(tmp_path: Path):
    from app.services.ai_presets import DEFAULT_PROMPT_PRESETS, build_few_shot_messages
    from app.services.ai_prompts import (
        build_expand_messages,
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
        assert [p["id"] for p in r_pre.json()["presets"]] == ["builtin_prompt_master"]
        assert r_pre.json()["presets"][0]["engine"]["enabled"] is False

        r_pm = client.get("/api/ai/prompts")
        assert r_pm.status_code == 200
        prompts = r_pm.json()["prompts"]
        assert len(prompts) >= 11
        for item in prompts:
            assert item["presets"] == []
            for bad in forbidden_terms:
                assert bad not in item["default"], f"{item['key']} still contains {bad}"

        # 管線組裝函式僅保留結構／格式說明，不偷偷注入風格導向
        injected = format_injected_tag_features([{"name": "黑絲", "ai_rule_include": "過膝"}])
        assert "女主角" not in injected and "感官" not in injected
        for mode in ("story_expand", "detail_zh", "prompt_pack"):
            for text_only in (True, False):
                sys_p, user_p, _ = build_expand_messages(
                    mode=mode,
                    keywords="",
                    length="medium",
                    prev_text="",
                    is_grid=False,
                    text_only_writer=text_only,
                )
                for bad in ("女主角", "感官狀態", "肢體狀態", "心理狀態", "徹底略過環境背景"):
                    assert bad not in sys_p and bad not in user_p

        turn_first = build_story_alchemy_turn(user_instruction="", injected_tags_block=injected, is_first_turn=True)
        turn_next = build_story_alchemy_turn(user_instruction="", injected_tags_block="", is_first_turn=False)
        for bad in ("女主角", "感官", "肢體", "心理"):
            assert bad not in turn_first and bad not in turn_next

        fs_msgs = build_few_shot_messages("這是一段超過二十字的使用者自訂範文範例內容供格式對齊。")
        assert len(fs_msgs) == 2
        assert "女主角" not in fs_msgs[0]["content"] and "感官" not in fs_msgs[0]["content"]

        # 前端擴寫浮框不含預填提示詞標籤晶片
        js_inline = client.get("/js/features/expand_sheet/expand_inline_view.js").text
        js_state = client.get("/js/features/expand_sheet/expand_state.js").text
        assert "QUICK_PROMPT_CHIPS" not in js_inline and "exp-kw-chip" not in js_inline
        assert "QUICK_PROMPT_CHIPS" not in js_state and "感官特寫" not in js_state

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
        j_expand = hub.start_job(
            kind="expand",
            scope_key="expand:m1",
            producer_fn=lambda _ev: iter([{"type": "delta", "text": "舊擴寫輸出"}, {"type": "done"}]),
        )
        for _ in range(40):
            if j_story.status == "done" and j_expand.status == "done":
                break
            time.sleep(0.02)
        r_del = client.delete("/api/ai/stream-jobs", params={"kind": "story_alchemy,chat"})
        assert r_del.status_code == 200 and r_del.json()["removed"] == 1
        rem_jobs = client.get("/api/ai/stream-jobs").json()["jobs"]
        assert [j["kind"] for j in rem_jobs] == ["expand"]

        r_del_exp = client.delete("/api/ai/stream-jobs", params={"scope_key": "expand:m1", "kind": "expand"})
        assert r_del_exp.status_code == 200 and r_del_exp.json()["removed"] == 1
        assert client.get("/api/ai/stream-jobs").json()["jobs"] == []
    finally:
        env["db"].close()
