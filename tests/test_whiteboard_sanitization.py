from __future__ import annotations

import re
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import ConfigManager, DEFAULT_CONFIG
from app.db import Database
from app.main import create_app

REPO_ROOT = Path(__file__).resolve().parent.parent

TEXT_EXTS = {
    ".py",
    ".pyw",
    ".js",
    ".mjs",
    ".css",
    ".html",
    ".json",
    ".toml",
    ".xml",
    ".java",
    ".ps1",
    ".bat",
    ".cmd",
    ".md",
    ".txt",
    ".webmanifest",
    ".gitignore",
}

SKIP_DIRS = {".git", ".venv", "__pycache__", ".pytest_cache", "data", "library", "models", "bin", "dist"}

# 僅保留泛用結構防呆規則，避免測試檔自身夾帶任何個人識別特徵
GENERIC_FORBIDDEN_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("non_ascii_windows_user_path", re.compile(r"C:[\\/]+Users[\\/]+[^\s\"'\\/]*[^\x00-\x7F]", re.IGNORECASE)),
    ("private_mutex_prefix", re.compile(r"Local\\+AGY_", re.IGNORECASE)),
    ("tailscale_ipv6_literal", re.compile(r"\bfd7a:115c:[0-9a-f:]{4,}", re.IGNORECASE)),
    ("hardcoded_drive_ai_models", re.compile(r"[A-Z]:[\\/]+AI_Models\b", re.IGNORECASE)),
]

ALLOWED_PLACEHOLDER_TS_DOMAINS = {"your-pc.tailnet.ts.net", "demo-pc.example.ts.net"}
ALLOWED_EXAMPLE_CGNAT_IPS = {"100.64.0.10", "100.64.0.20", "100.64.0.99"}

FORBIDDEN_FILENAMES = {"para.db", "cookies.txt", "ffmpeg.exe"}
FORBIDDEN_EXTS = {".jks", ".keystore", ".pass", ".db", ".db-wal", ".db-shm"}


def _iter_repo_files() -> list[Path]:
    files: list[Path] = []
    for p in REPO_ROOT.rglob("*"):
        if not p.is_file():
            continue
        rel_parts = set(p.relative_to(REPO_ROOT).parts)
        if rel_parts & SKIP_DIRS:
            continue
        if p.relative_to(REPO_ROOT).parts[:2] == ("android", "build"):
            continue
        files.append(p)
    return files


def test_no_pii_or_hardcoded_personal_paths():
    violations: list[str] = []
    for path in _iter_repo_files():
        rel = str(path.relative_to(REPO_ROOT))
        if path.name.lower() in FORBIDDEN_FILENAMES or path.suffix.lower() in FORBIDDEN_EXTS:
            violations.append(f"FORBIDDEN_FILE: {rel}")
            continue
        if path.suffix.lower() not in TEXT_EXTS and path.name not in (".gitignore", "LICENSE"):
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        for lineno, line in enumerate(text.splitlines(), start=1):
            for label, pattern in GENERIC_FORBIDDEN_PATTERNS:
                if pattern.search(line):
                    # 允許本測試檔自身的正則定義行
                    if path.name == Path(__file__).name and "re.compile(" in line:
                        continue
                    violations.append(f"{label} at {rel}:{lineno}: {line.strip()[:120]}")
    assert not violations, "發現未去識別化內容：\n" + "\n".join(violations)


def test_no_unexpected_network_identifiers():
    ts_re = re.compile(r"\b([a-z0-9-]+(?:\.[a-z0-9-]+)*\.ts\.net)\b", re.IGNORECASE)
    cgnat_re = re.compile(r"\b(100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3})\b")
    bad: list[str] = []
    for path in _iter_repo_files():
        if path.suffix.lower() not in TEXT_EXTS:
            continue
        rel = str(path.relative_to(REPO_ROOT))
        text = path.read_text(encoding="utf-8", errors="ignore")
        for lineno, line in enumerate(text.splitlines(), start=1):
            for m in ts_re.finditer(line):
                host = m.group(1).lower()
                if host not in ALLOWED_PLACEHOLDER_TS_DOMAINS:
                    bad.append(f"ts_domain {rel}:{lineno}: {host}")
            for m in cgnat_re.finditer(line):
                ip = m.group(1)
                if ip not in ALLOWED_EXAMPLE_CGNAT_IPS and ip != "100.64.0.0":
                    bad.append(f"cgnat_ip {rel}:{lineno}: {ip}")
    assert not bad, "發現未白名單化的網路識別資訊：\n" + "\n".join(bad)


def test_safe_zero_defaults():
    assert DEFAULT_CONFIG["tailscale_origin"] == ""
    assert DEFAULT_CONFIG["allowed_ips"] == ["127.0.0.1", "::1"]
    assert DEFAULT_CONFIG["local_self_ips"] == ["127.0.0.1", "::1"]
    assert DEFAULT_CONFIG["media_root"] == "./library"
    assert DEFAULT_CONFIG["ai_enabled"] is False
    assert DEFAULT_CONFIG["ai_provider"] == "ollama"
    assert DEFAULT_CONFIG["ai_auto_start_ollama"] is False
    assert DEFAULT_CONFIG["ai_model"] == ""
    assert DEFAULT_CONFIG["ai_expand_model"] == ""
    assert DEFAULT_CONFIG["ai_openai_base_url"] == ""
    assert DEFAULT_CONFIG["ai_openai_api_key_env"] == ""
    assert DEFAULT_CONFIG["ai_openai_model"] == ""
    assert DEFAULT_CONFIG["ai_openai_vision"] is False
    assert DEFAULT_CONFIG["ai_ollama_bin"] == ""
    assert DEFAULT_CONFIG["ai_ollama_models_dir"] == ""
    assert DEFAULT_CONFIG["ai_wd_model_dir"] == "./models/wd-eva02-large-tagger-v3"


def test_whiteboard_cold_start_and_editable_settings(tmp_path: Path):
    data_dir = tmp_path / "data"
    media_root = tmp_path / "library"
    data_dir.mkdir()
    media_root.mkdir()

    cfg = ConfigManager(config_path=data_dir / "config.json", data_dir=data_dir)
    cfg.update({"media_root": str(media_root)})
    db = Database(data_dir / "para.db")
    app = create_app(config=cfg, db=db, start_workers=False)
    client = TestClient(app, client=("127.0.0.1", 50000))

    assert client.post("/api/auth/setup", json={"password": "WhiteboardPass123!"}).status_code == 200

    # 未設定 tailscale_origin 時產生配對碼須回傳明確 400 引導而非崩潰
    r_pair = client.post("/api/auth/pair/start")
    assert r_pair.status_code == 400
    assert "tailscale_origin" in r_pair.json()["detail"]

    # 純白板狀態：無 Ollama 模型、無 WD 模型，但所有狀態 API 皆須 200 正常回應
    s = client.get("/api/settings").json()
    assert s["wd_ready"] is False
    assert s["ai_wd_ready"] is False
    assert isinstance(s["ollama_ready"], bool)
    assert isinstance(s["ffmpeg_ready"], bool)
    assert client.get("/api/media").status_code == 200
    assert client.get("/api/tags").status_code == 200
    assert client.get("/api/ai/status").status_code == 200
    assert client.get("/api/ai/wd/status").status_code == 200

    # 校驗 non-HTTPS tailscale_origin 被拒絕
    assert client.patch("/api/settings", json={"tailscale_origin": "http://example.com"}).status_code == 400

    # 本機可更新完整部署欄位
    r_patch = client.patch(
        "/api/settings",
        json={
            "tailscale_origin": "https://demo-pc.example.ts.net:8443/",
            "local_self_ips": ["100.64.0.10"],
            "allowed_ips": ["100.64.0.10", "100.64.0.20"],
            "ai_ollama_bin": "",
            "ai_ollama_models_dir": "",
            "ai_wd_model_dir": "./models/custom-wd",
            "ai_auto_start_ollama": False,
        },
    )
    assert r_patch.status_code == 200
    s2 = client.get("/api/settings").json()
    assert s2["tailscale_origin"] == "https://demo-pc.example.ts.net:8443"
    assert "127.0.0.1" in s2["local_self_ips"]
    assert "100.64.0.10" in s2["local_self_ips"]
    assert "100.64.0.20" in s2["allowed_ips"]
    assert s2["ai_wd_model_dir"] == "./models/custom-wd"

    # 非本機已配對裝置不可修改本機路徑或遠端網址
    pair = client.post("/api/auth/pair/start").json()
    phone = TestClient(app, client=("127.0.0.1", 50001))
    ph_headers = {"X-Forwarded-For": "100.64.0.20"}
    assert phone.post(
        "/api/auth/pair/complete",
        json={"code": pair["code"], "password": "WhiteboardPass123!", "device_name": "DemoPhone"},
        headers=ph_headers,
    ).status_code == 200
    assert phone.patch(
        "/api/settings",
        json={"tailscale_origin": "https://evil.example.com"},
        headers=ph_headers,
    ).status_code == 403
    assert phone.patch(
        "/api/settings",
        json={"ai_ollama_bin": "/tmp/fake"},
        headers=ph_headers,
    ).status_code == 403
    assert phone.patch(
        "/api/settings",
        json={"ai_provider": "openai_compat"},
        headers=ph_headers,
    ).status_code == 403
    assert phone.patch(
        "/api/settings",
        json={"ai_openai_api_key_env": "OPENAI_API_KEY"},
        headers=ph_headers,
    ).status_code == 403
    db.close()


def test_doctor_json_report():
    import doctor

    report = doctor.run_doctor()
    for key in ("os", "python", "paths", "packages", "network", "media_tools", "gpu", "ai_provider", "ollama", "wd_tagger", "tailscale"):
        assert key in report
    assert "recommended_tier" in report["gpu"]
    assert "entry_recommendation" in report["os"]
    assert "healthy_for_gallery" in report
