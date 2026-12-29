# 模型來源與硬體分級指南

> 本白板版 **不夾帶任何 AI 模型權重檔**。以下僅提供官方來源連結與本機放置方式；所有 AI 功能皆為選配，不安裝模型仍可完整使用純圖庫模式。

---

## 一、WD-Eva02-Large-Tagger-v3（推薦優先啟用，免獨顯）

用途：二次元與插畫特徵詞條萃取、全庫詞條統計、即時試算與純程式碼秒級自動分類。預設以 **CPU（`onnxruntime`）** 執行，完全不佔用顯示卡 VRAM，不會與 Ollama 搶顯存，且閒置超過 3 分鐘自動釋放記憶體。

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
- **驗證方式**：執行 `uv run python doctor.py`，看到 `WD-Eva02 : 就緒` 即完成。

---

## 二、Ollama（視覺分類、對話與文字擴寫）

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

## 三、依顯示卡 VRAM 分級推薦模型

> Ollama 模型生態更新快速，下表為常見分級參考。你可隨時替換為任何 Ollama 支援的視覺模型（含 multimodal projector）或純文字寫手模型；Para 會自動掃描 `manifests` 與 `manifests-v2` 並依視覺能力分組顯示。

| 顯卡 VRAM 檔位 | 建議模式 | 視覺看圖模型參考 | 純文字寫手模型參考 |
| :--- | :--- | :--- | :--- |
| **無獨顯 / < 6 GB** | 純圖庫或純 WD-Eva02 CPU | 略過（或僅試用極輕量 2B–3B 視覺模型） | 略過 |
| **6–8 GB VRAM** | 單模型輪流載入 | `ollama pull qwen2.5vl:3b` 或 `gemma3:4b` | `ollama pull qwen2.5:7b` |
| **10–12 GB VRAM** | 標準個人主力 | `ollama pull qwen2.5vl:7b` 或 `gemma3:12b` | `ollama pull qwen2.5:14b` |
| **16 GB VRAM** | 高品質辨識與寫作 | `ollama pull qwen2.5vl:7b` / 12B–14B 視覺模型（Q4_K_M） | 14B–22B 寫手模型（Q4_K_M） |
| **24 GB+ VRAM** | 旗艦本地體驗 | 27B–32B 級視覺模型（Q4_K_M） | 24B–32B 級寫手模型（Q4_K_M） |

> **如何拉取模型**？在終端機執行：
> ```bash
> ollama pull <模型名稱>
> ```
> 下載完成後回到 Para「AI 中心 → 模型切換」，點擊對應的**看圖模型**或**寫手模型**標籤即可立即切換；留空「寫手模型」則預設與看圖模型共用同一顆。

---

## 四、如何自行替換或新增自訂模型

1. 若你在 Ollama 使用 `ollama create my-model -f Modelfile` 建立自訂量化或微調模型，Ollama 0.40+ 會將索引寫入 `manifests-v2/ollama.com`，Para 已內建雙目錄掃描，重開「AI 中心」即可看到。
2. 若想更改模型存放硬碟（避免塞爆系統碟 C:）：
   - 設定系統環境變數 `OLLAMA_MODELS=/path/to/ollama_models` 並重啟 Ollama，或
   - 在 Para 網頁「設定 → 本機路徑與遠端存取 → Ollama 模型資料夾」指定新路徑。
3. 本專案預設關閉 `ai_auto_start_ollama`（避免未安裝時報錯）。若你已安裝 Ollama 且希望由 Para 按需自動啟動，可於 `data/config.json` 將 `"ai_auto_start_ollama"` 改為 `true`。
