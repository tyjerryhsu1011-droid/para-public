// 獨立頂層 Markdown 互動引擎寫法教學彈窗（關閉直回原編輯狀態）

import { bindMarkdownCopyButtons, renderMarkdown } from '../../ui/markdown.js';
import {
  buildFormatContractText,
  getAuctionDemoTemplate,
  getBlankSkeletonTemplate,
} from './engine_core.js';

const GUIDE_MARKDOWN = `# 互動引擎寫法教學

互動引擎會把**變數狀態交給程式管理**，讓本機語言模型專心寫劇情與判斷事件，避免忘記數值或算錯加減。

---

## 一、運作流程

1. 送出前，系統會**原地替換**手寫框內已宣告的 \`{變數鍵名}\`（未宣告的 \`{}\` 保持原樣）。
2. 自動在提示詞尾端附加 **【當前系統狀態】** 與可選的 **【輸出格式契約】**。
3. 模型依序輸出：
   - \`<thought>\`：隱藏思考與條件檢查（不混入正文，可在回覆列點「小抄」查看）
   - \`<state>\`：JSON 狀態更新（數值一律優先用 \`鍵名_delta\`，由程式精算加減）
   - \`<reply>\`：即時逐字顯示的正式台詞與劇情

---

## 二、變數欄位說明

| 欄位 | 說明 | 建議填法 |
| :--- | :--- | :--- |
| 鍵名 \`key\` | 程式與 JSON 用識別碼 | 簡短英文 \`snake_case\`，如 \`hp\`、\`trust\` |
| 類型 | \`進度條\` / \`數值\` / \`文字\` | 0~100 選進度條；金額／回合選數值；階段選文字 |
| 上下限 | 程式自動夾住不爆表 | 進度條預設 \`0 ~ 100\` |
| 隨機區間 | 開局或「重開一局」時重骰 | 例：隱藏底價 \`220 ~ 480\` |
| 絕密 | 預設隱藏不顯示在狀態條 | 按「揭曉絕密」或結算時可看 |

---

## 三、防呆鐵律：規則 0 ＋ 兩步思考檢查

本機模型最常在開場第一句就亂加／亂減數值。請務必把手寫提示詞加上這兩段：

\`\`\`text
【規則 0（最重要）】
開場介紹或本輪未觸發關鍵事件時，所有 _delta 一律保持 0，不得隨意變動數值。

【兩步思考檢查（寫在 <thought> 內）】
1. 本輪玩家行動是否確實觸發了規則條件？
2. 若觸發，合理變化量為何？若未觸發，直接輸出 0。
\`\`\`

---

## 四、標準輸出標籤範本

\`\`\`xml
<thought>
檢查 1：玩家剛進入場景，未觸發議價條件。
檢查 2：全部 delta 維持 0。
</thought>
<state>
{"trust_delta": 0, "status": "進行中"}
</state>
<reply>
這裡放給玩家閱讀的正式對話與劇情。
</reply>
\`\`\`

> 不想手寫？回到預設組列表選內建的 **「提示詞高手」**，直接描述你想玩的規則，它會幫你輸出變數表與完整提示詞！`;

export function openEngineGuideModal({
  engineCfg,
  icons,
  onInsertSkeleton,
  onLoadDemo,
  toast,
} = {}) {
  const overlay = document.createElement('div');
  overlay.className = 'modal-overlay aie-guide-overlay';
  overlay.innerHTML = `
    <div class="sheet aie-guide-sheet" role="dialog" aria-modal="true" aria-label="互動引擎寫法教學">
      <div class="sheet-header">
        <h2 class="sheet-title">互動引擎寫法教學</h2>
        <button type="button" class="icon-btn" id="aie-guide-close" aria-label="關閉">${icons?.close || '×'}</button>
      </div>
      <div class="sheet-body aie-guide-body">
        <div class="ai-msg-body">${renderMarkdown(GUIDE_MARKDOWN)}</div>
      </div>
      <div class="sheet-footer aie-guide-footer">
        <button type="button" class="btn btn-ghost btn-sm" id="aie-guide-copy-fmt">複製格式指令</button>
        <button type="button" class="btn btn-secondary btn-sm" id="aie-guide-skeleton">插入空白骨架</button>
        <button type="button" class="btn btn-primary btn-sm" id="aie-guide-demo">載入拍賣示範</button>
      </div>
    </div>
  `;

  document.body.appendChild(overlay);
  bindMarkdownCopyButtons(overlay, toast);

  const close = () => {
    overlay.remove();
    document.removeEventListener('keydown', onKey);
  };
  const onKey = (e) => {
    if (e.key === 'Escape') {
      e.stopPropagation();
      close();
    }
  };
  document.addEventListener('keydown', onKey, true);

  overlay.addEventListener('click', (e) => {
    if (e.target === overlay) close();
  });
  overlay.querySelector('#aie-guide-close')?.addEventListener('click', close);

  overlay.querySelector('#aie-guide-copy-fmt')?.addEventListener('click', async () => {
    try {
      await navigator.clipboard.writeText(buildFormatContractText(engineCfg));
      toast?.('已複製格式指令');
    } catch {
      toast?.('複製失敗', true);
    }
  });

  overlay.querySelector('#aie-guide-skeleton')?.addEventListener('click', () => {
    onInsertSkeleton?.(getBlankSkeletonTemplate());
    close();
    toast?.('已插入空白骨架');
  });

  overlay.querySelector('#aie-guide-demo')?.addEventListener('click', () => {
    onLoadDemo?.(getAuctionDemoTemplate());
    close();
    toast?.('已載入拍賣示範');
  });
}
