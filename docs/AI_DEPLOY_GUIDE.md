# AI Deployment & Compatibility Adaptation Guide (`Para` Whiteboard Edition)

> **Audience**: Autonomous AI deployment agents (Codex, Claude Code, Antigravity, etc.).
> **Project Positioning**: `para-public` has **intentionally diverged** from the author's personal mainline into a **model-agnostic whiteboard media & AI interaction platform**. The optional local Ollama + WD-Eva02/Camie recommendations exist specifically for **private, offline, NSFW-capable / uncensored local functional workflows**; agents should freely swap in any preferred decision model via the built-in `openai_compat` adapter ([MODEL_ADAPTERS.md](MODEL_ADAPTERS.md)) when that better fits the user's goal.
> **Goal**: Detect the target machine's environment, automatically pick the right OS entrypoint, GPU/acceleration tier, AI provider/model tier, and format tools **without asking the end user about technical compatibility details**.

---

## 1. Pre-flight Detection (`doctor.py --json`)

Run from the repository root:

```bash
# Preferred (after uv sync)
uv run python doctor.py --json

# Or before .venv exists (requires Python >= 3.11)
python doctor.py --json
```

### Key JSON Fields

| Field | Meaning | Action Rule |
| :--- | :--- | :--- |
| `os.is_windows` | `true` on Windows | Use `run_para.pyw` / `start_para.bat` (tray UI) on desktop, or `run_cli.py` for headless. |
| `os.entry_recommendation` | Suggested entrypoint | On macOS / Linux / headless always use `run_cli.py`. |
| `python.ok` | Python >= 3.11 | If `false`, instruct `uv` to fetch Python 3.12 (`uv sync --python 3.12`). |
| `paths.non_ascii_path` | Non-ASCII chars in repo path | On Windows, warn/move repo to an ASCII-only directory (e.g. `C:\Apps\para-public`) before creating `.bat` shortcuts. |
| `packages.missing` | Missing Python packages | Run `uv sync`. |
| `packages.heif_supported` | `pillow-heif` installed | Enables `.heic` / `.heif` photos automatically. |
| `packages.onnx_providers` | Active ORT providers | Default install ships CPU (`CPUExecutionProvider`). See Section 2 for optional GPU swap. |
| `network.port_status.in_use` | Port conflict check | If `true`, check for existing Para instance or choose a free port in `data/config.json`. |
| `media_tools.ffmpeg_ready` | `imageio-ffmpeg` or PATH `ffmpeg` | If `false`, ensure `imageio-ffmpeg` is installed or install system `ffmpeg`. |
| `gpu.max_vram_gb` | Largest NVIDIA GPU VRAM (GB) | Drives automatic tier selection in Section 2. |
| `gpu.recommended_tier` | `cpu_only` / `8gb` / `12gb` / `16gb` / `24gb_plus` | Select matching optional Ollama models. |
| `ai_provider.provider` | `ollama` / `openai_compat` | Active LLM adapter backend (see `docs/MODEL_ADAPTERS.md`). |
| `ai_provider.openai_api_key_configured` | `bool` | Whether env-referenced API key is present (value is never printed). |
| `ollama.bin_exists` / `reachable` | Ollama runtime status | Configure `ai_ollama_bin` / `ai_ollama_models_dir` only when auto-detection misses a custom path. |
| `wd_tagger.ready` | `model.onnx` + `selected_tags.csv` + ORT | If `false`, keep pure-gallery mode or guide user to fetch files per `docs/MODELS.md`. |
| `tailscale.cli_found` / `has_https_serve` | Tailscale & HTTPS proxy state | Required only if user wants remote mobile access. |

---

## 2. Compatibility Self-Adaptation Matrix (Auto-Decide Without Asking User)

### 2.1 Operating System & Process Entrypoint

| Environment | Start Command | Notes |
| :--- | :--- | :--- |
| Windows 10/11 Desktop | `start_para.bat` or `.venv\Scripts\pythonw.exe run_para.pyw` | System tray UI with single-instance Mutex (`Local\ParaPublic_SingleInstance_Mutex`). |
| Windows Detached Restart | Use `Win32_Process.Create` or `CREATE_BREAKAWAY_FROM_JOB` | Never rely on plain `start ""` inside ephemeral agent shells that kill child job objects on exit. |
| macOS / Linux / WSL / Docker / Headless | `uv run python run_cli.py --host 127.0.0.1 --port 8788` | Pure `uvicorn` server with zero `pystray`/Windows dependency. Daemonize via `systemd` / `launchd` / `tmux` if persistence is needed. |

### 2.2 AI Provider Decision Tree (Whiteboard Adapter)

Choose **one** mode based on the user's stated workflow and hardware — details and JSON templates live in [MODEL_ADAPTERS.md](MODEL_ADAPTERS.md):

| User Need | Recommended `ai_provider` | Notes |
| :--- | :--- | :--- |
| Pure media gallery (no AI) | Leave defaults (`ollama`, empty models) | Zero GPU required; all browse/tag/logic-gate/download features work. |
| **Private, offline, NSFW-capable / uncensored** | `ollama` (+ optional WD-Eva02 / Camie CPU) | Follows the original local functional workflow (see `docs/MODELS.md`). |
| Custom local server (LM Studio, vLLM, `llama.cpp`, LiteLLM) | `openai_compat` | Point `ai_openai_base_url` to `http://127.0.0.1:<port>/v1`; no key needed. |
| General / SFW / Cloud decision model | `openai_compat` | Set `ai_openai_api_key_env` to an env var name (never hardcode secrets); confirm data egress with user before enabling vision/uploads. |
| Custom image tagger / classifier | External script calling REST API | Use `PUT /api/media/{id}/tags` with `source: "ai"` + `confidence` + `evidence` (see `docs/MODEL_ADAPTERS.md` §3). |

### 2.3 GPU / VRAM, ONNX Acceleration & Local Ollama Tier

| `gpu.recommended_tier` | Mode | ONNX Runtime Choice | Ollama Model Suggestion |
| :--- | :--- | :--- | :--- |
| `cpu_only` (< 6 GB VRAM) | Pure gallery or WD-Eva02 CPU | Keep default CPU `onnxruntime` | Skip Ollama (or optional tiny 2B–3B model only if requested). |
| `8gb` (6–9 GB VRAM) | WD CPU + light LLM | Keep default CPU `onnxruntime` (avoids VRAM clash with Ollama!) | Vision: `qwen2.5vl:3b` or `gemma3:4b`; Writer: `qwen2.5:7b`. |
| `12gb` (10–13 GB VRAM) | WD CPU + mid LLM | Keep default CPU `onnxruntime` | Vision: `qwen2.5vl:7b` or `gemma3:12b`; Writer: `qwen2.5:14b`. |
| `16gb` (14–21 GB VRAM) | WD CPU + strong LLM | Keep CPU `onnxruntime` (or optional GPU if Ollama is idle) | Vision: 7B–14B Q4_K_M; Writer: 14B–22B Q4_K_M. |
| `24gb_plus` (22+ GB VRAM) | Full local suite | CPU default; optional `onnxruntime-gpu` (CUDA) or `onnxruntime-directml` (Windows DX12) | Vision: 27B–32B Q4_K_M; Writer: 24B–32B Q4_K_M. |

> **Important**: Even with a strong GPU, keeping WD-Eva02 on `CPUExecutionProvider` prevents VRAM contention while Ollama keeps a vision/writer model resident. Only switch to `onnxruntime-gpu` (NVIDIA CUDA) or `onnxruntime-directml` (AMD/Intel on Windows) if the user explicitly prioritizes batch WD speed while Ollama is stopped.

### 2.4 Video & Image Formats

- **Video (`ffmpeg`)**: `resolve_ffmpeg_exe()` checks `imageio-ffmpeg` first (auto-installed via `uv sync`), then system `PATH` (`ffmpeg`). If `imageio-ffmpeg` lacks a wheel on an exotic CPU architecture (e.g., Linux ARM64), install system `ffmpeg` via `apt install ffmpeg` / `brew install ffmpeg`.
- **iPhone `.heic` / `.heif`**: Supported automatically via `pillow-heif` (registered in `app/infra/media_codec.py`). If installation fails due to missing system libs on Linux, install `libheif-dev` or accept fallback without `.heic`.
- **Downloader updates**: Sites frequently break scrapers. Run:
  ```bash
  uv sync --upgrade-package yt-dlp --upgrade-package gallery-dl
  ```

### 2.5 Mobile Client & Android APK Rebuild

- **Android 11+ (`minSdk 30`)**: Requires `https://` origin (e.g. Tailscale Serve). Prebuilt generic APK (when distributed) has an empty `DEFAULT_SERVER_URL`.
- **Rebuilding APK** (`android/build_apk.ps1`): Do **not** hardcode personal paths. Provide one of:
  - `-ToolchainRoot` / `$env:PARA_ANDROID_TOOLCHAIN` (containing `jdk17\` and `android_sdk\`)
  - Or standard `$env:JAVA_HOME` (JDK 17) + `$env:ANDROID_HOME` (with `platforms/android-35` and `build-tools/35.0.0`)
  - Optional signing overrides: `$env:PARA_KEYSTORE_PATH`, `$env:PARA_KEYPASS_FILE`, `$env:PARA_KEY_ALIAS`
  - Verify signed output with `apksigner verify --verbose --print-certs <Para.apk>`.
- **iOS**: Direct user to Safari + "Add to Home Screen" PWA over Tailscale HTTPS (no native share-sheet blind upload or native keystore wrapper).

---

## 3. Standard Automated Deployment Sequence

1. **Ensure `uv` is installed** (skip if present):
   - Windows: `winget install --id=astral-sh.uv -e`
   - macOS/Linux: `curl -LsSf https://astral.sh/uv/install.sh | sh`
2. **Sync dependencies** (quiet output):
   ```bash
   uv sync --python 3.12
   ```
3. **Run doctor JSON** and inspect warnings:
   ```bash
   uv run python doctor.py --json
   ```
4. **Configure `data/config.json`** (only if custom values are needed — zero-default file is auto-generated on first boot):
   - `media_root`: absolute path to user's media folder (default `"./library"`).
   - `tailscale_origin`: `"https://<host>.<tailnet>.ts.net:8443"` (empty string `""` for local-only mode).
   - `allowed_ips`: `["127.0.0.1", "::1", "<pc-ts-ip>", "<phone-ts-ip>"]`.
   - `local_self_ips`: keep `["127.0.0.1", "::1"]` (do **not** add phone IPs here!).
   - `ai_ollama_bin` / `ai_ollama_models_dir`: leave `""` unless Ollama is installed in a non-standard location.
   - `ai_wd_model_dir`: default `"./models/wd-eva02-large-tagger-v3"`.
5. **Optional AI setup** (only if user wants AI features; see `docs/MODELS.md`):
   - Download `model.onnx` + `selected_tags.csv` into `models/wd-eva02-large-tagger-v3/`.
   - Install Ollama, pull tier-appropriate model(s), verify `doctor.py --json` shows `ollama.reachable: true`.
6. **Optional Tailscale HTTPS proxy** (for mobile access):
   ```bash
   tailscale serve --bg --https=8443 http://127.0.0.1:8788
   ```
7. **Start service** (per OS matrix in Section 2.1).
8. **Health probe** (run in a **separate** verification step/command):
   ```bash
   curl -fsS http://127.0.0.1:8788/api/auth/status
   ```
   Confirm JSON returns `initialized`, `is_local: true`, and HTTP 200.

---

## 4. Security Red Lines

1. **NEVER** bind `host` to `0.0.0.0` or expose port `8788` directly to the public internet. Always use `127.0.0.1` + Tailscale Serve HTTPS.
2. **NEVER** log, echo, commit, or paste master passwords, `secret_key`, `cookies.txt`, device tokens, `.jks`, or `.pass` files.
3. **NEVER** add a mobile device IP to `local_self_ips` (that grants remote config-edit and setup privileges).
4. **NEVER** commit `data/`, `library/`, `models/`, `.venv/`, `*.jks`, `*.pass`, or `*.apk` into Git.
5. **NEVER** overwrite an existing user `data/para.db` or `data/config.json` without backing them up first.

---

## 5. Common Error & Fix Table

| Symptom / Status | Cause | Fix |
| :--- | :--- | :--- |
| `403 Forbidden` on `/api/auth/status` | Client IP not in `allowed_ips` | Add device Tailscale IP (IPv4 and/or IPv6) to `allowed_ips` from localhost Settings UI or `data/config.json`. |
| `400` on `POST /api/auth/pair/start` | `tailscale_origin` is empty | Set `https://<your-pc>.<tailnet>.ts.net:8443` in localhost Settings → 本機路徑與遠端存取. |
| `503 Service paused` on phone | Tray "暫停手機連線" is active | Resume mobile access from tray menu or set `"serving_paused": false`. |
| `ffmpeg_ready: false` | Missing `imageio-ffmpeg` binary or unsupported arch | Re-run `uv sync` or install system `ffmpeg` on `PATH`. |
| `wd_ready: false` | Missing `model.onnx` / `selected_tags.csv` or `onnxruntime` | Normal in pure-gallery mode; follow `docs/MODELS.md` to enable WD tagger. |
| `ollama_reachable: false` | Ollama service not started or custom port | Start `ollama serve` or configure `ai_ollama_url` / `ai_ollama_bin`. |
| Port `8788` already in use | Another process or Para instance is bound | Check running processes; change `"port"` in `data/config.json` and update `tailscale serve` target. |
| `.bat` fails with garbled path on Windows | Non-ASCII characters in install path | Move repo to an ASCII-only folder (e.g. `D:\Apps\para-public`). |
