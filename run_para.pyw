import os
import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent
os.chdir(ROOT)
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# pythonw.exe 無視窗模式下 stdout/stderr 為 None，須重導避免 uvicorn/套件呼叫 isatty() 崩潰
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")

from app.tray import main

if __name__ == "__main__":
    try:
        main()
    except Exception:
        log_path = ROOT / "data" / "para_error.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text(traceback.format_exc(), encoding="utf-8")
        raise
