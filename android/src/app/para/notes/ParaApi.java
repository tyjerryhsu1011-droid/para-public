package app.para.notes;

import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.URL;
import java.net.URLConnection;
import java.net.URLEncoder;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.List;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

import javax.net.ssl.HttpsURLConnection;
import javax.net.ssl.SSLException;

public final class ParaApi {
    private static final int CONNECT_TIMEOUT_MS = 8000;
    private static final int READ_TIMEOUT_MS = 15000;
    private static final String USER_AGENT = "ParaAndroid/1.4";
    private static final Pattern URL_PATTERN = Pattern.compile("https?://[^\\s<>\"'`]+", Pattern.CASE_INSENSITIVE);
    private static final Pattern TRAILING_PUNCT_PATTERN = Pattern.compile("[),.;!?]+$");

    private final String baseUrl;

    public ParaApi(String baseUrl) {
        this.baseUrl = VaultCrypto.normalizeUrl(baseUrl);
    }

    public static final class ApiException extends Exception {
        public final int status;

        public ApiException(int status, String message) {
            super(message);
            this.status = status;
        }
    }

    public static final class PairResult {
        public final String deviceId;
        public final String deviceName;
        public final String deviceToken;
        public final String sessionToken;
        public final String biometricToken;

        public PairResult(String deviceId, String deviceName, String deviceToken, String sessionToken, String biometricToken) {
            this.deviceId = deviceId;
            this.deviceName = deviceName;
            this.deviceToken = deviceToken;
            this.sessionToken = sessionToken;
            this.biometricToken = biometricToken;
        }
    }

    public static final class DropResult {
        public final String jobId;
        public final String urlHost;
        public final String targetLabel;

        public DropResult(String jobId, String urlHost, String targetLabel) {
            this.jobId = jobId;
            this.urlHost = urlHost;
            this.targetLabel = targetLabel;
        }
    }

    public static final class TagItem {
        public final String id;
        public final String name;
        public final int count;
        public String aiPrompt;
        public String aiRuleInclude;
        public String aiRuleExclude;
        public String aiRuleNotes;

        public TagItem(
                String id,
                String name,
                int count,
                String aiPrompt,
                String aiRuleInclude,
                String aiRuleExclude,
                String aiRuleNotes
        ) {
            this.id = id;
            this.name = name;
            this.count = count;
            this.aiPrompt = aiPrompt == null ? "" : aiPrompt;
            this.aiRuleInclude = aiRuleInclude == null ? "" : aiRuleInclude;
            this.aiRuleExclude = aiRuleExclude == null ? "" : aiRuleExclude;
            this.aiRuleNotes = aiRuleNotes == null ? "" : aiRuleNotes;
        }

        public boolean hasAiRule() {
            return !aiRuleInclude.trim().isEmpty()
                    || !aiRuleExclude.trim().isEmpty()
                    || !aiRuleNotes.trim().isEmpty()
                    || !aiPrompt.trim().isEmpty();
        }
    }

    public static String extractFirstUrl(String... texts) {
        if (texts == null) {
            return null;
        }
        for (String text : texts) {
            if (text == null || text.isEmpty()) {
                continue;
            }
            Matcher m = URL_PATTERN.matcher(text);
            if (m.find()) {
                String cleaned = TRAILING_PUNCT_PATTERN.matcher(m.group()).replaceAll("");
                if (!cleaned.isEmpty()) {
                    return cleaned;
                }
            }
        }
        return null;
    }

    public PairResult pairComplete(String code, String password, String deviceName) throws ApiException {
        try {
            JSONObject body = new JSONObject();
            body.put("code", code == null ? "" : code.trim());
            body.put("password", password == null ? "" : password);
            body.put("device_name", (deviceName == null || deviceName.trim().isEmpty()) ? "Android Device" : deviceName.trim());
            body.put("native_client", true);

            JSONObject res = requestJson("POST", "/api/auth/pair/complete", body, null, null);
            String deviceToken = res.optString("device_token", "");
            String sessionToken = res.optString("session_token", "");
            if (deviceToken.isEmpty() || sessionToken.isEmpty()) {
                throw new ApiException(500, "配對回應缺少裝置權杖，請確認電腦端為最新版本");
            }
            return new PairResult(
                    res.optString("device_id", ""),
                    res.optString("device_name", ""),
                    deviceToken,
                    sessionToken,
                    res.optString("biometric_token", "")
            );
        } catch (JSONException e) {
            throw new ApiException(0, "資料格式解析失敗");
        }
    }

    public String loginPassword(String deviceToken, String password) throws ApiException {
        try {
            JSONObject body = new JSONObject();
            body.put("password", password == null ? "" : password);
            JSONObject res = requestJson("POST", "/api/auth/login", body, deviceToken, null);
            String sessionToken = res.optString("session_token", "");
            if (sessionToken.isEmpty()) {
                throw new ApiException(500, "登入回應缺少工作階段權杖");
            }
            return sessionToken;
        } catch (JSONException e) {
            throw new ApiException(0, "資料格式解析失敗");
        }
    }

    public String nativeEnroll(String deviceToken, String sessionToken) throws ApiException {
        JSONObject res = requestJson("POST", "/api/auth/native/enroll", null, deviceToken, sessionToken);
        String bioToken = res.optString("biometric_token", "");
        if (bioToken.isEmpty()) {
            throw new ApiException(500, "無法取得硬體指紋憑證");
        }
        return bioToken;
    }

    public String nativeUnlock(String deviceToken, String biometricToken) throws ApiException {
        try {
            JSONObject body = new JSONObject();
            body.put("biometric_token", biometricToken == null ? "" : biometricToken);
            JSONObject res = requestJson("POST", "/api/auth/native/unlock", body, deviceToken, null);
            String sessionToken = res.optString("session_token", "");
            if (sessionToken.isEmpty()) {
                throw new ApiException(500, "解鎖回應缺少工作階段權杖");
            }
            return sessionToken;
        } catch (JSONException e) {
            throw new ApiException(0, "資料格式解析失敗");
        }
    }

    public void lockSession(String deviceToken, String sessionToken) throws ApiException {
        requestJson("POST", "/api/auth/lock", null, deviceToken, sessionToken);
    }

    public void lockSessionQuietly(String deviceToken, String sessionToken) {
        if (sessionToken == null || sessionToken.isEmpty()) {
            return;
        }
        try {
            lockSession(deviceToken, sessionToken);
        } catch (Exception ignored) {
        }
    }

    public DropResult blindDrop(String deviceToken, String url) throws ApiException {
        try {
            JSONObject body = new JSONObject();
            body.put("url", url);
            body.put("tag_ids", new JSONArray());
            JSONObject res = requestJson("POST", "/api/drop", body, deviceToken, null);
            return new DropResult(
                    res.optString("job_id", ""),
                    res.optString("url_host", ""),
                    res.optString("target_label", "無標籤")
            );
        } catch (JSONException e) {
            throw new ApiException(0, "資料格式解析失敗");
        }
    }

    public List<TagItem> listTags(String deviceToken, String sessionToken) throws ApiException {
        JSONObject res = requestJson("GET", "/api/tags", null, deviceToken, sessionToken);
        List<TagItem> items = new ArrayList<>();
        JSONArray tags = res.optJSONArray("tags");
        if (tags != null) {
            for (int i = 0; i < tags.length(); i++) {
                JSONObject t = tags.optJSONObject(i);
                if (t == null) {
                    continue;
                }
                String id = t.optString("id", "").trim();
                String name = t.optString("name", "").trim();
                int count = t.optInt("count", 0);
                String aiPrompt = t.optString("ai_prompt", "").trim();
                String inc = t.optString("ai_rule_include", "").trim();
                String exc = t.optString("ai_rule_exclude", "").trim();
                String nts = t.optString("ai_rule_notes", "").trim();
                if (!id.isEmpty() && !name.isEmpty()) {
                    items.add(new TagItem(id, name, count, aiPrompt, inc, exc, nts));
                }
            }
        }
        return items;
    }

    public String updateTagAiPrompt(
            String deviceToken,
            String sessionToken,
            String tagId,
            String promptText
    ) throws ApiException {
        try {
            String encodedId = URLEncoder.encode(tagId, StandardCharsets.UTF_8.name());
            JSONObject body = new JSONObject();
            body.put("prompt", promptText == null ? "" : promptText);
            JSONObject res = requestJson("PUT", "/api/tags/" + encodedId + "/ai-prompt", body, deviceToken, sessionToken);
            return res.optString("ai_prompt", promptText == null ? "" : promptText.trim());
        } catch (Exception e) {
            if (e instanceof ApiException) {
                throw (ApiException) e;
            }
            throw new ApiException(0, "資料格式解析失敗");
        }
    }

    public static final class TagAiRuleResult {
        public final String aiPrompt;
        public final String include;
        public final String exclude;
        public final String notes;

        public TagAiRuleResult(String aiPrompt, String include, String exclude, String notes) {
            this.aiPrompt = aiPrompt == null ? "" : aiPrompt;
            this.include = include == null ? "" : include;
            this.exclude = exclude == null ? "" : exclude;
            this.notes = notes == null ? "" : notes;
        }
    }

    public TagAiRuleResult updateTagAiRules(
            String deviceToken,
            String sessionToken,
            String tagId,
            String includeText,
            String excludeText,
            String notesText
    ) throws ApiException {
        try {
            String encodedId = URLEncoder.encode(tagId, StandardCharsets.UTF_8.name());
            JSONObject body = new JSONObject();
            String inc = includeText == null ? "" : includeText.trim();
            String exc = excludeText == null ? "" : excludeText.trim();
            String nts = notesText == null ? "" : notesText.trim();
            body.put("ai_rule_include", inc);
            body.put("ai_rule_exclude", exc);
            body.put("ai_rule_notes", nts);
            // 改走 PATCH 寫入三欄結構化規則，避免覆蓋桌面端排除條件與補充備註
            JSONObject res = requestJson("PATCH", "/api/tags/" + encodedId, body, deviceToken, sessionToken);
            return new TagAiRuleResult(
                    res.optString("ai_prompt", ""),
                    res.optString("ai_rule_include", inc),
                    res.optString("ai_rule_exclude", exc),
                    res.optString("ai_rule_notes", nts)
            );
        } catch (Exception e) {
            if (e instanceof ApiException) {
                throw (ApiException) e;
            }
            throw new ApiException(0, "資料格式解析失敗");
        }
    }

    public String retargetDownloadTags(
            String deviceToken,
            String sessionToken,
            String jobId,
            List<String> tagIds
    ) throws ApiException {
        try {
            String encodedId = URLEncoder.encode(jobId, StandardCharsets.UTF_8.name());
            JSONArray idArray = new JSONArray();
            if (tagIds != null) {
                for (String tagId : tagIds) {
                    if (tagId != null && !tagId.trim().isEmpty()) {
                        idArray.put(tagId.trim());
                    }
                }
            }
            JSONObject body = new JSONObject();
            body.put("tag_ids", idArray);
            JSONObject res = requestJson("PATCH", "/api/downloads/" + encodedId + "/tags", body, deviceToken, sessionToken);
            String label = res.optString("target_label", "").trim();
            if (label.isEmpty()) {
                JSONArray names = res.optJSONArray("tag_names");
                if (names != null && names.length() > 0) {
                    StringBuilder sb = new StringBuilder();
                    for (int i = 0; i < names.length(); i++) {
                        String n = names.optString(i, "").trim();
                        if (!n.isEmpty()) {
                            if (sb.length() > 0) {
                                sb.append("、");
                            }
                            sb.append(n);
                        }
                    }
                    label = sb.toString();
                }
            }
            return label.isEmpty() ? "無標籤" : label;
        } catch (Exception e) {
            if (e instanceof ApiException) {
                throw (ApiException) e;
            }
            throw new ApiException(0, "資料格式解析失敗");
        }
    }

    private JSONObject requestJson(
            String method,
            String path,
            JSONObject body,
            String deviceToken,
            String sessionToken
    ) throws ApiException {
        if (!baseUrl.toLowerCase().startsWith("https://")) {
            throw new ApiException(0, "伺服器網址必須使用 https://");
        }
        HttpsURLConnection conn = null;
        try {
            URL url = new URL(baseUrl + path);
            URLConnection rawConn = url.openConnection();
            if (!(rawConn instanceof HttpsURLConnection)) {
                throw new ApiException(0, "伺服器網址必須使用 https://");
            }
            conn = (HttpsURLConnection) rawConn;
            conn.setUseCaches(false);
            conn.setDefaultUseCaches(false);
            conn.setConnectTimeout(CONNECT_TIMEOUT_MS);
            conn.setReadTimeout(READ_TIMEOUT_MS);
            conn.setInstanceFollowRedirects(false);
            conn.setRequestMethod(method);
            conn.setRequestProperty("Accept", "application/json");
            conn.setRequestProperty("User-Agent", USER_AGENT);
            conn.setRequestProperty("Cache-Control", "no-store");

            if (deviceToken != null && !deviceToken.isEmpty()) {
                conn.setRequestProperty("X-Para-Device", deviceToken);
            }
            if (sessionToken != null && !sessionToken.isEmpty()) {
                String cookie = (deviceToken != null && !deviceToken.isEmpty())
                        ? ("para_device=" + deviceToken + "; para_session=" + sessionToken)
                        : ("para_session=" + sessionToken);
                conn.setRequestProperty("Cookie", cookie);
            }

            if (body != null) {
                byte[] payload = body.toString().getBytes(StandardCharsets.UTF_8);
                conn.setDoOutput(true);
                conn.setRequestProperty("Content-Type", "application/json; charset=utf-8");
                conn.setFixedLengthStreamingMode(payload.length);
                try (OutputStream os = conn.getOutputStream()) {
                    os.write(payload);
                    os.flush();
                }
            } else if ("POST".equals(method) || "PATCH".equals(method)) {
                conn.setDoOutput(true);
                conn.setFixedLengthStreamingMode(0);
            }

            int status = conn.getResponseCode();
            InputStream stream = (status >= 200 && status < 300) ? conn.getInputStream() : conn.getErrorStream();
            String respText = readStreamUtf8(stream);

            if (status >= 200 && status < 300) {
                if (respText.trim().isEmpty()) {
                    return new JSONObject();
                }
                return new JSONObject(respText);
            }

            String detail = extractDetail(respText);
            if (detail.isEmpty()) {
                detail = fallbackErrorMessage(status);
            }
            throw new ApiException(status, detail);
        } catch (ApiException e) {
            throw e;
        } catch (SSLException e) {
            throw new ApiException(0, "HTTPS 憑證驗證失敗，請確認伺服器網址與 Tailscale 狀態");
        } catch (IOException e) {
            throw new ApiException(0, "無法連線至電腦，請確認 Tailscale 已開啟且電腦開機中");
        } catch (JSONException e) {
            throw new ApiException(0, "伺服器回應格式異常");
        } finally {
            if (conn != null) {
                conn.disconnect();
            }
        }
    }

    private static String readStreamUtf8(InputStream is) throws IOException {
        if (is == null) {
            return "";
        }
        try (InputStream in = is; ByteArrayOutputStream out = new ByteArrayOutputStream()) {
            byte[] buf = new byte[4096];
            int n;
            while ((n = in.read(buf)) != -1) {
                out.write(buf, 0, n);
            }
            return out.toString(StandardCharsets.UTF_8.name());
        }
    }

    private static String extractDetail(String jsonText) {
        if (jsonText == null || jsonText.trim().isEmpty()) {
            return "";
        }
        try {
            JSONObject obj = new JSONObject(jsonText);
            String detail = obj.optString("detail", "").trim();
            if (!detail.isEmpty()) {
                return detail;
            }
            return obj.optString("message", "").trim();
        } catch (Exception e) {
            return "";
        }
    }

    private static String fallbackErrorMessage(int status) {
        switch (status) {
            case 400:
                return "請求內容有誤";
            case 401:
                return "驗證失敗或密碼不正確";
            case 403:
                return "裝置尚未配對或已被撤銷";
            case 404:
                return "找不到目標資源";
            case 429:
                return "嘗試次數過多，請稍後再試";
            case 503:
                return "電腦端已暫停對外連線服務";
            default:
                return "連線異常（HTTP " + status + "）";
        }
    }
}
