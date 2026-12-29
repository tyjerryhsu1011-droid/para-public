from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import uvicorn

from app.config import ConfigManager
from app.main import create_app


def main() -> None:
    parser = argparse.ArgumentParser(description="Para cross-platform CLI server (no system tray required)")
    parser.add_argument("--host", default="", help="Bind host (defaults to data/config.json host, usually 127.0.0.1)")
    parser.add_argument("--port", type=int, default=0, help="Bind port (defaults to data/config.json port, usually 8788)")
    parser.add_argument("--no-workers", action="store_true", help="Disable background cleanup/download workers")
    parser.add_argument("--log-level", default="info", choices=["critical", "error", "warning", "info", "debug"])
    args = parser.parse_args()

    cfg = ConfigManager()
    host = (args.host or str(cfg.get("host", "127.0.0.1"))).strip()
    port = args.port or int(cfg.get("port", 8788))
    app = create_app(config=cfg, start_workers=not args.no_workers)

    print(f"Para CLI server listening on http://{host}:{port}")
    uvicorn.run(app, host=host, port=port, log_level=args.log_level, access_log=False)


if __name__ == "__main__":
    main()
