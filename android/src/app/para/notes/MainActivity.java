package app.para.notes;

import android.app.Activity;
import android.app.AlertDialog;
import android.content.ActivityNotFoundException;
import android.content.ClipData;
import android.content.Intent;
import android.graphics.Color;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.hardware.biometrics.BiometricPrompt;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.CancellationSignal;
import android.os.Handler;
import android.os.Looper;
import android.text.InputFilter;
import android.text.InputType;
import android.text.TextUtils;
import android.util.TypedValue;
import android.view.Gravity;
import android.view.View;
import android.view.ViewGroup;
import android.view.WindowInsets;
import android.view.WindowInsetsController;
import android.view.WindowManager;
import android.view.inputmethod.EditorInfo;
import android.view.inputmethod.InputMethodManager;
import android.webkit.CookieManager;
import android.webkit.ValueCallback;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.EditText;
import android.widget.FrameLayout;
import android.widget.ImageView;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;
import android.widget.Toast;
import android.window.OnBackInvokedCallback;
import android.window.OnBackInvokedDispatcher;

import java.util.ArrayList;
import java.util.List;
import java.util.Locale;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

import javax.crypto.Cipher;

public class MainActivity extends Activity {
    private static final int REQ_FILE_CHOOSER = 1001;

    private VaultCrypto vault;
    private Handler mainHandler;
    private ExecutorService executor;

    private FrameLayout rootLayout;
    private LinearLayout webContainer;
    private LinearLayout bioEnrollBanner;
    private TextView bioEnrollBtn;
    private WebView webView;
    private FrameLayout fullscreenContainer;

    private ScrollView lockOverlay;
    private TextView lockStatusText;
    private TextView lockBioBtn;
    private TextView lockTogglePwBtn;
    private LinearLayout lockPwContainer;
    private EditText lockPwInput;
    private TextView lockPwSubmitBtn;

    private ScrollView pairingOverlay;
    private EditText pairUrlInput;
    private EditText pairCodeInput;
    private EditText pairPwInput;
    private TextView pairErrorText;
    private TextView pairSubmitBtn;

    private boolean isUnlocked;
    private boolean suppressAutoLock;
    private boolean shouldAutoPromptBiometric = true;
    private boolean biometricPromptInFlight;
    private boolean clearHistoryOnNextPageFinished;
    private boolean bannerDismissedThisSession;
    private long lastHomeBackPressMs;
    private volatile boolean destroyed;

    private String currentSessionToken;
    private CancellationSignal bioCancel;
    private ValueCallback<Uri[]> pendingFileCallback;
    private View fullscreenView;
    private WebChromeClient.CustomViewCallback fullscreenCallback;
    private OnBackInvokedCallback backInvokedCallback;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        getWindow().setFlags(
                WindowManager.LayoutParams.FLAG_SECURE,
                WindowManager.LayoutParams.FLAG_SECURE
        );
        getWindow().setStatusBarColor(Color.BLACK);
        getWindow().setNavigationBarColor(Color.BLACK);
        getWindow().setSoftInputMode(WindowManager.LayoutParams.SOFT_INPUT_ADJUST_RESIZE);

        vault = new VaultCrypto(this);
        mainHandler = new Handler(Looper.getMainLooper());
        executor = Executors.newSingleThreadExecutor();

        buildUi();
        configureSystemBarsDark();
        registerBackNavigation();

        if (vault.hasDeviceToken()) {
            showLockOverlay(null, false);
        } else {
            showPairingOverlay();
        }
    }

    @Override
    protected void onResume() {
        super.onResume();
        if (isUnlocked) {
            webView.onResume();
            return;
        }
        if (vault.hasDeviceToken()) {
            refreshLockOverlayControls();
            if (vault.hasBioToken()
                    && VaultCrypto.isStrongBiometricAvailable(this)
                    && shouldAutoPromptBiometric
                    && !biometricPromptInFlight) {
                shouldAutoPromptBiometric = false;
                mainHandler.postDelayed(() -> {
                    if (!destroyed && !isUnlocked && !biometricPromptInFlight && vault.hasBioToken()) {
                        triggerBiometricUnlock();
                    }
                }, 80L);
            }
        }
    }

    @Override
    protected void onStop() {
        super.onStop();
        if (!suppressAutoLock) {
            cancelBioPrompt();
            biometricPromptInFlight = false;
            shouldAutoPromptBiometric = true;
            if (isUnlocked) {
                lockVault(true, null);
            }
        }
    }

    @Override
    protected void onDestroy() {
        destroyed = true;
        cancelBioPrompt();
        mainHandler.removeCallbacksAndMessages(null);
        if (pendingFileCallback != null) {
            pendingFileCallback.onReceiveValue(null);
            pendingFileCallback = null;
        }
        if (Build.VERSION.SDK_INT >= 33 && backInvokedCallback != null) {
            try {
                getOnBackInvokedDispatcher().unregisterOnBackInvokedCallback(backInvokedCallback);
            } catch (Exception ignored) {
            }
        }
        String tokenToLock = currentSessionToken;
        currentSessionToken = null;
        if (tokenToLock != null && !tokenToLock.isEmpty()) {
            String devToken = vault.getDeviceToken();
            String url = vault.getServerUrl();
            Thread t = new Thread(() -> new ParaApi(url).lockSessionQuietly(devToken, tokenToLock), "para-destroy-lock");
            t.setDaemon(true);
            t.start();
        }
        if (webView != null) {
            try {
                webView.stopLoading();
                webView.loadUrl("about:blank");
                webView.clearCache(true);
                webView.destroy();
            } catch (Exception ignored) {
            }
        }
        if (executor != null) {
            executor.shutdownNow();
        }
        super.onDestroy();
    }

    @SuppressWarnings("deprecation")
    @Override
    public void onBackPressed() {
        handleBackNavigation();
    }

    @Override
    protected void onActivityResult(int requestCode, int resultCode, Intent data) {
        super.onActivityResult(requestCode, resultCode, data);
        if (requestCode == REQ_FILE_CHOOSER) {
            suppressAutoLock = false;
            ValueCallback<Uri[]> cb = pendingFileCallback;
            pendingFileCallback = null;
            if (cb == null) {
                return;
            }
            Uri[] result = null;
            if (resultCode == RESULT_OK && data != null) {
                ClipData clip = data.getClipData();
                if (clip != null && clip.getItemCount() > 0) {
                    List<Uri> uris = new ArrayList<>();
                    for (int i = 0; i < clip.getItemCount(); i++) {
                        Uri u = clip.getItemAt(i).getUri();
                        if (u != null) {
                            uris.add(u);
                        }
                    }
                    if (!uris.isEmpty()) {
                        result = uris.toArray(new Uri[0]);
                    }
                } else if (data.getData() != null) {
                    result = new Uri[]{data.getData()};
                } else {
                    result = WebChromeClient.FileChooserParams.parseResult(resultCode, data);
                }
            }
            cb.onReceiveValue(result);
        }
    }

    private void registerBackNavigation() {
        if (Build.VERSION.SDK_INT >= 33) {
            backInvokedCallback = this::handleBackNavigation;
            getOnBackInvokedDispatcher().registerOnBackInvokedCallback(
                    OnBackInvokedDispatcher.PRIORITY_DEFAULT,
                    backInvokedCallback
            );
        }
    }

    private void handleBackNavigation() {
        if (fullscreenView != null) {
            exitFullscreenVideo();
            return;
        }
        if (isUnlocked && webView != null && webContainer.getVisibility() == View.VISIBLE) {
            // 優先交給 SPA 依層級返回（彈窗 -> 全螢幕檢視 -> 選取模式 -> 分類回首頁），避免直接退出
            webView.evaluateJavascript(
                    "(function(){ try { return window.__paraHandleBack ? window.__paraHandleBack() : 'home'; } catch(e) { return 'home'; } })()",
                    rawResult -> {
                        if (destroyed) {
                            return;
                        }
                        if (rawResult != null && rawResult.contains("handled")) {
                            lastHomeBackPressMs = 0L;
                            return;
                        }
                        if (webView.canGoBack()) {
                            webView.goBack();
                            return;
                        }
                        long now = System.currentTimeMillis();
                        if (now - lastHomeBackPressMs < 2000L) {
                            finish();
                        } else {
                            lastHomeBackPressMs = now;
                            Toast.makeText(MainActivity.this, "再按一次返回鍵退出 Para", Toast.LENGTH_SHORT).show();
                        }
                    }
            );
            return;
        }
        if (lockOverlay != null && lockOverlay.getVisibility() == View.VISIBLE
                && lockPwContainer != null && lockPwContainer.getVisibility() == View.VISIBLE
                && lockTogglePwBtn != null && lockTogglePwBtn.getVisibility() == View.VISIBLE) {
            toggleLockPasswordSection();
            return;
        }
        finish();
    }

    private void configureSystemBarsDark() {
        WindowInsetsController controller = getWindow().getInsetsController();
        if (controller != null) {
            controller.setSystemBarsAppearance(
                    0,
                    WindowInsetsController.APPEARANCE_LIGHT_STATUS_BARS
                            | WindowInsetsController.APPEARANCE_LIGHT_NAVIGATION_BARS
            );
        }
    }

    private void buildUi() {
        rootLayout = new FrameLayout(this);
        rootLayout.setBackgroundColor(Color.BLACK);

        // Android 15 (targetSdk 35) 強制 edge-to-edge，手動套用系統列與輸入法內距
        rootLayout.setOnApplyWindowInsetsListener((v, insets) -> {
            if (fullscreenView != null) {
                v.setPadding(0, 0, 0, 0);
                return insets;
            }
            android.graphics.Insets sys = insets.getInsets(WindowInsets.Type.systemBars());
            android.graphics.Insets ime = insets.getInsets(WindowInsets.Type.ime());
            v.setPadding(sys.left, sys.top, sys.right, Math.max(sys.bottom, ime.bottom));
            return insets;
        });

        buildWebLayer();
        buildLockLayer();
        buildPairingLayer();

        fullscreenContainer = new FrameLayout(this);
        fullscreenContainer.setBackgroundColor(Color.BLACK);
        fullscreenContainer.setVisibility(View.GONE);

        rootLayout.addView(webContainer, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT
        ));
        rootLayout.addView(lockOverlay, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT
        ));
        rootLayout.addView(pairingOverlay, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT
        ));
        rootLayout.addView(fullscreenContainer, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT
        ));

        setContentView(rootLayout);
    }

    private void buildWebLayer() {
        webContainer = new LinearLayout(this);
        webContainer.setOrientation(LinearLayout.VERTICAL);
        webContainer.setBackgroundColor(Color.BLACK);
        webContainer.setVisibility(View.GONE);

        // 主密碼解鎖後的單鍵指紋綁定橫幅
        bioEnrollBanner = new LinearLayout(this);
        bioEnrollBanner.setOrientation(LinearLayout.HORIZONTAL);
        bioEnrollBanner.setGravity(Gravity.CENTER_VERTICAL);
        bioEnrollBanner.setBackgroundColor(0xFF111115);
        bioEnrollBanner.setPadding(dp(14), dp(10), dp(10), dp(10));
        bioEnrollBanner.setVisibility(View.GONE);

        TextView bannerText = new TextView(this);
        bannerText.setText("啟用硬體指紋，下次一秒解鎖");
        bannerText.setTextColor(0xFFE4E4E7);
        bannerText.setTextSize(TypedValue.COMPLEX_UNIT_SP, 13);
        bioEnrollBanner.addView(bannerText, new LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f));

        bioEnrollBtn = makeButton("啟用硬體指紋解鎖", 0xFFFFFFFF, 0xFF000000, 12.5f);
        bioEnrollBtn.setPadding(dp(12), dp(6), dp(12), dp(6));
        bioEnrollBtn.setOnClickListener(v -> startBiometricEnrollFromBanner());
        bioEnrollBanner.addView(bioEnrollBtn);

        TextView dismissBannerBtn = new TextView(this);
        dismissBannerBtn.setText("✕");
        dismissBannerBtn.setTextColor(0xFF71717A);
        dismissBannerBtn.setTextSize(TypedValue.COMPLEX_UNIT_SP, 15);
        dismissBannerBtn.setPadding(dp(10), dp(4), dp(6), dp(4));
        dismissBannerBtn.setOnClickListener(v -> {
            bannerDismissedThisSession = true;
            bioEnrollBanner.setVisibility(View.GONE);
        });
        bioEnrollBanner.addView(dismissBannerBtn);
        webContainer.addView(bioEnrollBanner, new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT
        ));

        webView = new WebView(this);
        webView.setBackgroundColor(Color.BLACK);
        webView.setOverScrollMode(View.OVER_SCROLL_NEVER);
        webView.setHapticFeedbackEnabled(true);
        // 交由前端 SPA 接管長按 3 秒提示詞手勢，不觸發系統選字浮層干擾
        webView.setOnLongClickListener(v -> false);

        WebSettings s = webView.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setCacheMode(WebSettings.LOAD_NO_CACHE);
        s.setMediaPlaybackRequiresUserGesture(false);
        s.setAllowFileAccess(false);
        // 允許透過系統檔案選擇器選取 content:// 媒體上傳
        s.setAllowContentAccess(true);
        s.setSaveFormData(false);
        s.setDatabaseEnabled(false);
        s.setGeolocationEnabled(false);
        s.setSupportMultipleWindows(false);
        s.setUserAgentString(s.getUserAgentString() + " ParaAndroid/1.4");

        webView.setWebViewClient(new WebViewClient() {
            @Override
            public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
                if (request == null || request.getUrl() == null) {
                    return true;
                }
                return !isAllowedServerUrl(request.getUrl());
            }

            @Override
            public void onPageFinished(WebView view, String url) {
                if (clearHistoryOnNextPageFinished && url != null && !"about:blank".equals(url)) {
                    view.clearHistory();
                    clearHistoryOnNextPageFinished = false;
                }
            }

            @Override
            public void onReceivedError(WebView view, WebResourceRequest request, WebResourceError error) {
                if (request != null && request.isForMainFrame() && isUnlocked) {
                    lockVault(false, "無法連線至電腦，請確認 Tailscale 已開啟並重試");
                }
            }
        });

        webView.setWebChromeClient(new WebChromeClient() {
            @Override
            public boolean onShowFileChooser(
                    WebView view,
                    ValueCallback<Uri[]> filePathCallback,
                    FileChooserParams fileChooserParams
            ) {
                if (pendingFileCallback != null) {
                    pendingFileCallback.onReceiveValue(null);
                    pendingFileCallback = null;
                }
                pendingFileCallback = filePathCallback;
                suppressAutoLock = true;
                try {
                    Intent intent = buildFileChooserIntent(fileChooserParams);
                    startActivityForResult(intent, REQ_FILE_CHOOSER);
                    return true;
                } catch (ActivityNotFoundException e) {
                    suppressAutoLock = false;
                    pendingFileCallback = null;
                    Toast.makeText(MainActivity.this, "無法開啟檔案選擇器", Toast.LENGTH_SHORT).show();
                    return false;
                }
            }

            @Override
            public void onShowCustomView(View view, CustomViewCallback callback) {
                enterFullscreenVideo(view, callback);
            }

            @Override
            public void onHideCustomView() {
                exitFullscreenVideo();
            }
        });

        webContainer.addView(webView, new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, 0, 1f
        ));
    }

    private void buildLockLayer() {
        lockOverlay = new ScrollView(this);
        lockOverlay.setFillViewport(true);
        lockOverlay.setBackgroundColor(Color.BLACK);
        lockOverlay.setVisibility(View.GONE);

        LinearLayout outer = new LinearLayout(this);
        outer.setOrientation(LinearLayout.VERTICAL);
        outer.setGravity(Gravity.CENTER_HORIZONTAL);
        outer.setPadding(dp(28), dp(48), dp(28), dp(28));

        View topSpacer = new View(this);
        outer.addView(topSpacer, new LinearLayout.LayoutParams(1, 0, 1f));

        LinearLayout card = new LinearLayout(this);
        card.setOrientation(LinearLayout.VERTICAL);
        card.setGravity(Gravity.CENTER_HORIZONTAL);

        ImageView logo = new ImageView(this);
        logo.setImageResource(R.drawable.ic_para_logo);
        LinearLayout.LayoutParams logoLp = new LinearLayout.LayoutParams(dp(76), dp(76));
        logoLp.bottomMargin = dp(18);
        card.addView(logo, logoLp);

        TextView title = new TextView(this);
        title.setText("Para");
        title.setTextColor(Color.WHITE);
        title.setTextSize(TypedValue.COMPLEX_UNIT_SP, 22);
        title.setTypeface(Typeface.DEFAULT_BOLD);
        LinearLayout.LayoutParams titleLp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT
        );
        titleLp.bottomMargin = dp(8);
        card.addView(title, titleLp);

        lockStatusText = new TextView(this);
        lockStatusText.setTextColor(0xFFA1A1AA);
        lockStatusText.setTextSize(TypedValue.COMPLEX_UNIT_SP, 13.5f);
        lockStatusText.setGravity(Gravity.CENTER);
        LinearLayout.LayoutParams statusLp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT
        );
        statusLp.bottomMargin = dp(24);
        card.addView(lockStatusText, statusLp);

        lockBioBtn = makeButton("指紋解鎖", 0xFFFFFFFF, 0xFF000000, 15f);
        lockBioBtn.setOnClickListener(v -> triggerBiometricUnlock());
        LinearLayout.LayoutParams bioLp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, dp(48)
        );
        bioLp.bottomMargin = dp(14);
        card.addView(lockBioBtn, bioLp);

        lockTogglePwBtn = new TextView(this);
        lockTogglePwBtn.setText("改用主密碼");
        lockTogglePwBtn.setTextColor(0xFFA1A1AA);
        lockTogglePwBtn.setTextSize(TypedValue.COMPLEX_UNIT_SP, 13.5f);
        lockTogglePwBtn.setPadding(dp(12), dp(8), dp(12), dp(8));
        lockTogglePwBtn.setOnClickListener(v -> toggleLockPasswordSection());
        card.addView(lockTogglePwBtn);

        lockPwContainer = new LinearLayout(this);
        lockPwContainer.setOrientation(LinearLayout.VERTICAL);
        lockPwContainer.setVisibility(View.GONE);
        lockPwContainer.setPadding(0, dp(12), 0, 0);

        lockPwInput = makeInput("輸入主密碼", InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_PASSWORD);
        lockPwInput.setImeOptions(EditorInfo.IME_ACTION_DONE);
        lockPwInput.setOnEditorActionListener((v, actionId, event) -> {
            if (actionId == EditorInfo.IME_ACTION_DONE) {
                submitLockPassword();
                return true;
            }
            return false;
        });
        LinearLayout.LayoutParams pwInLp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, dp(48)
        );
        pwInLp.bottomMargin = dp(12);
        lockPwContainer.addView(lockPwInput, pwInLp);

        lockPwSubmitBtn = makeButton("解鎖", 0xFF27272A, 0xFFFFFFFF, 15f);
        lockPwSubmitBtn.setOnClickListener(v -> submitLockPassword());
        lockPwContainer.addView(lockPwSubmitBtn, new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, dp(48)
        ));

        card.addView(lockPwContainer, new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT
        ));

        int cardWidth = Math.min(dp(340), getResources().getDisplayMetrics().widthPixels - dp(56));
        outer.addView(card, new LinearLayout.LayoutParams(
                Math.max(dp(240), cardWidth),
                ViewGroup.LayoutParams.WRAP_CONTENT
        ));

        View bottomSpacer = new View(this);
        outer.addView(bottomSpacer, new LinearLayout.LayoutParams(1, 0, 1.2f));

        TextView repairLink = new TextView(this);
        repairLink.setText("重新配對");
        repairLink.setTextColor(0xFF52525B);
        repairLink.setTextSize(TypedValue.COMPLEX_UNIT_SP, 12.5f);
        repairLink.setPadding(dp(12), dp(10), dp(12), dp(4));
        repairLink.setOnClickListener(v -> confirmResetPairing());
        outer.addView(repairLink);

        lockOverlay.addView(outer, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT
        ));
    }

    private void buildPairingLayer() {
        pairingOverlay = new ScrollView(this);
        pairingOverlay.setFillViewport(true);
        pairingOverlay.setBackgroundColor(Color.BLACK);
        pairingOverlay.setVisibility(View.GONE);

        LinearLayout outer = new LinearLayout(this);
        outer.setOrientation(LinearLayout.VERTICAL);
        outer.setGravity(Gravity.CENTER_HORIZONTAL);
        outer.setPadding(dp(28), dp(40), dp(28), dp(28));

        View topSpacer = new View(this);
        outer.addView(topSpacer, new LinearLayout.LayoutParams(1, 0, 0.7f));

        ImageView logo = new ImageView(this);
        logo.setImageResource(R.drawable.ic_para_logo);
        LinearLayout.LayoutParams logoLp = new LinearLayout.LayoutParams(dp(72), dp(72));
        logoLp.bottomMargin = dp(14);
        outer.addView(logo, logoLp);

        TextView title = new TextView(this);
        title.setText("Para");
        title.setTextColor(Color.WHITE);
        title.setTextSize(TypedValue.COMPLEX_UNIT_SP, 22);
        title.setTypeface(Typeface.DEFAULT_BOLD);
        outer.addView(title);

        TextView subtitle = new TextView(this);
        subtitle.setText("請在電腦端設定 → 配對手機取得 6 位數配對碼");
        subtitle.setTextColor(0xFFA1A1AA);
        subtitle.setTextSize(TypedValue.COMPLEX_UNIT_SP, 13);
        subtitle.setGravity(Gravity.CENTER);
        LinearLayout.LayoutParams subLp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT
        );
        subLp.topMargin = dp(6);
        subLp.bottomMargin = dp(24);
        outer.addView(subtitle, subLp);

        LinearLayout form = new LinearLayout(this);
        form.setOrientation(LinearLayout.VERTICAL);

        form.addView(makeFieldLabel("伺服器網址"));
        pairUrlInput = makeInput("https://your-pc.tailnet.ts.net:8443", InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_URI);
        pairUrlInput.setText(vault.getServerUrl());
        form.addView(pairUrlInput, makeFieldInputLp());

        form.addView(makeFieldLabel("6 位數配對碼"));
        pairCodeInput = makeInput("000000", InputType.TYPE_CLASS_NUMBER);
        pairCodeInput.setFilters(new InputFilter[]{new InputFilter.LengthFilter(6)});
        form.addView(pairCodeInput, makeFieldInputLp());

        form.addView(makeFieldLabel("主密碼"));
        pairPwInput = makeInput("輸入主密碼", InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_PASSWORD);
        pairPwInput.setImeOptions(EditorInfo.IME_ACTION_DONE);
        pairPwInput.setOnEditorActionListener((v, actionId, event) -> {
            if (actionId == EditorInfo.IME_ACTION_DONE) {
                submitPairing();
                return true;
            }
            return false;
        });
        form.addView(pairPwInput, makeFieldInputLp());

        pairErrorText = new TextView(this);
        pairErrorText.setTextColor(0xFFF87171);
        pairErrorText.setTextSize(TypedValue.COMPLEX_UNIT_SP, 13);
        pairErrorText.setGravity(Gravity.CENTER);
        pairErrorText.setVisibility(View.GONE);
        LinearLayout.LayoutParams errLp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT
        );
        errLp.bottomMargin = dp(12);
        form.addView(pairErrorText, errLp);

        pairSubmitBtn = makeButton("配對並登入", 0xFFFFFFFF, 0xFF000000, 15f);
        pairSubmitBtn.setOnClickListener(v -> submitPairing());
        LinearLayout.LayoutParams submitLp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, dp(48)
        );
        submitLp.topMargin = dp(6);
        form.addView(pairSubmitBtn, submitLp);

        outer.addView(form, new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT
        ));

        View bottomSpacer = new View(this);
        outer.addView(bottomSpacer, new LinearLayout.LayoutParams(1, 0, 1f));

        pairingOverlay.addView(outer, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT
        ));
    }

    private void showPairingOverlay() {
        isUnlocked = false;
        webContainer.setVisibility(View.GONE);
        lockOverlay.setVisibility(View.GONE);
        pairingOverlay.setVisibility(View.VISIBLE);
        pairUrlInput.setText(vault.getServerUrl());
        pairCodeInput.setText("");
        pairPwInput.setText("");
        pairErrorText.setVisibility(View.GONE);
        setPairingBusy(false);
    }

    private void showLockOverlay(String statusMessage, boolean isError) {
        isUnlocked = false;
        webContainer.setVisibility(View.GONE);
        pairingOverlay.setVisibility(View.GONE);
        lockOverlay.setVisibility(View.VISIBLE);
        lockPwInput.setText("");
        setLockBusy(false);
        refreshLockOverlayControls();
        if (TextUtils.isEmpty(statusMessage)) {
            lockStatusText.setTextColor(0xFFA1A1AA);
            lockStatusText.setText(vault.hasBioToken() ? "已鎖定，輕觸指紋解鎖" : "已鎖定，請輸入主密碼");
        } else {
            lockStatusText.setTextColor(isError ? 0xFFF87171 : 0xFFA1A1AA);
            lockStatusText.setText(statusMessage);
        }
    }

    private void refreshLockOverlayControls() {
        boolean bioReady = vault.hasBioToken() && VaultCrypto.isStrongBiometricAvailable(this);
        lockBioBtn.setVisibility(bioReady ? View.VISIBLE : View.GONE);
        lockTogglePwBtn.setVisibility(bioReady ? View.VISIBLE : View.GONE);
        if (!bioReady) {
            lockPwContainer.setVisibility(View.VISIBLE);
            lockPwSubmitBtn.setBackground(makeRoundedRect(0xFFFFFFFF, 0xFFFFFFFF, dp(14), 0));
            lockPwSubmitBtn.setTextColor(0xFF000000);
        } else {
            lockPwSubmitBtn.setBackground(makeRoundedRect(0xFF27272A, 0xFF3F3F46, dp(14), dp(1)));
            lockPwSubmitBtn.setTextColor(0xFFFFFFFF);
        }
    }

    private void toggleLockPasswordSection() {
        boolean visible = lockPwContainer.getVisibility() == View.VISIBLE;
        lockPwContainer.setVisibility(visible ? View.GONE : View.VISIBLE);
        if (!visible) {
            lockPwInput.requestFocus();
            InputMethodManager imm = getSystemService(InputMethodManager.class);
            if (imm != null) {
                imm.showSoftInput(lockPwInput, InputMethodManager.SHOW_IMPLICIT);
            }
        } else {
            hideKeyboard();
        }
    }

    private void triggerBiometricUnlock() {
        if (biometricPromptInFlight || isUnlocked) {
            return;
        }
        Cipher cipher = vault.prepareDecryptBioCipher();
        if (cipher == null) {
            refreshLockOverlayControls();
            lockStatusText.setTextColor(0xFFF87171);
            lockStatusText.setText("硬體指紋憑證不可用，請改用主密碼解鎖");
            lockPwContainer.setVisibility(View.VISIBLE);
            return;
        }

        biometricPromptInFlight = true;
        cancelBioPrompt();
        bioCancel = BiometricAuthHelper.authenticate(
                this,
                cipher,
                "Para",
                "輕觸指紋解鎖",
                "改用主密碼",
                new BiometricAuthHelper.Callback() {
                    @Override
                    public void onSucceeded(Cipher authed) {
                        biometricPromptInFlight = false;
                        bioCancel = null;
                        try {
                            String bioToken = vault.decryptBioToken(authed);
                            performNativeBiometricUnlock(bioToken);
                        } catch (Exception e) {
                            vault.clearBioToken();
                            refreshLockOverlayControls();
                            lockStatusText.setTextColor(0xFFF87171);
                            lockStatusText.setText("硬體指紋憑證已失效，請改用主密碼");
                        }
                    }

                    @Override
                    public void onError(int errorCode, CharSequence errString) {
                        biometricPromptInFlight = false;
                        bioCancel = null;
                        if (errorCode != BiometricPrompt.BIOMETRIC_ERROR_USER_CANCELED
                                && errorCode != BiometricPrompt.BIOMETRIC_ERROR_CANCELED
                                && !TextUtils.isEmpty(errString)) {
                            lockStatusText.setTextColor(0xFFA1A1AA);
                            lockStatusText.setText(errString.toString());
                        }
                    }

                    @Override
                    public void onNegative() {
                        biometricPromptInFlight = false;
                        bioCancel = null;
                        lockPwContainer.setVisibility(View.VISIBLE);
                        lockPwInput.requestFocus();
                    }
                }
        );
    }

    private void performNativeBiometricUnlock(String bioToken) {
        String devToken = vault.getDeviceToken();
        if (TextUtils.isEmpty(devToken)) {
            vault.clearAll();
            showPairingOverlay();
            return;
        }
        setLockBusy(true);
        lockStatusText.setTextColor(0xFFA1A1AA);
        lockStatusText.setText("正在解鎖…");

        final ParaApi api = new ParaApi(vault.getServerUrl());
        executor.execute(() -> {
            try {
                String sessionToken = api.nativeUnlock(devToken, bioToken);
                runOnUiIfAlive(() -> openUnlockedWebView(devToken, sessionToken));
            } catch (ParaApi.ApiException e) {
                runOnUiIfAlive(() -> {
                    setLockBusy(false);
                    if (e.status == 401) {
                        vault.clearBioToken();
                        refreshLockOverlayControls();
                        lockPwContainer.setVisibility(View.VISIBLE);
                        lockStatusText.setTextColor(0xFFF87171);
                        lockStatusText.setText("硬體指紋憑證已失效，請改用主密碼解鎖");
                    } else {
                        lockStatusText.setTextColor(0xFFF87171);
                        lockStatusText.setText(e.getMessage());
                    }
                });
            } catch (Exception e) {
                runOnUiIfAlive(() -> {
                    setLockBusy(false);
                    lockStatusText.setTextColor(0xFFF87171);
                    lockStatusText.setText("解鎖失敗，請稍後重試");
                });
            }
        });
    }

    private void submitLockPassword() {
        String pw = lockPwInput.getText().toString();
        if (pw.isEmpty()) {
            lockStatusText.setTextColor(0xFFF87171);
            lockStatusText.setText("請輸入主密碼");
            return;
        }
        String devToken = vault.getDeviceToken();
        if (TextUtils.isEmpty(devToken)) {
            vault.clearAll();
            showPairingOverlay();
            return;
        }
        hideKeyboard();
        setLockBusy(true);
        lockStatusText.setTextColor(0xFFA1A1AA);
        lockStatusText.setText("正在驗證主密碼…");

        final ParaApi api = new ParaApi(vault.getServerUrl());
        executor.execute(() -> {
            try {
                String sessionToken = api.loginPassword(devToken, pw);
                runOnUiIfAlive(() -> {
                    lockPwInput.setText("");
                    openUnlockedWebView(devToken, sessionToken);
                });
            } catch (ParaApi.ApiException e) {
                runOnUiIfAlive(() -> {
                    setLockBusy(false);
                    lockStatusText.setTextColor(0xFFF87171);
                    lockStatusText.setText(e.getMessage());
                });
            } catch (Exception e) {
                runOnUiIfAlive(() -> {
                    setLockBusy(false);
                    lockStatusText.setTextColor(0xFFF87171);
                    lockStatusText.setText("登入失敗，請稍後重試");
                });
            }
        });
    }

    private void submitPairing() {
        String serverUrl = VaultCrypto.normalizeUrl(pairUrlInput.getText().toString());
        String code = pairCodeInput.getText().toString().trim();
        String pw = pairPwInput.getText().toString();

        if (!serverUrl.toLowerCase(Locale.US).startsWith("https://")) {
            showPairError("伺服器網址必須以 https:// 開頭");
            return;
        }
        if (code.length() != 6) {
            showPairError("請輸入 6 位數配對碼");
            return;
        }
        if (pw.isEmpty()) {
            showPairError("請輸入主密碼");
            return;
        }

        hideKeyboard();
        vault.setServerUrl(serverUrl);
        pairErrorText.setVisibility(View.GONE);
        setPairingBusy(true);

        final ParaApi api = new ParaApi(serverUrl);
        final String modelName = TextUtils.isEmpty(Build.MODEL) ? "Android Device" : Build.MODEL;
        executor.execute(() -> {
            try {
                ParaApi.PairResult res = api.pairComplete(code, pw, modelName);
                vault.saveDeviceToken(res.deviceToken);
                runOnUiIfAlive(() -> {
                    pairCodeInput.setText("");
                    pairPwInput.setText("");
                    setPairingBusy(false);
                    promptSealBiometricAfterPairing(res.deviceToken, res.sessionToken, res.biometricToken);
                });
            } catch (ParaApi.ApiException e) {
                runOnUiIfAlive(() -> {
                    setPairingBusy(false);
                    showPairError(e.getMessage());
                });
            } catch (Exception e) {
                runOnUiIfAlive(() -> {
                    setPairingBusy(false);
                    showPairError("配對失敗，請確認連線與金鑰儲存狀態");
                });
            }
        });
    }

    private void promptSealBiometricAfterPairing(String devToken, String sessionToken, String rawBioToken) {
        if (TextUtils.isEmpty(rawBioToken) || !VaultCrypto.isStrongBiometricAvailable(this)) {
            openUnlockedWebView(devToken, sessionToken);
            return;
        }
        Cipher encryptCipher = vault.prepareEncryptBioCipher();
        if (encryptCipher == null) {
            openUnlockedWebView(devToken, sessionToken);
            return;
        }

        biometricPromptInFlight = true;
        cancelBioPrompt();
        bioCancel = BiometricAuthHelper.authenticate(
                this,
                encryptCipher,
                "啟用硬體指紋解鎖",
                "輕觸指紋一次，將憑證鎖入裝置硬體金鑰庫",
                "先略過",
                new BiometricAuthHelper.Callback() {
                    @Override
                    public void onSucceeded(Cipher authed) {
                        biometricPromptInFlight = false;
                        bioCancel = null;
                        try {
                            vault.saveEncryptedBioToken(authed, rawBioToken);
                            Toast.makeText(MainActivity.this, "已啟用硬體指紋解鎖", Toast.LENGTH_SHORT).show();
                        } catch (Exception ignored) {
                            vault.clearBioToken();
                        }
                        openUnlockedWebView(devToken, sessionToken);
                    }

                    @Override
                    public void onError(int errorCode, CharSequence errString) {
                        biometricPromptInFlight = false;
                        bioCancel = null;
                        openUnlockedWebView(devToken, sessionToken);
                    }

                    @Override
                    public void onNegative() {
                        biometricPromptInFlight = false;
                        bioCancel = null;
                        openUnlockedWebView(devToken, sessionToken);
                    }
                }
        );
    }

    private void startBiometricEnrollFromBanner() {
        String devToken = vault.getDeviceToken();
        String sessToken = currentSessionToken;
        if (TextUtils.isEmpty(devToken) || TextUtils.isEmpty(sessToken)) {
            return;
        }
        bioEnrollBtn.setEnabled(false);
        bioEnrollBtn.setText("準備中…");

        final ParaApi api = new ParaApi(vault.getServerUrl());
        executor.execute(() -> {
            try {
                String rawBioToken = api.nativeEnroll(devToken, sessToken);
                runOnUiIfAlive(() -> {
                    bioEnrollBtn.setEnabled(true);
                    bioEnrollBtn.setText("啟用硬體指紋解鎖");
                    if (!isUnlocked) {
                        return;
                    }
                    Cipher encryptCipher = vault.prepareEncryptBioCipher();
                    if (encryptCipher == null) {
                        Toast.makeText(MainActivity.this, "裝置尚未設定系統指紋", Toast.LENGTH_SHORT).show();
                        return;
                    }
                    // 保護已解鎖的 WebView 不因指紋彈窗誤觸背景上鎖
                    suppressAutoLock = true;
                    biometricPromptInFlight = true;
                    cancelBioPrompt();
                    bioCancel = BiometricAuthHelper.authenticate(
                            MainActivity.this,
                            encryptCipher,
                            "啟用硬體指紋解鎖",
                            "輕觸指紋將解鎖憑證封存至硬體金鑰庫",
                            "取消",
                            new BiometricAuthHelper.Callback() {
                                @Override
                                public void onSucceeded(Cipher authed) {
                                    suppressAutoLock = false;
                                    biometricPromptInFlight = false;
                                    bioCancel = null;
                                    try {
                                        vault.saveEncryptedBioToken(authed, rawBioToken);
                                        bioEnrollBanner.setVisibility(View.GONE);
                                        Toast.makeText(MainActivity.this, "已啟用硬體指紋解鎖", Toast.LENGTH_SHORT).show();
                                    } catch (Exception e) {
                                        vault.clearBioToken();
                                        Toast.makeText(MainActivity.this, "封存硬體憑證失敗", Toast.LENGTH_SHORT).show();
                                    }
                                }

                                @Override
                                public void onError(int errorCode, CharSequence errString) {
                                    suppressAutoLock = false;
                                    biometricPromptInFlight = false;
                                    bioCancel = null;
                                }

                                @Override
                                public void onNegative() {
                                    suppressAutoLock = false;
                                    biometricPromptInFlight = false;
                                    bioCancel = null;
                                }
                            }
                    );
                });
            } catch (ParaApi.ApiException e) {
                runOnUiIfAlive(() -> {
                    bioEnrollBtn.setEnabled(true);
                    bioEnrollBtn.setText("啟用硬體指紋解鎖");
                    Toast.makeText(MainActivity.this, e.getMessage(), Toast.LENGTH_SHORT).show();
                });
            } catch (Exception e) {
                runOnUiIfAlive(() -> {
                    bioEnrollBtn.setEnabled(true);
                    bioEnrollBtn.setText("啟用硬體指紋解鎖");
                    Toast.makeText(MainActivity.this, "無法啟用指紋解鎖", Toast.LENGTH_SHORT).show();
                });
            }
        });
    }

    private void openUnlockedWebView(String devToken, String sessionToken) {
        hideKeyboard();
        isUnlocked = true;
        shouldAutoPromptBiometric = false;
        currentSessionToken = sessionToken;

        String serverUrl = vault.getServerUrl();
        injectWebViewCookies(serverUrl, devToken, sessionToken);

        pairingOverlay.setVisibility(View.GONE);
        lockOverlay.setVisibility(View.GONE);
        webContainer.setVisibility(View.VISIBLE);

        boolean offerBioEnroll = !bannerDismissedThisSession
                && !vault.hasBioToken()
                && VaultCrypto.isStrongBiometricAvailable(this);
        bioEnrollBanner.setVisibility(offerBioEnroll ? View.VISIBLE : View.GONE);

        clearHistoryOnNextPageFinished = true;
        webView.onResume();
        webView.loadUrl(serverUrl + "/");
    }

    private void lockVault(boolean notifyServer, String reason) {
        isUnlocked = false;
        String tokenToLock = currentSessionToken;
        currentSessionToken = null;
        exitFullscreenVideo();

        webContainer.setVisibility(View.GONE);
        bioEnrollBanner.setVisibility(View.GONE);

        String serverUrl = vault.getServerUrl();
        clearSessionCookie(serverUrl);
        if (webView != null) {
            webView.stopLoading();
            webView.loadUrl("about:blank");
            webView.clearHistory();
            webView.clearCache(true);
            webView.onPause();
        }

        if (vault.hasDeviceToken()) {
            showLockOverlay(reason, !TextUtils.isEmpty(reason));
        } else {
            showPairingOverlay();
        }

        if (notifyServer && !TextUtils.isEmpty(tokenToLock)) {
            final String devToken = vault.getDeviceToken();
            final String url = serverUrl;
            executor.execute(() -> new ParaApi(url).lockSessionQuietly(devToken, tokenToLock));
        }
    }

    private void confirmResetPairing() {
        new AlertDialog.Builder(this, android.R.style.Theme_DeviceDefault_Dialog_Alert)
                .setTitle("重新配對")
                .setMessage("將清除此手機端儲存的配對與硬體指紋憑證，並回到配對畫面。確定要繼續嗎？")
                .setPositiveButton("清除並重新配對", (dialog, which) -> {
                    cancelBioPrompt();
                    vault.clearAll();
                    CookieManager cm = CookieManager.getInstance();
                    cm.removeAllCookies(null);
                    cm.flush();
                    showPairingOverlay();
                })
                .setNegativeButton("取消", null)
                .show();
    }

    private void injectWebViewCookies(String serverUrl, String devToken, String sessionToken) {
        CookieManager cm = CookieManager.getInstance();
        cm.setAcceptCookie(true);
        cm.setAcceptThirdPartyCookies(webView, false);
        String flags = "; Path=/; Secure; HttpOnly; SameSite=Lax";
        cm.setCookie(serverUrl, "para_device=" + devToken + flags);
        cm.setCookie(serverUrl, "para_session=" + sessionToken + flags);
        cm.flush();
    }

    private void clearSessionCookie(String serverUrl) {
        try {
            CookieManager cm = CookieManager.getInstance();
            cm.setCookie(serverUrl, "para_session=; Max-Age=0; Path=/; Secure; HttpOnly; SameSite=Lax");
            cm.removeSessionCookies(null);
            cm.flush();
        } catch (Exception ignored) {
        }
    }

    private boolean isAllowedServerUrl(Uri uri) {
        if (uri == null || !"https".equalsIgnoreCase(uri.getScheme())) {
            return false;
        }
        Uri allowed = Uri.parse(vault.getServerUrl());
        String allowedHost = allowed.getHost();
        String targetHost = uri.getHost();
        if (TextUtils.isEmpty(allowedHost) || TextUtils.isEmpty(targetHost)) {
            return false;
        }
        return allowedHost.equalsIgnoreCase(targetHost) && allowed.getPort() == uri.getPort();
    }

    private Intent buildFileChooserIntent(WebChromeClient.FileChooserParams params) {
        Intent intent = (params != null) ? params.createIntent() : new Intent(Intent.ACTION_GET_CONTENT);
        if (intent.getAction() == null) {
            intent.setAction(Intent.ACTION_GET_CONTENT);
        }
        if (params != null) {
            String[] types = params.getAcceptTypes();
            List<String> valid = new ArrayList<>();
            if (types != null) {
                for (String t : types) {
                    if (t != null && !t.trim().isEmpty()) {
                        valid.add(t.trim());
                    }
                }
            }
            if (valid.size() == 1) {
                intent.setType(valid.get(0));
            } else if (valid.size() > 1) {
                intent.setType("*/*");
                intent.putExtra(Intent.EXTRA_MIME_TYPES, valid.toArray(new String[0]));
            } else if (intent.getType() == null) {
                intent.setType("*/*");
            }
            if (params.getMode() == WebChromeClient.FileChooserParams.MODE_OPEN_MULTIPLE) {
                intent.putExtra(Intent.EXTRA_ALLOW_MULTIPLE, true);
            }
        } else {
            intent.setType("*/*");
        }
        intent.addCategory(Intent.CATEGORY_OPENABLE);
        return intent;
    }

    private void enterFullscreenVideo(View view, WebChromeClient.CustomViewCallback callback) {
        if (fullscreenView != null) {
            if (callback != null) {
                callback.onCustomViewHidden();
            }
            return;
        }
        fullscreenView = view;
        fullscreenCallback = callback;
        fullscreenContainer.removeAllViews();
        fullscreenContainer.addView(view, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT
        ));
        fullscreenContainer.setVisibility(View.VISIBLE);
        rootLayout.setPadding(0, 0, 0, 0);
        WindowInsetsController controller = getWindow().getInsetsController();
        if (controller != null) {
            controller.hide(WindowInsets.Type.systemBars());
            controller.setSystemBarsBehavior(WindowInsetsController.BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE);
        }
    }

    private void exitFullscreenVideo() {
        if (fullscreenView == null) {
            return;
        }
        fullscreenContainer.removeAllViews();
        fullscreenContainer.setVisibility(View.GONE);
        fullscreenView = null;
        if (fullscreenCallback != null) {
            try {
                fullscreenCallback.onCustomViewHidden();
            } catch (Exception ignored) {
            }
            fullscreenCallback = null;
        }
        WindowInsetsController controller = getWindow().getInsetsController();
        if (controller != null) {
            controller.show(WindowInsets.Type.systemBars());
        }
        rootLayout.requestApplyInsets();
    }

    private void setLockBusy(boolean busy) {
        lockBioBtn.setEnabled(!busy);
        lockPwInput.setEnabled(!busy);
        lockPwSubmitBtn.setEnabled(!busy);
        lockPwSubmitBtn.setText(busy ? "解鎖中…" : "解鎖");
    }

    private void setPairingBusy(boolean busy) {
        pairUrlInput.setEnabled(!busy);
        pairCodeInput.setEnabled(!busy);
        pairPwInput.setEnabled(!busy);
        pairSubmitBtn.setEnabled(!busy);
        pairSubmitBtn.setText(busy ? "配對中…" : "配對並登入");
    }

    private void showPairError(String msg) {
        pairErrorText.setText(msg);
        pairErrorText.setVisibility(View.VISIBLE);
    }

    private void cancelBioPrompt() {
        BiometricAuthHelper.cancelQuietly(bioCancel);
        bioCancel = null;
    }

    private void hideKeyboard() {
        UiKit.hideKeyboard(this, null);
    }

    private void runOnUiIfAlive(Runnable r) {
        if (destroyed) {
            return;
        }
        mainHandler.post(() -> {
            if (!destroyed && !isFinishing()) {
                r.run();
            }
        });
    }

    private TextView makeFieldLabel(String text) {
        return UiKit.makeFieldLabel(this, text);
    }

    private EditText makeInput(String hint, int inputType) {
        return UiKit.makeInput(this, hint, inputType);
    }

    private LinearLayout.LayoutParams makeFieldInputLp() {
        return UiKit.makeFieldInputLp(this);
    }

    private TextView makeButton(String text, int bgColor, int textColor, float textSp) {
        return UiKit.makeButton(this, text, bgColor, textColor, textSp);
    }

    private GradientDrawable makeRoundedRect(int fillColor, int strokeColor, int radiusPx, int strokePx) {
        return UiKit.roundedRect(fillColor, strokeColor, radiusPx, strokePx);
    }

    private int dp(int value) {
        return UiKit.dp(this, value);
    }
}
