"""真實 Chrome 無頭瀏覽器多視口 UI 排版自動化稽核測試。

安全原則：
- 全程僅使用隔離的 tmp_path 暫存目錄與記憶體合成純色假圖，絕不觸碰任何真實媒體庫。
- 在 10 組手機、平板、筆電與桌機視口下，
  自動驗證所有主要畫面與彈窗的可見按鈕不超出視口、不被遮擋、不折成直排、無異常水平溢位。
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import shutil
import socket
import struct
import subprocess
import tempfile
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from PIL import Image

from app.config import ConfigManager
from app.db import Database
from app.main import create_app


def _find_chrome() -> str | None:
    candidates = [
        os.path.expandvars(r"%ProgramFiles%\Google\Chrome\Application\chrome.exe"),
        os.path.expandvars(r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe"),
        os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
        os.path.expandvars(r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe"),
        os.path.expandvars(r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe"),
    ]
    for p in candidates:
        if p and Path(p).is_file():
            return p
    return None


class _MiniCDP:
    """零外部依賴 RFC6455 Chrome DevTools Protocol 精簡客戶端。"""

    def __init__(self, ws_url: str) -> None:
        rest = ws_url.replace("ws://", "", 1)
        host_port, path = rest.split("/", 1)
        host, port_s = host_port.split(":")
        self._sock = socket.create_connection((host, int(port_s)), timeout=20.0)
        self._sock.settimeout(20.0)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET /{path} HTTP/1.1\r\n"
            f"Host: {host_port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self._sock.sendall(req.encode("ascii"))
        buf = b""
        while b"\r\n\r\n" not in buf:
            buf += self._sock.recv(4096)
        if b"101 " not in buf.split(b"\r\n", 1)[0]:
            raise RuntimeError(f"WS handshake failed: {buf[:200]!r}")
        self._buf = buf.split(b"\r\n\r\n", 1)[1]
        self._msg_id = 0

    def _recv_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self._sock.recv(65536)
            if not chunk:
                raise ConnectionError("CDP socket closed")
            self._buf += chunk
        out = self._buf[:n]
        self._buf = self._buf[n:]
        return out

    def _send_text(self, text: str) -> None:
        payload = text.encode("utf-8")
        mask = os.urandom(4)
        header = bytearray([0x81])
        length = len(payload)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        self._sock.sendall(bytes(header) + masked)

    def _recv_frame(self) -> str:
        while True:
            b1, b2 = self._recv_exact(2)
            opcode = b1 & 0x0F
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8))[0]
            payload = self._recv_exact(length)
            if opcode == 0x8:
                raise ConnectionError("CDP closed")
            if opcode == 0x9:
                # pong
                self._sock.sendall(bytes([0x8A, 0x80]) + b"\x00\x00\x00\x00")
                continue
            if opcode == 0x1:
                return payload.decode("utf-8", errors="replace")

    def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self._msg_id += 1
        mid = self._msg_id
        self._send_text(json.dumps({"id": mid, "method": method, "params": params or {}}))
        while True:
            msg = json.loads(self._recv_frame())
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError(f"CDP {method} error: {msg['error']}")
                return msg.get("result", {})

    def eval_js(self, expr: str) -> Any:
        res = self.call(
            "Runtime.evaluate",
            {
                "expression": f"(async () => {{ {expr} }})()",
                "awaitPromise": True,
                "returnByValue": True,
            },
        )
        if "exceptionDetails" in res:
            raise RuntimeError(f"JS exception: {res['exceptionDetails']}")
        return res.get("result", {}).get("value")

    def screenshot(self, out_path: Path) -> None:
        res = self.call("Page.captureScreenshot", {"format": "png"})
        out_path.write_bytes(base64.b64decode(res["data"]))

    def close(self) -> None:
        try:
            self._sock.close()
        except Exception:
            pass


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _make_png(color: tuple[int, int, int], size: tuple[int, int] = (320, 480)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


def _audit_screen(
    cdp: _MiniCDP,
    screen_name: str,
    *,
    root_selector: str = "body",
    require_selector: str | None = None,
) -> dict[str, Any]:
    """在真實 Chrome 頁面裡量測可見按鈕與關鍵排版幾何，強制驗證目標元素確實已渲染可見（杜絕假綠燈）。"""
    js = f"""
    const vw = window.innerWidth;
    const vh = window.innerHeight;
    const root = document.querySelector({json.dumps(root_selector)}) || document.body;
    const issues = [];

    const isVisible = (el) => {{
      if (!el) return false;
      const st = getComputedStyle(el);
      if (st.display === 'none' || st.visibility === 'hidden' || parseFloat(st.opacity) < 0.05) return false;
      const r = el.getBoundingClientRect();
      return r.width > 1 && r.height > 1;
    }};

    const reqSel = {json.dumps(require_selector)};
    if (reqSel) {{
      const reqEl = document.querySelector(reqSel);
      if (!isVisible(reqEl)) {{
        issues.push(`required_element_not_visible: ${{reqSel}}`);
      }}
    }}

    const inScrollableX = (el) => {{
      let p = el.parentElement;
      while (p && p !== document.body) {{
        const st = getComputedStyle(p);
        if ((st.overflowX === 'auto' || st.overflowX === 'scroll') && p.scrollWidth > p.clientWidth + 2) {{
          return true;
        }}
        p = p.parentElement;
      }}
      return false;
    }};

    // 1. 檢查根文件不應有水平捲軸溢位
    if (document.documentElement.scrollWidth > vw + 2) {{
      issues.push(`doc_overflow_x: scrollWidth=${{document.documentElement.scrollWidth}} > vw=${{vw}}`);
    }}

    // 2. 檢查所有可見按鈕（排除明確橫滑容器內的項目）是否在視口內、沒折成直排、且真的點得到
    const buttons = [...root.querySelectorAll('button, a.btn')].filter(isVisible);
    for (const btn of buttons) {{
      const r = btn.getBoundingClientRect();
      const label = (btn.id || btn.className || '').toString().slice(0, 45) + ':' + (btn.innerText || btn.getAttribute('aria-label') || '').replace(/\\s+/g, ' ').slice(0, 20);

      if (!inScrollableX(btn)) {{
        if (r.right > vw + 2) {{
          issues.push(`btn_clipped_right: ${{label}} right=${{Math.round(r.right)}} > vw=${{vw}}`);
        }}
        if (r.left < -2) {{
          issues.push(`btn_clipped_left: ${{label}} left=${{Math.round(r.left)}}`);
        }}
      }}

      // 若按鈕本身完全位於視口且沒被父捲動容器裁切，才檢查 elementFromPoint 確保沒被遮擋
      let clippedByScroller = false;
      let sc = btn.parentElement;
      while (sc && sc !== document.body) {{
        const st = getComputedStyle(sc);
        if (/(auto|scroll|hidden)/.test(st.overflowX) || /(auto|scroll|hidden)/.test(st.overflowY)) {{
          const sr = sc.getBoundingClientRect();
          if (r.right > sr.right + 1 || r.left < sr.left - 1 || r.bottom > sr.bottom + 1 || r.top < sr.top - 1) {{
            clippedByScroller = true;
            break;
          }}
        }}
        sc = sc.parentElement;
      }}
      const cx = Math.min(vw - 2, Math.max(2, r.left + r.width / 2));
      const cy = Math.min(vh - 2, Math.max(2, r.top + r.height / 2));
      if (!clippedByScroller && r.left >= 0 && r.right <= vw && r.top >= 0 && r.bottom <= vh && !btn.disabled) {{
        const hit = document.elementFromPoint(cx, cy);
        if (hit && hit !== btn && !btn.contains(hit) && !hit.contains(btn)) {{
          // 可捲動主內容區底部邊緣落在固定底欄後方的元素屬正常捲動裁切，非排版遮擋
          const underFixedBar = Boolean(
            btn.closest('#content')
            && hit.closest('#bottom-bar, #topbar')
            && document.documentElement.scrollHeight > vh + 4
          );
          if (!underFixedBar) {{
            const hitDesc = (hit.id || (typeof hit.className === 'string' ? hit.className : hit.tagName) || '').toString().slice(0, 40);
            issues.push(`btn_occluded: ${{label}} hit=${{hitDesc}}`);
          }}
        }}
      }}

      const cls = typeof btn.className === 'string' ? btn.className : '';
      if (/(btn-sm|topbar-pill-btn|topbar-ai-btn|seg-btn|viewer-pill-btn|tr-mini-btn)/.test(cls)) {{
        if (r.height > 48) {{
          issues.push(`btn_vertical_wrap: ${{label}} h=${{Math.round(r.height)}}`);
        }}
      }}
    }}

    // 3. 檢查標題是否被壓成直排
    for (const h of [...root.querySelectorAll('.sheet-title, .page-title')].filter(isVisible)) {{
      const r = h.getBoundingClientRect();
      if (r.height > 44) {{
        issues.push(`title_vertical_wrap: ${{h.innerText.slice(0, 20)}} h=${{Math.round(r.height)}} w=${{Math.round(r.width)}}`);
      }}
    }}

    return {{ screen: {json.dumps(screen_name)}, vw, vh, btnCount: buttons.length, issues }};
    """
    return cdp.eval_js(js)


def run_ui_audit(*, save_screenshots_dir: Path | None = None) -> list[dict[str, Any]]:
    chrome_exe = _find_chrome()
    if not chrome_exe:
        pytest.skip("本機未安裝 Chrome / Edge，略過無頭瀏覽器 UI 排版稽核")

    tmp_dir = Path(tempfile.mkdtemp(prefix="para_ui_audit_"))
    chrome_profile = tmp_dir / "chrome_profile"
    chrome_proc = None
    server = None
    cdp = None

    try:
        media_root = tmp_dir / "media_root"
        data_dir = tmp_dir / "data"
        media_root.mkdir()
        data_dir.mkdir()

        # 寫入 6 張合成假圖（零真實內容）
        colors = [(40, 80, 140), (140, 50, 70), (50, 130, 90), (130, 110, 45), (90, 60, 140), (45, 115, 135)]
        for i, c in enumerate(colors):
            (media_root / f"synth_{i}.png").write_bytes(_make_png(c, (400, 600 if i % 2 == 0 else 300)))

        app_port = _pick_free_port()
        cdp_port = _pick_free_port()

        cfg = ConfigManager(config_path=data_dir / "config.json", data_dir=data_dir)
        cfg.update(
            {
                "media_root": str(media_root),
                "host": "127.0.0.1",
                "port": app_port,
                "allowed_ips": ["127.0.0.1", "::1"],
                "local_self_ips": ["127.0.0.1", "::1"],
                "thumb_preview_mode": "clear",
            }
        )
        db = Database(data_dir / "para.db")
        app = create_app(config=cfg, db=db, start_workers=False)

        # 建立極端測試標籤：含超長中文標籤名、超長規則描述、AI 待審標、8 個以上標籤貼在同一張圖
        app.state.media.sync_library(force=True)
        long_tag_names = [
            "超長測試標籤名稱用來驗證手機窄螢幕不會把右側星星按鈕擠出畫面外",
            "遠景晨霧山景與湖畔倒影超長複合分類名稱測試",
            "日系二次元高解析插畫風格",
            "仰角構圖特寫",
            "雙馬尾",
            "水手服",
            "室內黃昏暖光",
            "高飽和色彩",
            "精選參考圖集",
            "長規則備註標籤測試",
        ]
        created_tags = []
        for idx, nm in enumerate(long_tag_names):
            t = app.state.media.create_tag(nm)
            app.state.media.update_tag(
                t["id"],
                pinned=(idx < 2),
                ai_rule_include="這是一段刻意寫得非常非常長的視覺規則描述文字，用來測試標籤清單的預覽列在手機窄螢幕與字體放大設定下，絕不會把整個側欄撐寬或切斷右側釘選星星按鈕" if idx < 3 else "",
            )
            created_tags.append(t)

        all_items = app.state.media.query_media()["items"]
        # 第 0 張圖一次貼上 9 個標籤（含超長標籤 + 模擬 AI 標），測試預覽左側堆疊
        app.state.media.set_item_tags(all_items[0]["id"], [t["id"] for t in created_tags[:7]])
        app.state.media.batch_update_tags(
            [all_items[0]["id"], all_items[1]["id"]],
            add_tag_ids=[created_tags[7]["id"], created_tags[8]["id"]],
            source="ai",
            confidence_map={created_tags[7]["id"]: 0.88, created_tags[8]["id"]: 0.65},
            apply_logic=False,
        )
        # 建 1 條邏輯門與 1 個主頁快捷標籤集合
        app.state.media.create_logic_rule("implies", [created_tags[4]["id"]], created_tags[5]["id"])
        app.state.media.create_collection(
            "精選熱榜",
            [created_tags[0]["id"]],
            match_mode="all",
            sort_mode="hot",
        )
        # 補 2 筆下載紀錄與 source_url（純假網址，測下載查詢介面展開與預覽頁右上角來源膠囊）
        now_ts = time.time()
        with db.session() as conn:
            conn.execute(
                "UPDATE media_items SET source_url = ? WHERE id = ?",
                ("https://www.pixiv.net/artworks/999888777", all_items[0]["id"]),
            )
            # 預寫合成 WD-Eva02 特徵快取與 1 條純碼規則，供 WD 統計頁 4 視口完整稽核（含縮圖預覽與排除推薦）
            for idx_m, item_m in enumerate(all_items):
                wd_payload = {
                    "rating": "questionable" if idx_m < 4 else "general",
                    "rating_score": 0.91,
                    "characters": ["sample_character"] if idx_m == 0 else [],
                    "general_tags": (
                        ["1girl", "solo", "black thighhighs", "garter straps", "pleated skirt"]
                        if idx_m < 3
                        else (
                            ["1girl", "solo", "black thighhighs", "white socks"]
                            if idx_m == 3
                            else ["1girl", "solo", "swimsuit", "beach"]
                        )
                    ),
                    "scored_tags": (
                        [
                            {"tag": "1girl", "score": 0.98},
                            {"tag": "solo", "score": 0.94},
                            {"tag": "black thighhighs", "score": 0.95},
                            {"tag": "garter straps", "score": 0.89},
                            {"tag": "pleated skirt", "score": 0.82},
                        ]
                        if idx_m < 3
                        else (
                            [
                                {"tag": "1girl", "score": 0.97},
                                {"tag": "black thighhighs", "score": 0.68},
                                {"tag": "white socks", "score": 0.92},
                            ]
                            if idx_m == 3
                            else [
                                {"tag": "1girl", "score": 0.98},
                                {"tag": "swimsuit", "score": 0.95},
                                {"tag": "beach", "score": 0.88},
                            ]
                        )
                    ),
                }
                conn.execute(
                    "UPDATE media_items SET wd_tags_json = ?, wd_scanned_at = ? WHERE id = ?",
                    (json.dumps(wd_payload, ensure_ascii=False), now_ts, item_m["id"]),
                )
            conn.execute(
                "UPDATE tags SET wd_rule_json = ? WHERE id = ?",
                (
                    json.dumps(
                        {"must": ["black thighhighs"], "any": [], "not": [], "min_score": 0.35, "enabled": True},
                        ensure_ascii=False,
                    ),
                    created_tags[0]["id"],
                ),
            )
            conn.execute(
                """
                INSERT INTO download_jobs
                    (id, url, url_host, target_category_id, target_category_name, target_tag_ids, target_tag_names,
                     status, engine, saved_count, saved_media_ids, error, created_at, finished_at)
                VALUES
                    ('dl_audit_1', 'https://www.pixiv.net/artworks/999888777', 'www.pixiv.net', '', '雙馬尾', '[]', '["雙馬尾"]',
                     'done', 'pixiv-web', 1, ?, NULL, ?, ?),
                    ('dl_audit_2', 'https://x.com/sample_author/status/1234567890', 'x.com', '', '無標籤', '[]', '[]',
                     'error', NULL, 0, '[]', '模擬逾時錯誤', ?, ?)
                """,
                (json.dumps([all_items[0]["id"]]), now_ts - 60, now_ts - 55, now_ts - 30, now_ts - 29),
            )

        uv_cfg = uvicorn.Config(app, host="127.0.0.1", port=app_port, log_config=None, access_log=False)
        server = uvicorn.Server(uv_cfg)
        sv_thread = threading.Thread(target=server.run, daemon=True)
        sv_thread.start()

        base_url = f"http://127.0.0.1:{app_port}"
        for _ in range(50):
            try:
                with urllib.request.urlopen(f"{base_url}/api/auth/status", timeout=1) as r:
                    if r.status == 200:
                        break
            except Exception:
                time.sleep(0.1)

        # 啟動真 Chrome Headless
        chrome_proc = subprocess.Popen(
            [
                chrome_exe,
                "--headless=new",
                "--disable-gpu",
                "--no-sandbox",
                "--disable-extensions",
                f"--remote-debugging-port={cdp_port}",
                f"--user-data-dir={chrome_profile}",
                "about:blank",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

        ws_url = None
        for _ in range(60):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{cdp_port}/json", timeout=1) as r:
                    tabs = json.loads(r.read().decode("utf-8"))
                    page_tab = next((t for t in tabs if t.get("type") == "page"), None)
                    if page_tab and page_tab.get("webSocketDebuggerUrl"):
                        ws_url = page_tab["webSocketDebuggerUrl"]
                        break
            except Exception:
                time.sleep(0.15)
        assert ws_url, "無法連線至無頭 Chrome CDP"

        cdp = _MiniCDP(ws_url)
        cdp.call("Page.enable")
        cdp.call("Runtime.enable")
        cdp.call("DOM.enable")

        # 視口矩陣：涵蓋極窄手機、常見手機、平板直橫、筆電 DPI 縮放、標準桌面與寬屏（共 10 視口）
        viewports = [
            ("phone_narrow_360", 360, 800, 1.15),
            ("phone_ios_390", 390, 844, 1.05),
            ("phone_android_412", 412, 915, 1.0),
            ("tablet_portrait_768", 768, 1024, 1.0),
            ("tablet_landscape_1024", 1024, 768, 1.0),
            ("laptop_hd_1280", 1280, 720, 1.0),
            ("laptop_scaled_1366", 1366, 768, 1.0),
            ("desktop_1440", 1440, 900, 1.0),
            ("desktop_1920", 1920, 1080, 1.0),
            ("desktop_2560", 2560, 1440, 1.0),
        ]

        # 先初始化密碼（只需一次）
        cdp.call("Emulation.setDeviceMetricsOverride", {"width": 393, "height": 851, "deviceScaleFactor": 2, "mobile": True})
        cdp.call("Page.navigate", {"url": base_url})
        time.sleep(1.0)
        cdp.eval_js(
            """
            await fetch('/api/auth/setup', {
              method: 'POST',
              headers: {'Content-Type': 'application/json'},
              body: JSON.stringify({password: 'AuditPass123!'})
            });
            """
        )

        reports: list[dict[str, Any]] = []
        if save_screenshots_dir:
            save_screenshots_dir.mkdir(parents=True, exist_ok=True)

        for vp_name, vw, vh, font_scale in viewports:
            cdp.call(
                "Emulation.setDeviceMetricsOverride",
                {"width": vw, "height": vh, "deviceScaleFactor": 2, "mobile": vw < 960},
            )
            cdp.call("Page.navigate", {"url": f"{base_url}/?vp={vp_name}"})
            time.sleep(0.8)
            # Para 離開頁面時會基於隱私安全自動上鎖，因此在每個新視口先用 UI 表單登入解鎖
            cdp.eval_js(
                """
                const pw = document.querySelector('input[type="password"]');
                if (pw) {
                  pw.value = 'AuditPass123!';
                  pw.dispatchEvent(new Event('input', { bubbles: true }));
                  pw.closest('form')?.querySelector('button[type="submit"]')?.click();
                }
                """
            )
            time.sleep(1.1)
            # 模擬 Android 系統字體縮放（中偏大字體）
            cdp.eval_js(f"document.documentElement.style.fontSize = '{int(round(15 * font_scale))}px';")
            time.sleep(0.25)

            is_desktop = vw >= 960
            # 1. 首頁（驗證雙端外殼：電腦窄版純圖示右側 Rail＋無底部下巴；手機固定 5 顆純圖示底列＋右上上鎖＋>=40px 觸控區）
            rep_home = _audit_screen(cdp, f"{vp_name}:home", require_selector=".category-grid .cat-card")
            home_checks = cdp.eval_js(
                """
                const bad = [];
                const isDesk = window.innerWidth >= 960;
                if (document.querySelector('#home-collections-row')) bad.push('old_collections_row_should_be_removed');
                if (document.querySelector('.dock-primary-btn')) bad.push('dock_primary_pill_should_be_removed');
                const colCard = document.querySelector('.category-grid .cat-card.is-collection');
                const tagCard = document.querySelector('.category-grid .cat-card[data-tag-id]');
                if (!colCard) bad.push('missing_collection_grid_card');
                if (tagCard) {
                  const rad = parseFloat(getComputedStyle(tagCard).borderTopLeftRadius || '0');
                  if (rad > 6) bad.push(`cat_card_radius_too_large rad=${rad}`);
                  if (tagCard.getAttribute('tabindex') !== '0') bad.push('cat_card_not_keyboard_focusable');
                }
                if (colCard && tagCard) {
                  const cr = colCard.getBoundingClientRect();
                  const tr = tagCard.getBoundingClientRect();
                  if (Math.abs(cr.width - tr.width) > 3) {
                    bad.push(`collection_card_width_mismatch colW=${Math.round(cr.width)} tagW=${Math.round(tr.width)}`);
                  }
                }
                for (const card of [colCard, tagCard].filter(Boolean)) {
                  const menuBtn = card.querySelector('.cat-menu-btn');
                  if (!menuBtn) {
                    bad.push('missing_cat_menu_btn');
                  } else {
                    const cr = card.getBoundingClientRect();
                    const mr = menuBtn.getBoundingClientRect();
                    if ((mr.left - cr.left) > cr.width * 0.45) {
                      bad.push(`cat_menu_not_left offset=${Math.round(mr.left - cr.left)} cardW=${Math.round(cr.width)}`);
                    }
                    if (!isDesk && (mr.width < 39 || mr.height < 39)) {
                      bad.push(`mobile_cat_menu_too_small w=${Math.round(mr.width)} h=${Math.round(mr.height)}`);
                    }
                  }
                }
                if (isDesk) {
                  const rail = document.querySelector('#side-rail');
                  const rr = rail?.getBoundingClientRect();
                  if (!rr || rr.width < 60 || rr.width > 80 || rr.height < window.innerHeight - 2) {
                    bad.push(`desktop_side_rail_invalid rect=${rr ? `${Math.round(rr.width)}x${Math.round(rr.height)}` : 'null'}`);
                  }
                  if (rr && Math.abs(rr.right - document.documentElement.clientWidth) > 3) {
                    bad.push(`desktop_side_rail_not_right right=${Math.round(rr.right)} cw=${document.documentElement.clientWidth}`);
                  }
                  for (const id of ['#rail-home', '#rail-all', '#rail-untagged', '#rail-ai-pending', '#rail-search', '#rail-studio', '#rail-ai-chat', '#rail-downloads', '#rail-settings', '#rail-add', '#rail-lock']) {
                    if (!document.querySelector(id)) bad.push(`missing_rail_btn_${id}`);
                  }
                  const bar = document.querySelector('#bottom-bar');
                  if (bar && getComputedStyle(bar).display !== 'none') {
                    bad.push('desktop_bottom_bar_should_be_hidden_outside_select');
                  }
                } else {
                  const rail = document.querySelector('#side-rail');
                  if (rail && getComputedStyle(rail).display !== 'none') {
                    bad.push('mobile_side_rail_should_be_hidden');
                  }
                  const dockBtns = [...document.querySelectorAll('#bottom-bar .dock-btn')];
                  if (dockBtns.length !== 5) bad.push(`mobile_dock_expected_5 got=${dockBtns.length}`);
                  for (const b of dockBtns) {
                    if ((b.innerText || '').trim().length > 0) bad.push(`dock_btn_should_be_icon_only id=${b.id} txt=${b.innerText.trim()}`);
                    const br = b.getBoundingClientRect();
                    if (br.height < 40) bad.push(`mobile_dock_btn_too_short id=${b.id} h=${Math.round(br.height)}`);
                  }
                  if (!document.querySelector('#tb-lock-btn')) bad.push('missing_mobile_topbar_lock_btn');
                  if (!document.querySelector('#tb-ai-chat-btn')) bad.push('missing_mobile_topbar_ai_btn');
                }
                return bad;
                """
            )
            rep_home["issues"].extend(home_checks or [])
            reports.append(rep_home)
            if save_screenshots_dir and vp_name in ("pixel_std_393", "desktop_1280"):
                cdp.screenshot(save_screenshots_dir / f"{vp_name}_home.png")
                if vp_name == "desktop_1280":
                    cdp.call(
                        "Emulation.setDeviceMetricsOverride",
                        {"width": 1920, "height": 1080, "deviceScaleFactor": 1, "mobile": False},
                    )
                    time.sleep(0.25)
                    cdp.screenshot(save_screenshots_dir / "desktop_1920_home.png")
                    cdp.call(
                        "Emulation.setDeviceMetricsOverride",
                        {"width": vw, "height": vh, "deviceScaleFactor": 2, "mobile": False},
                    )
                    time.sleep(0.2)

            # 1b. 集合格位左手側選單（驗證編輯條件、自訂封面與刪除）與集合封面編輯器
            cdp.eval_js("document.querySelector('.cat-card.is-collection [data-col-menu]')?.click();")
            time.sleep(0.3)
            reports.append(
                _audit_screen(
                    cdp,
                    f"{vp_name}:collection_actions",
                    root_selector=".sheet",
                    require_selector="#ca-delete",
                )
            )
            cdp.eval_js("document.querySelector('#ca-cover')?.click();")
            time.sleep(0.45)
            rep_cover = _audit_screen(
                cdp,
                f"{vp_name}:collection_cover_editor",
                root_selector="#submodal-root .sheet",
                require_selector="#ce-save-btn",
            )
            cover_fill = cdp.eval_js(
                """
                const bad = [];
                const panel = document.querySelector('#ce-tab-panel');
                const footer = document.querySelector('#submodal-root .sheet-footer');
                if (panel && footer) {
                  const pr = panel.getBoundingClientRect();
                  const fr = footer.getBoundingClientRect();
                  if (fr.top - pr.bottom > 24) {
                    bad.push(`cover_panel_bottom_gap gap=${Math.round(fr.top - pr.bottom)}`);
                  }
                }
                // 模擬 40 張大量縮圖注入，確認捲動層與 Grid 分離後每張仍維持標準 1:1 正方形絕不被壓扁
                const grid = document.querySelector('#ce-tab-panel .cover-picker-grid');
                const firstItem = grid?.querySelector('.cover-pick-item');
                if (grid && firstItem) {
                  const clones = [];
                  for (let i = 0; i < 39; i++) {
                    const c = firstItem.cloneNode(true);
                    grid.appendChild(c);
                    clones.push(c);
                  }
                  const r = firstItem.getBoundingClientRect();
                  if (r.width < 40 || Math.abs(r.width - r.height) > 2) {
                    bad.push(`cover_pick_item_squished w=${Math.round(r.width)} h=${Math.round(r.height)}`);
                  }
                  clones.forEach((c) => c.remove());
                }
                return bad;
                """
            )
            rep_cover["issues"].extend(cover_fill or [])
            reports.append(rep_cover)
            if save_screenshots_dir and vp_name == "desktop_1280":
                cdp.screenshot(save_screenshots_dir / "desktop_1280_cover_editor.png")
            cdp.eval_js("document.querySelector('#ce-close-btn')?.click();")
            time.sleep(0.2)

            # 1c. 新增內容「標籤與集合」同區附加功能與記憶體草稿保留驗證
            cdp.eval_js(f"document.querySelector('{'#rail-add' if is_desktop else '#bb-add'}')?.click();")
            time.sleep(0.3)
            cdp.eval_js(
                """
                const inp = document.querySelector('#dl-url-input');
                if (inp) { inp.value = 'https://example.com/draft-keep'; inp.dispatchEvent(new Event('input', { bubbles: true })); }
                document.querySelector('[data-close-modal]')?.click();
                """
            )
            time.sleep(0.2)
            cdp.eval_js(f"document.querySelector('{'#rail-add' if is_desktop else '#bb-add'}')?.click();")
            time.sleep(0.25)
            kept_url = cdp.eval_js("return document.querySelector('#dl-url-input')?.value || '';")
            if kept_url != "https://example.com/draft-keep":
                reports.append({"screen": f"{vp_name}:add_draft_keep", "vw": vw, "vh": vh, "btnCount": 0, "issues": [f"draft_lost got={kept_url!r}"]})
            cdp.eval_js("document.querySelector('[data-add-tab=\"tag\"]')?.click();")
            time.sleep(0.2)
            reports.append(
                _audit_screen(
                    cdp,
                    f"{vp_name}:add_tag_and_collection",
                    root_selector=".sheet",
                    require_selector="#add-new-collection-btn",
                )
            )
            cdp.eval_js("document.querySelector('[data-close-modal]')?.click();")
            time.sleep(0.2)

            # 2. 標籤管理中心 - 清單頁（電腦版由右側 Rail 開啟，手機版由「更多」抽屜開啟）
            if is_desktop:
                cdp.eval_js("document.querySelector('#rail-studio')?.click();")
            else:
                cdp.eval_js("document.querySelector('#bb-more')?.click();")
                time.sleep(0.25)
                cdp.eval_js("document.querySelector('#mm-studio')?.click();")
            time.sleep(0.55)
            rep_ts = _audit_screen(
                cdp,
                f"{vp_name}:tag_studio_list",
                root_selector=".ts-sheet",
                require_selector=".ts-sheet .ts-pin-btn",
            )
            pin_check = cdp.eval_js(
                """
                const vw = window.innerWidth;
                const pins = [...document.querySelectorAll('.ts-pin-btn')];
                const bad = [];
                if (pins.length === 0) bad.push('no_pin_buttons_rendered');
                for (const p of pins.slice(0, 6)) {
                  const r = p.getBoundingClientRect();
                  if (r.width < 20 || r.right > vw + 1 || r.left < 0) {
                    bad.push(`pin_out_of_view left=${Math.round(r.left)} right=${Math.round(r.right)} vw=${vw}`);
                  }
                }
                const sheet = document.querySelector('.ts-sheet');
                const sb = document.querySelector('.ts-sidebar');
                if (sb && sheet && sb.getBoundingClientRect().width > sheet.getBoundingClientRect().width + 2) {
                  bad.push(`sidebar_overflow sb=${Math.round(sb.getBoundingClientRect().width)} sheet=${Math.round(sheet.getBoundingClientRect().width)}`);
                }
                return bad;
                """
            )
            rep_ts["issues"].extend(pin_check or [])
            reports.append(rep_ts)
            if save_screenshots_dir and vp_name in ("pixel_compact_360", "pixel_std_393"):
                cdp.screenshot(save_screenshots_dir / f"{vp_name}_tag_studio_list.png")

            # 3. 標籤管理中心 - 詳情頁預設直接顯示內嵌 WD 特徵統計與縮圖預覽
            cdp.eval_js("document.querySelector('.ts-row')?.click();")
            time.sleep(0.55)
            reports.append(
                _audit_screen(
                    cdp,
                    f"{vp_name}:tag_studio_wd_tab",
                    root_selector=".ts-sheet",
                    require_selector=".ts-detail .wd-feat-row",
                )
            )
            if save_screenshots_dir and vp_name == "pixel_compact_360":
                cdp.screenshot(save_screenshots_dir / f"{vp_name}_tag_studio_detail.png")

            # 3a. 點縮圖開啟內嵌 WD 單圖詞條檢視浮層
            cdp.eval_js("document.querySelector('.ts-detail .wd-thumb-card')?.click();")
            time.sleep(0.4)
            reports.append(
                _audit_screen(
                    cdp,
                    f"{vp_name}:tag_studio_wd_inspector",
                    root_selector=".wd-insp-card",
                    require_selector=".wd-insp-row",
                )
            )
            cdp.eval_js("document.querySelector('[data-wd-insp-close]')?.click();")
            time.sleep(0.2)

            # 3b. 切換到「詞條描寫」分頁：驗證三欄描寫正常渲染，且舊版視覺分類折疊區與樣本選圖已移除
            cdp.eval_js("document.querySelector('[data-ts-tab=\"prompt\"]')?.click();")
            time.sleep(0.25)
            rep_ts_prompt = _audit_screen(
                cdp,
                f"{vp_name}:tag_studio_writing_tab",
                root_selector=".ts-sheet",
                require_selector="#tsd-inc",
            )
            ts_prompt_chk = cdp.eval_js(
                """
                const bad = [];
                if (!document.querySelector('#tsd-exc')) bad.push('missing_tsd_exc');
                if (!document.querySelector('#tsd-nts')) bad.push('missing_tsd_nts');
                if (document.querySelector('.ts-adv-legacy')) bad.push('legacy_vlm_block_should_be_removed');
                if (document.querySelector('#tsd-pick-samples-btn')) bad.push('samples_picker_btn_should_be_removed');
                return bad;
                """
            )
            rep_ts_prompt["issues"].extend(ts_prompt_chk or [])
            reports.append(rep_ts_prompt)

            # 4. 標籤邏輯門子彈窗
            cdp.eval_js("document.querySelector('#ts-logic-rules-btn')?.click();")
            time.sleep(0.45)
            reports.append(
                _audit_screen(
                    cdp,
                    f"{vp_name}:logic_rules",
                    root_selector=".lg-sheet",
                    require_selector="#lg-create-form",
                )
            )
            if save_screenshots_dir and vp_name == "pixel_compact_360":
                cdp.screenshot(save_screenshots_dir / f"{vp_name}_logic_rules.png")

            # 關閉兩層彈窗回到首頁
            cdp.eval_js("document.querySelector('[data-close-submodal]')?.click();")
            time.sleep(0.2)
            cdp.eval_js("document.querySelector('[data-close-modal]')?.click();")
            time.sleep(0.2)

            # 4b. 進入「未加標籤」規整長方格與頂列「分析特徵」按鈕
            cdp.eval_js(f"document.querySelector('{'#rail-untagged' if is_desktop else '#untagged-card'}')?.click();")
            time.sleep(0.55)
            rep_un = _audit_screen(cdp, f"{vp_name}:untagged_grid", require_selector=".untagged-grid .media-tile")
            un_check = cdp.eval_js(
                """
                const bad = [];
                if (!document.querySelector('#tb-analyze-untagged-btn')) bad.push('missing_untagged_analyze_btn');
                if (document.querySelector('.dock-strip')) bad.push('dock_strip_should_be_removed');
                return bad;
                """
            )
            rep_un["issues"].extend(un_check or [])
            reports.append(rep_un)
            cdp.eval_js("document.querySelector('#tb-back')?.click();")
            time.sleep(0.35)

            # 5. 進入「全部圖影」瀑布流（驗證雙端純圖瀑布流＋無雜亂篩選條＋頂列多選按鈕）
            cdp.eval_js(f"document.querySelector('{'#rail-all' if is_desktop else '#bb-all'}')?.click();")
            time.sleep(0.65)
            rep_all = _audit_screen(cdp, f"{vp_name}:gallery_all", require_selector=".media-tile")
            all_check = cdp.eval_js(
                """
                const bad = [];
                if (document.querySelector('.dock-strip')) bad.push('dock_strip_should_be_removed');
                if (!document.querySelector('#tb-select-btn')) bad.push('missing_tb_select_btn');
                const firstTile = document.querySelector('.media-tile');
                if (firstTile && firstTile.getAttribute('tabindex') !== '0') bad.push('media_tile_not_keyboard_focusable');
                return bad;
                """
            )
            rep_all["issues"].extend(all_check or [])
            reports.append(rep_all)
            if save_screenshots_dir and vp_name in ("pixel_std_393", "desktop_1280"):
                cdp.screenshot(save_screenshots_dir / f"{vp_name}_gallery.png")

            # 5b. 開啟「篩選」抽屜（電腦版驗證右側 420px 抽屜，雙端驗證排序預設最新加入且逐字輸入不跳動）
            cdp.eval_js(f"document.querySelector('{'#rail-search' if is_desktop else '#bb-filter'}')?.click();")
            time.sleep(0.35)
            rep_filter = _audit_screen(
                cdp,
                f"{vp_name}:gallery_filter_sheet",
                root_selector=".sheet",
                require_selector="[data-ts-sort=\"newest\"]",
            )
            filter_stable = cdp.eval_js(
                """
                const bad = [];
                const sh = document.querySelector('#modal-root .sheet');
                const inp = sh?.querySelector('.tcp-input');
                if (!sh || !inp) return ['missing_filter_sheet_or_input'];
                const sr0 = sh.getBoundingClientRect();
                const ir0 = inp.getBoundingClientRect();
                if (sr0.top > 2 || sr0.height < window.innerHeight - 2) {
                  bad.push(`filter_sheet_not_full_height top=${Math.round(sr0.top)} h=${Math.round(sr0.height)} vh=${window.innerHeight}`);
                }
                if (window.innerWidth >= 960) {
                  if (sr0.width > 430 || Math.abs(sr0.right - window.innerWidth) > 3) {
                    bad.push(`desktop_filter_not_right_drawer w=${Math.round(sr0.width)} right=${Math.round(sr0.right)} vw=${window.innerWidth}`);
                  }
                }
                for (const kw of ['超長', '不存在的關鍵字xyz', '']) {
                  inp.value = kw;
                  inp.dispatchEvent(new Event('input', { bubbles: true }));
                  const sr = sh.getBoundingClientRect();
                  const ir = inp.getBoundingClientRect();
                  if (Math.abs(sr.height - sr0.height) > 1 || Math.abs(ir.top - ir0.top) > 1) {
                    bad.push(`filter_sheet_jumped kw=${kw} dh=${Math.round(sr.height - sr0.height)} dTop=${Math.round(ir.top - ir0.top)}`);
                  }
                }
                return bad;
                """
            )
            rep_filter["issues"].extend(filter_stable or [])
            reports.append(rep_filter)
            if save_screenshots_dir and vp_name == "desktop_1280":
                cdp.screenshot(save_screenshots_dir / "desktop_1280_filter_sheet.png")
            cdp.eval_js("document.querySelector('[data-close-modal]')?.click();")
            time.sleep(0.2)

            # 6. 多選模式（全部頁批量勾選上標籤）
            cdp.eval_js("document.querySelector('#tb-select-btn')?.click();")
            time.sleep(0.35)
            cdp.eval_js("document.querySelector('.media-tile')?.click();")
            time.sleep(0.25)
            reports.append(_audit_screen(cdp, f"{vp_name}:gallery_select", require_selector="#bb-quick-tags"))
            if save_screenshots_dir and vp_name == "pixel_compact_360":
                cdp.screenshot(save_screenshots_dir / f"{vp_name}_gallery_select.png")
            cdp.eval_js("document.querySelector('#bb-batch-cancel')?.click();")
            time.sleep(0.25)

            # 7. 全螢幕圖片預覽（驗證移除貼標與問AI、左側實線描邊堆疊標籤、展開 40% 透明標籤窗）
            cdp.eval_js("document.querySelector('.media-tile')?.click();")
            time.sleep(0.55)
            rep_vw = _audit_screen(
                cdp,
                f"{vp_name}:viewer",
                root_selector="#viewer-root",
                require_selector="#vw-tag-strip .viewer-tag-pill",
            )
            viewer_tag_check = cdp.eval_js(
                """
                const vw = window.innerWidth;
                const vh = window.innerHeight;
                const dock = document.querySelector('#vw-tag-strip');
                const bar = document.querySelector('.viewer-hud-bar');
                const bad = [];
                if (document.querySelector('#vw-ai-btn')) bad.push('vw_ai_btn_should_be_removed');
                if (document.querySelector('#vw-ask-ai-btn')) bad.push('vw_ask_ai_btn_should_be_removed');
                if (!dock) {
                  bad.push('missing_vw_tag_strip');
                } else {
                  const dr = dock.getBoundingClientRect();
                  const br = bar ? bar.getBoundingClientRect() : { top: vh };
                  if (dr.right > vw * 0.52 + 14 && vw < 960) {
                    bad.push(`viewer_tags_too_wide right=${Math.round(dr.right)} vw=${vw}`);
                  }
                  if (dr.height > vh * 0.5) {
                    bad.push(`viewer_tags_too_tall h=${Math.round(dr.height)} vh=${vh}`);
                  }
                  if (dr.bottom > br.top + 2) {
                    bad.push(`viewer_tags_overlap_bar bottom=${Math.round(dr.bottom)} barTop=${Math.round(br.top)}`);
                  }
                  const st = getComputedStyle(dock);
                  if (st.flexWrap !== 'wrap-reverse') {
                    bad.push(`viewer_tags_not_wrap_reverse got=${st.flexWrap}`);
                  }
                  const pills = [...dock.querySelectorAll('.viewer-tag-pill')];
                  if (pills.length >= 1) {
                    const pst = getComputedStyle(pills[0]);
                    if (pst.borderTopStyle !== 'solid' || parseFloat(pst.borderTopWidth) < 1) {
                      bad.push(`viewer_tag_not_crisp_solid_border style=${pst.borderTopStyle} w=${pst.borderTopWidth}`);
                    }
                    if (pst.backdropFilter && pst.backdropFilter !== 'none') {
                      bad.push(`viewer_tag_still_blurred bf=${pst.backdropFilter}`);
                    }
                  }
                  if (pills.length >= 4) {
                    const firstR = pills[0].getBoundingClientRect();
                    const lastR = pills[pills.length - 1].getBoundingClientRect();
                    if (lastR.bottom > firstR.bottom + 2) {
                      bad.push(`viewer_tags_not_bottom_up firstBottom=${Math.round(firstR.bottom)} lastBottom=${Math.round(lastR.bottom)}`);
                    }
                  }
                }
                if (!document.querySelector('#vw-close-btn')) {
                  bad.push('missing_vw_close_btn');
                }
                const srcBtn = document.querySelector('#vw-source-btn');
                const counter = document.querySelector('.viewer-counter');
                if (!srcBtn) {
                  bad.push('missing_vw_source_btn');
                } else {
                  const sr = srcBtn.getBoundingClientRect();
                  const cr = counter ? counter.getBoundingClientRect() : null;
                  if (sr.right > vw + 1 || sr.left < 0) {
                    bad.push(`viewer_source_clipped left=${Math.round(sr.left)} right=${Math.round(sr.right)} vw=${vw}`);
                  }
                  if (cr && sr.left < cr.right + 4) {
                    bad.push(`viewer_source_overlap_counter srcLeft=${Math.round(sr.left)} counterRight=${Math.round(cr.right)}`);
                  }
                }
                return bad;
                """
            )
            rep_vw["issues"].extend(viewer_tag_check or [])
            reports.append(rep_vw)
            if save_screenshots_dir and vp_name in ("pixel_compact_360", "pixel_std_393", "desktop_1280"):
                cdp.screenshot(save_screenshots_dir / f"{vp_name}_viewer.png")

            # 7b. 看圖「標籤」：電腦版從右側滑出 320px 抽屜不遮原圖；手機版開啟 40% 透明底部抽屜
            cdp.eval_js("document.querySelector('#vw-tags-btn')?.click();")
            time.sleep(0.35)
            if is_desktop:
                rep_itags = _audit_screen(
                    cdp,
                    f"{vp_name}:viewer_item_tags_drawer",
                    root_selector="#vw-drawer",
                    require_selector="#vd-note-input",
                )
                drawer_chk = cdp.eval_js(
                    """
                    const bad = [];
                    const dr = document.querySelector('#vw-drawer')?.getBoundingClientRect();
                    const st = document.querySelector('#vw-stage')?.getBoundingClientRect();
                    if (!dr || dr.width < 280) bad.push('desktop_viewer_drawer_not_visible');
                    if (dr && st && st.right > dr.left + 2) bad.push(`viewer_drawer_overlap_stage stageRight=${Math.round(st.right)} drawerLeft=${Math.round(dr.left)}`);
                    return bad;
                    """
                )
                rep_itags["issues"].extend(drawer_chk or [])
                reports.append(rep_itags)
                if save_screenshots_dir and vp_name == "desktop_1440":
                    cdp.screenshot(save_screenshots_dir / "desktop_1440_viewer_drawer.png")
                cdp.eval_js("document.querySelector('#vw-drawer-close')?.click();")
                time.sleep(0.2)
            else:
                rep_itags = _audit_screen(
                    cdp,
                    f"{vp_name}:viewer_item_tags",
                    root_selector=".sheet.is-translucent-tags",
                    require_selector=".sheet.is-translucent-tags .tag-chip",
                )
                itags_check = cdp.eval_js(
                    r"""
                    const bad = [];
                    const overlay = document.querySelector('#submodal-root');
                    const sh = document.querySelector('.sheet.is-translucent-tags');
                    if (!overlay || !sh) {
                      bad.push('missing_translucent_tags_sheet');
                    } else {
                      const ost = getComputedStyle(overlay);
                      if (ost.backgroundColor !== 'rgba(0, 0, 0, 0)' && ost.backgroundColor !== 'transparent') {
                        bad.push(`submodal_backdrop_not_clear bg=${ost.backgroundColor}`);
                      }
                      if (ost.backdropFilter && ost.backdropFilter !== 'none') {
                        bad.push(`submodal_backdrop_still_blurred bf=${ost.backdropFilter}`);
                      }
                      const sst = getComputedStyle(sh);
                      if (!(sst.backgroundColor || '').includes('0.4')) {
                        bad.push(`item_tags_not_40pct_opacity bg=${sst.backgroundColor}`);
                      }
                      if (sst.backdropFilter && sst.backdropFilter !== 'none') {
                        bad.push(`item_tags_sheet_still_blurred bf=${sst.backdropFilter}`);
                      }
                      const chip = sh.querySelector('.tag-chip:not(.active)') || sh.querySelector('.tag-chip');
                      if (chip) {
                        const cst = getComputedStyle(chip);
                        if (cst.borderTopStyle !== 'solid' || parseFloat(cst.borderTopWidth) < 1) {
                          bad.push(`item_tag_chip_not_crisp_solid style=${cst.borderTopStyle} w=${cst.borderTopWidth}`);
                        }
                        const m = (cst.borderTopColor || '').match(/rgba?\([^,]+,[^,]+,[^,]+(?:,\s*([0-9.]+))?\)/);
                        const alpha = m && m[1] !== undefined ? parseFloat(m[1]) : 1;
                        if (alpha < 0.7) {
                          bad.push(`item_tag_chip_border_too_faint color=${cst.borderTopColor}`);
                        }
                      }
                    }
                    return bad;
                    """
                )
                rep_itags["issues"].extend(itags_check or [])
                reports.append(rep_itags)
                cdp.eval_js("document.querySelector('[data-close-submodal]')?.click();")
                time.sleep(0.2)

            # 8. 檢視器圖片下方「整理」鍵（整合快速標籤編輯與看點備註）與「AI 對話」直跳帶圖
            cdp.eval_js("document.querySelector('#vw-triage-btn')?.click();")
            time.sleep(0.35)
            rep_qt = _audit_screen(
                cdp,
                f"{vp_name}:viewer_quick_organize",
                root_selector=".sheet.is-translucent-tags",
                require_selector="#it-save-next-btn",
            )
            reports.append(rep_qt)
            cdp.eval_js("document.querySelector('[data-close-submodal]')?.click();")
            time.sleep(0.2)

            cdp.eval_js("document.querySelector('#vw-expand-btn')?.click();")
            time.sleep(0.4)
            rep_exp = _audit_screen(
                cdp,
                f"{vp_name}:viewer_jump_to_ai_chat",
                root_selector=".ai-chat-sheet",
                require_selector="#aic-media-note-inp",
            )
            reports.append(rep_exp)
            cdp.eval_js("document.querySelector('[data-close-modal]')?.click();")
            time.sleep(0.25)
            # AI 對話跳轉已自動關閉燈箱，重新點第一張進入瀑布流後驗 Triage
            cdp.eval_js("window.__paraHandleBack?.();")
            time.sleep(0.2)
            if cdp.eval_js("return !document.querySelector('#tb-triage-btn');"):
                cdp.eval_js(f"document.querySelector('{'#rail-all' if is_desktop else '#bb-all'}')?.click();")
                time.sleep(0.45)

            # 9. 極速整理台 (Triage)
            cdp.eval_js("document.querySelector('#tb-triage-btn')?.click();")
            time.sleep(0.45)
            reports.append(
                _audit_screen(
                    cdp,
                    f"{vp_name}:triage",
                    root_selector="#triage-root",
                    require_selector="#tr-confirm-next-btn",
                )
            )
            if save_screenshots_dir and vp_name == "pixel_compact_360":
                cdp.screenshot(save_screenshots_dir / f"{vp_name}_triage.png")
            cdp.eval_js("document.querySelector('#tr-exit-btn')?.click();")
            time.sleep(0.25)

            # 10. 回到首頁並開啟 AI 創作視窗、大版面模型微調視窗、完整圖庫挑圖器
            cdp.eval_js("document.querySelector('#tb-back')?.click();")
            time.sleep(0.35)
            cdp.eval_js(f"document.querySelector('{'#rail-ai-chat' if is_desktop else '#tb-ai-chat-btn'}')?.click();")
            time.sleep(0.4)
            rep_aic = _audit_screen(
                cdp,
                f"{vp_name}:ai_chat_general",
                root_selector=".ai-chat-sheet",
                require_selector="#aic-send-btn",
            )
            aic_checks = cdp.eval_js(
                """
                const bad = [];
                const inp = document.querySelector('#aic-input');
                if (!inp || inp.getAttribute('placeholder') !== '點擊輸入') bad.push('input_placeholder_not_minimal');
                if (document.querySelector('[data-aic-mode="inspect"]')) bad.push('inspect_mode_should_be_removed');
                const emptyTxt = (document.querySelector('#aic-messages')?.innerText || '').trim();
                if (emptyTxt.length > 0) bad.push(`empty_state_should_be_blank got=${emptyTxt.slice(0, 20)}`);
                if (document.querySelector('#aic-attach-slot img.ai-attach-thumb')) bad.push('ghost_attach_thumb_on_empty_open');
                return bad;
                """
            )
            rep_aic["issues"].extend(aic_checks or [])
            reports.append(rep_aic)

            # 10a1. 點三個圓點開啟大版面「模型與指令微調」視窗
            cdp.eval_js("document.querySelector('#aic-tuning-btn')?.click();")
            time.sleep(0.45)
            reports.append(
                _audit_screen(
                    cdp,
                    f"{vp_name}:ai_tuning_modal",
                    root_selector=".aic-tune-sheet",
                    require_selector="#ait-prompt-ta",
                )
            )
            cdp.eval_js("document.querySelector('#ait-close')?.click();")
            time.sleep(0.2)

            # 10a2. 開啟升級版「從圖庫選擇圖片」子彈窗（含完整標籤搜尋）並選圖驗證 40% 霧化背景
            cdp.eval_js("document.querySelector('#aic-pick-media-btn')?.click();")
            time.sleep(0.45)
            reports.append(
                _audit_screen(
                    cdp,
                    f"{vp_name}:ai_chat_library_picker",
                    root_selector=".aic-picker-sheet",
                    require_selector="#aic-pick-tag-q",
                )
            )
            cdp.eval_js("document.querySelector('.aic-pick-tile')?.click();")
            time.sleep(0.35)
            bg_ok = cdp.eval_js("return Boolean(document.querySelector('.ai-chat-sheet.has-bg-media .aic-bg-media'));")
            if not bg_ok:
                reports.append({"screen": f"{vp_name}:ai_chat_bg_media", "vw": vw, "vh": vh, "btnCount": 0, "issues": ["missing_40pct_blurred_bg"]})
            cdp.eval_js("document.querySelector('[data-close-modal]')?.click();")
            time.sleep(0.2)

            # 10b. 開啟「下載紀錄」抽屜並展開完整連結
            cdp.eval_js(f"document.querySelector('{'#rail-downloads' if is_desktop else '#tb-downloads-btn'}')?.click();")
            time.sleep(0.45)
            cdp.eval_js("document.querySelector('[data-toggle-url]')?.click();")
            time.sleep(0.2)
            reports.append(
                _audit_screen(
                    cdp,
                    f"{vp_name}:downloads_sheet",
                    root_selector=".dl-sheet",
                    require_selector=".dl-url-raw",
                )
            )
            cdp.eval_js("document.querySelector('[data-close-modal]')?.click();")
            time.sleep(0.2)

            # 11. 開啟純淨版「設定」抽屜（驗證 AI 控制台已抽離，僅留系統與安全設定）
            if is_desktop:
                cdp.eval_js("document.querySelector('#rail-settings')?.click();")
            else:
                cdp.eval_js("document.querySelector('#bb-more')?.click();")
                time.sleep(0.25)
                cdp.eval_js("document.querySelector('#mm-settings')?.click();")
            time.sleep(0.45)
            rep_st = _audit_screen(
                cdp,
                f"{vp_name}:settings_sheet",
                root_selector=".sheet",
                require_selector="#st-pw-form",
            )
            if cdp.eval_js("return Boolean(document.querySelector('#st-ai-live'));"):
                rep_st["issues"].append("settings_still_contains_old_ai_console")
            reports.append(rep_st)
            if save_screenshots_dir and vp_name == "pixel_compact_360":
                cdp.screenshot(save_screenshots_dir / f"{vp_name}_settings.png")
            cdp.eval_js("document.querySelector('[data-close-modal]')?.click();")
            time.sleep(0.2)

            # 12. 開啟獨立「AI 中心」抽屜＋精簡後「提示詞與互動引擎」子彈窗
            if is_desktop:
                cdp.eval_js("document.querySelector('#tb-ai-center-btn')?.click();")
            else:
                cdp.eval_js("document.querySelector('#bb-more')?.click();")
                time.sleep(0.25)
                cdp.eval_js("document.querySelector('#mm-ai-center')?.click();")
            time.sleep(0.45)
            rep_aicen = _audit_screen(
                cdp,
                f"{vp_name}:ai_center_sheet",
                root_selector=".aic-center-sheet",
                require_selector="#aicen-wd-analyze",
            )
            aicen_chk = cdp.eval_js(
                """
                const bad = [];
                if (document.querySelector('.aic-center-sheet details')) bad.push('legacy_vlm_details_should_be_removed');
                if (document.querySelector('#aicen-all-prompts')) bad.push('legacy_all_prompts_btn_should_be_removed');
                return bad;
                """
            )
            rep_aicen["issues"].extend(aicen_chk or [])
            reports.append(rep_aicen)
            cdp.eval_js("document.querySelector('#aicen-open-tuning')?.click();")
            time.sleep(0.45)
            rep_tune = _audit_screen(
                cdp,
                f"{vp_name}:ai_tuning_modal",
                root_selector=".aic-tune-sheet",
                require_selector="#ait-prompt-ta",
            )
            tune_chk = cdp.eval_js(
                """
                const bad = [];
                if (document.querySelector('#ait-fewshot-ta')) bad.push('fewshot_should_be_removed');
                if (document.querySelector('#ait-models')) bad.push('duplicate_models_should_be_removed');
                return bad;
                """
            )
            rep_tune["issues"].extend(tune_chk or [])
            reports.append(rep_tune)
            cdp.eval_js("document.querySelector('#ait-close')?.click();")
            time.sleep(0.15)
            cdp.eval_js("document.querySelector('[data-close-modal]')?.click();")
            time.sleep(0.15)

        return reports
    finally:
        if cdp:
            cdp.close()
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
        try:
            db.close()
        except Exception:
            pass
        shutil.rmtree(tmp_dir, ignore_errors=True)


def test_mobile_and_desktop_ui_layout_health():
    shots_env = os.environ.get("PARA_AUDIT_SHOTS_DIR", "").strip()
    shots_dir = Path(shots_env) if shots_env else None
    reports = run_ui_audit(save_screenshots_dir=shots_dir)
    failures = [r for r in reports if r["issues"]]
    if failures:
        lines = [f"- {r['screen']} ({r['vw']}x{r['vh']}): " + "; ".join(r["issues"]) for r in failures]
        pytest.fail("發現 UI 排版異常：\n" + "\n".join(lines))


def test_whiteboard_cold_start_ui_zero_errors():
    """真實 Chrome 驗證純白板冷啟動（0 媒體、0 標籤、0 模型）多視口零例外與設定/AI 中心排版健康。"""
    chrome_exe = _find_chrome()
    if not chrome_exe:
        pytest.skip("本機未安裝 Chrome / Edge，略過真實瀏覽器冷啟動測試")

    tmp_dir = Path(tempfile.mkdtemp(prefix="para_wb_ui_"))
    chrome_profile = tmp_dir / "chrome_profile"
    chrome_proc = None
    server = None
    cdp = None
    try:
        media_root = tmp_dir / "library"
        data_dir = tmp_dir / "data"
        media_root.mkdir()
        data_dir.mkdir()
        cfg = ConfigManager(config_path=data_dir / "config.json", data_dir=data_dir)
        cfg.update({"media_root": str(media_root), "tailscale_origin": ""})
        db = Database(data_dir / "para.db")
        app = create_app(config=cfg, db=db, start_workers=False)

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            cdp_port = s.getsockname()[1]

        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
        t = threading.Thread(target=server.run, daemon=True)
        t.start()
        base_url = f"http://127.0.0.1:{port}"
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
                targets = json.loads(raw)
                page = next((x for x in targets if x.get("type") == "page"), None)
                if page and page.get("webSocketDebuggerUrl"):
                    ws_url = page["webSocketDebuggerUrl"]
                    break
            except Exception:
                time.sleep(0.1)
        assert ws_url, "Chrome CDP failed to start"
        cdp = _MiniCDP(ws_url)
        cdp.call("Page.enable")
        cdp.call("Runtime.enable")

        js_errors: list[str] = []

        # 初始化主密碼
        cdp.call("Emulation.setDeviceMetricsOverride", {"width": 390, "height": 844, "deviceScaleFactor": 2, "mobile": True})
        cdp.call("Page.navigate", {"url": base_url})
        time.sleep(0.9)
        cdp.eval_js(
            """
            window.__wbErrors = [];
            window.addEventListener('error', (e) => window.__wbErrors.push(e.message || String(e)));
            window.addEventListener('unhandledrejection', (e) => window.__wbErrors.push(String(e.reason || e)));
            await fetch('/api/auth/setup', {
              method: 'POST',
              headers: {'Content-Type': 'application/json'},
              body: JSON.stringify({password: 'WhiteboardPass123!'})
            });
            """
        )

        for vw, vh in ((360, 800), (1366, 768), (1920, 1080)):
            cdp.call("Emulation.setDeviceMetricsOverride", {"width": vw, "height": vh, "deviceScaleFactor": 1, "mobile": vw < 960})
            cdp.call("Page.navigate", {"url": f"{base_url}/?wb={vw}"})
            time.sleep(0.8)
            cdp.eval_js(
                """
                window.__wbErrors = [];
                window.addEventListener('error', (e) => window.__wbErrors.push(e.message || String(e)));
                window.addEventListener('unhandledrejection', (e) => window.__wbErrors.push(String(e.reason || e)));
                const pw = document.querySelector('input[type="password"]');
                if (pw) {
                  pw.value = 'WhiteboardPass123!';
                  pw.dispatchEvent(new Event('input', { bubbles: true }));
                  pw.closest('form')?.querySelector('button[type="submit"]')?.click();
                }
                """
            )
            time.sleep(1.0)
            # 確認無異常水平溢位
            res = cdp.eval_js(
                """
                return {
                  overflow: document.documentElement.scrollWidth - window.innerWidth,
                  errors: window.__wbErrors || []
                };
                """
            )
            assert res["overflow"] <= 2, f"冷啟動首頁水平溢位 ({vw}x{vh}): {res['overflow']}px"
            js_errors.extend([f"{vw}x{vh}: {e}" for e in res["errors"]])

            # 開啟設定抽屜並展開本機路徑設定（雙端新外殼）
            if vw >= 960:
                cdp.eval_js("document.querySelector('#rail-settings')?.click();")
            else:
                cdp.eval_js("document.querySelector('#bb-more')?.click();")
                time.sleep(0.25)
                cdp.eval_js("document.querySelector('#mm-settings')?.click();")
            time.sleep(0.6)
            cdp.eval_js(
                """
                const det = document.querySelector('#st-local-net-details');
                if (det) det.open = true;
                """
            )
            time.sleep(0.3)
            st_check = cdp.eval_js(
                """
                const body = document.querySelector('#settings-body');
                return {
                  hasLocalForm: Boolean(document.querySelector('#st-local-net-form')),
                  bodyOverflow: body ? (body.scrollWidth - body.clientWidth) : 0,
                  errors: window.__wbErrors || []
                };
                """
            )
            assert st_check["hasLocalForm"], f"本機設定表單未渲染 ({vw}x{vh})"
            assert st_check["bodyOverflow"] <= 4, f"設定抽屜水平溢位 ({vw}x{vh}): {st_check['bodyOverflow']}px"
            js_errors.extend([f"{vw}x{vh} settings: {e}" for e in st_check["errors"]])

            # 開啟 AI 中心確認純圖庫引導訊息
            cdp.eval_js(
                """
                const aiBtn = document.querySelector('#st-open-ai-center');
                if (aiBtn) aiBtn.click();
                """
            )
            time.sleep(0.6)
            ai_check = cdp.eval_js(
                """
                const body = document.querySelector('#aicen-body');
                return {
                  text: body ? body.innerText : '',
                  bodyOverflow: body ? (body.scrollWidth - body.clientWidth) : 0,
                  errors: window.__wbErrors || []
                };
                """
            )
            assert "純圖庫模式" in ai_check["text"], f"AI 中心未顯示純圖庫模式引導 ({vw}x{vh})"
            assert ai_check["bodyOverflow"] <= 4, f"AI 中心水平溢位 ({vw}x{vh}): {ai_check['bodyOverflow']}px"
            js_errors.extend([f"{vw}x{vh} ai-center: {e}" for e in ai_check["errors"]])

        assert not js_errors, "冷啟動期間發生 JS 例外：\n" + "\n".join(js_errors)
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
        try:
            db.close()
        except Exception:
            pass
        shutil.rmtree(tmp_dir, ignore_errors=True)


def test_ai_exit_guard_and_session_persistence():
    """真實 Chrome 驗證：AI 慢速生成中防黑幕誤觸、退出轉背景續跑、重進同窗口完整保留、跨窗口隔離、上鎖清零。"""
    chrome_exe = _find_chrome()
    if not chrome_exe:
        pytest.skip("本機未安裝 Chrome / Edge，略過真實瀏覽器 AI 退出保護測試")

    tmp_dir = Path(tempfile.mkdtemp(prefix="para_ai_guard_"))
    chrome_profile = tmp_dir / "chrome_profile"
    chrome_proc = None
    server = None
    cdp = None

    try:
        media_root = tmp_dir / "media_root"
        data_dir = tmp_dir / "data"
        media_root.mkdir()
        data_dir.mkdir()

        for i, c in enumerate([(50, 90, 150), (150, 70, 90)]):
            (media_root / f"guard_{i}.png").write_bytes(_make_png(c, (360, 480)))

        app_port = _pick_free_port()
        cdp_port = _pick_free_port()

        cfg = ConfigManager(config_path=data_dir / "config.json", data_dir=data_dir)
        cfg.update(
            {
                "media_root": str(media_root),
                "host": "127.0.0.1",
                "port": app_port,
                "allowed_ips": ["127.0.0.1", "::1"],
                "local_self_ips": ["127.0.0.1", "::1"],
                "thumb_preview_mode": "clear",
            }
        )
        db = Database(data_dir / "para.db")
        app = create_app(config=cfg, db=db, start_workers=False)
        app.state.media.sync_library(force=True)
        t_alpha = app.state.media.create_tag("測試標籤甲")
        t_beta = app.state.media.create_tag("測試標籤乙")
        guard_items = app.state.media.query_media()["items"]
        app.state.media.set_item_tags(guard_items[0]["id"], [t_alpha["id"]])

        # 以受控延遲模擬慢速大模型 SSE 串流（不呼叫真實 Ollama）
        def fake_stream_story(
            *,
            messages,
            tag_ids=None,
            length="medium",
            word_limit=None,
            media_id=None,
            image_base64=None,
            include_wd_hints=True,
            system_prompt=None,
            model_override=None,
            engine=None,
            engine_state=None,
            stop_event=None,
        ):
            last_user = str((messages[-1] if messages else {}).get("content") or "")
            if "設計拍賣玩法" in last_user and not (isinstance(engine, dict) and engine.get("enabled")):
                yield {
                    "type": "delta",
                    "text": (
                        "## 1. 互動引擎設定\n"
                        "```para-engine\n"
                        '{"name":"古董拍賣","end_statuses":["DEAL","KICK_OUT"],"vars":['
                        '{"key":"secret_floor","label":"真實底價","type":"number","initial":400,"random_min":300,"random_max":500,"secret":true},'
                        '{"key":"ask_price","label":"目前喊價","type":"number","initial":900,"min":0,"max":9999,"secret":false},'
                        '{"key":"patience","label":"老闆耐心","type":"meter","initial":100,"min":0,"max":100,"secret":false},'
                        '{"key":"status","label":"狀態","type":"text","initial":"NEGOTIATING","secret":false}'
                        "]}\n"
                        "```\n\n"
                        "## 2. 可直接貼上的手寫提示詞\n"
                        "```text\n"
                        "# 角色設定\n你是黑市古董商，絕不可透露 {secret_floor}。\n"
                        "- 喊價：{ask_price} 元\n- 耐心：{patience} / 100\n"
                        "# 思考步驟\nStep 1：沒喊價走規則 0，輸出 {}。\n"
                        "Step 2：喊價低於底價 70% 輸出 \"patience_delta\": -25。\n"
                        "```\n"
                    ),
                }
                yield {"type": "done"}
                return
            if isinstance(engine, dict) and engine.get("enabled"):
                yield {"type": "engine_phase", "phase": "thinking"}
                time.sleep(0.1)
                yield {"type": "thought", "text": "**隱藏推演**：顧客出價低於底價 `70%`，扣耐心 30"}
                next_st = dict(engine_state or {})
                next_st["patience"] = max(0, int(next_st.get("patience", 100)) - 30)
                next_st["current_offer"] = 760
                yield {
                    "type": "state",
                    "state": next_st,
                    "changes": {"patience": {"prev": 100, "next": next_st["patience"], "delta": -30}},
                    "ended": False,
                }
                yield {"type": "delta", "text": "老闆皺眉：這價太低了，最低 760！"}
                yield {"type": "done"}
                return
            yield {"type": "status", "text": "煉丹生成中…"}
            for _ in range(8):
                if stop_event and stop_event.is_set():
                    return
                time.sleep(0.1)
            tag_n = len(tag_ids or [])
            yield {"type": "delta", "text": f"背景續跑完成段落一（已注{tag_n}條）"}
            for _ in range(8):
                if stop_event and stop_event.is_set():
                    return
                time.sleep(0.1)
            yield {"type": "delta", "text": "與段落二"}
            yield {"type": "done"}

        app.state.ai_tagger.stream_story_alchemy = fake_stream_story

        uv_cfg = uvicorn.Config(app, host="127.0.0.1", port=app_port, log_config=None, access_log=False)
        server = uvicorn.Server(uv_cfg)
        threading.Thread(target=server.run, daemon=True).start()

        base_url = f"http://127.0.0.1:{app_port}"
        for _ in range(50):
            try:
                with urllib.request.urlopen(f"{base_url}/api/auth/status", timeout=1) as r:
                    if r.status == 200:
                        break
            except Exception:
                time.sleep(0.1)

        chrome_proc = subprocess.Popen(
            [
                chrome_exe,
                "--headless=new",
                "--disable-gpu",
                "--no-sandbox",
                "--disable-extensions",
                f"--remote-debugging-port={cdp_port}",
                f"--user-data-dir={chrome_profile}",
                "about:blank",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

        ws_url = None
        for _ in range(60):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{cdp_port}/json", timeout=1) as r:
                    tabs = json.loads(r.read().decode("utf-8"))
                    page_tab = next((t for t in tabs if t.get("type") == "page"), None)
                    if page_tab and page_tab.get("webSocketDebuggerUrl"):
                        ws_url = page_tab["webSocketDebuggerUrl"]
                        break
            except Exception:
                time.sleep(0.15)
        assert ws_url, "無法連線至無頭 Chrome CDP"

        cdp = _MiniCDP(ws_url)
        cdp.call("Page.enable")
        cdp.call("Runtime.enable")
        cdp.call("Emulation.setDeviceMetricsOverride", {"width": 393, "height": 851, "deviceScaleFactor": 2, "mobile": True})
        cdp.call("Page.navigate", {"url": base_url})
        time.sleep(0.8)

        # 建立密碼並透過 UI 登入
        cdp.eval_js(
            """
            await fetch('/api/auth/setup', {
              method: 'POST',
              headers: {'Content-Type': 'application/json'},
              body: JSON.stringify({password: 'GuardPass123!'})
            });
            """
        )
        cdp.call("Page.navigate", {"url": f"{base_url}/?guard=1"})
        time.sleep(0.9)
        cdp.eval_js(
            """
            const pw = document.querySelector('input[type="password"]');
            if (pw) {
              pw.value = 'GuardPass123!';
              pw.dispatchEvent(new Event('input', { bubbles: true }));
              pw.closest('form')?.querySelector('button[type="submit"]')?.click();
            }
            """
        )
        time.sleep(0.9)

        # ── A. 主頁頂部「AI 創作」視窗＋大版面微調視窗＋草稿保留＋黑幕防誤觸＋純閃爍退出背景續跑＋淨空 ──
        cdp.eval_js("document.querySelector('#tb-ai-chat-btn').click();")
        time.sleep(0.4)

        # 手機端視窗須貼頂滿版展開、無看圖解析分頁、空白處零廢話、直接選詞條注入
        sheet_box = cdp.eval_js(
            """
            const r = document.querySelector('.ai-chat-sheet')?.getBoundingClientRect();
            return r ? { top: Math.round(r.top), height: Math.round(r.height), vh: window.innerHeight } : null;
            """
        )
        assert sheet_box and sheet_box["top"] <= 2 and sheet_box["height"] >= sheet_box["vh"] - 2, f"手機端 AI 視窗應貼頂全高：{sheet_box}"
        assert cdp.eval_js("return document.querySelector('[data-aic-mode=\"inspect\"]') === null;") is True
        assert (cdp.eval_js("return (document.querySelector('#aic-messages')?.innerText || '').trim();") or "") == ""
        cdp.eval_js("document.querySelector('#aic-toggle-pool')?.click();")
        time.sleep(0.15)
        cdp.eval_js("document.querySelector('[data-toggle-tag]')?.click();")
        time.sleep(0.15)
        assert cdp.eval_js("return document.querySelectorAll('.aic-sel-chip').length;") == 1

        # 點三個圓點開啟大版面模型與前置提示詞微調視窗（驗證僅含工具預設「提示詞高手」、原地覆寫編輯、另存與自動對焦）
        cdp.eval_js("document.querySelector('#aic-tuning-btn')?.click();")
        time.sleep(0.4)
        tune_sys = cdp.eval_js("return document.querySelector('#ait-prompt-ta')?.value || '';")
        assert "繁體中文正文" in tune_sys
        assert "女主角本人當下的三軸狀態" not in tune_sys
        init_chips = cdp.eval_js("return [...document.querySelectorAll('.ait-preset-btn')].map((b) => b.innerText.trim());")
        assert init_chips == ["提示詞高手"]

        # 點「提示詞高手」應立即高亮、載入規格與顯示「內建工具」標籤（不可誤覆寫）
        cdp.eval_js("document.querySelector('[data-use-preset=\"builtin_prompt_master\"]')?.click();")
        time.sleep(0.15)
        pm_ui = cdp.eval_js(
            """
            return {
              status: document.querySelector('#ait-status-pill')?.innerText || '',
              updHidden: Boolean(document.querySelector('#ait-update-preset')?.classList.contains('hidden')),
              hasSpec: (document.querySelector('#ait-prompt-ta')?.value || '').includes('規則 0'),
            };
            """
        )
        assert pm_ui == {"status": "內建工具", "updHidden": True, "hasSpec": True}

        # 建立新預設 → 自動選中並顯示「已儲存」與「儲存更新」按鈕
        cdp.eval_js(
            """
            const nm = document.querySelector('#ait-preset-name');
            const ta = document.querySelector('#ait-prompt-ta');
            nm.value = '我的控制組A';
            nm.dispatchEvent(new Event('input', { bubbles: true }));
            ta.value = '測試控制指令第一版';
            ta.dispatchEvent(new Event('input', { bubbles: true }));
            document.querySelector('#ait-save-preset')?.click();
            """
        )
        time.sleep(0.35)
        st_created = cdp.eval_js(
            """
            return {
              cnt: document.querySelectorAll('.ait-preset-chip').length,
              status: document.querySelector('#ait-status-pill')?.innerText || '',
              updVisible: !document.querySelector('#ait-update-preset')?.classList.contains('hidden'),
              nameVal: document.querySelector('#ait-preset-name')?.value || '',
            };
            """
        )
        assert st_created == {"cnt": 2, "status": "已儲存", "updVisible": True, "nameVal": "我的控制組A"}

        # 直接修改名稱與內容 → 狀態切換為「未儲存」，按「儲存更新」原地覆寫不重複新建
        cdp.eval_js(
            """
            const nm = document.querySelector('#ait-preset-name');
            const ta = document.querySelector('#ait-prompt-ta');
            nm.value = '我的控制組A2';
            nm.dispatchEvent(new Event('input', { bubbles: true }));
            ta.value = '測試控制指令第二版';
            ta.dispatchEvent(new Event('input', { bubbles: true }));
            """
        )
        assert cdp.eval_js("return document.querySelector('#ait-status-pill')?.innerText || '';") == "未儲存"
        cdp.eval_js("document.querySelector('#ait-update-preset')?.click();")
        time.sleep(0.35)
        st_updated = cdp.eval_js(
            """
            return {
              cnt: document.querySelectorAll('.ait-preset-chip').length,
              chipTexts: [...document.querySelectorAll('.ait-preset-btn')].map((b) => b.innerText.trim()),
              status: document.querySelector('#ait-status-pill')?.innerText || '',
            };
            """
        )
        assert st_updated == {"cnt": 2, "chipTexts": ["提示詞高手", "我的控制組A2"], "status": "已儲存"}

        # 套用至本次對話後重新開啟微調視窗，應自動對焦對應預設組方便續編
        cdp.eval_js("document.querySelector('#ait-apply-session')?.click();")
        time.sleep(0.2)
        cdp.eval_js("document.querySelector('#aic-tuning-btn')?.click();")
        time.sleep(0.4)
        st_reopen = cdp.eval_js(
            """
            return {
              activeCnt: document.querySelectorAll('.ait-preset-chip.active').length,
              nameVal: document.querySelector('#ait-preset-name')?.value || '',
              status: document.querySelector('#ait-status-pill')?.innerText || '',
            };
            """
        )
        assert st_reopen == {"activeCnt": 1, "nameVal": "我的控制組A2", "status": "已儲存"}

        # 刪除該測試預設（須經過確認防手滑）並保留內建「提示詞高手」
        cdp.eval_js("document.querySelector('[data-del-preset]')?.click();")
        time.sleep(0.15)
        cdp.eval_js("document.querySelector('#cf-ok')?.click();")
        time.sleep(0.3)
        assert cdp.eval_js("return document.querySelectorAll('.ait-preset-chip').length;") == 1
        cdp.eval_js("document.querySelector('#ait-close')?.click();")
        time.sleep(0.2)

        # 點左下角圖片鈕從圖庫挑圖附掛 → 啟動 40% 透明霧化背景層，移除後還原
        cdp.eval_js("document.querySelector('#aic-pick-media-btn')?.click();")
        time.sleep(0.45)
        cdp.eval_js("document.querySelector('.aic-pick-tile')?.click();")
        time.sleep(0.35)
        assert cdp.eval_js("return Boolean(document.querySelector('.ai-chat-sheet.has-bg-media .aic-bg-media'));") is True
        cdp.eval_js("document.querySelector('#aic-attach-remove')?.click();")
        time.sleep(0.15)
        assert cdp.eval_js("return !document.querySelector('.ai-chat-sheet')?.classList.contains('has-bg-media');") is True

        cdp.eval_js(
            """
            const inp = document.querySelector('#aic-input');
            inp.value = '測試草稿保留內容';
            inp.dispatchEvent(new Event('input', { bubbles: true }));
            """
        )
        cdp.eval_js("document.querySelector('[data-close-modal]').click();")
        time.sleep(0.25)

        # 退出後頂部 AI 鈕應出現保留小點
        assert cdp.eval_js("return Boolean(document.querySelector('#tb-ai-chat-btn .ai-btn-dot'));") is True

        # 重進同一個窗口，草稿與已選詞條須完整保留
        cdp.eval_js("document.querySelector('#tb-ai-chat-btn').click();")
        time.sleep(0.35)
        assert cdp.eval_js("return document.querySelector('#aic-input')?.value || '';") == "測試草稿保留內容"
        assert cdp.eval_js("return document.querySelectorAll('.aic-sel-chip').length;") == 1

        # 送出啟動慢速串流：頂部顯示純閃爍點（無文字狀態）
        cdp.eval_js("document.querySelector('#aic-send-btn').click();")
        time.sleep(0.35)
        assert cdp.eval_js("return !document.querySelector('#aic-pulse-dot')?.classList.contains('hidden');") is True

        # 模擬手滑點外部黑幕 -> 必須攔截不關閉
        cdp.eval_js(
            """
            const mr = document.querySelector('#modal-root');
            mr.dispatchEvent(new MouseEvent('click', { bubbles: true }));
            """
        )
        time.sleep(0.2)
        assert cdp.eval_js("return Boolean(document.querySelector('.ai-chat-sheet'));") is True, "生成中點外部黑幕不應關閉視窗"

        # 點右上角 X 主動退出 -> 視窗關閉但背景續跑（AI 鈕點脈動）
        cdp.eval_js("document.querySelector('[data-close-modal]').click();")
        time.sleep(0.25)
        assert cdp.eval_js("return !document.querySelector('.ai-chat-sheet');") is True
        assert cdp.eval_js("return Boolean(document.querySelector('#tb-ai-chat-btn .ai-btn-dot.is-streaming'));") is True

        # 等待背景串流跑完，重進同窗口確認完整回覆（含注入詞條數）都在，且不含去味精修鈕
        time.sleep(2.4)
        cdp.eval_js("document.querySelector('#tb-ai-chat-btn').click();")
        time.sleep(0.35)
        chat_text = cdp.eval_js("return document.querySelector('#aic-messages')?.innerText || '';")
        assert "測試草稿保留內容" in chat_text
        assert "背景續跑完成段落一（已注1條）與段落二" in chat_text
        assert cdp.eval_js("return document.querySelector('[data-aic-polish]') === null;") is True
        cdp.eval_js("document.querySelector('[data-close-modal]').click();")
        time.sleep(0.2)

        # ── B. 「看圖文字擴寫」退出保護 + 同圖保留 + 換圖隔離＋背景橫幅 ──
        cdp.eval_js("document.querySelector('#all-media-btn')?.click() || document.querySelector('#bb-all')?.click();")
        time.sleep(0.6)
        cdp.eval_js("document.querySelector('.media-tile').click();")
        time.sleep(0.45)

        # ── B. 檢視器點「AI 創作」直接關閉燈箱並帶入主頁 AI 創作（含看點備註列）──
        cdp.eval_js("document.querySelector('#vw-expand-btn').click();")
        time.sleep(0.45)
        assert cdp.eval_js("return document.querySelector('#viewer-root')?.classList.contains('hidden');") is True
        assert cdp.eval_js("return Boolean(document.querySelector('.ai-chat-sheet.has-bg-media .aic-bg-media'));") is True
        assert cdp.eval_js("return Boolean(document.querySelector('#aic-media-note-inp'));") is True
        cdp.eval_js("document.querySelector('[data-close-modal]').click();")
        time.sleep(0.25)

        # ── C. 電腦本機端放寬驗證：切分頁／pagehide 不自動上鎖；僅手動點上鎖才會鎖並清零 AI 會話 ──
        cdp.eval_js("document.querySelector('#tb-back').click();")
        time.sleep(0.35)

        # 模擬電腦端觸發 pagehide / visibilitychange，不應自動上鎖也不應清空 AI 對話
        cdp.eval_js("window.dispatchEvent(new Event('pagehide'));")
        time.sleep(0.25)
        assert cdp.eval_js("return !document.querySelector('input[type=\"password\"]');") is True, "電腦端 pagehide 不應自動上鎖"
        cdp.eval_js("document.querySelector('#tb-ai-chat-btn').click();")
        time.sleep(0.25)
        still_kept = cdp.eval_js("return document.querySelector('#aic-messages')?.innerText || '';")
        assert "背景續跑完成段落一（已注1條）與段落二" in still_kept
        assert cdp.eval_js("return document.querySelector('#aic-random-tags') === null;") is True
        assert cdp.eval_js("return document.querySelector('[data-edit-fs-msg]') === null;") is True

        # 點「清空」按鈕應立即清零全部上下文並恢復極簡留白（同時保留已選詞條）
        cdp.eval_js("document.querySelector('#aic-clear-btn').click();")
        time.sleep(0.25)
        after_manual_clear = (cdp.eval_js("return document.querySelector('#aic-messages')?.innerText || '';") or "").strip()
        assert after_manual_clear == ""
        assert cdp.eval_js("return document.querySelectorAll('.aic-sel-chip').length;") == 1
        cdp.eval_js("document.querySelector('[data-close-modal]').click();")
        time.sleep(0.2)

        # 重新產出一段內容後按「上鎖」-> 上鎖畫面清空 DOM 遮蔽隱私，解鎖後保留 AI 產出
        cdp.eval_js("document.querySelector('#tb-ai-chat-btn').click();")
        time.sleep(0.3)
        cdp.eval_js("document.querySelector('#aic-send-btn').click();")
        time.sleep(2.4)
        assert "背景續跑完成段落一（已注1條）與段落二" in (cdp.eval_js("return document.querySelector('#aic-messages')?.innerText || '';") or "")
        cdp.eval_js("document.querySelector('[data-close-modal]')?.click();")
        time.sleep(0.2)

        cdp.eval_js("document.querySelector('#tb-lock-btn').click();")
        time.sleep(0.8)
        locked_state = cdp.eval_js(
            """
            return {
              hasPw: Boolean(document.querySelector('input[type="password"]')),
              appHidden: Boolean(document.querySelector('#app-root')?.classList.contains('hidden')),
              contentEmpty: (document.querySelector('#content')?.innerHTML || '').trim() === '',
            };
            """
        )
        assert locked_state == {"hasPw": True, "appHidden": True, "contentEmpty": True}
        cdp.eval_js(
            """
            const pw = document.querySelector('input[type="password"]');
            pw.value = 'GuardPass123!';
            pw.dispatchEvent(new Event('input', { bubbles: true }));
            pw.closest('form')?.querySelector('button[type="submit"]')?.click();
            """
        )
        time.sleep(0.9)
        cdp.eval_js("document.querySelector('#tb-ai-chat-btn').click();")
        time.sleep(0.35)
        after_unlock_chat = cdp.eval_js("return document.querySelector('#aic-messages')?.innerText || '';")
        assert "背景續跑完成段落一（已注1條）與段落二" in after_unlock_chat, "上鎖重登後應保留 AI 產出，僅由使用者手動點清空清除"

        # 手動點清空後直接重整頁面並重開 AI 視窗，舊對話最後一段輸出絕不可復活
        cdp.eval_js("document.querySelector('#aic-clear-btn')?.click();")
        time.sleep(0.35)
        cdp.call("Page.reload", {"ignoreCache": True})
        time.sleep(1.1)
        cdp.eval_js("document.querySelector('#tb-ai-chat-btn')?.click();")
        time.sleep(0.4)
        after_reload_clear = (cdp.eval_js("return document.querySelector('#aic-messages')?.innerText || '';") or "").strip()
        assert after_reload_clear == "", f"清空上下文重開後不應殘留舊輸出，卻出現：{after_reload_clear!r}"

        # ── D. 互動引擎（獨立教學彈窗＋Markdown＋拍賣示範＋公開狀態條＋摺疊小抄＋頂端重開一局） ──
        cdp.eval_js("document.querySelector('#aic-tuning-btn')?.click();")
        time.sleep(0.35)
        cdp.eval_js("document.querySelector('#ait-eng-guide-btn')?.click();")
        time.sleep(0.2)
        guide_chk = cdp.eval_js(
            """
            const md = document.querySelector('#ait-guide-md');
            const txt = md?.innerText || '';
            return {
              hasOverlay: Boolean(document.querySelector('#ait-guide-overlay')),
              hasHeading: Boolean(md?.querySelector('.md-h1')),
              hasTable: Boolean(md?.querySelector('.md-table')),
              hasQuote: Boolean(md?.querySelector('.md-quote')),
              copyBtns: md ? md.querySelectorAll('.md-code-copy').length : 0,
              hasRuleZero: txt.includes('規則 0') && txt.includes('開場問價'),
            };
            """
        )
        assert guide_chk["hasOverlay"] is True
        assert guide_chk["hasHeading"] is True
        assert guide_chk["hasTable"] is True
        assert guide_chk["hasQuote"] is True
        assert guide_chk["copyBtns"] >= 3
        assert guide_chk["hasRuleZero"] is True

        cdp.eval_js("document.querySelector('#ait-guide-load-demo')?.click();")
        time.sleep(0.25)
        assert cdp.eval_js("return document.querySelector('#ait-guide-overlay') === null;") is True
        eng_ui = cdp.eval_js(
            """
            return {
              varChips: document.querySelectorAll('.ait-var-chip').length,
              hasPreview: (document.querySelector('#ait-eng-preview-pre')?.textContent || '').includes('<thought>'),
              demoHasRuleZero: (document.querySelector('#ait-prompt-ta')?.value || '').includes('開場問價'),
            };
            """
        )
        assert eng_ui["varChips"] >= 5 and eng_ui["hasPreview"] is True and eng_ui["demoHasRuleZero"] is True
        cdp.eval_js("document.querySelector('#ait-apply-session')?.click();")
        time.sleep(0.25)

        # 驗證頂端重開按鈕可見、新對話/清空按鈕已移至左側遠離「⋮」且公開狀態條隱藏絕密底價
        bar_before = cdp.eval_js(
            """
            const restartBtn = document.querySelector('#aic-restart-game-btn');
            const clearBtn = document.querySelector('#aic-clear-btn');
            const tuningBtn = document.querySelector('#aic-tuning-btn');
            const barTxt = document.querySelector('#aic-engine-bar')?.innerText || '';
            return {
              restartVisible: Boolean(restartBtn && !restartBtn.classList.contains('hidden')),
              clearInLeftRow: Boolean(clearBtn && clearBtn.closest('.ai-chat-title-row')),
              awayFromTuning: Boolean(clearBtn && tuningBtn && !clearBtn.nextElementSibling?.isSameNode?.(tuningBtn) && clearBtn.nextElementSibling !== tuningBtn),
              hasPublicOffer: barTxt.includes('目前報價') && barTxt.includes('老闆耐心'),
              hidesSecret: !barTxt.includes('真實底價'),
            };
            """
        )
        assert bar_before == {"restartVisible": True, "clearInLeftRow": True, "awayFromTuning": True, "hasPublicOffer": True, "hidesSecret": True}

        # 送出講價訊息 → 只顯示純淨台詞、狀態條扣耐心 -30、小抄預設摺疊點開可見
        cdp.eval_js(
            """
            const inp = document.querySelector('#aic-input');
            inp.value = '我出 200 元';
            inp.dispatchEvent(new Event('input', { bubbles: true }));
            document.querySelector('#aic-send-btn')?.click();
            """
        )
        time.sleep(0.6)
        turn_state = cdp.eval_js(
            """
            const msgTxt = document.querySelector('#aic-messages')?.innerText || '';
            const barTxt = document.querySelector('#aic-engine-bar')?.innerText || '';
            return {
              hasReply: msgTxt.includes('老闆皺眉：這價太低了，最低 760！'),
              thoughtInitiallyHidden: document.querySelector('.aic-thought-box') === null,
              hasThoughtBtn: Boolean(document.querySelector('[data-toggle-thought]')),
              patienceUpdated: barTxt.includes('70/100') && barTxt.includes('-30'),
            };
            """
        )
        assert turn_state == {"hasReply": True, "thoughtInitiallyHidden": True, "hasThoughtBtn": True, "patienceUpdated": True}

        # 點開「小抄」可檢視 Markdown 渲染的隱藏推演；點頂端「重開一局」清空對話並重設耐心回 100/100
        cdp.eval_js("document.querySelector('[data-toggle-thought]')?.click();")
        time.sleep(0.15)
        thought_md = cdp.eval_js(
            """
            const box = document.querySelector('.aic-thought-box');
            return {
              hasText: (box?.innerText || '').includes('隱藏推演'),
              hasStrong: Boolean(box?.querySelector('strong')),
              hasCode: Boolean(box?.querySelector('code.ai-inline-code')),
            };
            """
        )
        assert thought_md == {"hasText": True, "hasStrong": True, "hasCode": True}
        cdp.eval_js("document.querySelector('#aic-restart-game-btn')?.click();")
        time.sleep(0.3)
        after_restart = cdp.eval_js(
            """
            return {
              msgEmpty: (document.querySelector('#aic-messages')?.innerText || '').trim() === '',
              patienceReset: (document.querySelector('#aic-engine-bar')?.innerText || '').includes('100/100'),
            };
            """
        )
        assert after_restart == {"msgEmpty": True, "patienceReset": True}

        # ── D2. 純代碼變數掃描（編輯器自動偵測）＋「提示詞高手」回覆三層解析一鍵匯入 ──
        parser_unit = cdp.eval_js(
            """
            const mod = await import('/js/features/ai_engine/engine_parser.js');
            // 1) 普通對話絕不誤觸匯入
            const plain = mod.parseEngineImportFromMessage('老闆笑著說：今天古董懷錶只賣 800 元，要不要看看？');
            // 2) Layer 2：無 JSON、純 Markdown 變數表降級解析
            const mdTableReply = [
              '## 1. 變數黑板設定表',
              '| 鍵名 | 顯示名 | 型別 | 初始值 (start_value) | 上下限 / 隨機起迄 | 絕密 (secret) | 用途 |',
              '| :--- | :--- | :--- | :--- | :--- | :--- | :--- |',
              '| `trust` | 信任度 | meter | 60 | 0~100 | 否 | 好感量表 |',
              '| `true_id` | 真實底細 | number | 450 | 隨機 300~600 | 是 | 絕密數值 |',
              '| `status` | 狀態 | text | ACTIVE | - | 否 | 流程 |',
              '結束狀態詞：CONFESSED, ESCAPED',
              '## 2. 可直接貼上的手寫提示詞',
              '```text',
              '# 角色設定',
              '你是審訊官，檢查 {trust} 與 {true_id}，命中結束輸出 "status": "CONFESSED"。',
              '```',
            ].join('\\n');
            const tblParsed = mod.parseEngineImportFromMessage(mdTableReply);
            // 3) Layer 3：純手寫提示詞區塊自動掃描
            const scanOnlyReply = [
              '```text',
              '# 角色設定',
              '- 警戒值：{alert} / 100',
              '- 暗號金庫：{vault_pin}（絕密，不可透露，隨機 100~999）',
              '0. 規則 0：閒聊不變。',
              '1. 失敗時輸出 "alert_delta": 25，滿額輸出 "status": "CAUGHT"。',
              '```',
            ].join('\\n');
            const scanParsed = mod.parseEngineImportFromMessage(scanOnlyReply);
            return {
              plainNull: plain === null,
              tblSource: tblParsed?.source,
              tblKeys: tblParsed?.engine?.vars?.map((v) => `${v.key}:${v.type}:${v.secret ? 'S' : 'P'}:${v.random_min ?? ''}-${v.random_max ?? ''}`),
              tblEnds: tblParsed?.engine?.end_statuses,
              scanSource: scanParsed?.source,
              scanKeys: scanParsed?.engine?.vars?.map((v) => `${v.key}:${v.type}:${v.label}:${v.secret ? 'S' : 'P'}:${v.random_min ?? ''}-${v.random_max ?? ''}`),
              scanEnds: scanParsed?.engine?.end_statuses,
            };
            """
        )
        assert parser_unit["plainNull"] is True
        assert parser_unit["tblSource"] == "table"
        assert parser_unit["tblKeys"] == ["trust:meter:P:-", "true_id:number:S:300-600", "status:text:P:-"]
        assert parser_unit["tblEnds"] == ["CONFESSED", "ESCAPED"]
        assert parser_unit["scanSource"] == "scan"
        assert "alert:meter:警戒值:P:-" in parser_unit["scanKeys"]
        assert "vault_pin:number:暗號金庫:S:100-999" in parser_unit["scanKeys"]
        assert "CAUGHT" in parser_unit["scanEnds"]

        # 編輯器功能 1：先關閉引擎並貼入含 {變數} 提示詞 → 自動浮出快捷補齊鈕 → 一鍵開啟並補齊變數
        cdp.eval_js("document.querySelector('#aic-tuning-btn')?.click();")
        time.sleep(0.35)
        cdp.eval_js(
            """
            const chk = document.querySelector('#ait-eng-enabled');
            if (chk && chk.checked) chk.click();
            const ta = document.querySelector('#ait-prompt-ta');
            ta.value = '# 規則\\n- 信任度：{trust} / 100\\n- 暗碼：{secret_code}（絕密，不可透露）\\n扣分輸出 "trust_delta": -10，失敗輸出 "status": "CAUGHT"';
            ta.dispatchEvent(new Event('input', { bubbles: true }));
            """
        )
        time.sleep(0.15)
        quick_vis = cdp.eval_js("return !document.querySelector('#ait-eng-quick-detect')?.classList.contains('hidden');")
        assert quick_vis is True
        cdp.eval_js("document.querySelector('#ait-eng-quick-detect')?.click();")
        time.sleep(0.2)
        detected_ui = cdp.eval_js(
            """
            const keys = [...document.querySelectorAll('.ait-var-card [data-vf="key"]')].map((i) => i.value);
            return {
              enabled: Boolean(document.querySelector('#ait-eng-enabled')?.checked),
              keys,
            };
            """
        )
        assert detected_ui["enabled"] is True
        assert "trust" in detected_ui["keys"] and "secret_code" in detected_ui["keys"] and "status" in detected_ui["keys"]

        # 關閉引擎並套用以模擬先使用「提示詞高手」對話，收到回覆後點擊「匯入互動設定」一鍵套用
        cdp.eval_js("document.querySelector('#ait-eng-enabled')?.click();")
        time.sleep(0.15)
        cdp.eval_js("document.querySelector('#ait-apply-session')?.click();")
        time.sleep(0.2)
        cdp.eval_js(
            """
            const inp = document.querySelector('#aic-input');
            inp.value = '請幫我設計拍賣玩法';
            inp.dispatchEvent(new Event('input', { bubbles: true }));
            document.querySelector('#aic-send-btn')?.click();
            """
        )
        time.sleep(0.55)
        assert cdp.eval_js("return Boolean(document.querySelector('[data-import-engine]'));") is True
        cdp.eval_js("document.querySelector('[data-import-engine]')?.click();")
        time.sleep(0.4)
        imp_modal = cdp.eval_js(
            """
            return {
              hasBanner: Boolean(document.querySelector('#ait-import-banner')),
              presetName: document.querySelector('#ait-preset-name')?.value || '',
              enabled: Boolean(document.querySelector('#ait-eng-enabled')?.checked),
              varKeys: [...document.querySelectorAll('.ait-var-card [data-vf="key"]')].map((i) => i.value),
              promptHasRole: (document.querySelector('#ait-prompt-ta')?.value || '').includes('黑市古董商'),
            };
            """
        )
        assert imp_modal == {
            "hasBanner": True,
            "presetName": "古董拍賣",
            "enabled": True,
            "varKeys": ["secret_floor", "ask_price", "patience", "status"],
            "promptHasRole": True,
        }
        cdp.eval_js("document.querySelector('#ait-apply-session')?.click();")
        time.sleep(0.25)
        bar_after_imp = cdp.eval_js("return document.querySelector('#aic-engine-bar')?.innerText || '';")
        assert "目前喊價" in bar_after_imp and "老闆耐心" in bar_after_imp and "真實底價" not in bar_after_imp

        # ── E. WD 離線繁中詞典（懶載入查表、中英雙搜、中文反查全詞表產出精準英文鍵） ──
        wd_i18n_chk = cdp.eval_js(
            """
            const i18n = await import('/js/features/wd_stats/wd_i18n.js');
            await i18n.ensureWdDictLoaded();
            const zhBlueSky = i18n.lookupWdZh('blue sky');
            const zhRating = i18n.lookupWdZh('rating:general');
            const zhChar = i18n.lookupWdZh('char:hatsune miku');
            const matchZh = i18n.matchWdTagQuery('blue sky', '藍天');
            const matchEn = i18n.matchWdTagQuery('blue sky', 'blue');
            const cands = i18n.searchWdDictCandidates('初音未來', { limit: 4 });
            const candsStock = i18n.searchWdDictCandidates('藍天', { limit: 4 });
            return {
              zhBlueSky,
              zhRating,
              zhChar,
              matchZh,
              matchEn,
              hasCharKey: cands.some((c) => c.tag === 'char:hatsune miku'),
              hasBlueSkyKey: candsStock.some((c) => c.tag === 'blue sky'),
            };
            """
        )
        assert wd_i18n_chk == {
            "zhBlueSky": "藍天",
            "zhRating": "全齡",
            "zhChar": "初音未來",
            "matchZh": True,
            "matchEn": True,
            "hasCharKey": True,
            "hasBlueSkyKey": True,
        }

        # 驗證漏掉分頁提供單張移除 × 與「移除全部漏掉」按鈕且事件正確派發
        missed_ui_chk = cdp.eval_js(
            """
            const prevMod = await import('/js/features/wd_stats/wd_rule_preview.js');
            const host = document.createElement('div');
            const removedOne = [];
            const removedAll = [];
            prevMod.renderWdPreviewBox({
              box: host,
              curTagName: '藍天',
              rule: { must: ['blue sky'], any: [], not: [], min_score: 0.35, enabled: true },
              previewData: {
                in_tag_total: 4,
                in_tag_matched: 2,
                in_tag_recall: 0.5,
                new_match_count: 0,
                new_match_samples: [],
                missed_samples: [
                  { media_id: 'm_err_1', thumb_url: '/api/media/m_err_1/thumb' },
                  { media_id: 'm_err_2', thumb_url: '/api/media/m_err_2/thumb' },
                ],
                missed_media_ids: ['m_err_1', 'm_err_2', 'm_err_3'],
                exclude_hints: [],
              },
              previewTab: 'missed',
              onChangeTab: () => {},
              onQuickNot: () => {},
              onInspectMedia: () => {},
              onRemoveMissed: (mid) => removedOne.push(mid),
              onRemoveAllMissed: (ids) => removedAll.push(...ids),
            });
            host.querySelector('[data-wd-rm-missed="m_err_1"]')?.click();
            host.querySelector('[data-wd-rm-all-missed]')?.click();
            return {
              rmBtnCount: host.querySelectorAll('[data-wd-rm-missed]').length,
              allBtnText: host.querySelector('[data-wd-rm-all-missed]')?.innerText || '',
              removedOne,
              removedAll,
            };
            """
        )
        assert missed_ui_chk == {
            "rmBtnCount": 2,
            "allBtnText": "移除全部漏掉 (3)",
            "removedOne": ["m_err_1"],
            "removedAll": ["m_err_1", "m_err_2", "m_err_3"],
        }

        # 驗證特徵清單每列皆具一鍵屏蔽 ⊘、本標結果優先於全詞表匹配、且搜尋落日詞條時不跳無效手動詞條
        feat_noise_chk = cdp.eval_js(
            """
            const prevMod = await import('/js/features/wd_stats/wd_rule_preview.js');
            const host = document.createElement('div');
            const ignored = [];
            prevMod.renderWdFeatureList({
              listEl: host,
              curStatus: { scanned_images: 10 },
              statsData: {
                tag_scanned_images: 10,
                out_scanned_images: 10,
                features: [
                  { tag: 'sunset', in_count: 2, in_total: 10, in_rate: 0.2, out_count: 0, out_total: 10, out_rate: 0, diff: 0.2, avg_score: 0.66 },
                  { tag: 'white gloves', in_count: 3, in_total: 10, in_rate: 0.3, out_count: 2, out_total: 10, out_rate: 0.2, diff: 0.1, avg_score: 0.7 },
                ],
              },
              rule: { must: [], any: [], not: [], min_score: 0.35, enabled: true },
              noiseFilter: { hide_characters: false, hide_ratings: false, hide_censor: false, hide_background: false, hide_hair: false, hide_eyes: false, hide_people: false, ignored_tags: [] },
              searchQuery: '落日',
              sortMode: 'diff',
              onlySelected: false,
              onSetRole: () => {},
              onIgnoreTag: (t) => ignored.push(t),
            });
            host.querySelector('[data-wd-ignore="sunset"]')?.click();
            const firstChildCls = host.firstElementChild?.className || '';
            const rawManual = host.querySelector('.wd-manual-add:not(.is-dict)');
            return {
              firstIsFeatRow: firstChildCls.includes('wd-feat-row'),
              hasBogusManualRaw: rawManual !== null,
              ignored,
            };
            """
        )
        assert feat_noise_chk == {
            "firstIsFeatRow": True,
            "hasBogusManualRaw": False,
            "ignored": ["sunset"],
        }

        # ── F. 標籤邏輯門 v2 完整互動＋桌機/360px 窄手機排版稽核 ──
        cdp.call(
            "Emulation.setDeviceMetricsOverride",
            {"width": 1280, "height": 800, "deviceScaleFactor": 1, "mobile": False},
        )
        time.sleep(0.15)
        cdp.eval_js(
            """
            const lgMod = await import('/js/features/logic_rules_sheet.js');
            await lgMod.openLogicRulesSheet({ useSubmodal: false });
            """
        )
        time.sleep(0.35)
        audit_lg_desk = _audit_screen(
            cdp,
            "logic_rules_v2_desktop_1280",
            root_selector=".sheet.lg-sheet",
            require_selector="#lg-create-form",
        )
        assert audit_lg_desk["issues"] == [], f"邏輯門 v2 桌機排版異常：{audit_lg_desk['issues']}"

        # 驗證邏輯門單一視窗上下頂滿，且逐字搜尋 WD/Para 詞條時視窗、輸入框與下方試算區完全零跳動
        lg_stable = cdp.eval_js(
            """
            const bad = [];
            const sh = document.querySelector('.sheet.lg-sheet');
            document.querySelector('[data-lg-pmode="wd"]')?.click();
            const inp = document.querySelector('#lg-picker-input');
            const pv = document.querySelector('#lg-draft-preview');
            if (!sh || !inp || !pv) return ['missing_lg_elements'];
            const sr0 = sh.getBoundingClientRect();
            const ir0 = inp.getBoundingClientRect();
            const pr0 = pv.getBoundingClientRect();
            if (sr0.top > 2 || sr0.height < window.innerHeight - 2) {
              bad.push(`lg_sheet_not_full_height top=${Math.round(sr0.top)} h=${Math.round(sr0.height)} vh=${window.innerHeight}`);
            }
            for (const kw of ['藍', '藍天', 'zzz_no_match', '']) {
              inp.value = kw;
              inp.dispatchEvent(new Event('input', { bubbles: true }));
              const sr = sh.getBoundingClientRect();
              const ir = inp.getBoundingClientRect();
              const pr = pv.getBoundingClientRect();
              if (Math.abs(sr.height - sr0.height) > 1 || Math.abs(ir.top - ir0.top) > 1 || Math.abs(pr.top - pr0.top) > 1) {
                bad.push(`lg_sheet_jumped kw=${kw} dh=${Math.round(sr.height - sr0.height)} dInp=${Math.round(ir.top - ir0.top)} dPv=${Math.round(pr.top - pr0.top)}`);
              }
            }
            document.querySelector('[data-lg-pmode="para"]')?.click();
            return bad;
            """
        )
        assert lg_stable == [], f"邏輯門搜尋視窗發生跳動：{lg_stable}"
        shots_env = os.environ.get("PARA_AUDIT_SHOTS_DIR", "").strip()
        if shots_env:
            shots_path = Path(shots_env)
            shots_path.mkdir(parents=True, exist_ok=True)
            cdp.screenshot(shots_path / "desktop_1280_logic_rules.png")

        # 切換到 360px 窄手機視口確認雙模選取器與所有按鈕不溢位不折行
        cdp.call(
            "Emulation.setDeviceMetricsOverride",
            {"width": 360, "height": 800, "deviceScaleFactor": 2, "mobile": True},
        )
        time.sleep(0.2)
        audit_lg_mob = _audit_screen(
            cdp,
            "logic_rules_v2_mobile_360",
            root_selector=".sheet.lg-sheet",
            require_selector="#lg-picker-input",
        )
        assert audit_lg_mob["issues"] == [], f"邏輯門 v2 窄手機排版異常：{audit_lg_mob['issues']}"

        # 切回桌機測試：選 Para 必備＋目標、切 Camie/WD 搜中文加任一、驗證門檻浮現、提交新增並原地編輯＋單條試算
        cdp.call(
            "Emulation.setDeviceMetricsOverride",
            {"width": 1280, "height": 800, "deviceScaleFactor": 1, "mobile": False},
        )
        time.sleep(0.15)
        lg_flow = cdp.eval_js(
            """
            const rows = [...document.querySelectorAll('.lg-pick-row')];
            const firstMust = rows[0]?.querySelector('[data-lg-p-act="must"]');
            const secondTgt = rows[1]?.querySelector('[data-lg-p-act="target"]');
            firstMust?.click();
            secondTgt?.click();

            // 切到 Camie/WD 詞條分頁搜「藍天」加入任一（等候離線繁中詞表非同步載入完成）
            document.querySelector('[data-lg-pmode="wd"]')?.click();
            const inp = document.querySelector('#lg-picker-input');
            inp.value = '藍天';
            inp.dispatchEvent(new Event('input', { bubbles: true }));
            let wdAnyBtn = null;
            for (let i = 0; i < 40; i++) {
              wdAnyBtn = document.querySelector('[data-lg-w-act="any"]');
              if (wdAnyBtn) break;
              await new Promise((r) => setTimeout(r, 50));
            }
            wdAnyBtn?.click();

            const nameInp = document.querySelector('#lg-rule-name');
            nameInp.value = 'UI測試複合規則';
            nameInp.dispatchEvent(new Event('input', { bubbles: true }));

            const hasThr = document.querySelectorAll('[data-lg-wd-thr]').length === 5;
            const chipCount = document.querySelectorAll('#lg-slots-wrap .lg-chip').length;

            // 提交新增規則
            document.querySelector('#lg-create-form')?.requestSubmit();
            await new Promise((r) => setTimeout(r, 350));
            const createdCount = document.querySelectorAll('#lg-rules-list .lg-rule-row').length;

            // 點「編輯」確認原地編輯模式啟動並可存檔改名
            document.querySelector('[data-lg-edit]')?.click();
            await new Promise((r) => setTimeout(r, 150));
            const editBannerVisible = !document.querySelector('#lg-edit-banner')?.classList.contains('hidden');
            const submitTxt = document.querySelector('#lg-submit-label')?.textContent || '';
            const nameInp2 = document.querySelector('#lg-rule-name');
            nameInp2.value = 'UI測試複合規則_已修改';
            nameInp2.dispatchEvent(new Event('input', { bubbles: true }));
            document.querySelector('#lg-create-form')?.requestSubmit();
            await new Promise((r) => setTimeout(r, 350));
            const updatedName = document.querySelector('#lg-rules-list .lg-rule-name')?.textContent || '';

            // 點「試算」確認單條試算預覽區成功渲染
            document.querySelector('[data-lg-test-one]')?.click();
            await new Promise((r) => setTimeout(r, 350));
            const singlePvVisible = Boolean(document.querySelector('#lg-batch-preview .lg-pv-box'));

            return {
              hasThr,
              chipCount,
              createdCount,
              editBannerVisible,
              submitTxt,
              updatedName,
              singlePvVisible,
            };
            """
        )
        assert lg_flow == {
            "hasThr": True,
            "chipCount": 3,
            "createdCount": 1,
            "editBannerVisible": True,
            "submitTxt": "儲存修改",
            "updatedName": "UI測試複合規則_已修改",
            "singlePvVisible": True,
        }

        # ── G. 重複檔案查重面板 1280px 桌機與 360px 窄手機排版＋互動 ──
        dup_bytes = _make_png((210, 90, 60), (240, 240))
        (media_root / "dup_orig.png").write_bytes(dup_bytes)
        (media_root / "dup_orig_1.png").write_bytes(dup_bytes)
        app.state.media.sync_library(force=True)

        cdp.eval_js(
            """
            const dupMod = await import('/js/features/duplicates_sheet.js');
            await dupMod.openDuplicatesSubmodal({ useSubmodal: false });
            """
        )
        time.sleep(0.35)
        audit_dup_desk = _audit_screen(
            cdp,
            "duplicates_desktop_1280",
            root_selector=".sheet.dup-sheet",
            require_selector="#dup-delete-selected",
        )
        assert audit_dup_desk["issues"] == [], f"查重面板桌機排版異常：{audit_dup_desk['issues']}"

        cdp.call(
            "Emulation.setDeviceMetricsOverride",
            {"width": 360, "height": 800, "deviceScaleFactor": 2, "mobile": True},
        )
        time.sleep(0.2)
        audit_dup_mob = _audit_screen(
            cdp,
            "duplicates_mobile_360",
            root_selector=".sheet.dup-sheet",
            require_selector=".dup-group-card",
        )
        assert audit_dup_mob["issues"] == [], f"查重面板窄手機排版異常：{audit_dup_mob['issues']}"

        dup_ui = cdp.eval_js(
            """
            const groups = document.querySelectorAll('.dup-group-card').length;
            const copyBadges = document.querySelectorAll('.dup-copy-badge').length;
            const delBtnText = document.querySelector('#dup-delete-selected')?.innerText || '';
            return { groups, copyBadges, delBtnText };
            """
        )
        assert dup_ui["groups"] == 1
        assert dup_ui["copyBadges"] == 1
        assert "1 項" in dup_ui["delBtnText"]
    finally:
        if cdp:
            cdp.close()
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
        try:
            db.close()
        except Exception:
            pass
        shutil.rmtree(tmp_dir, ignore_errors=True)
