"""真實 Chrome 無頭瀏覽器多視口 UI 排版自動化稽核測試。

安全原則：
- 全程僅使用隔離的 tmp_path 暫存目錄與記憶體合成純色假圖，絕不觸碰任何真實媒體庫。
- 在 手機緊湊(360x800)、標準(390x844)、寬(412x915)與桌機(1280x800) 視口下，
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
          const hitDesc = (hit.id || (typeof hit.className === 'string' ? hit.className : hit.tagName) || '').toString().slice(0, 40);
          issues.push(`btn_occluded: ${{label}} hit=${{hitDesc}}`);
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
            "過膝黑絲與百褶裙超長複合分類名稱測試",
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
                {"width": vw, "height": vh, "deviceScaleFactor": 2 if vw < 1024 else 1, "mobile": vw < 960},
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
            # 模擬 Android 系統字體縮放（模擬手機系統較大字體）
            cdp.eval_js(f"document.documentElement.style.fontSize = '{int(round(15 * font_scale))}px';")
            time.sleep(0.25)

            # 1. 首頁（驗證集合與標籤共用格位、左手側選單按鈕、AI/新增換位、獨立 AI 中心入口）
            rep_home = _audit_screen(cdp, f"{vp_name}:home", require_selector="#all-media-btn")
            home_checks = cdp.eval_js(
                """
                const bad = [];
                if (!document.querySelector('#bb-ai-chat-btn')) bad.push('missing_home_bottom_ai_btn');
                if (!document.querySelector('#tb-add-btn')) bad.push('missing_home_top_add_btn');
                if (!document.querySelector('#tb-ai-center-btn')) bad.push('missing_home_ai_center_btn');
                if (document.querySelector('#home-collections-row')) bad.push('old_collections_row_should_be_removed');
                const colCard = document.querySelector('.category-grid .cat-card.is-collection');
                const tagCard = document.querySelector('.category-grid .cat-card[data-tag-id]');
                if (!colCard) bad.push('missing_collection_grid_card');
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
                  }
                }
                return bad;
                """
            )
            rep_home["issues"].extend(home_checks or [])
            reports.append(rep_home)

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
            reports.append(
                _audit_screen(
                    cdp,
                    f"{vp_name}:collection_cover_editor",
                    root_selector="#submodal-root .sheet",
                    require_selector="#ce-save-btn",
                )
            )
            cdp.eval_js("document.querySelector('#ce-close-btn')?.click();")
            time.sleep(0.2)

            # 1c. 新增內容「標籤與集合」同區附加功能驗證
            cdp.eval_js("document.querySelector('#tb-add-btn')?.click();")
            time.sleep(0.3)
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

            # 2. 標籤管理中心 - 清單頁（重點驗證長標籤名、星星按鈕與頂欄）
            cdp.eval_js("document.querySelector('#tb-tag-studio-btn')?.click();")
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
            if save_screenshots_dir and vp_name in ("phone_narrow_360", "phone_ios_390"):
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
            if save_screenshots_dir and vp_name == "phone_narrow_360":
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

            # 3b. 切換到「煉丹描寫」分頁並展開折疊舊版區塊 → 開啟標準樣本選圖子彈窗
            cdp.eval_js("document.querySelector('[data-ts-tab=\"prompt\"]')?.click();")
            time.sleep(0.25)
            cdp.eval_js("const d = document.querySelector('.ts-adv-legacy'); if (d) d.open = true;")
            time.sleep(0.15)
            reports.append(
                _audit_screen(
                    cdp,
                    f"{vp_name}:tag_studio_writing_tab",
                    root_selector=".ts-sheet",
                    require_selector="#tsd-inc",
                )
            )
            cdp.eval_js("document.querySelector('#tsd-pick-samples-btn')?.click();")
            time.sleep(0.5)
            cdp.eval_js("document.querySelector('.ts-sp-tile')?.click();")
            time.sleep(0.2)
            reports.append(
                _audit_screen(
                    cdp,
                    f"{vp_name}:tag_samples_picker",
                    root_selector=".ts-sp-sheet",
                    require_selector=".ts-sp-tile.is-pos",
                )
            )
            cdp.eval_js("document.querySelector('[data-close-submodal]')?.click();")
            time.sleep(0.2)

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
            if save_screenshots_dir and vp_name == "phone_narrow_360":
                cdp.screenshot(save_screenshots_dir / f"{vp_name}_logic_rules.png")

            # 關閉兩層彈窗回到首頁
            cdp.eval_js("document.querySelector('[data-close-submodal]')?.click();")
            time.sleep(0.2)
            cdp.eval_js("document.querySelector('[data-close-modal]')?.click();")
            time.sleep(0.2)

            # 4b. 進入「無標籤」規整長方格與底部「分析」按鈕
            cdp.eval_js("document.querySelector('#untagged-card')?.click();")
            time.sleep(0.55)
            rep_un = _audit_screen(cdp, f"{vp_name}:untagged_grid", require_selector=".untagged-grid .media-tile")
            un_check = cdp.eval_js(
                """
                const bad = [];
                if (!document.querySelector('#bb-analyze-untagged-btn')) bad.push('missing_untagged_analyze_btn');
                if (document.querySelector('.dock-strip')) bad.push('dock_strip_should_be_removed');
                return bad;
                """
            )
            rep_un["issues"].extend(un_check or [])
            reports.append(rep_un)
            cdp.eval_js("document.querySelector('#bb-back')?.click();")
            time.sleep(0.35)

            # 5. 進入「全部圖影」瀑布流（驗證僅單顆多選取代新增、無 dock-strip、篩選抽屜整合排序類型）
            cdp.eval_js("document.querySelector('#all-media-btn')?.click();")
            time.sleep(0.65)
            rep_all = _audit_screen(cdp, f"{vp_name}:gallery_all", require_selector=".media-tile")
            all_check = cdp.eval_js(
                """
                const bad = [];
                if (document.querySelector('.dock-strip')) bad.push('dock_strip_should_be_removed');
                const selBtns = document.querySelectorAll('#bb-dock-select, #bb-select-btn');
                if (selBtns.length !== 1) bad.push(`expected_single_select_btn got=${selBtns.length}`);
                return bad;
                """
            )
            rep_all["issues"].extend(all_check or [])
            reports.append(rep_all)

            # 5b. 開啟「篩選」抽屜（整合排序／熱度／類型／狀態與存為集合）
            cdp.eval_js("document.querySelector('#bb-filter')?.click();")
            time.sleep(0.35)
            reports.append(
                _audit_screen(
                    cdp,
                    f"{vp_name}:gallery_filter_sheet",
                    root_selector=".sheet",
                    require_selector="[data-ts-sort=\"hot\"]",
                )
            )
            cdp.eval_js("document.querySelector('[data-close-modal]')?.click();")
            time.sleep(0.2)

            # 6. 多選模式（全部頁批量勾選上標籤）
            cdp.eval_js("(document.querySelector('#bb-dock-select') || document.querySelector('#bb-select-btn'))?.click();")
            time.sleep(0.35)
            cdp.eval_js("document.querySelector('.media-tile')?.click();")
            time.sleep(0.25)
            reports.append(_audit_screen(cdp, f"{vp_name}:gallery_select", require_selector="#bb-quick-tags"))
            if save_screenshots_dir and vp_name == "phone_narrow_360":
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
            if save_screenshots_dir and vp_name in ("phone_narrow_360", "phone_ios_390", "desktop_1280"):
                cdp.screenshot(save_screenshots_dir / f"{vp_name}_viewer.png")

            # 7b. 看圖「標籤」展開視窗（驗證外層零黑幕零霧化、40% 透明底不霧化原圖＋清楚實線描邊）
            cdp.eval_js("document.querySelector('#vw-tags-btn')?.click();")
            time.sleep(0.35)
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

            # 8. 從 Viewer 開啟圖片懸浮極簡擴寫（驗證僅 4 鈕、電腦端貼左手邊、40% 透明可收合畫布與提示詞浮框）
            cdp.eval_js("document.querySelector('#vw-expand-btn')?.click();")
            time.sleep(0.4)
            rep_exp = _audit_screen(
                cdp,
                f"{vp_name}:expand_overlay",
                root_selector="#viewer-root",
                require_selector="#exp-dock",
            )
            exp_geom_check = cdp.eval_js(
                """
                const vw = window.innerWidth;
                const bad = [];
                const dock = document.querySelector('#exp-dock');
                const btns = dock ? [...dock.querySelectorAll('.exp-dock-btn')] : [];
                if (btns.length !== 4) bad.push(`expected_4_dock_btns got=${btns.length}`);
                if (vw >= 960 && dock) {
                  const dr = dock.getBoundingClientRect();
                  if (dr.left > 32) bad.push(`desktop_dock_not_left left=${Math.round(dr.left)}`);
                  if (dr.height < dr.width) bad.push(`desktop_dock_not_vertical w=${Math.round(dr.width)} h=${Math.round(dr.height)}`);
                }
                const canvas = document.querySelector('#exp-canvas');
                if (!canvas) {
                  bad.push('missing_exp_canvas');
                } else {
                  const bg = getComputedStyle(canvas).backgroundColor || '';
                  if (!bg.includes('0.4')) bad.push(`canvas_not_40pct_opacity bg=${bg}`);
                }
                return bad;
                """
            )
            rep_exp["issues"].extend(exp_geom_check or [])
            reports.append(rep_exp)

            # 8a2. 展開「輸入提示詞」浮框再驗一次零遮擋零溢位（且不含舊預填標籤晶片）
            cdp.eval_js("document.querySelector('#exp-prompt-btn')?.click();")
            time.sleep(0.25)
            rep_exp_p = _audit_screen(
                cdp,
                f"{vp_name}:expand_overlay_prompt",
                root_selector="#viewer-root",
                require_selector="#exp-keywords",
            )
            if cdp.eval_js("return document.querySelectorAll('.exp-kw-chip').length;") != 0:
                rep_exp_p["issues"].append("expand_prompt_still_has_prefilled_chips")
            reports.append(rep_exp_p)
            cdp.eval_js("document.querySelector('#exp-close-btn')?.click();")
            time.sleep(0.2)
            cdp.eval_js("window.__paraHandleBack?.();")
            time.sleep(0.25)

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
            if save_screenshots_dir and vp_name == "phone_narrow_360":
                cdp.screenshot(save_screenshots_dir / f"{vp_name}_triage.png")
            cdp.eval_js("document.querySelector('#tr-exit-btn')?.click();")
            time.sleep(0.25)

            # 10. 回到首頁並開啟底部「AI」創作視窗、大版面模型微調視窗、完整圖庫挑圖器
            cdp.eval_js("document.querySelector('#bb-back')?.click();")
            time.sleep(0.35)
            cdp.eval_js("document.querySelector('#bb-ai-chat-btn')?.click();")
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
            cdp.eval_js("document.querySelector('#bb-downloads')?.click();")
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
            cdp.eval_js("document.querySelector('#bb-settings')?.click();")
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
            if save_screenshots_dir and vp_name == "phone_narrow_360":
                cdp.screenshot(save_screenshots_dir / f"{vp_name}_settings.png")
            cdp.eval_js("document.querySelector('[data-close-modal]')?.click();")
            time.sleep(0.2)

            # 12. 開啟獨立「AI 中心」抽屜＋內嵌提示詞中心子彈窗
            cdp.eval_js("document.querySelector('#tb-ai-center-btn')?.click();")
            time.sleep(0.45)
            reports.append(
                _audit_screen(
                    cdp,
                    f"{vp_name}:ai_center_sheet",
                    root_selector=".aic-center-sheet",
                    require_selector="#aicen-wd-analyze",
                )
            )
            cdp.eval_js("const d = document.querySelector('.aic-center-sheet details'); if (d) d.open = true;")
            time.sleep(0.15)
            cdp.eval_js("document.querySelector('#aicen-all-prompts')?.click();")
            time.sleep(0.45)
            reports.append(
                _audit_screen(
                    cdp,
                    f"{vp_name}:ai_prompts_center",
                    root_selector=".pm-sheet",
                    require_selector="#pm-save-all",
                )
            )
            cdp.eval_js("document.querySelector('[data-close-submodal]')?.click();")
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
    reports = run_ui_audit()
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

            # 開啟設定抽屜並展開本機路徑設定
            cdp.eval_js(
                """
                const btn = document.querySelector('#btn-settings, [data-action="open-settings"], button[aria-label="設定"]');
                if (btn) btn.click();
                """
            )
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

        draft_cancel_hits = {"count": 0}
        orig_cancel = app.state.ai_tagger.cancel_current_job

        def tracked_cancel():
            draft_cancel_hits["count"] += 1
            return orig_cancel()

        async def fake_draft_tag_rule(tag_id, media_ids=None, neg_media_ids=None):
            import asyncio

            rt = app.state.ai_tagger.runtime
            rt.cancel_event.clear()
            rt.set_state(running=True, phase="drafting_rule", job_kind="draft_rule")
            try:
                for _ in range(16):
                    if rt.cancel_event.is_set():
                        raise InterruptedError("已手動停止起草")
                    await asyncio.sleep(0.1)
                return {
                    "ok": True,
                    "tag_id": tag_id,
                    "sample_count": 1,
                    "neg_count": 0,
                    "wd_anchor": {},
                    "include": "背景起草完成規則甲",
                    "exclude": "測試排除項目",
                    "notes": "sample_tag",
                }
            finally:
                rt.set_state(running=False, phase="idle")

        app.state.ai_tagger.draft_tag_rule = fake_draft_tag_rule
        app.state.ai_tagger.cancel_current_job = tracked_cancel

        # 以受控延遲模擬慢速大模型 SSE 串流（不呼叫真實 Ollama）
        def fake_stream_chat(
            *,
            messages,
            media_id=None,
            image_base64=None,
            include_tags=False,
            include_wd_hints=True,
            system_prompt=None,
            stop_event=None,
            **_kwargs,
        ):
            yield {"type": "status", "text": "模擬載入 36B 模型中…"}
            for _ in range(12):
                if stop_event and stop_event.is_set():
                    return
                time.sleep(0.1)
            yield {"type": "delta", "text": "背景續跑完成段落一"}
            for _ in range(8):
                if stop_event and stop_event.is_set():
                    return
                time.sleep(0.1)
            yield {"type": "delta", "text": "與段落二"}
            yield {"type": "done"}

        def fake_stream_expand(
            media_id,
            *,
            mode="story_expand",
            keywords="",
            length="medium",
            prev_text="",
            focus_x=None,
            focus_y=None,
            stop_event=None,
            **_kwargs,
        ):
            yield {"type": "status", "text": "模擬看圖構思中…"}
            for _ in range(12):
                if stop_event and stop_event.is_set():
                    return
                time.sleep(0.1)
            focus_part = f"｜焦點={round(focus_x)},{round(focus_y)}" if focus_x is not None and focus_y is not None else ""
            yield {"type": "delta", "text": f"【{length}完成】關鍵字={keywords}{focus_part}"}
            for _ in range(8):
                if stop_event and stop_event.is_set():
                    return
                time.sleep(0.1)
            yield {"type": "delta", "text": "｜柔和光影與細節"}
            yield {"type": "done"}

        def fake_stream_story(
            *,
            messages,
            tag_ids=None,
            length="medium",
            media_id=None,
            image_base64=None,
            include_wd_hints=True,
            system_prompt=None,
            model_override=None,
            engine=None,
            engine_state=None,
            stop_event=None,
        ):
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

        def fake_stream_polish(*, text, tag_ids=None, model_override=None, stop_event=None):
            yield {"type": "delta", "text": "已去味精修正文段落"}
            yield {"type": "done"}

        app.state.ai_tagger.stream_chat = fake_stream_chat
        app.state.ai_tagger.stream_story_alchemy = fake_stream_story
        app.state.ai_tagger.stream_polish_text = fake_stream_polish
        app.state.ai_tagger.stream_expand_media = fake_stream_expand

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

        # ── A. 主頁底部中央「AI」創作視窗＋大版面微調視窗＋草稿保留＋黑幕防誤觸＋純閃爍退出背景續跑＋淨空 ──
        cdp.eval_js("document.querySelector('#bb-ai-chat-btn').click();")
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

        # 點三個圓點開啟大版面模型與前置提示詞微調視窗（驗證無預填內建預設、原地覆寫編輯、另存與自動對焦）
        cdp.eval_js("document.querySelector('#aic-tuning-btn')?.click();")
        time.sleep(0.4)
        tune_sys = cdp.eval_js("return document.querySelector('#ait-prompt-ta')?.value || '';")
        assert "繁體中文正文" in tune_sys
        assert "女主角本人當下的三軸狀態" not in tune_sys
        assert cdp.eval_js("return Array.from(document.querySelectorAll('.ait-preset-btn')).map(b => b.innerText);") == ["提示詞高手"]
        assert cdp.eval_js("return document.querySelectorAll('[data-del-preset]').length;") == 0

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
              chipText: document.querySelector('.ait-preset-chip.active .ait-preset-btn')?.innerText || '',
              status: document.querySelector('#ait-status-pill')?.innerText || '',
            };
            """
        )
        assert st_updated == {"cnt": 2, "chipText": "我的控制組A2", "status": "已儲存"}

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

        # 刪除該測試預設（須經過確認防手滑）並還原空白狀態
        cdp.eval_js("document.querySelector('[data-del-preset]')?.click();")
        time.sleep(0.15)
        cdp.eval_js("document.querySelector('#cf-ok')?.click();")
        time.sleep(0.3)
        assert cdp.eval_js("return Array.from(document.querySelectorAll('.ait-preset-btn')).map(b => b.innerText);") == ["提示詞高手"]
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

        # 退出後底部 AI 鈕應出現保留小點
        assert cdp.eval_js("return Boolean(document.querySelector('#bb-ai-chat-btn .ai-btn-dot'));") is True

        # 重進同一個窗口，草稿與已選詞條須完整保留
        cdp.eval_js("document.querySelector('#bb-ai-chat-btn').click();")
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

        # 點右上角 X 主動退出 -> 視窗關閉但背景續跑（底部 AI 鈕點脈動）
        cdp.eval_js("document.querySelector('[data-close-modal]').click();")
        time.sleep(0.25)
        assert cdp.eval_js("return !document.querySelector('.ai-chat-sheet');") is True
        assert cdp.eval_js("return Boolean(document.querySelector('#bb-ai-chat-btn .ai-btn-dot.is-streaming'));") is True

        # 等待背景串流跑完，重進同窗口確認完整回覆（含注入詞條數）都在，且不含去味精修鈕
        time.sleep(2.4)
        cdp.eval_js("document.querySelector('#bb-ai-chat-btn').click();")
        time.sleep(0.35)
        chat_text = cdp.eval_js("return document.querySelector('#aic-messages')?.innerText || '';")
        assert "測試草稿保留內容" in chat_text
        assert "背景續跑完成段落一（已注1條）與段落二" in chat_text
        assert cdp.eval_js("return document.querySelector('[data-aic-polish]') === null;") is True
        cdp.eval_js("document.querySelector('[data-close-modal]').click();")
        time.sleep(0.2)

        # ── B. 「看圖文字擴寫」退出保護 + 同圖保留 + 換圖隔離＋背景橫幅 ──
        cdp.eval_js("document.querySelector('#all-media-btn').click();")
        time.sleep(0.6)
        cdp.eval_js("document.querySelector('.media-tile').click();")
        time.sleep(0.45)

        # 開啟第 0 張圖「懸浮極簡擴寫」-> 切詳細程度/輸入提示詞/手動選焦點/收合展開 40% 畫布 -> 退出 -> 重進確認全部保留
        cdp.eval_js("document.querySelector('#vw-expand-btn').click();")
        time.sleep(0.35)
        cdp.eval_js(
            """
            // 1. 切換詳細程度：標準 -> 詳細
            document.querySelector('#exp-detail-btn').click();
            // 2. 展開輸入提示詞並填寫希望描述的部位
            document.querySelector('#exp-prompt-btn').click();
            const kw = document.querySelector('#exp-keywords');
            kw.value = '表情特寫、第一人稱';
            kw.dispatchEvent(new Event('input', { bubbles: true }));
            // 3. 手動選擇焦點：進入選點模式並點擊圖片上指定座標
            document.querySelector('#exp-focus-btn').click();
            const img = document.querySelector('#vw-img');
            const r = img.getBoundingClientRect();
            const layer = document.querySelector('#exp-focus-picker-layer');
            layer.dispatchEvent(new MouseEvent('click', {
              bubbles: true,
              clientX: r.left + r.width * 0.65,
              clientY: r.top + r.height * 0.35,
            }));
            """
        )
        time.sleep(0.25)

        # 驗證 40% 透明畫布可隨意收合再展開
        cdp.eval_js("document.querySelector('#exp-canvas-toggle').click();")
        time.sleep(0.15)
        assert cdp.eval_js("return document.querySelector('#exp-canvas')?.classList.contains('is-collapsed');") is True
        cdp.eval_js("document.querySelector('#exp-canvas-toggle').click();")
        time.sleep(0.15)
        assert cdp.eval_js("return document.querySelector('#exp-canvas')?.classList.contains('is-collapsed');") is False

        # 關閉懸浮列再重開 -> 詳細程度、提示詞、焦點準心全部完整保留
        cdp.eval_js("document.querySelector('#exp-close-btn').click();")
        time.sleep(0.25)
        cdp.eval_js("document.querySelector('#vw-expand-btn').click();")
        time.sleep(0.35)
        state_after_reopen = cdp.eval_js(
            """
            return {
              detailLabel: document.querySelector('#exp-detail-btn')?.getAttribute('aria-label'),
              kw: document.querySelector('#exp-keywords')?.value,
              pinVisible: !document.querySelector('#exp-focus-pin')?.classList.contains('hidden'),
            };
            """
        )
        assert state_after_reopen == {"detailLabel": "詳細", "kw": "表情特寫、第一人稱", "pinVisible": True}

        # 按「開始擴寫」-> 關掉懸浮列安全轉背景 -> Viewer「擴寫」鈕應亮起脈動點
        cdp.eval_js("document.querySelector('#exp-run-btn').click();")
        time.sleep(0.35)
        cdp.eval_js("document.querySelector('#exp-close-btn').click();")
        time.sleep(0.25)
        assert cdp.eval_js("return Boolean(document.querySelector('#vw-expand-btn .ai-btn-dot.is-streaming'));") is True

        # 切到下一張圖（第 1 張）點開「擴寫」-> 應顯示背景續跑橫幅（含回去看＋停止）
        cdp.eval_js("document.querySelector('#vw-next-btn').click();")
        time.sleep(0.35)
        cdp.eval_js("document.querySelector('#vw-expand-btn').click();")
        time.sleep(0.35)
        banner_state = cdp.eval_js(
            """
            const b = document.querySelector('#exp-bg-banner');
            return {
              visible: Boolean(b && !b.classList.contains('hidden')),
              hasJump: Boolean(document.querySelector('#exp-jump-other')),
              hasStop: Boolean(document.querySelector('#exp-stop-other')),
            };
            """
        )
        assert banner_state == {"visible": True, "hasJump": True, "hasStop": True}

        # 等背景完成後退回第 0 張重進 -> 確認完整擴寫文字（含手動焦點座標）保留，且按鈕切換為「繼續擴寫」
        time.sleep(2.4)
        cdp.eval_js("document.querySelector('#vw-prev-btn').click();")
        time.sleep(0.4)
        exp_text = cdp.eval_js("return document.querySelector('#exp-output')?.innerText || '';")
        assert "【long完成】關鍵字=表情特寫、第一人稱｜焦點=" in exp_text
        assert "｜柔和光影與細節" in exp_text
        run_btn_txt = cdp.eval_js("return document.querySelector('#exp-run-btn')?.innerText || '';")
        assert "繼續" in run_btn_txt

        # ── C. 電腦本機端放寬驗證：切分頁／pagehide 不自動上鎖；僅手動點上鎖才會鎖並清零 AI 會話 ──
        cdp.eval_js("document.querySelector('#exp-close-btn').click();")
        time.sleep(0.2)
        cdp.eval_js("window.__paraHandleBack();")
        time.sleep(0.25)
        cdp.eval_js("document.querySelector('#bb-back').click();")
        time.sleep(0.35)

        # 模擬電腦端觸發 pagehide / visibilitychange，不應自動上鎖也不應清空 AI 對話
        cdp.eval_js("window.dispatchEvent(new Event('pagehide'));")
        time.sleep(0.25)
        assert cdp.eval_js("return !document.querySelector('input[type=\"password\"]');") is True, "電腦端 pagehide 不應自動上鎖"
        cdp.eval_js("document.querySelector('#bb-ai-chat-btn').click();")
        time.sleep(0.25)
        still_kept = cdp.eval_js("return document.querySelector('#aic-messages')?.innerText || '';")
        assert "背景續跑完成段落一（已注1條）與段落二" in still_kept

        # 點「清空」按鈕應立即清零全部上下文並恢復極簡留白（同時保留已選詞條）
        cdp.eval_js("document.querySelector('#aic-clear-btn').click();")
        time.sleep(0.25)
        after_manual_clear = (cdp.eval_js("return document.querySelector('#aic-messages')?.innerText || '';") or "").strip()
        assert after_manual_clear == ""
        assert cdp.eval_js("return document.querySelectorAll('.aic-sel-chip').length;") == 1
        cdp.eval_js("document.querySelector('[data-close-modal]').click();")
        time.sleep(0.2)

        # ── C2. 標籤管理中心（Tag Studio）模型切斷保護＋換標籤／關視窗背景保留＋立即停止模型 ──
        cdp.eval_js("document.querySelector('#tb-tag-studio-btn').click();")
        time.sleep(0.45)
        cdp.eval_js(
            """
            const rows = [...document.querySelectorAll('.ts-row')];
            const alpha = rows.find((r) => r.innerText.includes('測試標籤甲')) || rows[0];
            alpha?.click();
            """
        )
        time.sleep(0.3)
        # 切到「煉丹描寫」分頁並展開折疊舊版區塊啟動起草
        cdp.eval_js("document.querySelector('[data-ts-tab=\"prompt\"]')?.click();")
        time.sleep(0.2)
        cdp.eval_js("const d = document.querySelector('.ts-adv-legacy'); if (d) d.open = true;")
        time.sleep(0.15)
        cdp.eval_js("document.querySelector('#tsd-draft-btn')?.click();")
        time.sleep(0.3)

        # 運行中：應顯示模型運行中標示＋橫幅停止按鈕，且點擊外部黑幕不可誤關
        ts_guard = cdp.eval_js(
            """
            return {
              guardVisible: !document.querySelector('#ts-guard-badge')?.classList.contains('hidden'),
              bannerVisible: !document.querySelector('#ts-ai-banner')?.classList.contains('hidden'),
              hasStopBtn: Boolean(document.querySelector('#ts-stop-task')),
            };
            """
        )
        assert ts_guard == {"guardVisible": True, "bannerVisible": True, "hasStopBtn": True}
        cdp.eval_js("document.querySelector('#modal-root').dispatchEvent(new MouseEvent('click', { bubbles: true }));")
        time.sleep(0.2)
        assert cdp.eval_js("return Boolean(document.querySelector('.ts-sheet'));") is True, "標籤起草中點黑幕不可誤關"

        # 切換到另一個標籤（標籤乙）-> 應顯示「前往該標籤」＋「停止模型」
        cdp.eval_js("document.querySelector('#ts-mobile-back')?.click();")
        time.sleep(0.2)
        cdp.eval_js(
            """
            const rows = [...document.querySelectorAll('.ts-row')];
            const beta = rows.find((r) => r.innerText.includes('測試標籤乙')) || rows[1];
            beta?.click();
            """
        )
        time.sleep(0.2)
        assert cdp.eval_js("return Boolean(document.querySelector('#ts-jump-task'));") is True

        # 關閉標籤管理中心轉背景續跑 -> 首頁「標籤」按鈕亮脈動綠點
        cdp.eval_js("document.querySelector('[data-close-modal]')?.click();")
        time.sleep(0.2)
        assert cdp.eval_js("return Boolean(document.querySelector('#tb-tag-studio-btn .ai-btn-dot.is-streaming'));") is True

        # 等待背景起草完成 -> 重進標籤管理中心切到煉丹描寫分頁確認規則完整保留在「測試標籤甲」
        time.sleep(1.8)
        cdp.eval_js("document.querySelector('#tb-tag-studio-btn').click();")
        time.sleep(0.45)
        cdp.eval_js(
            """
            const rows = [...document.querySelectorAll('.ts-row')];
            const alpha = rows.find((r) => r.innerText.includes('測試標籤甲')) || rows[0];
            alpha?.click();
            """
        )
        time.sleep(0.25)
        cdp.eval_js("document.querySelector('[data-ts-tab=\"prompt\"]')?.click();")
        time.sleep(0.2)
        assert cdp.eval_js("return document.querySelector('#tsd-inc')?.value || '';") == "背景起草完成規則甲"

        # 再次啟動起草 -> 點「停止模型」必須立即切斷前端並呼叫後端 /api/ai/cancel 停掉模型
        cdp.eval_js("const d = document.querySelector('.ts-adv-legacy'); if (d) d.open = true;")
        time.sleep(0.15)
        cdp.eval_js("document.querySelector('#tsd-draft-btn')?.click();")
        time.sleep(0.3)
        cdp.eval_js("document.querySelector('#ts-stop-task')?.click();")
        time.sleep(0.35)
        assert draft_cancel_hits["count"] >= 1, "點停止模型必須觸發後端 /api/ai/cancel 中止推論"
        assert cdp.eval_js("return document.querySelector('#ts-ai-banner')?.classList.contains('hidden');") is True
        cdp.eval_js("document.querySelector('[data-close-modal]')?.click();")
        time.sleep(0.2)

        # 重新產出一段內容後按「上鎖」-> 上鎖畫面清空 DOM 遮蔽隱私，解鎖後保留 AI 產出
        cdp.eval_js("document.querySelector('#bb-ai-chat-btn').click();")
        time.sleep(0.3)
        cdp.eval_js("document.querySelector('#aic-send-btn').click();")
        time.sleep(2.4)
        assert "背景續跑完成段落一（已注1條）與段落二" in (cdp.eval_js("return document.querySelector('#aic-messages')?.innerText || '';") or "")
        cdp.eval_js("document.querySelector('[data-close-modal]')?.click();")
        time.sleep(0.2)

        cdp.eval_js("document.querySelector('#bb-lock').click();")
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
        cdp.eval_js("document.querySelector('#bb-ai-chat-btn').click();")
        time.sleep(0.35)
        after_unlock_chat = cdp.eval_js("return document.querySelector('#aic-messages')?.innerText || '';")
        assert "背景續跑完成段落一（已注1條）與段落二" in after_unlock_chat, "上鎖重登後應保留 AI 產出，僅由使用者手動點清空清除"

        # 手動點清空後直接重整頁面並重開 AI 視窗，舊對話最後一段輸出絕不可復活
        cdp.eval_js("document.querySelector('#aic-clear-btn')?.click();")
        time.sleep(0.35)
        cdp.call("Page.reload", {"ignoreCache": True})
        time.sleep(1.1)
        cdp.eval_js("document.querySelector('#bb-ai-chat-btn')?.click();")
        time.sleep(0.4)
        after_reload_clear = (cdp.eval_js("return document.querySelector('#aic-messages')?.innerText || '';") or "").strip()
        assert after_reload_clear == "", f"清空上下文重開後不應殘留舊輸出，卻出現：{after_reload_clear!r}"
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
