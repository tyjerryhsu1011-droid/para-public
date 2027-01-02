"""破壞性測試與 UI 互動回歸測試（斷線防清庫、回收無損還原、外部改名追蹤、原子批次復原、IME／焦點／Esc／草稿）。"""

from __future__ import annotations

import io
import json
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

import pytest
import uvicorn
from fastapi.testclient import TestClient
from PIL import Image

from app.config import ConfigManager
from app.db import Database
from app.main import create_app


def _make_png(color: tuple[int, int, int], size: tuple[int, int] = (240, 320)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color=color).save(buf, format="PNG")
    return buf.getvalue()


def _setup_app(tmp_path: Path):
    media_root = tmp_path / "library"
    data_dir = tmp_path / "data"
    media_root.mkdir()
    data_dir.mkdir()
    cfg = ConfigManager(config_path=data_dir / "config.json", data_dir=data_dir)
    cfg.update(
        {
            "media_root": str(media_root),
            "host": "127.0.0.1",
            "allowed_ips": ["127.0.0.1", "::1"],
            "local_self_ips": ["127.0.0.1", "::1"],
            "thumb_preview_mode": "clear",
            "tailscale_origin": "",
        }
    )
    db = Database(data_dir / "para.db")
    app = create_app(config=cfg, db=db, start_workers=False)
    return app, cfg, db, media_root


def test_sync_circuit_breaker_on_missing_or_empty_library(tmp_path: Path):
    """外接碟拔除／資料夾改名／空資料夾掛載時，絕不可清空 DB 標籤與備註；單張正常刪檔仍可同步。"""
    app, _cfg, db, media_root = _setup_app(tmp_path)
    try:
        for i in range(6):
            (media_root / f"img_{i}.png").write_bytes(_make_png((20 + i * 30, 60, 120)))
        app.state.media.sync_library(force=True)
        tag = app.state.media.create_tag("山景")
        items = app.state.media.query_media()["items"]
        assert len(items) == 6
        for it in items:
            app.state.media.set_item_tags(it["id"], [tag["id"]])
            app.state.media.update_media_note(it["id"], f"備註-{it['id']}")

        # 情境 A：整個圖庫資料夾改名／未掛載
        renamed_root = tmp_path / "library_unplugged"
        media_root.rename(renamed_root)
        app.state.media.sync_library(force=True)
        assert not media_root.exists(), "圖庫未掛載時不可擅自建立空目錄覆蓋"
        assert "已中止同步" in app.state.media.sync_svc.last_sync_warning
        after_missing = app.state.media.query_media()["items"]
        assert len(after_missing) == 6
        assert all(tag["id"] in x["tag_ids"] and x["user_note"].startswith("備註-") for x in after_missing)

        # 情境 B：原路徑被換成空資料夾
        media_root.mkdir()
        app.state.media.sync_library(force=True)
        assert "暫停自動清除" in app.state.media.sync_svc.last_sync_warning
        assert len(app.state.media.query_media()["items"]) == 6

        # 情境 C：接回原本圖庫並一次消失 4/6（67% > 50%），觸發熔斷保護
        media_root.rmdir()
        renamed_root.rename(media_root)
        temp_moved = tmp_path / "temp_moved"
        temp_moved.mkdir()
        for i in range(4):
            (media_root / f"img_{i}.png").rename(temp_moved / f"img_{i}.png")
        app.state.media.sync_library(force=True)
        assert "暫停自動清除" in app.state.media.sync_svc.last_sync_warning
        assert len(app.state.media.query_media()["items"]) == 6

        # 接回後僅正常移除 1/6（17% < 50%），仍會如常清除該筆
        for i in range(4):
            (temp_moved / f"img_{i}.png").rename(media_root / f"img_{i}.png")
        (media_root / "img_5.png").unlink()
        app.state.media.sync_library(force=True)
        assert app.state.media.sync_svc.last_sync_warning == ""
        assert len(app.state.media.query_media()["items"]) == 5
    finally:
        db.close()


def test_trash_restore_preserves_full_metadata_and_ai_tags(tmp_path: Path):
    """刪除移入回收區再救回時，必須完整保留備註、來源網址、觀看次數、審核時間、AI 標籤來源／信心值／證據與否決紀錄。"""
    app, _cfg, db, media_root = _setup_app(tmp_path)
    try:
        (media_root / "keep_meta.png").write_bytes(_make_png((80, 140, 200)))
        app.state.media.sync_library(force=True)
        t_manual = app.state.media.create_tag("手動標")
        t_ai = app.state.media.create_tag("AI標")
        t_rej = app.state.media.create_tag("否決標")

        item = app.state.media.query_media()["items"][0]
        mid = item["id"]
        now = time.time()
        with db.session() as conn:
            conn.execute(
                """
                UPDATE media_items
                SET user_note = ?, source_url = ?, view_count = ?, manual_reviewed_at = ?,
                    wd_tags_json = ?, wd_scanned_at = ?
                WHERE id = ?
                """,
                ("迷因解析文字", "https://example.com/post/42", 7, now - 100, '{"sky": 0.91}', now - 50, mid),
            )
            conn.execute(
                "INSERT INTO media_tags (media_id, tag_id, created_at, source, assigned_at) VALUES (?, ?, ?, 'manual', ?)",
                (mid, t_manual["id"], now, now),
            )
            conn.execute(
                """
                INSERT INTO media_tags (media_id, tag_id, created_at, source, confidence, evidence, assigned_at)
                VALUES (?, ?, ?, 'ai', ?, ?, ?)
                """,
                (mid, t_ai["id"], now, 0.84, "wd:sky", now),
            )
            conn.execute(
                "INSERT INTO media_tag_rejections (media_id, tag_id, rejected_at) VALUES (?, ?, ?)",
                (mid, t_rej["id"], now - 20),
            )

        # 模擬尚未 flush 的最新觀看次數
        app.state.media.record_media_view(mid)

        trashed_cnt, trash_ids = app.state.media.trash_items_detailed([mid])
        assert trashed_cnt == 1 and len(trash_ids) == 1
        assert app.state.media.query_media()["items"] == []

        restored_cnt = app.state.media.restore_trash(trash_ids)
        assert restored_cnt == 1

        after = app.state.media.query_media()["items"][0]
        assert after["user_note"] == "迷因解析文字"
        assert after["source_url"] == "https://example.com/post/42"
        assert after["view_count"] == 8
        assert after["reviewed_at"] is not None and abs(after["reviewed_at"] - (now - 100)) < 1.0
        assert after["has_ai_tags"] is True

        details_by_tid = {d["tag_id"]: d for d in after["tag_details"]}
        assert details_by_tid[t_manual["id"]]["source"] == "manual"
        assert details_by_tid[t_ai["id"]]["source"] == "ai"
        assert abs(details_by_tid[t_ai["id"]]["confidence"] - 0.84) < 1e-6
        assert details_by_tid[t_ai["id"]]["evidence"] == "wd:sky"

        with db.read() as conn:
            row = conn.execute("SELECT wd_tags_json FROM media_items WHERE id = ?", (after["id"],)).fetchone()
            rej = conn.execute(
                "SELECT tag_id FROM media_tag_rejections WHERE media_id = ?", (after["id"],)
            ).fetchall()
        assert row["wd_tags_json"] == '{"sky": 0.91}'
        assert [r["tag_id"] for r in rej] == [t_rej["id"]]
    finally:
        db.close()


def test_external_rename_preserves_tags_and_note(tmp_path: Path):
    """在外部改檔名後重新同步，無論是否有 content_hash 皆保留原 ID、標籤與備註。"""
    app, _cfg, db, media_root = _setup_app(tmp_path)
    try:
        p1 = media_root / "orig_hashed.png"
        p2 = media_root / "orig_legacy.png"
        p1.write_bytes(_make_png((110, 50, 200)))
        p2.write_bytes(_make_png((200, 110, 50)))
        app.state.media.sync_library(force=True)

        tag = app.state.media.create_tag("外改保留")
        items = app.state.media.query_media()["items"]
        rec1 = next(x for x in items if app.state.media.get_media_record(x["id"])["rel_path"] == "orig_hashed.png")
        rec2 = next(x for x in items if app.state.media.get_media_record(x["id"])["rel_path"] == "orig_legacy.png")

        for r, note in ((rec1, "有雜湊備註"), (rec2, "舊紀錄備註")):
            app.state.media.set_item_tags(r["id"], [tag["id"]])
            app.state.media.update_media_note(r["id"], note)

        # 模擬 rec1 已在查重時快取過 content_hash，rec2 為舊資料庫無 content_hash
        from app.services.media_dedup import compute_file_sha256

        with db.session() as conn:
            conn.execute(
                "UPDATE media_items SET content_hash = ? WHERE id = ?",
                (compute_file_sha256(p1), rec1["id"]),
            )
            conn.execute("UPDATE media_items SET content_hash = NULL WHERE id = ?", (rec2["id"],))

        # 改名並刻意改掉 p1 的 mtime，驗證 SHA-256 仍能精準追蹤
        new_p1 = media_root / "renamed_hashed_new.png"
        new_p2 = media_root / "renamed_legacy_new.png"
        p1.rename(new_p1)
        os.utime(new_p1, (time.time() + 120, time.time() + 120))
        p2.rename(new_p2)

        app.state.media.sync_library(force=True)
        after = {x["id"]: x for x in app.state.media.query_media()["items"]}
        assert set(after.keys()) == {rec1["id"], rec2["id"]}
        assert after[rec1["id"]]["user_note"] == "有雜湊備註"
        assert tag["id"] in after[rec1["id"]]["tag_ids"]
        assert after[rec2["id"]]["user_note"] == "舊紀錄備註"
        assert tag["id"] in after[rec2["id"]]["tag_ids"]
        assert app.state.media.get_media_record(rec1["id"])["rel_path"] == "renamed_hashed_new.png"
        assert app.state.media.get_media_record(rec2["id"])["rel_path"] == "renamed_legacy_new.png"
    finally:
        db.close()


def test_batch_restore_tags_atomic_endpoint(tmp_path: Path):
    """批次復原端點單一交易原子還原全部標籤快照（含 AI 來源／信心／審核時間並清除否決紀錄）。"""
    app, _cfg, db, media_root = _setup_app(tmp_path)
    client = TestClient(app, client=("127.0.0.1", 50000))
    try:
        r = client.post("/api/auth/setup", json={"password": "SafetyPassword123!"})
        assert r.status_code == 200
        for i in range(40):
            (media_root / f"bulk_{i:02d}.png").write_bytes(_make_png((i * 5 % 250, 90, 140)))
        app.state.media.sync_library(force=True)
        t_ai = app.state.media.create_tag("批次AI標")
        items = app.state.media.query_media()["items"]
        now = time.time()
        snaps = []
        with db.session() as conn:
            for i, it in enumerate(items):
                mid = it["id"]
                conf = round(0.6 + (i % 4) * 0.08, 2)
                rev = now - i
                conn.execute(
                    "UPDATE media_items SET manual_reviewed_at = ? WHERE id = ?",
                    (rev, mid),
                )
                conn.execute(
                    """
                    INSERT INTO media_tags (media_id, tag_id, created_at, source, confidence, evidence, assigned_at)
                    VALUES (?, ?, ?, 'ai', ?, ?, ?)
                    """,
                    (mid, t_ai["id"], now, conf, f"ev:{i}", now),
                )
                snaps.append(
                    {
                        "id": mid,
                        "tag_ids": [t_ai["id"]],
                        "tag_details": [
                            {"tag_id": t_ai["id"], "source": "ai", "confidence": conf, "evidence": f"ev:{i}"}
                        ],
                        "reviewed_at": rev,
                    }
                )

        # 整批剝除 AI 標籤（會寫入 media_tag_rejections）
        res_strip = client.post(
            "/api/media/tags/batch",
            json={"media_ids": [s["id"] for s in snaps], "strip_all_ai": True},
        )
        assert res_strip.status_code == 200
        assert all(not x["has_ai_tags"] for x in app.state.media.query_media()["items"])

        # 單一請求原子復原全部 40 筆
        res_restore = client.post("/api/media/tags/batch-restore", json={"items": snaps})
        assert res_restore.status_code == 200
        body = res_restore.json()
        assert body["ok"] is True and body["restored"] == 40
        assert len(body["item_tags_map"]) == 40

        after_items = {x["id"]: x for x in app.state.media.query_media()["items"]}
        for s in snaps:
            it = after_items[s["id"]]
            assert it["has_ai_tags"] is True
            assert it["tag_details"][0]["source"] == "ai"
            assert abs(it["tag_details"][0]["confidence"] - s["tag_details"][0]["confidence"]) < 1e-6
            assert it["tag_details"][0]["evidence"] == s["tag_details"][0]["evidence"]
            assert abs(it["reviewed_at"] - s["reviewed_at"]) < 1e-3

        with db.read() as conn:
            rej_cnt = conn.execute("SELECT COUNT(*) FROM media_tag_rejections").fetchone()[0]
        assert rej_cnt == 0
    finally:
        db.close()


def test_ui_ux_regressions_in_real_chrome(tmp_path: Path):
    """真實 Chrome 驗證：空白鍵不關看圖、Tab 鎖定看圖內、多選 Esc 結束、新增不帶錯標籤、IME 不毀輸入、Enter 不誤刪。"""
    from tests.test_ui_layout import _MiniCDP, _find_chrome, _pick_free_port

    chrome_exe = _find_chrome()
    if not chrome_exe:
        pytest.skip("本機未安裝 Chrome / Edge")

    app, _cfg, db, media_root = _setup_app(tmp_path)
    chrome_profile = tmp_path / "chrome_profile"
    chrome_proc = None
    server = None
    cdp = None
    try:
        for i, c in enumerate([(70, 120, 180), (180, 90, 70), (60, 170, 120)]):
            (media_root / f"ux_{i}.png").write_bytes(_make_png(c, (320, 420)))
        app.state.media.sync_library(force=True)
        t_mtn = app.state.media.create_tag("山景")
        app.state.media.create_tag("海邊")
        items = app.state.media.query_media()["items"]
        app.state.media.set_item_tags(items[0]["id"], [t_mtn["id"]])

        app_port = _pick_free_port()
        cdp_port = _pick_free_port()
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=app_port, log_level="warning"))
        threading.Thread(target=server.run, daemon=True).start()
        base_url = f"http://127.0.0.1:{app_port}"
        for _ in range(50):
            try:
                urllib.request.urlopen(f"{base_url}/api/auth/status", timeout=1)
                break
            except Exception:
                time.sleep(0.1)

        chrome_proc = subprocess.Popen(
            [
                chrome_exe,
                "--headless=new",
                "--disable-gpu",
                "--no-sandbox",
                f"--remote-debugging-port={cdp_port}",
                f"--user-data-dir={chrome_profile}",
                "about:blank",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        ws_url = None
        for _ in range(50):
            try:
                raw = urllib.request.urlopen(f"http://127.0.0.1:{cdp_port}/json/list", timeout=1).read()
                page = next((x for x in json.loads(raw) if x.get("type") == "page"), None)
                if page and page.get("webSocketDebuggerUrl"):
                    ws_url = page["webSocketDebuggerUrl"]
                    break
            except Exception:
                time.sleep(0.1)
        assert ws_url
        cdp = _MiniCDP(ws_url)
        cdp.call("Page.enable")
        cdp.call("Runtime.enable")
        cdp.call("Emulation.setDeviceMetricsOverride", {"width": 1280, "height": 800, "deviceScaleFactor": 1, "mobile": False})
        cdp.call("Page.navigate", {"url": base_url})
        time.sleep(0.9)

        # 建立密碼並解鎖
        cdp.eval_js(
            """
            await fetch('/api/auth/setup', {
              method: 'POST',
              headers: {'Content-Type': 'application/json'},
              body: JSON.stringify({password: 'UxTestPass123!'})
            });
            """
        )
        cdp.call("Page.navigate", {"url": base_url})
        time.sleep(0.9)
        cdp.eval_js(
            """
            const pw = document.querySelector('input[type="password"]');
            if (pw) {
              pw.value = 'UxTestPass123!';
              pw.dispatchEvent(new Event('input', { bubbles: true }));
              pw.closest('form')?.querySelector('button[type="submit"]')?.click();
            }
            """
        )
        time.sleep(1.0)

        # 1. 新增內容不帶錯標籤：進入「山景」→ 開新增 → 關閉 → 回首頁 → 開新增，不應預選「山景」
        cdp.eval_js(f"document.querySelector('.cat-card[data-tag-id=\"{t_mtn['id']}\"]')?.click();")
        time.sleep(0.5)
        cdp.eval_js("document.querySelector('#rail-add')?.click();")
        time.sleep(0.3)
        cdp.eval_js("document.querySelector('[data-close-modal]')?.click();")
        time.sleep(0.25)
        cdp.eval_js("document.querySelector('#rail-home')?.click();")
        time.sleep(0.45)
        cdp.eval_js("document.querySelector('#rail-add')?.click();")
        time.sleep(0.3)
        active_add_tags = cdp.eval_js(
            "return [...document.querySelectorAll('#add-tag-picker .tag-chip.active')].map(el => el.innerText.trim());"
        )
        assert active_add_tags == [], f"回首頁重開新增不應殘留先前標籤：{active_add_tags}"
        cdp.eval_js("document.querySelector('[data-close-modal]')?.click();")
        time.sleep(0.25)

        # 2. 多選模式按 Escape 直接結束多選
        cdp.eval_js("document.querySelector('#rail-all')?.click();")
        time.sleep(0.5)
        cdp.eval_js("document.querySelector('#tb-select-btn')?.click();")
        time.sleep(0.25)
        assert cdp.eval_js("return document.querySelector('#app-root')?.classList.contains('is-select-mode');") is True
        cdp.eval_js("window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));")
        time.sleep(0.25)
        assert cdp.eval_js("return !document.querySelector('#app-root')?.classList.contains('is-select-mode');") is True

        # 3. 看圖按空白鍵不會關閉圖片
        cdp.eval_js("document.querySelector('.media-tile')?.click();")
        time.sleep(0.4)
        active_id_after_open = cdp.eval_js("return document.activeElement?.id || '';")
        assert active_id_after_open != "vw-close-btn", "開啟看圖焦點不應停在關閉鈕上"
        cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": " ", "code": "Space"})
        cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": " ", "code": "Space"})
        time.sleep(0.25)
        assert cdp.eval_js("return !document.querySelector('#viewer-root')?.classList.contains('hidden');") is True

        # 4. 看圖連按 Tab 焦點始終停留在 #viewer-root 內，不穿透到 #side-rail
        for _ in range(15):
            cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Tab", "code": "Tab", "windowsVirtualKeyCode": 9})
            cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Tab", "code": "Tab", "windowsVirtualKeyCode": 9})
            inside = cdp.eval_js("return Boolean(document.querySelector('#viewer-root')?.contains(document.activeElement));")
            assert inside is True, "Tab 焦點穿透出看圖檢視器！"

        # 5. 看圖抽屜 IME 組字不重繪 input + 搜已有「山景」按 Enter 不移除標籤
        cdp.eval_js("document.querySelector('#vw-tags-btn')?.click();")
        time.sleep(0.35)
        ime_and_enter = cdp.eval_js(
            """
            const inp = document.querySelector('#vd-tag-search');
            const origInp = inp;
            inp.focus();
            inp.dispatchEvent(new CompositionEvent('compositionstart', { bubbles: true }));
            inp.value = 'ㄕ';
            inp.dispatchEvent(new InputEvent('input', { bubbles: true, isComposing: true }));
            inp.value = 'ㄕㄢ';
            inp.dispatchEvent(new InputEvent('input', { bubbles: true, isComposing: true }));
            inp.value = '山';
            inp.dispatchEvent(new CompositionEvent('compositionend', { bubbles: true, data: '山' }));
            inp.dispatchEvent(new InputEvent('input', { bubbles: true, isComposing: false }));
            const sameNode = document.querySelector('#vd-tag-search') === origInp;
            const valAfter = document.querySelector('#vd-tag-search')?.value || '';
            // 搜尋已有「山景」並按 Enter
            inp.value = '山景';
            inp.dispatchEvent(new InputEvent('input', { bubbles: true, isComposing: false }));
            inp.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }));
            return { sameNode, valAfter };
            """
        )
        time.sleep(0.4)
        assert ime_and_enter == {"sameNode": True, "valAfter": "山"}
        manual_chips = cdp.eval_js(
            "return [...document.querySelectorAll('#vw-drawer [data-vd-remove]')].map(el => el.innerText.replace('×', '').trim());"
        )
        assert "山景" in manual_chips, "搜尋已有標籤按 Enter 不應移除「山景」"

        # 關閉檢視器後進極速整理確認 IME 不重繪 input
        cdp.eval_js("document.querySelector('#vw-drawer-close')?.click();")
        time.sleep(0.15)
        cdp.eval_js("document.querySelector('#vw-close-btn')?.click();")
        time.sleep(0.25)
        cdp.eval_js("document.querySelector('#tb-triage-btn')?.click();")
        time.sleep(0.45)
        triage_ime = cdp.eval_js(
            """
            const inp = document.querySelector('#tr-tag-search');
            if (!inp) return { found: false };
            const origInp = inp;
            inp.focus();
            inp.dispatchEvent(new CompositionEvent('compositionstart', { bubbles: true }));
            inp.value = 'ㄕ';
            inp.dispatchEvent(new InputEvent('input', { bubbles: true, isComposing: true }));
            inp.value = '山';
            inp.dispatchEvent(new CompositionEvent('compositionend', { bubbles: true, data: '山' }));
            inp.dispatchEvent(new InputEvent('input', { bubbles: true, isComposing: false }));
            return {
              found: true,
              sameNode: document.querySelector('#tr-tag-search') === origInp,
              valAfter: document.querySelector('#tr-tag-search')?.value || '',
            };
            """
        )
        assert triage_ime == {"found": True, "sameNode": True, "valAfter": "山"}
    finally:
        if cdp:
            try:
                cdp.close()
            except Exception:
                pass
        if chrome_proc:
            try:
                chrome_proc.terminate()
                chrome_proc.wait(timeout=5)
            except Exception:
                try:
                    chrome_proc.kill()
                except Exception:
                    pass
        if server:
            server.should_exit = True
        db.close()
