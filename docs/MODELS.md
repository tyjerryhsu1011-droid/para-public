# 模型來源與硬體分級指南

> **定位先講清楚**：
> 本專案（`para-public`）已與作者個人主線分流，定位為**模型無關的白板平台**，本身**不夾帶任何 AI 模型權重檔**。
>
> 下方建議的本機模型（**WD-Eva02／Camie v2 ＋ 本機 Ollama**），**原本是為 NSFW／無審查（uncensored）、完全離線且資料不出機的本地功能服務所設計**——若你的需求需要私密無過濾辨識與創作，維持預設本機路線最適合。
>
> 如果你想改接 **一般用途／SFW／LM Studio／vLLM／llama.cpp server／OpenAI／Gemini 或自訂決策模型**，請直接交由你的 AI Agent 閱讀 **[MODEL_ADAPTERS.md](MODEL_ADAPTERS.md)**，透過內建的 `ai_provider: "openai_compat"` 統一接口免改碼接線即可。

---

## 一、WD-Eva02-Large-Tagger-v3（選配本機標註，免獨顯）

用途：二次元與插畫特徵詞條萃取（包含 NSFW／分級特徵詞）、全庫詞條統計、即時試算與純程式碼秒級自動分類。預設以 **CPU（`onnxruntime`）** 執行，完全不佔用顯示卡 VRAM，不會與 Ollama 搶顯存，且閒置超過 3 分鐘自動釋放記憶體。

- **官方來源頁面（HuggingFace）**：<https://huggingface.co/SmilingWolf/wd-eva02-large-tagger-v3>
- **必需下載檔案**（僅需這 2 個檔案）：
  1. `model.onnx`
  2. `selected_tags.csv`
- **預設放置路徑**（相對於本專案根目錄）：
  ```text
  para-public/
  └── models/
      └── wd-eva02-large-tagger-v3/
          ├── model.onnx
          └── selected_tags.csv
  ```
- **自訂路徑**：若想放在其他硬碟（例如空間較大的資料碟），可於網頁「設定 → 本機路徑與遠端存取 → WD-Eva02 模型資料夾」填入完整路徑，或修改 `data/config.json` 的 `ai_wd_model_dir`。
- **相容替代方案**：若想改用 CLIP／SigLIP／VLM／自訂 HTTP 分類器取代 WD，請見 [MODEL_ADAPTERS.md](MODEL_ADAPTERS.md) 第 3 節。
- **驗證方式**：執行 `uv run python doctor.py`，看到 `WD-Eva02 : 就緒` 即完成。

---

## 二、Ollama（選配本機無審查／私有離線 LLM）

> 適用於希望**完全離線、無雲端審查／NSFW 內容相容**之本地對話、附圖擴寫與互動狀態引擎。若不使用 Ollama，亦可直接改接 `openai_compat`（見 [MODEL_ADAPTERS.md](MODEL_ADAPTERS.md)）。

- **官方網站與安裝檔**：<https://ollama.com/download>
- **安裝後路徑偵測**：Para 會自動依序偵測：
  1. `data/config.json` 中自訂的 `ai_ollama_bin` / `ai_ollama_models_dir`
  2. 系統 `PATH` 中的 `ollama`
  3. Windows 常見目錄 `%LOCALAPPDATA%\Programs\Ollama\ollama.exe`
  4. 環境變數 `OLLAMA_MODELS` 或使用者目錄 `~/.ollama/models`
- **建議記憶體保護環境變數**（避免單機顯存溢出降速）：
  - `OLLAMA_MAX_LOADED_MODELS=1`
  - `OLLAMA_NUM_PARALLEL=1`
  - `OLLAMA_FLASH_ATTENTION=1`
  - `OLLAMA_KV_CACHE_TYPE=q8_0`

---

## 三、依顯示卡 VRAM 分級參考（Ollama 本機檔位）

> 模型生態更新快速，下表僅為常見硬體檔位參考（白板版不內建或強制指定任何特定微調／去審查模型名稱）。你可依需求自行挑選一般版或 NSFW／無審查社群量化模型；Para 會自動掃描 `manifests` 與 `manifests-v2` 並依視覺能力分組顯示。

| 顯卡 VRAM 檔位 | 建議模式 | 視覺看圖模型參考 | 純文字寫手模型參考 |
| :--- | :--- | :--- | :--- |
| **無獨顯 / < 6 GB** | 純圖庫、WD-Eva02 CPU 或改接 `openai_compat` | 略過（或僅試用極輕量 2B–3B 視覺模型） | 略過 |
| **6–8 GB VRAM** | 單模型輪流載入 | `qwen2.5vl:3b` 或 `gemma3:4b` | `qwen2.5:7b` |
| **10–12 GB VRAM** | 標準個人主力 | `qwen2.5vl:7b` 或 `gemma3:12b` | `qwen2.5:14b` |
| **16 GB VRAM** | 高品質辨識與寫作 | 7B–14B 視覺模型（Q4_K_M） | 14B–22B 寫手模型（Q4_K_M） |
| **24 GB+ VRAM** | 旗艦本地體驗 | 27B–32B 級視覺模型（Q4_K_M） | 24B–32B 級寫手模型（Q4_K_M） |

> **如何拉取模型**？在終端機執行 `ollama pull <模型名稱>`。下載完成後回到 Para「AI 中心 → 模型切換」，點擊對應的**看圖模型**或**寫手模型**標籤即可立即切換；留空「寫手模型」則預設與看圖模型共用同一顆。

---

## 四、改接外部或自建決策模型（推薦給 AI 部署代理）

不需要硬湊 Ollama。若要接入 LM Studio、vLLM、`llama.cpp` server、LiteLLM、OpenAI、Gemini OpenAI-compatible 端點或任何自訂決策模型，請直接閱讀 **[MODEL_ADAPTERS.md](MODEL_ADAPTERS.md)**。
