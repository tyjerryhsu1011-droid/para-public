# 遠端 VPN（Tailscale）與手機端設定指南

> **安全原則**：切勿將 Para 直接綁定 `0.0.0.0` 並透過路由器轉埠暴露至公開網際網路。請一律透過 **Tailscale 私人加密網路＋Tailscale Serve HTTPS 反向代理**，搭配 Para 的 IP 白名單、配對碼與主密碼多層防護。

---

## 一、建立 Tailscale 私人網路

1. 前往 <https://tailscale.com> 註冊免費個人帳號（支援 Google / GitHub / Apple 等登入）。
2. 在**電腦**與**手機**分別安裝 Tailscale App，並登入同一個帳號，讓兩台裝置加入同一個 Tailnet。
3. 打開 Tailscale 管理後台 **DNS** 頁面：
   - 確認 **MagicDNS** 已開啟。
   - 開啟 **HTTPS Certificates**（讓 `tailscale serve` 能自動簽發有效 TLS 憑證）。
4. 在 Tailscale 後台或 App 中記下你的兩組資訊：
   - **電腦的 Tailscale IP**（例如 `100.x.y.10`）
   - **手機的 Tailscale IP**（例如 `100.x.y.20`）
   - **電腦的 MagicDNS 完整網域名稱**（例如 `your-pc.tailnet.ts.net`）

---

## 二、開啟本機 HTTPS 反向代理（Tailscale Serve）

在電腦終端機執行：

```bash
tailscale serve --bg --https=8443 http://127.0.0.1:8788
```

執行後確認狀態：

```bash
tailscale serve status
```

你應該會看到類似 `https://your-pc.tailnet.ts.net:8443` 指向 `http://127.0.0.1:8788` 的紀錄。

> 若你修改了 Para 的本機連接埠（例如改成 `8799`），請同步把指令尾端的 `8788` 改為你的連接埠。

---

## 三、在 Para 本機設定頁填入白名單與 HTTPS 網址

1. 在**電腦本機瀏覽器**打開 `http://127.0.0.1:8788` 並解鎖。
2. 打開「設定 → **本機路徑與遠端存取**」：
   - **Tailscale HTTPS 網址**：填入 `https://your-pc.tailnet.ts.net:8443`
   - **允許連線 IP 白名單**：填入 `127.0.0.1, ::1, <電腦 Tailscale IP>, <手機 Tailscale IP>`（逗號分隔；若手機走 IPv6 也可一併填入 `fd7a:...`）
   - **本機電腦 IP（選填）**：預設保留 `127.0.0.1, ::1`（不建議將手機 IP 填入此欄，以免手機被視為電腦本機而獲得設定修改權限）
3. 點擊「儲存本機與遠端設定」。
4. 回到「設定 → 裝置與手機配對」，點擊「**配對手機**」即可產生 QR Code 與 6 位數一次性配對碼（3 分鐘有效）。

---

## 四、手機端使用方式

### Android（原生 APK，推薦）
- **系統需求**：**Android 11+**（`minSdk 30`）
- **連線要求**：強制走 **`https://`**（搭配 Tailscale Serve 自動憑證）
- **安裝與配對步驟**：
  1. 確認本發行包提供預編 `Para.apk`（位於 `android/build/Para.apk` 或 `dist/Para.apk`），可於電腦「設定 → Android App」點擊下載，或直接傳輸至手機安裝（需允許「安裝未知應用程式」）。
  2. 確認手機的 Tailscale VPN 已開啟。
  3. 開啟 Para App，輸入：
     - **伺服器網址**：`https://your-pc.tailnet.ts.net:8443`
     - **6 位數配對碼**：電腦端剛產生的配對碼
     - **主密碼**：你的 Para 主密碼
  4. 配對完成後即可依提示啟用原生指紋解鎖，並可從其他 App（如瀏覽器、社群 App）透過 Android「分享 → Para」直接盲投下載網址。
- **如需自行重新編譯 APK**：請參考 `android/build_apk.ps1` 與 [docs/AI_DEPLOY_GUIDE.md](AI_DEPLOY_GUIDE.md) 的工具鏈環境變數說明（`PARA_ANDROID_TOOLCHAIN`、`ANDROID_HOME`、`JAVA_HOME`）。

### iOS（Safari＋主畫面 PWA 替代方案）
因 iOS 平台限制，目前不提供原生 IPA，建議使用 **Safari PWA**：
1. 確認 iPhone 的 Tailscale VPN 已開啟。
2. 用 Safari 打開 `https://your-pc.tailnet.ts.net:8443`。
3. 依畫面完成 6 位數配對碼＋主密碼綁定（綁定後可在設定頁新增 WebAuthn Passkey，以 Face ID / Touch ID 解鎖）。
4. 點擊 Safari 下方「分享 → **加入主畫面**」，之後即可像獨立 App 一樣全螢幕開啟。

> **iOS PWA 與 Android APK 差異**：
> - iOS PWA **沒有**系統分享面板背景盲投（需打開網頁貼上網址）。
> - iOS PWA 使用瀏覽器 Passkey，而非原生 `AndroidKeyStore` 加密殼層與 `FLAG_SECURE` 防截圖保護。

---

## 五、瀏覽器 Cookies 匯出教學（選配）

部分圖影網站需要登入或年齡驗證才能下載原圖或影片：
1. 在桌面瀏覽器安裝支援 **Netscape HTTP Cookie File** 格式的開源匯出擴充功能（例如 *Get cookies.txt LOCALLY*）。
2. 登入目標網站後匯出 `cookies.txt`。
3. 打開 Para「設定 → 網站 Cookie」，上傳 `.txt` 檔案或直接貼上內容儲存。
4. 若出現無法下載原圖的情況，請重新登入網站並匯出更新一次 Cookies。

> **安全提醒**：`cookies.txt` 等同你的網站登入狀態，僅限存放在本機 `data/cookies.txt`，請勿傳送給他人或提交進任何 Git 倉庫。
