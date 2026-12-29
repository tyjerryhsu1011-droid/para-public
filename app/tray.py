from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes as wintypes
import logging
import os
import subprocess
import sys
import threading
import time
import traceback
import webbrowser
from pathlib import Path

import pystray
import uvicorn
from PIL import Image, ImageDraw

from app.config import ConfigManager, PROJECT_DIR, STATIC_DIR
from app.main import create_app

MUTEX_NAME = r"Local\ParaPublic_SingleInstance_Mutex"
STOP_EVENT_NAME = r"Local\ParaPublic_GracefulStop_Event"
ERROR_ALREADY_EXISTS = 183
EVENT_MODIFY_STATE = 0x0002
WAIT_OBJECT_0 = 0x00000000

_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_k32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
_k32.CreateMutexW.restype = wintypes.HANDLE
_k32.CreateEventW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
_k32.CreateEventW.restype = wintypes.HANDLE
_k32.OpenEventW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
_k32.OpenEventW.restype = wintypes.HANDLE
_k32.SetEvent.argtypes = [wintypes.HANDLE]
_k32.SetEvent.restype = wintypes.BOOL
_k32.ResetEvent.argtypes = [wintypes.HANDLE]
_k32.ResetEvent.restype = wintypes.BOOL
_k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
_k32.WaitForSingleObject.restype = wintypes.DWORD
_k32.CloseHandle.argtypes = [wintypes.HANDLE]
_k32.CloseHandle.restype = wintypes.BOOL


def signal_existing_instance_stop(wait_timeout: float = 15.0) -> bool:
    """透過 Windows Named Event 通知舊進程乾淨移除托盤圖示並退出，避免強制 kill 殘留幽靈圖示。"""
    ev = _k32.OpenEventW(EVENT_MODIFY_STATE, False, STOP_EVENT_NAME)
    if not ev:
        return False
    try:
        _k32.SetEvent(ev)
    finally:
        _k32.CloseHandle(ev)

    deadline = time.monotonic() + wait_timeout
    while time.monotonic() < deadline:
        probe = SingleInstanceLock()
        if probe.acquire():
            probe.release()
            return True
        time.sleep(0.2)
    return False


class SingleInstanceLock:
    """Windows Named Mutex 防止開機或手動重複啟動多份常駐服務。"""

    def __init__(self, name: str = MUTEX_NAME) -> None:
        self.name = name
        self._handle: int | None = None

    def acquire(self) -> bool:
        handle = _k32.CreateMutexW(None, False, self.name)
        if not handle:
            return False
        if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
            _k32.CloseHandle(handle)
            return False
        self._handle = handle
        return True

    def release(self) -> None:
        if self._handle:
            _k32.CloseHandle(self._handle)
            self._handle = None


def _load_tray_icon() -> Image.Image:
    for candidate in (
        STATIC_DIR / "icons" / "tray.ico",
        STATIC_DIR / "icons" / "icon-192.png",
    ):
        if candidate.exists():
            try:
                return Image.open(candidate).convert("RGBA")
            except Exception:
                pass
    # 備用極簡白底圖示
    img = Image.new("RGBA", (64, 64), (255, 255, 255, 255))
    draw = ImageDraw.Draw(img)
    draw.ellipse((12, 12, 52, 52), outline=(66, 133, 244, 255), width=6)
    return img


class ParaRunner:
    def __init__(self) -> None:
        self.config = ConfigManager()
        self.app = create_app(config=self.config)
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None
        self._server_error: BaseException | None = None

    def _run_server(self) -> None:
        assert self._server is not None
        try:
            self._server.run()
            if not self._server.started and not self._server.should_exit:
                raise RuntimeError("Uvicorn 伺服器啟動失敗（可能連接埠已被佔用）")
        except BaseException as exc:
            self._server_error = exc
            logging.getLogger("para").exception("Para server thread failed")
            try:
                log_path = self.config.data_dir / "para_error.log"
                log_path.parent.mkdir(parents=True, exist_ok=True)
                tb = traceback.format_exc()
                detail = tb if "NoneType: None" not in tb else f"{type(exc).__name__}: {exc}\n"
                log_path.write_text(detail, encoding="utf-8")
            except Exception:
                pass

    def start_server(self) -> None:
        host = str(self.config.get("host", "127.0.0.1"))
        port = int(self.config.get("port", 8788))
        uv_cfg = uvicorn.Config(
            self.app,
            host=host,
            port=port,
            log_config=None,
            access_log=False,
            timeout_graceful_shutdown=3,
        )
        self._server_error = None
        self._server = uvicorn.Server(uv_cfg)
        self._thread = threading.Thread(target=self._run_server, daemon=True)
        self._thread.start()

    def stop_server(self) -> None:
        if self._server:
            self._server.should_exit = True
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5.0)

    def open_local_ui(self) -> None:
        port = int(self.config.get("port", 8788))
        webbrowser.open(f"http://localhost:{port}")

    def open_media_folder(self) -> None:
        root = self.config.media_root
        root.mkdir(parents=True, exist_ok=True)
        os.startfile(str(root))

    def toggle_pause(self, icon: pystray.Icon) -> None:
        self.config.set_serving_paused(not self.config.serving_paused)
        icon.update_menu()

    def restart_process(self, icon: pystray.Icon, lock: SingleInstanceLock) -> None:
        self.stop_server()
        icon.stop()
        lock.release()
        pyw = PROJECT_DIR / ".venv" / "Scripts" / "pythonw.exe"
        exe = str(pyw) if pyw.exists() else sys.executable
        cmd = [exe, str(PROJECT_DIR / "run_para.pyw"), "--restart"]
        base_flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        breakaway_flag = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)
        try:
            subprocess.Popen(
                cmd,
                cwd=str(PROJECT_DIR),
                creationflags=base_flags | breakaway_flag,
            )
        except (PermissionError, OSError):
            # 部分 Windows Job 環境禁止 BREAKAWAY（WinError 5），自動降級為一般分離程序
            subprocess.Popen(
                cmd,
                cwd=str(PROJECT_DIR),
                creationflags=base_flags,
            )


def main() -> None:
    parser = argparse.ArgumentParser(description="Para local service")
    parser.add_argument("--headless", action="store_true", help="Run without system tray icon")
    parser.add_argument("--restart", action="store_true", help="Gracefully stop existing Para before starting")
    parser.add_argument(
        "--open-if-running",
        action="store_true",
        help="Open local UI if another Para instance is already running",
    )
    args = parser.parse_args()

    if args.restart:
        signal_existing_instance_stop(wait_timeout=15.0)

    lock = SingleInstanceLock()
    if not lock.acquire():
        if args.open_if_running:
            cfg = ConfigManager(create_dirs=False)
            port = int(cfg.get("port", 8788))
            webbrowser.open(f"http://localhost:{port}")
        sys.exit(0)

    runner = ParaRunner()
    stop_event = _k32.CreateEventW(None, True, False, STOP_EVENT_NAME)
    if stop_event:
        _k32.ResetEvent(stop_event)

    try:
        if args.headless:
            host = str(runner.config.get("host", "127.0.0.1"))
            port = int(runner.config.get("port", 8788))
            uvicorn.run(runner.app, host=host, port=port, log_level="warning", access_log=False)
            return

        runner.start_server()
        time.sleep(0.3)
        if runner._server_error is not None:
            raise RuntimeError(f"Para 伺服器啟動失敗: {runner._server_error}") from runner._server_error
        if runner._thread is not None and not runner._thread.is_alive():
            raise RuntimeError("Para 伺服器執行緒於啟動後意外終止")

        menu = pystray.Menu(
            pystray.MenuItem("開啟本機介面", lambda icon, item: runner.open_local_ui(), default=True),
            pystray.MenuItem(
                lambda item: "恢復手機連線" if runner.config.serving_paused else "暫停手機連線",
                lambda icon, item: runner.toggle_pause(icon),
            ),
            pystray.MenuItem("開啟圖影資料夾", lambda icon, item: runner.open_media_folder()),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("重新啟動", lambda icon, item: runner.restart_process(icon, lock)),
            pystray.MenuItem("結束 Para", lambda icon, item: (runner.stop_server(), icon.stop())),
        )
        icon = pystray.Icon("Para", _load_tray_icon(), "Para", menu)

        def _watch_stop_event() -> None:
            if not stop_event:
                return
            while True:
                res = _k32.WaitForSingleObject(stop_event, 500)
                if res == WAIT_OBJECT_0:
                    # 直接觸發托盤結束，由主執行緒 finally 單次執行 stop_server 避免雙重等待
                    try:
                        icon.stop()
                    except Exception:
                        pass
                    return

        if stop_event:
            threading.Thread(target=_watch_stop_event, daemon=True).start()

        icon.run()
    finally:
        runner.stop_server()
        if stop_event:
            _k32.CloseHandle(stop_event)
        lock.release()


if __name__ == "__main__":
    main()
