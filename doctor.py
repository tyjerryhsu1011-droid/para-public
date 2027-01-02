from __future__ import annotations

import argparse
import importlib.util
import json
import os
import platform
import shutil
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any

PROJECT_DIR = Path(__file__).resolve().parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from app.config import ConfigManager, resolve_ffmpeg_exe
from app.services.ai_runtime import (
    normalize_ai_provider,
    resolve_ollama_bin,
    resolve_ollama_models_dir,
    resolve_openai_api_key,
    resolve_openai_base_url,
)
from app.services.wd_tagger import WDTaggerService

REQUIRED_MODULES = [
    ("fastapi", "fastapi"),
    ("uvicorn", "uvicorn"),
    ("python-multipart", "multipart"),
    ("argon2-cffi", "argon2"),
    ("pillow", "PIL"),
    ("pillow-heif", "pillow_heif"),
    ("numpy", "numpy"),
    ("onnxruntime", "onnxruntime"),
    ("httpx", "httpx"),
    ("yt-dlp", "yt_dlp"),
    ("gallery-dl", "gallery_dl"),
    ("pystray", "pystray"),
    ("qrcode", "qrcode"),
    ("imageio-ffmpeg", "imageio_ffmpeg"),
]


def _check_port(host: str, port: int) -> dict[str, Any]:
    in_use = False
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        try:
            in_use = s.connect_ex((host if host not in ("0.0.0.0", "::") else "127.0.0.1", port)) == 0
        except OSError:
            in_use = False
    return {"host": host, "port": port, "in_use": in_use}


def _detect_gpu() -> dict[str, Any]:
    nvidia_smi = shutil.which("nvidia-smi")
    gpus: list[dict[str, Any]] = []
    if nvidia_smi:
        try:
            res = subprocess.run(
                [nvidia_smi, "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if res.returncode == 0:
                for line in res.stdout.splitlines():
                    parts = [p.strip() for p in line.split(",")]
                    if len(parts) >= 2:
                        try:
                            vram_mb = int(float(parts[1]))
                        except ValueError:
                            vram_mb = 0
                        gpus.append({"name": parts[0], "vram_mb": vram_mb, "vram_gb": round(vram_mb / 1024.0, 1)})
        except Exception:
            pass

    max_vram_gb = max((g["vram_gb"] for g in gpus), default=0.0)
    if max_vram_gb >= 22:
        tier = "24gb_plus"
        rec = "可跑 24B–32B 視覺／寫手模型（Q4_K_M）＋ WD-Eva02 CPU"
    elif max_vram_gb >= 14:
        tier = "16gb"
        rec = "建議 12B–14B 視覺／寫手模型（Q4_K_M）＋ WD-Eva02 CPU"
    elif max_vram_gb >= 10:
        tier = "12gb"
        rec = "建議 7B–9B 視覺／寫手模型（Q4_K_M）＋ WD-Eva02 CPU"
    elif max_vram_gb >= 6:
        tier = "8gb"
        rec = "建議 4B–8B 輕量視覺／文字模型（Q4_K_M）＋ WD-Eva02 CPU"
    else:
        tier = "cpu_only"
        rec = "無可用 NVIDIA 獨顯：建議純圖庫模式或僅啟用 WD-Eva02 CPU 標註"

    return {
        "nvidia_smi_found": bool(nvidia_smi),
        "gpus": gpus,
        "max_vram_gb": max_vram_gb,
        "recommended_tier": tier,
        "recommendation": rec,
    }


def _check_onnx_providers() -> list[str]:
    if importlib.util.find_spec("onnxruntime") is None:
        return []
    try:
        import onnxruntime as ort

        return list(ort.get_available_providers())
    except Exception:
        return []


def _check_ollama(cfg: ConfigManager) -> dict[str, Any]:
    url = str(cfg.get("ai_ollama_url", "http://127.0.0.1:11434")).rstrip("/")
    bin_path = resolve_ollama_bin(str(cfg.get("ai_ollama_bin", "") or ""))
    models_dir = resolve_ollama_models_dir(str(cfg.get("ai_ollama_models_dir", "") or ""))
    reachable = False
    version = None
    models: list[str] = []
    if importlib.util.find_spec("httpx") is not None:
        try:
            import httpx

            with httpx.Client(timeout=2.0) as client:
                vr = client.get(f"{url}/api/version")
                if vr.status_code == 200:
                    reachable = True
                    version = vr.json().get("version")
                    tr = client.get(f"{url}/api/tags")
                    if tr.status_code == 200:
                        models = [str(m.get("name", "")) for m in tr.json().get("models", []) if m.get("name")]
        except Exception:
            pass
    return {
        "url": url,
        "bin_resolved": str(bin_path) if bin_path else "",
        "bin_exists": bool(bin_path and bin_path.is_file()),
        "models_dir_resolved": str(models_dir) if models_dir else "",
        "models_dir_exists": bool(models_dir and models_dir.is_dir()),
        "reachable": reachable,
        "version": version,
        "installed_models": models,
    }


def _check_tailscale() -> dict[str, Any]:
    ts_cli = shutil.which("tailscale")
    serve_status = ""
    has_https_serve = False
    if ts_cli:
        try:
            res = subprocess.run(
                [ts_cli, "serve", "status"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            serve_status = (res.stdout or res.stderr or "").strip()
            has_https_serve = "https://" in serve_status.lower() or "8443" in serve_status
        except Exception as exc:
            serve_status = str(exc)
    return {
        "cli_found": bool(ts_cli),
        "cli_path": ts_cli or "",
        "has_https_serve": has_https_serve,
        "serve_status_preview": serve_status[:400],
    }


def _check_downloaders() -> dict[str, Any]:
    yt_dlp_bin = shutil.which("yt-dlp")
    gallery_dl_bin = shutil.which("gallery-dl")
    return {
        "yt_dlp_module": importlib.util.find_spec("yt_dlp") is not None,
        "yt_dlp_cli": yt_dlp_bin or "",
        "gallery_dl_module": importlib.util.find_spec("gallery_dl") is not None,
        "gallery_dl_cli": gallery_dl_bin or "",
    }


def run_doctor() -> dict[str, Any]:
    cfg = ConfigManager(create_dirs=False)
    wd = WDTaggerService(cfg, allow_disk_model=True)

    missing_packages = [pkg for pkg, mod in REQUIRED_MODULES if importlib.util.find_spec(mod) is None]
    venv_dir = PROJECT_DIR / ".venv"
    path_str = str(PROJECT_DIR)
    non_ascii_path = not path_str.isascii()

    ffmpeg_exe = resolve_ffmpeg_exe()
    port = int(cfg.get("port", 8788))
    host = str(cfg.get("host", "127.0.0.1"))
    wd_dir = wd.model_dir
    onnx_ok = (wd_dir / "model.onnx").is_file()
    tags_ok = (wd_dir / "selected_tags.csv").is_file()

    gpu = _detect_gpu()
    ollama = _check_ollama(cfg)
    ai_provider_info = {
        "provider": normalize_ai_provider(str(cfg.get("ai_provider", "ollama") or "ollama")),
        "openai_base_url": resolve_openai_base_url(str(cfg.get("ai_openai_base_url", "") or "")),
        "openai_model": str(cfg.get("ai_openai_model", "") or "").strip(),
        "openai_vision": bool(cfg.get("ai_openai_vision", False)),
        "openai_api_key_env": str(cfg.get("ai_openai_api_key_env", "") or "").strip(),
        "openai_api_key_configured": bool(resolve_openai_api_key(cfg)),
    }
    tailscale = _check_tailscale()
    port_info = _check_port(host, port)
    downloaders = _check_downloaders()
    providers = _check_onnx_providers()

    py_ok = sys.version_info >= (3, 11)
    warnings: list[str] = []
    if not py_ok:
        warnings.append(f"Python 版本需 >= 3.11（目前 {platform.python_version()}）")
    if non_ascii_path and os.name == "nt":
        warnings.append("安裝路徑含非 ASCII／中文字元，建議移至純英文路徑（如 D:\\Apps\\para-public）")
    if missing_packages:
        warnings.append(f"缺少 Python 套件：{', '.join(missing_packages)}（請執行 uv sync）")
    if port_info["in_use"]:
        warnings.append(f"連接埠 {port} 目前已被佔用，啟動前請關閉衝突服務或修改 data/config.json 的 port")
    if not ffmpeg_exe:
        warnings.append("未偵測到 ffmpeg（影音縮圖與轉碼將不可用，請確認已安裝 imageio-ffmpeg 或系統 ffmpeg）")

    return {
        "os": {
            "system": platform.system(),
            "release": platform.release(),
            "machine": platform.machine(),
            "is_windows": os.name == "nt",
            "entry_recommendation": "run_para.pyw / start_para.bat" if os.name == "nt" else "run_cli.py",
        },
        "python": {
            "version": platform.python_version(),
            "executable": sys.executable,
            "ok": py_ok,
            "venv_exists": venv_dir.is_dir(),
        },
        "paths": {
            "project_dir": path_str,
            "non_ascii_path": non_ascii_path,
            "media_root": str(cfg.media_root),
            "config_exists": cfg.config_path.is_file(),
        },
        "packages": {
            "missing": missing_packages,
            "all_installed": len(missing_packages) == 0,
            "onnx_providers": providers,
            "heif_supported": importlib.util.find_spec("pillow_heif") is not None,
        },
        "network": {
            "port_status": port_info,
            "tailscale_origin": str(cfg.get("tailscale_origin", "") or ""),
            "allowed_ips_count": len(cfg.allowed_ips),
        },
        "media_tools": {
            "ffmpeg_ready": bool(ffmpeg_exe),
            "ffmpeg_path": ffmpeg_exe or "",
            **downloaders,
        },
        "gpu": gpu,
        "ai_provider": ai_provider_info,
        "ollama": ollama,
        "wd_tagger": {
            "model_dir": str(wd_dir),
            "model_onnx_exists": onnx_ok,
            "selected_tags_csv_exists": tags_ok,
            "ready": wd.is_ready(),
        },
        "tailscale": tailscale,
        "warnings": warnings,
        "healthy_for_gallery": py_ok and len(missing_packages) == 0,
    }


def _print_human(report: dict[str, Any]) -> None:
    print("=== Para 環境體檢報告 ===")
    print(f"作業系統      : {report['os']['system']} {report['os']['release']} ({report['os']['machine']})")
    print(f"建議啟動入口  : {report['os']['entry_recommendation']}")
    print(f"Python        : {report['python']['version']} ({'OK' if report['python']['ok'] else '需升級 >= 3.11'})")
    print(f"虛擬環境 .venv: {'已建立' if report['python']['venv_exists'] else '未建立（請執行 uv sync）'}")
    print(f"專案路徑      : {report['paths']['project_dir']} ({'純英文 OK' if not report['paths']['non_ascii_path'] else '含非 ASCII 警告'})")
    print(f"媒體庫路徑    : {report['paths']['media_root']}")

    missing = report["packages"]["missing"]
    print(f"核心套件      : {'全數就緒' if not missing else '缺少 ' + ', '.join(missing)}")
    print(f"HEIC 支援     : {'已啟用 (pillow-heif)' if report['packages']['heif_supported'] else '未安裝'}")
    print(f"ONNX Provider : {', '.join(report['packages']['onnx_providers']) or '未安裝'}")

    ps = report["network"]["port_status"]
    print(f"服務連接埠    : {ps['host']}:{ps['port']} ({'已被佔用' if ps['in_use'] else '可用'})")
    mt = report["media_tools"]
    print(f"ffmpeg        : {'就緒 (' + mt['ffmpeg_path'] + ')' if mt['ffmpeg_ready'] else '未偵測'}")
    print(f"下載器        : yt-dlp={'OK' if mt['yt_dlp_module'] else '缺'} / gallery-dl={'OK' if mt['gallery_dl_module'] else '缺'}")

    gpu = report["gpu"]
    if gpu["gpus"]:
        g_txt = "; ".join(f"{g['name']} ({g['vram_gb']} GB)" for g in gpu["gpus"])
    else:
        g_txt = "未偵測到 NVIDIA GPU"
    print(f"顯示卡 VRAM   : {g_txt}")
    print(f"建議 AI 檔位  : {gpu['recommended_tier']} — {gpu['recommendation']}")

    ap = report["ai_provider"]
    if ap["provider"] == "openai_compat":
        print(f"AI 後端       : openai_compat ({ap['openai_base_url'] or '未設端點'}) / 模型={ap['openai_model'] or '未設定'} / Key={'已設定' if ap['openai_api_key_configured'] else '未設定'}")
    else:
        print("AI 後端       : ollama（本機優先；可改接 openai_compat 任意決策模型）")
    ol = report["ollama"]
    print(f"Ollama        : 執行檔={'OK' if ol['bin_exists'] else '未偵測'} / 連線={'在線 v' + str(ol['version'] or '?') if ol['reachable'] else '離線'} / 已載入清單={len(ol['installed_models'])} 個")
    wd = report["wd_tagger"]
    print(f"WD-Eva02      : {'就緒' if wd['ready'] else '尚未放置模型檔'} ({wd['model_dir']})")
    ts = report["tailscale"]
    print(f"Tailscale     : CLI={'OK' if ts['cli_found'] else '未安裝'} / HTTPS Serve={'已設定' if ts['has_https_serve'] else '未設定'}")

    if report["warnings"]:
        print("\n--- 注意事項 ---")
        for w in report["warnings"]:
            print(f"  [!] {w}")
    else:
        print("\n狀態：純圖庫模式環境完全就緒！")


def main() -> None:
    parser = argparse.ArgumentParser(description="Para environment doctor")
    parser.add_argument("--json", action="store_true", help="Output structured JSON for AI deploy agents")
    args = parser.parse_args()
    report = run_doctor()
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        _print_human(report)


if __name__ == "__main__":
    main()
