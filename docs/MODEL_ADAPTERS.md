# 白板化模型轉接規格書（AI Agent 接線指南）

> **適用對象**：自主部署與整合的 AI Agent（Codex、Claude Code、Antigravity 等）。
> **定位**：`para-public` 已與作者個人主線分流，定位為**模型無關（model-agnostic）的私密媒體與 AI 互動白板底座**。本文件定義如何免改核心程式碼，直接將任何偏好的對話／決策／標註模型接上本系統。

---

## 1. 與主線分流及本機模型定位說明

- 原始專案推薦的「本機 Ollama＋WD-Eva02／Camie v2」組合，是針對 **NSFW／無審查（uncensored）、完全離線、資料不出機** 的個人本地功能服務所設計。
- 在本公開白板版中，這些本機模型皆為**完全選配**：
  - 若使用者需求是 **NSFW／高度私密離線工作流**：維持預設 `ai_provider: "ollama"`（搭配本機模型與可選 WD/Camie CPU 標註，詳見 [MODELS.md](MODELS.md)）。
  - 若使用者需求是一般用途、SFW、企業／雲端 API、LM Studio、vLLM、`llama.cpp` server、LiteLLM 或自訂決策代理：直接切換至 **`ai_provider: "openai_compat"`**，即可完整沿用本系統的主頁 AI 對話、附圖擴寫、互動狀態引擎（`engine`）、防復讀煞車與背景續接。

---

## 2. 對話／創作／決策模型統一接口（`ai_provider`）

所有設定皆位於 `data/config.json`（或由本機 `PATCH /api/settings` 更新；遠端裝置改寫回傳 `403`）。

### 2.1 設定欄位契約

| 欄位 | 型別 | 預設值 | 說明 |
| :--- | :--- | :--- | :--- |
| `ai_provider` | `"ollama"` \| `"openai_compat"` | `"ollama"` | 選擇模型後端。`openai_compat` 相容任何標準 `/chat/completions`＋`/models` 端點。 |
| `ai_ollama_url` | `string` | `"http://127.0.0.1:11434"` | `ollama` 模式端點。 |
| `ai_model` | `string` | `""` | `ollama` 模式看圖／主模型名稱。 |
| `ai_expand_model` | `string` | `""` | `ollama` 模式獨立寫手模型（留空則沿用 `ai_model`）。 |
| `ai_openai_base_url` | `string` | `""` | `openai_compat` 基底 URL（**含 `/v1` 或對應前綴，不含尾斜線 `/chat/completions`**）。 |
| `ai_openai_api_key_env` | `string` | `""` | **環境變數名稱**（僅允許 `^[A-Z_][A-Z0-9_]*$`，例如 `"OPENAI_API_KEY"`）。**切勿將明文金鑰寫入設定檔**；API 與 `doctor.py` 僅回報布林 `api_key_configured`，絕不回傳密鑰。 |
| `ai_openai_model` | `string` | `""` | `openai_compat` 模型 ID（如 `"gpt-4o-mini"`、`"gemini-2.5-flash"`、`"local-model"`）。 |
| `ai_openai_vision` | `boolean` | `false` | `true` 時會將附圖轉為 OpenAI `image_url`（`data:image/jpeg;base64,...`）傳送；純文字決策模型保持 `false`。 |

> **相容協定**：`openai_compat` 會將系統內部訊息自動轉換為 OpenAI Chat Completions JSON，並以 SSE（`data: {...}`／`[DONE]`）逐字串流回前端，同時套用 `RepetitionLoopGuard` 防復讀煞車與中止訊號。

### 2.2 Agent 可直接套用的設定範例

#### 範本 A：本機 LM Studio / vLLM / llama.cpp server（免金鑰、資料不出機）

```json
{
  "ai_provider": "openai_compat",
  "ai_openai_base_url": "http://127.0.0.1:1234/v1",
  "ai_openai_api_key_env": "",
  "ai_openai_model": "your-local-model-id",
  "ai_openai_vision": false
}
```

#### 範本 B：雲端／代理 OpenAI-compatible 決策模型（金鑰走環境變數）

啟動服務前先於環境注入金鑰（如 `export PARA_LLM_API_KEY="sk-..."` 或 PowerShell `$env:PARA_LLM_API_KEY="..."`），再寫入：

```json
{
  "ai_provider": "openai_compat",
  "ai_openai_base_url": "https://api.example.com/v1",
  "ai_openai_api_key_env": "PARA_LLM_API_KEY",
  "ai_openai_model": "chosen-decision-model",
  "ai_openai_vision": true
}
```

> **資料外流提示**：從本機 `ollama` 切換到外部雲端 `openai_compat` 前，AI Agent 必須確認使用者已同意將對話內容（以及在 `ai_openai_vision: true` 時的附圖）送往第三方端點。

#### 範本 C：本機 Ollama（NSFW／無審查或離線私有工作流）

```json
{
  "ai_provider": "ollama",
  "ai_ollama_url": "http://127.0.0.1:11434",
  "ai_model": "<your-vision-model>",
  "ai_expand_model": "<optional-writer-model>"
}
```

---

## 3. 自訂標註／分類決策模型接線契約（替代 WD／Camie）

若部署端想用 **CLIP／SigLIP、YOLO、多模態 VLM、雲端分類 API 或自訂 Python 決策腳本** 取代預設的 WD-Eva02／Camie v2，不需修改 `para-public` 核心，只需透過現有 REST API 注入決策結果即可：

1. **列舉待標註媒體**：`GET /api/media?untagged=1`（取得 `items[].id` 與 `stream_url`）
2. **讀取／建立標籤**：`GET /api/tags`、`POST /api/tags`（`{"name": "..."}`）
3. **寫入 AI 決策標籤（保留來源與信心值，供使用者在檢視器逐一審核）**：
   - `PUT /api/media/{media_id}/tags`
   - 傳入 `tag_entries`：
     ```json
     {
       "tag_entries": [
         {
           "tag_id": "tag_xxxxxxxx",
           "source": "ai",
           "confidence": 0.87,
           "evidence": "custom-model:label_name"
         }
       ]
     }
     ```
   - 若要批次套用或回復大量標籤，請使用單一交易原子端點 `POST /api/media/tags/batch` 或 `POST /api/media/tags/batch-restore`。
4. **寫入文字摘要／解析備註**：
   - `PATCH /api/media/{media_id}/note`（`{"note": "..."}`，上限 500 字，刪除救回與外部改檔名皆會完整保留）。
5. **（進階選配）原生特徵詞表相容**：
   - 若替代模型為 ONNX 圖片標籤器且想直接沿用「邏輯門／詞條統計／試算」介面，只需輸出 `model.onnx` 與含 `name`（及可選 `category`）欄位的 `selected_tags.csv`，並將 `ai_wd_model_dir` 指向該目錄即可。

> 透過 `source: "ai"` 寫入的標籤，在前端會自動享有：AI 待審核計數、低信心排序、檢視器右側逐一「正確／移除並否決」、以及整批原子復原。

---

## 4. 部署 Agent 驗證指令

```bash
# 1. 檢查環境與目前 AI 後端狀態（不洩漏金鑰）
uv run python doctor.py --json

# 2. 帶 session 驗證健康檢查（GET /api/ai/status?health=1）
#    確認 health.provider / health.reachable / health.model_installed / health.api_key_configured
```

### 常見接線錯誤對照

| 訊息／現象 | 原因 | 修正方式 |
| :--- | :--- | :--- |
| `ai_openai_api_key_env 須為大寫環境變數名稱` | 誤把明文金鑰填入欄位或格式錯誤 | 改填變數名（如 `OPENAI_API_KEY`），將實際密鑰放進系統環境變數。 |
| `尚未設定 ai_openai_base_url` | 已切到 `openai_compat` 但未填端點 | 填入含 `/v1` 之基底 URL（如 `http://127.0.0.1:1234/v1`）。 |
| `OpenAI-compatible 端點暫無回應` | 服務未啟動、URL 多了 `/chat/completions` 或缺 `/v1` | 移除尾端 `/chat/completions` 並確認 `{base_url}/models` 可達。 |
| `403 切換 AI 模型後端僅限本機操作` | 從手機或遠端 IP 呼叫設定 API | 改由本機 `127.0.0.1` 或直接編輯 `data/config.json` 後重啟。 |
| 附圖請求被遠端模型拒絕 | 端點為純文字模型但開啟了 `ai_openai_vision` | 將 `ai_openai_vision` 設為 `false`（系統會自動改送文字提示＋既有標籤／備註）。 |
