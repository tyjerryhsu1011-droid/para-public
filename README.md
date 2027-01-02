# Para（公開白板版）

> **本機優先的私密媒體收藏架**：零帳號、零雲端上傳、支援密碼／Passkey／Android 原生指紋鎖、標籤與邏輯門整理、網頁連結收錄，以及選配的本機離線 AI 標註與創作輔助。

本發行版為 **完全去識別化白板版本**（`MIT` 授權），已與個人主線分流，定位為**模型無關的私密媒體與 AI 互動底座**——不含任何個人設定、金鑰、媒體檔或大型 AI 模型權重。

> **關於本機模型推薦定位**：文件內提及的選配本機方案（Ollama ＋ WD-Eva02／Camie v2）原始出發點是 **NSFW／無審查、完全離線的本地功能服務**。若你要接的是其他一般用途、SFW 或自選決策模型，可透過內建 `ai_provider: "openai_compat"` 統一轉接介面直接接入（詳見 [docs/MODEL_ADAPTERS.md](docs/MODEL_ADAPTERS.md)）。

---

## 核心特色

- **本機私密安全**：預設僅綁定 `127.0.0.1:8788` 與 IP 白名單；密碼採 Argon2id 雜湊，遠端手機強制走 HTTPS（建議搭配 Tailscale Serve）與閒置自動上鎖。
- **三種開箱模式**：
  - **純圖庫模式（零 GPU 門檻）**：安裝完即可瀏覽、上傳、建標籤、霧化預覽、邏輯門篩選、資源回收區、斷線防清保護與網址下載。
  - **本機無審查／離線 AI 模式（選配）**：可自行放入 WD-Eva02／Camie ONNX 模型做純 CPU 特徵標註與規則分類，或連接本機 Ollama（適合 NSFW／完全離線工作流）。
  - **白板轉接模式（接任意決策模型）**：內建 `openai_compat` 接口（支援 LM Studio、vLLM、`llama.cpp` server、LiteLLM、OpenAI、Gemini 等）與標準標籤寫入 API，專供 AI 部署代理直接適配。
- **完整格式相容**：內建 `imageio-ffmpeg` 自動處理影片縮圖與中繼資料，內建 `pillow-heif` 支援 iPhone `.heic` / `.heif` 照片。
- **跨平台與手機協作**：Windows 提供系統匣（`start_para.bat` / `run_para.pyw`）；macOS / Linux / 無頭伺服器提供純 CLI 模式（`run_cli.py`）；手機支援 Android 11+ 原生 APK（分享面板盲投＋硬體指紋鎖）與 iOS PWA。

---

## 系統需求

| 項目 | 最低需求（純圖庫模式） | 建議規格（含本機 AI） |
| :--- | :--- | :--- |
| 作業系統 | Windows 10/11（亦支援 macOS / Linux） | Windows 10/11 x64 |
| Python 環境 | Python 3.11+（建議使用 `uv` 自動管理） | 同左 |
| 記憶體 | 4 GB RAM | 16–32 GB RAM |
| 顯示卡 | 不需要 | NVIDIA GPU 8GB+ VRAM（見 [docs/MODELS.md](docs/MODELS.md)） |
| 硬碟空間 | 約 500 MB（不含你的圖影） | 額外預留 2–30 GB 存放選配模型 |

---

## 5 分鐘快速開始

> 若你希望由 **AI 代理（Codex / Claude / Antigravity 等）** 幫你自動檢測硬體與完成部署，請直接叫它閱讀 [docs/AI_DEPLOY_GUIDE.md](docs/AI_DEPLOY_GUIDE.md)。

### 1. 準備純英文安裝路徑
請將本專案放在**不含中文與特殊符號**的路徑（例如 `C:\Apps\para-public` 或 `D:\Apps\para-public`），避免 Windows 批次檔或部分命令列工具遇到編碼問題。

### 2. 安裝 `uv` 並同步套件
在專案根目錄開啟終端機執行：

```powershell
# 若尚未安裝 uv（Windows PowerShell）
winget install --id=astral-sh.uv -e

# 建立 .venv 並安裝所有依賴（預設 CPU 版 onnxruntime，零顯卡門檻）
uv sync
```

### 3. 執行環境體檢
- **Windows**：雙擊 `check_env.bat`（或終端機執行 `uv run python doctor.py`）
- **macOS / Linux**：執行 `uv run python doctor.py`

系統會自動檢查 Python、套件、`ffmpeg`、連接埠 `8788`、GPU VRAM、Ollama、WD 模型與 Tailscale 狀態。

### 4. 啟動服務並初始化主密碼
- **Windows（桌面系統匣）**：雙擊 `start_para.bat`
- **macOS / Linux / 無頭伺服器**：`uv run python run_cli.py`

瀏覽器打開 `http://127.0.0.1:8788`，依照畫面提示建立**主密碼（至少 8 碼）**即可開始使用。媒體庫預設位於 `./library`（可在網頁「設定 → 本機路徑與遠端存取」修改為任意資料夾）。

---

## 日常使用指南

### 1. 分類、標籤與邏輯門
- 直接把圖片或影片放進媒體庫資料夾，或在網頁按「新增」上傳／貼上網址下載。
- 透過「標籤中心」建立階層標籤、別名與色彩；系統會自動為影片與動態圖加上格式標籤。
- 使用「邏輯門」可設定交集（AND）、聯集（OR）與排除（NOT）條件，動態彙整跨標籤內容。

### 2. WD 純碼自動分類（選配，免顯卡）
依 [docs/MODELS.md](docs/MODELS.md) 下載 `model.onnx` 與 `selected_tags.csv` 放入 `./models/wd-eva02-large-tagger-v3/`，即可於「AI 中心」使用純 CPU 特徵萃取、全庫詞條出現率統計、即時試算與零大模型秒級規則分類。

### 3. 視覺分類與文字擴寫（選配，需 Ollama）
安裝 Ollama 並拉取符合你顯卡 VRAM 的模型（推薦檔位見 [docs/MODELS.md](docs/MODELS.md)），於「AI 中心 → 模型切換」即可選擇看圖模型與寫手模型，並可在微調視窗自訂前置提示詞。

### 4. 匯入瀏覽器 Cookies（下載需登入內容）
1. 以瀏覽器擴充功能匯出 **Netscape HTTP Cookie File（`.txt`）** 格式。
2. 進入 Para「設定 → 網站 Cookie」，上傳檔案或直接貼上文字儲存。
3. Cookies 僅存於本機 `data/cookies.txt`，不會上傳至任何第三方；如需撤銷，點擊「清除」即可。

### 5. 手機遠端連線（Tailscale VPN）
詳細設定與安全白名單說明請見 [docs/VPN_AND_MOBILE.md](docs/VPN_AND_MOBILE.md)。

### 6. 備份與遷移
只需要備份以下兩個項目即可完整遷移：
1. **媒體庫資料夾**（預設 `./library`，或你在設定中指定的資料夾）。
2. **`./data/` 資料夾**（包含 `para.db` 標籤與分類資料庫、`config.json` 設定與 `covers/` 封面）。

> 遷移到新電腦後，若需要繼續使用手機連線，請在新電腦確認 Tailscale 網址與 IP 白名單。`data/config.json` 與 `data/cookies.txt` 含本機金鑰與憑證，**切勿上傳至公開 Git 倉庫**。

---

## 常見問題排錯

| 問題情境 | 解決方式 |
| :--- | :--- |
| Windows 雙擊 `.bat` 閃退或找不到路徑 | 確認資料夾位於純英文路徑，且已先執行過 `uv sync`；可改用 `check_env.bat` 查看錯誤訊息。 |
| 防毒軟體誤報攔截 `pythonw.exe` 或 `yt-dlp` | 本工具完全開源可檢視，請確認安裝自官方 `uv` 與本專案後，自行決定是否將專案資料夾加入例外清單。 |
| 某影音網站突然下載失敗 | 影音平台常改版反爬蟲，Windows 雙擊 `update_downloaders.bat`（或執行 `uv sync --upgrade-package yt-dlp --upgrade-package gallery-dl`）即可更新。 |
| 連接埠 `8788` 被佔用 | 執行 `doctor.py` 確認；關閉衝突程式，或修改 `data/config.json` 的 `"port"` 為其他埠號（如 `8799`）。 |
| 打開 AI 中心顯示「純圖庫模式」 | 這是正常的安全零預設狀態。若需 AI 功能，請參考 [docs/MODELS.md](docs/MODELS.md) 安裝 Ollama 或放置 WD-Eva02 模型。 |

---

## 進階文件

- [docs/MODEL_ADAPTERS.md](docs/MODEL_ADAPTERS.md) — **白板化模型轉接規格書**（OpenAI-compatible 接口、環境變數金鑰、自訂標註／決策模型 API 契約，專供 AI Agent 接線）
- [docs/MODELS.md](docs/MODELS.md) — 本機 NSFW／無審查離線模型定位說明、WD-Eva02 與 Ollama 官方來源與 VRAM 檔位參考
- [docs/VPN_AND_MOBILE.md](docs/VPN_AND_MOBILE.md) — Tailscale HTTPS 反代、Android APK（Android 11+）與 iOS PWA 設定教學
- [docs/AI_DEPLOY_GUIDE.md](docs/AI_DEPLOY_GUIDE.md) — 專為 AI 部署代理撰寫的結構化自適應部署規格書

---

## 授權與免責聲明

- 本專案程式碼以 [MIT License](LICENSE) 授權釋出，**不包含**任何第三方 AI 模型權重、`ffmpeg` 二進位檔（安裝時由 `imageio-ffmpeg` 依其授權自動取得）或受版權保護之媒體檔案。
- 本工具為本機離線管理與輔助工具，使用者應自行遵守所在地區之法律法規與各網站服務條款，並妥善保管個人密碼、Cookies 與備份資料。
