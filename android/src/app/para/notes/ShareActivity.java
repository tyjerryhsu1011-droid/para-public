package app.para.notes;

import android.animation.ValueAnimator;
import android.app.Activity;
import android.content.ClipData;
import android.content.Intent;
import android.graphics.Color;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.os.Build;
import android.os.Bundle;
import android.os.CancellationSignal;
import android.os.Handler;
import android.os.Looper;
import android.os.VibrationEffect;
import android.os.Vibrator;
import android.os.VibratorManager;
import android.text.InputFilter;
import android.text.InputType;
import android.text.TextUtils;
import android.util.TypedValue;
import android.view.Gravity;
import android.view.MotionEvent;
import android.view.View;
import android.view.ViewGroup;
import android.view.WindowInsets;
import android.view.WindowManager;
import android.view.animation.LinearInterpolator;
import android.view.inputmethod.EditorInfo;
import android.view.inputmethod.InputMethodManager;
import android.widget.EditText;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.ProgressBar;
import android.widget.TextView;
import android.widget.Toast;

import java.util.ArrayList;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Set;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

import javax.crypto.Cipher;

public class ShareActivity extends Activity {
    private static final long AUTO_DISMISS_MS = 2800L;
    private static final long RETARGET_DONE_DISMISS_MS = 900L;
    private static final long HOLD_PROMPT_MS = 3000L;
    private static final long HOLD_VISUAL_DELAY_MS = 220L;

    private VaultCrypto vault;
    private Handler mainHandler;
    private ExecutorService executor;

    private FrameLayout rootLayout;
    private LinearLayout cardLayout;
    private ProgressBar spinner;
    private TextView statusIcon;
    private TextView statusText;
    private TextView addTagsBtn;
    private LinearLayout errorActionRow;
    private LinearLayout passwordSection;
    private EditText passwordInput;
    private TextView passwordSubmitBtn;
    private LinearLayout tagSection;
    private TextView tagHeaderTitle;
    private TextView keepUntaggedBtn;
    private UiKit.MaxHeightScrollView tagScroll;
    private UiKit.FlowLayout tagFlow;
    private TextView emptyTagsHint;
    private LinearLayout tagFooterRow;
    private TextView applyTagsBtn;
    private TextView emptyCloseBtn;
    private LinearLayout holdFeedbackWrap;
    private TextView holdFeedbackText;
    private View holdFeedbackFill;
    private ValueAnimator holdAnimator;
    private LinearLayout aiPromptSection;
    private TextView aiPromptTitle;
    private EditText aiRuleIncludeInput;
    private EditText aiRuleExcludeInput;
    private EditText aiRuleNotesInput;
    private TextView aiPromptClearBtn;
    private TextView aiPromptSaveBtn;
    private ParaApi.TagItem editingPromptTag;
    private TextView editingPromptChip;

    private final List<ParaApi.TagItem> loadedTags = new ArrayList<>();
    private final Set<String> selectedTagIds = new LinkedHashSet<>();

    private String sharedUrl;
    private String deviceToken;
    private String currentJobId;
    private String activeSessionToken;
    private CancellationSignal bioCancel;
    private boolean finishing;
    private volatile boolean destroyed;

    private final Runnable autoDismissRunnable = this::dismissWithFade;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        getWindow().setFlags(
                WindowManager.LayoutParams.FLAG_SECURE,
                WindowManager.LayoutParams.FLAG_SECURE
        );
        getWindow().setSoftInputMode(WindowManager.LayoutParams.SOFT_INPUT_ADJUST_RESIZE);

        vault = new VaultCrypto(this);
        mainHandler = new Handler(Looper.getMainLooper());
        executor = Executors.newSingleThreadExecutor();

        buildUi();
        handleShareIntent(getIntent());
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        setIntent(intent);
        cancelAutoDismiss();
        cancelBioPrompt();
        stopHoldFeedback();
        releaseSessionAsync();
        loadedTags.clear();
        selectedTagIds.clear();
        editingPromptTag = null;
        editingPromptChip = null;
        if (aiPromptSection != null) aiPromptSection.setVisibility(View.GONE);
        finishing = false;
        cardLayout.animate().cancel();
        cardLayout.setAlpha(1f);
        cardLayout.setTranslationY(0f);
        handleShareIntent(intent);
    }

    @Override
    protected void onDestroy() {
        destroyed = true;
        cancelAutoDismiss();
        cancelBioPrompt();
        stopHoldFeedback();
        if (mainHandler != null) {
            mainHandler.removeCallbacksAndMessages(null);
        }
        releaseSessionAsync();
        if (executor != null) {
            executor.shutdownNow();
        }
        super.onDestroy();
    }

    private void buildUi() {
        rootLayout = new FrameLayout(this);
        rootLayout.setBackgroundColor(Color.TRANSPARENT);
        rootLayout.setClickable(true);
        rootLayout.setOnClickListener(v -> dismissWithFade());

        cardLayout = new LinearLayout(this);
        cardLayout.setOrientation(LinearLayout.VERTICAL);
        cardLayout.setClickable(true);
        cardLayout.setBackground(makeRoundedRect(0xFF0C0C0F, 0xFF26262B, dp(20), dp(1)));
        cardLayout.setElevation(dp(16));
        cardLayout.setPadding(dp(16), dp(14), dp(16), dp(14));

        FrameLayout.LayoutParams cardLp = new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT,
                Gravity.BOTTOM | Gravity.CENTER_HORIZONTAL
        );
        cardLp.leftMargin = dp(14);
        cardLp.rightMargin = dp(14);
        cardLp.bottomMargin = dp(18);
        rootLayout.addView(cardLayout, cardLp);

        // 避開底部手勢導覽列與輸入法鍵盤
        rootLayout.setOnApplyWindowInsetsListener((v, insets) -> {
            int navBottom = insets.getInsets(WindowInsets.Type.systemBars()).bottom;
            int imeBottom = insets.getInsets(WindowInsets.Type.ime()).bottom;
            FrameLayout.LayoutParams lp = (FrameLayout.LayoutParams) cardLayout.getLayoutParams();
            lp.bottomMargin = Math.max(navBottom, imeBottom) + dp(16);
            cardLayout.setLayoutParams(lp);
            return insets;
        });

        // 頂部精簡狀態列
        LinearLayout topRow = new LinearLayout(this);
        topRow.setOrientation(LinearLayout.HORIZONTAL);
        topRow.setGravity(Gravity.CENTER_VERTICAL);

        spinner = new ProgressBar(this, null, android.R.attr.progressBarStyleSmall);
        LinearLayout.LayoutParams spinLp = new LinearLayout.LayoutParams(dp(18), dp(18));
        spinLp.rightMargin = dp(10);
        topRow.addView(spinner, spinLp);

        statusIcon = new TextView(this);
        statusIcon.setTextSize(TypedValue.COMPLEX_UNIT_SP, 15);
        statusIcon.setTypeface(Typeface.DEFAULT_BOLD);
        statusIcon.setVisibility(View.GONE);
        LinearLayout.LayoutParams iconLp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT
        );
        iconLp.rightMargin = dp(8);
        topRow.addView(statusIcon, iconLp);

        statusText = new TextView(this);
        statusText.setTextColor(0xFFF4F4F5);
        statusText.setTextSize(TypedValue.COMPLEX_UNIT_SP, 14);
        statusText.setMaxLines(3);
        statusText.setEllipsize(TextUtils.TruncateAt.END);
        LinearLayout.LayoutParams textLp = new LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f);
        topRow.addView(statusText, textLp);

        addTagsBtn = makePillButton("加標籤", 0xFF1A1A20, 0xFF34343D, 0xFFE4E4E7);
        addTagsBtn.setVisibility(View.GONE);
        addTagsBtn.setOnClickListener(v -> onAddTagsClicked());
        LinearLayout.LayoutParams addLp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT
        );
        addLp.leftMargin = dp(10);
        topRow.addView(addTagsBtn, addLp);

        cardLayout.addView(topRow);

        // 錯誤操作列（重試 / 關閉）
        errorActionRow = new LinearLayout(this);
        errorActionRow.setOrientation(LinearLayout.HORIZONTAL);
        errorActionRow.setGravity(Gravity.END);
        errorActionRow.setVisibility(View.GONE);
        errorActionRow.setPadding(0, dp(12), 0, 0);

        TextView retryBtn = makePillButton("重試", 0xFFFFFFFF, 0xFFFFFFFF, 0xFF000000);
        retryBtn.setOnClickListener(v -> {
            // 若盲投已成功建立任務，僅重試載入標籤流程，避免重複送出下載
            if (TextUtils.isEmpty(currentJobId)) {
                startBlindDrop();
            } else {
                onAddTagsClicked();
            }
        });
        TextView closeBtn = makePillButton("關閉", 0xFF1A1A20, 0xFF32323A, 0xFFD4D4D8);
        closeBtn.setOnClickListener(v -> dismissWithFade());

        LinearLayout.LayoutParams closeLp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT
        );
        closeLp.leftMargin = dp(8);
        errorActionRow.addView(retryBtn);
        errorActionRow.addView(closeBtn, closeLp);
        cardLayout.addView(errorActionRow);

        // 主密碼備援輸入區（無指紋或取消指紋時展開）
        passwordSection = new LinearLayout(this);
        passwordSection.setOrientation(LinearLayout.VERTICAL);
        passwordSection.setVisibility(View.GONE);
        passwordSection.setPadding(0, dp(12), 0, 0);

        passwordInput = new EditText(this);
        passwordInput.setHint("輸入主密碼以選取標籤");
        passwordInput.setHintTextColor(0xFF71717A);
        passwordInput.setTextColor(0xFFFFFFFF);
        passwordInput.setTextSize(TypedValue.COMPLEX_UNIT_SP, 14);
        passwordInput.setSingleLine(true);
        passwordInput.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_PASSWORD);
        passwordInput.setImeOptions(EditorInfo.IME_ACTION_DONE);
        passwordInput.setBackground(makeRoundedRect(0xFF141418, 0xFF2E2E36, dp(12), dp(1)));
        passwordInput.setPadding(dp(12), dp(10), dp(12), dp(10));
        passwordInput.setOnEditorActionListener((v, actionId, event) -> {
            if (actionId == EditorInfo.IME_ACTION_DONE) {
                submitInlinePassword();
                return true;
            }
            return false;
        });
        passwordSection.addView(passwordInput, new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT
        ));

        LinearLayout pwBtnRow = new LinearLayout(this);
        pwBtnRow.setOrientation(LinearLayout.HORIZONTAL);
        pwBtnRow.setGravity(Gravity.END);
        pwBtnRow.setPadding(0, dp(10), 0, 0);

        TextView pwCancelBtn = makePillButton("取消", 0xFF1A1A20, 0xFF32323A, 0xFFD4D4D8);
        pwCancelBtn.setOnClickListener(v -> dismissWithFade());
        passwordSubmitBtn = makePillButton("解鎖", 0xFFFFFFFF, 0xFFFFFFFF, 0xFF000000);
        passwordSubmitBtn.setOnClickListener(v -> submitInlinePassword());

        LinearLayout.LayoutParams submitLp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT
        );
        submitLp.leftMargin = dp(8);
        pwBtnRow.addView(pwCancelBtn);
        pwBtnRow.addView(passwordSubmitBtn, submitLp);
        passwordSection.addView(pwBtnRow);
        cardLayout.addView(passwordSection);

        // 標籤複選區（解鎖後展開）
        tagSection = new LinearLayout(this);
        tagSection.setOrientation(LinearLayout.VERTICAL);
        tagSection.setVisibility(View.GONE);
        tagSection.setPadding(0, dp(12), 0, 0);

        LinearLayout tagHeader = new LinearLayout(this);
        tagHeader.setOrientation(LinearLayout.HORIZONTAL);
        tagHeader.setGravity(Gravity.CENTER_VERTICAL);
        tagHeader.setPadding(0, 0, 0, dp(8));

        tagHeaderTitle = new TextView(this);
        tagHeaderTitle.setText("選擇標籤（長按 3 秒設 AI 提示詞）");
        tagHeaderTitle.setTextColor(0xFFA1A1AA);
        tagHeaderTitle.setTextSize(TypedValue.COMPLEX_UNIT_SP, 12.5f);
        tagHeader.addView(tagHeaderTitle, new LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f));

        keepUntaggedBtn = new TextView(this);
        keepUntaggedBtn.setText("交給 AI 自動分");
        keepUntaggedBtn.setTextColor(0xFF93C5FD);
        keepUntaggedBtn.setTextSize(TypedValue.COMPLEX_UNIT_SP, 12.5f);
        keepUntaggedBtn.setPadding(dp(6), dp(2), dp(2), dp(2));
        keepUntaggedBtn.setOnClickListener(v -> dismissWithFade());
        tagHeader.addView(keepUntaggedBtn);
        tagSection.addView(tagHeader);

        // 長按 3 秒蓄力提示條
        holdFeedbackWrap = new LinearLayout(this);
        holdFeedbackWrap.setOrientation(LinearLayout.VERTICAL);
        holdFeedbackWrap.setVisibility(View.GONE);
        holdFeedbackWrap.setPadding(0, 0, 0, dp(8));

        holdFeedbackText = new TextView(this);
        holdFeedbackText.setTextColor(0xFFBFDBFE);
        holdFeedbackText.setTextSize(TypedValue.COMPLEX_UNIT_SP, 11.5f);
        holdFeedbackText.setPadding(0, 0, 0, dp(4));
        holdFeedbackWrap.addView(holdFeedbackText);

        FrameLayout track = new FrameLayout(this);
        track.setBackground(makeRoundedRect(0xFF1F2430, 0, dp(99), 0));
        holdFeedbackFill = new View(this);
        holdFeedbackFill.setBackground(makeRoundedRect(0xFF8AB4F8, 0, dp(99), 0));
        holdFeedbackFill.setPivotX(0f);
        holdFeedbackFill.setScaleX(0f);
        track.addView(holdFeedbackFill, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT
        ));
        holdFeedbackWrap.addView(track, new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, dp(4)
        ));
        tagSection.addView(holdFeedbackWrap);

        tagScroll = new UiKit.MaxHeightScrollView(this, dp(220));
        tagScroll.setVerticalScrollBarEnabled(false);
        tagFlow = new UiKit.FlowLayout(this, dp(8), dp(8));
        tagScroll.addView(tagFlow, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT
        ));
        tagSection.addView(tagScroll, new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT
        ));

        emptyTagsHint = new TextView(this);
        emptyTagsHint.setText("尚未建立標籤，將保留於無標籤");
        emptyTagsHint.setTextColor(0xFFA1A1AA);
        emptyTagsHint.setTextSize(TypedValue.COMPLEX_UNIT_SP, 13.5f);
        emptyTagsHint.setPadding(dp(2), dp(4), dp(2), dp(4));
        emptyTagsHint.setVisibility(View.GONE);
        tagSection.addView(emptyTagsHint, new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT
        ));

        tagFooterRow = new LinearLayout(this);
        tagFooterRow.setOrientation(LinearLayout.HORIZONTAL);
        tagFooterRow.setGravity(Gravity.END);
        tagFooterRow.setPadding(0, dp(12), 0, 0);

        emptyCloseBtn = makePillButton("關閉", 0xFF1A1A20, 0xFF32323A, 0xFFD4D4D8);
        emptyCloseBtn.setOnClickListener(v -> dismissWithFade());
        emptyCloseBtn.setVisibility(View.GONE);
        tagFooterRow.addView(emptyCloseBtn);

        applyTagsBtn = makePillButton("套用標籤", 0xFF27272A, 0xFF3F3F46, 0xFF71717A);
        applyTagsBtn.setOnClickListener(v -> onApplyTagsClicked());
        tagFooterRow.addView(applyTagsBtn);

        tagSection.addView(tagFooterRow, new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT
        ));
        cardLayout.addView(tagSection);

        // 原生標籤 AI 三欄結構化規則編輯區（長按標籤 3 秒展開，與桌面端同步不互相覆蓋）
        aiPromptSection = new LinearLayout(this);
        aiPromptSection.setOrientation(LinearLayout.VERTICAL);
        aiPromptSection.setVisibility(View.GONE);
        aiPromptSection.setPadding(0, dp(12), 0, 0);

        aiPromptTitle = new TextView(this);
        aiPromptTitle.setTextColor(0xFFBFDBFE);
        aiPromptTitle.setTextSize(TypedValue.COMPLEX_UNIT_SP, 13);
        aiPromptTitle.setTypeface(Typeface.DEFAULT_BOLD);
        aiPromptTitle.setPadding(0, 0, 0, dp(4));
        aiPromptSection.addView(aiPromptTitle);

        TextView aiPromptHint = new TextView(this);
        aiPromptHint.setText("三欄結構化規則（最高優先，儲存後同步電腦端）");
        aiPromptHint.setTextColor(0xFFA1A1AA);
        aiPromptHint.setTextSize(TypedValue.COMPLEX_UNIT_SP, 11.5f);
        aiPromptHint.setPadding(0, 0, 0, dp(8));
        aiPromptSection.addView(aiPromptHint);

        UiKit.MaxHeightScrollView ruleScroll = new UiKit.MaxHeightScrollView(this, dp(240));
        ruleScroll.setVerticalScrollBarEnabled(false);
        LinearLayout ruleFields = new LinearLayout(this);
        ruleFields.setOrientation(LinearLayout.VERTICAL);

        ruleFields.addView(makeRuleFieldLabel("符合條件（Include）", 0xFF93C5FD));
        aiRuleIncludeInput = UiKit.makeMultilineInput(this, "必含外觀、服裝、動作或場景特徵", 2, 4, 0xFF36455E);
        aiRuleIncludeInput.setFilters(new InputFilter[]{new InputFilter.LengthFilter(500)});
        ruleFields.addView(aiRuleIncludeInput, makeRuleInputLp());

        ruleFields.addView(makeRuleFieldLabel("排除條件（Exclude）", 0xFFFCA5A5));
        aiRuleExcludeInput = UiKit.makeMultilineInput(this, "容易誤判、須排除的條件", 1, 3, 0xFF5E363A);
        aiRuleExcludeInput.setFilters(new InputFilter[]{new InputFilter.LengthFilter(300)});
        ruleFields.addView(aiRuleExcludeInput, makeRuleInputLp());

        ruleFields.addView(makeRuleFieldLabel("補充備註（Notes）", 0xFFA1A1AA));
        aiRuleNotesInput = UiKit.makeMultilineInput(this, "語氣、界線或額外說明（選填）", 1, 2, 0xFF32323A);
        aiRuleNotesInput.setFilters(new InputFilter[]{new InputFilter.LengthFilter(240)});
        ruleFields.addView(aiRuleNotesInput, new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT
        ));

        ruleScroll.addView(ruleFields, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT
        ));
        aiPromptSection.addView(ruleScroll, new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT
        ));

        LinearLayout aiPromptBtnRow = new LinearLayout(this);
        aiPromptBtnRow.setOrientation(LinearLayout.HORIZONTAL);
        aiPromptBtnRow.setGravity(Gravity.END);
        aiPromptBtnRow.setPadding(0, dp(10), 0, 0);

        TextView aiPromptBackBtn = makePillButton("返回", 0xFF1A1A20, 0xFF32323A, 0xFFD4D4D8);
        aiPromptBackBtn.setOnClickListener(v -> closeInlineAiPromptEditor());
        aiPromptClearBtn = makePillButton("清空", 0xFF1A1A20, 0xFF3F2629, 0xFFFCA5A5);
        aiPromptClearBtn.setOnClickListener(v -> submitInlineAiRules("", "", ""));
        aiPromptSaveBtn = makePillButton("儲存規則", 0xFFFFFFFF, 0xFFFFFFFF, 0xFF000000);
        aiPromptSaveBtn.setOnClickListener(v -> submitInlineAiRules(
                aiRuleIncludeInput.getText().toString(),
                aiRuleExcludeInput.getText().toString(),
                aiRuleNotesInput.getText().toString()
        ));

        LinearLayout.LayoutParams clearLp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT
        );
        clearLp.leftMargin = dp(8);
        LinearLayout.LayoutParams saveLp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT
        );
        saveLp.leftMargin = dp(8);
        aiPromptBtnRow.addView(aiPromptBackBtn);
        aiPromptBtnRow.addView(aiPromptClearBtn, clearLp);
        aiPromptBtnRow.addView(aiPromptSaveBtn, saveLp);
        aiPromptSection.addView(aiPromptBtnRow);
        cardLayout.addView(aiPromptSection);

        setContentView(rootLayout);
    }

    private void handleShareIntent(Intent intent) {
        String url = extractUrlFromIntent(intent);
        if (url == null) {
            Toast.makeText(this, "未偵測到連結", Toast.LENGTH_SHORT).show();
            finishImmediately();
            return;
        }
        if (!vault.hasDeviceToken()) {
            Toast.makeText(this, "請先開啟 Para 完成手機配對", Toast.LENGTH_SHORT).show();
            Intent openMain = new Intent(this, MainActivity.class);
            openMain.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
            startActivity(openMain);
            finishImmediately();
            return;
        }
        deviceToken = vault.getDeviceToken();
        if (deviceToken == null || deviceToken.isEmpty()) {
            Toast.makeText(this, "請先開啟 Para 重新完成手機配對", Toast.LENGTH_SHORT).show();
            Intent openMain = new Intent(this, MainActivity.class);
            openMain.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
            startActivity(openMain);
            finishImmediately();
            return;
        }
        sharedUrl = url;
        currentJobId = null;
        startBlindDrop();
    }

    private String extractUrlFromIntent(Intent intent) {
        if (intent == null) {
            return null;
        }
        String text = intent.getStringExtra(Intent.EXTRA_TEXT);
        String subject = intent.getStringExtra(Intent.EXTRA_SUBJECT);
        String url = ParaApi.extractFirstUrl(text, subject);
        if (url != null) {
            return url;
        }
        ClipData clip = intent.getClipData();
        if (clip != null) {
            for (int i = 0; i < clip.getItemCount(); i++) {
                CharSequence coerced = clip.getItemAt(i).coerceToText(this);
                if (coerced != null) {
                    url = ParaApi.extractFirstUrl(coerced.toString());
                    if (url != null) {
                        return url;
                    }
                }
            }
        }
        return null;
    }

    private void startBlindDrop() {
        cancelAutoDismiss();
        setLoadingState("正在傳送至電腦…");
        final String targetUrl = sharedUrl;
        final String token = deviceToken;
        final ParaApi api = new ParaApi(vault.getServerUrl());

        executor.execute(() -> {
            try {
                ParaApi.DropResult result = api.blindDrop(token, targetUrl);
                runOnUiIfAlive(() -> {
                    currentJobId = result.jobId;
                    String label = TextUtils.isEmpty(result.targetLabel) ? "無標籤" : result.targetLabel;
                    setSuccessState("已送往電腦背景下載（" + label + "）", !TextUtils.isEmpty(currentJobId));
                    scheduleAutoDismiss(AUTO_DISMISS_MS);
                });
            } catch (ParaApi.ApiException e) {
                runOnUiIfAlive(() -> setErrorState(e.getMessage()));
            } catch (Exception e) {
                runOnUiIfAlive(() -> setErrorState("傳送失敗，請稍後重試"));
            }
        });
    }

    private void onAddTagsClicked() {
        cancelAutoDismiss();
        addTagsBtn.setVisibility(View.GONE);
        errorActionRow.setVisibility(View.GONE);

        if (vault.hasBioToken() && VaultCrypto.isStrongBiometricAvailable(this)) {
            Cipher cipher = vault.prepareDecryptBioCipher();
            if (cipher != null) {
                setLoadingState("請驗證指紋以載入標籤…");
                launchBiometricForTags(cipher);
                return;
            }
        }
        showInlinePasswordPrompt("請輸入主密碼以選取標籤");
    }

    private void launchBiometricForTags(Cipher decryptCipher) {
        cancelBioPrompt();
        bioCancel = BiometricAuthHelper.authenticate(
                this,
                decryptCipher,
                "Para 選取標籤",
                "驗證指紋以載入標籤列表",
                "改用主密碼",
                new BiometricAuthHelper.Callback() {
                    @Override
                    public void onSucceeded(Cipher authed) {
                        bioCancel = null;
                        try {
                            String rawBioToken = vault.decryptBioToken(authed);
                            unlockAndLoadTagsWithBio(rawBioToken);
                        } catch (Exception e) {
                            vault.clearBioToken();
                            showInlinePasswordPrompt("硬體指紋憑證已失效，請改用主密碼");
                        }
                    }

                    @Override
                    public void onError(int errorCode, CharSequence errString) {
                        bioCancel = null;
                        runOnUiIfAlive(() -> showInlinePasswordPrompt("改用主密碼以選取標籤"));
                    }

                    @Override
                    public void onNegative() {
                        runOnUiIfAlive(() -> showInlinePasswordPrompt("改用主密碼驗證"));
                    }
                }
        );
    }

    private void unlockAndLoadTagsWithBio(String rawBioToken) {
        setLoadingState("正在載入標籤…");
        final ParaApi api = new ParaApi(vault.getServerUrl());
        final String devTok = deviceToken;
        executor.execute(() -> {
            String sessionToken = null;
            try {
                sessionToken = api.nativeUnlock(devTok, rawBioToken);
                List<ParaApi.TagItem> tags = api.listTags(devTok, sessionToken);
                final String readySession = sessionToken;
                if (destroyed) {
                    api.lockSessionQuietly(devTok, readySession);
                    return;
                }
                mainHandler.post(() -> {
                    if (destroyed || isFinishing()) {
                        lockTokenInBackground(api, devTok, readySession);
                        return;
                    }
                    activeSessionToken = readySession;
                    showTagPicker(tags);
                });
            } catch (ParaApi.ApiException e) {
                if (sessionToken != null) {
                    api.lockSessionQuietly(devTok, sessionToken);
                }
                if (e.status == 401) {
                    vault.clearBioToken();
                    runOnUiIfAlive(() -> showInlinePasswordPrompt("硬體指紋憑證已失效，請輸入主密碼"));
                } else {
                    runOnUiIfAlive(() -> setErrorState(e.getMessage()));
                }
            } catch (Exception e) {
                if (sessionToken != null) {
                    api.lockSessionQuietly(devTok, sessionToken);
                }
                runOnUiIfAlive(() -> setErrorState("載入標籤失敗"));
            }
        });
    }

    private void showInlinePasswordPrompt(String message) {
        cancelAutoDismiss();
        spinner.setVisibility(View.GONE);
        statusIcon.setVisibility(View.GONE);
        statusText.setTextColor(0xFFE4E4E7);
        statusText.setText(message);
        addTagsBtn.setVisibility(View.GONE);
        errorActionRow.setVisibility(View.GONE);
        tagSection.setVisibility(View.GONE);
        passwordSection.setVisibility(View.VISIBLE);
        passwordSubmitBtn.setEnabled(true);
        passwordInput.setEnabled(true);
        passwordInput.requestFocus();
        InputMethodManager imm = getSystemService(InputMethodManager.class);
        if (imm != null) {
            imm.showSoftInput(passwordInput, InputMethodManager.SHOW_IMPLICIT);
        }
    }

    private void submitInlinePassword() {
        String pw = passwordInput.getText().toString();
        if (pw.isEmpty()) {
            statusText.setTextColor(0xFFF87171);
            statusText.setText("請輸入主密碼");
            return;
        }
        hideKeyboard();
        passwordSubmitBtn.setEnabled(false);
        passwordInput.setEnabled(false);
        setLoadingState("正在驗證並載入標籤…");

        final ParaApi api = new ParaApi(vault.getServerUrl());
        final String devTok = deviceToken;
        executor.execute(() -> {
            String sessionToken = null;
            try {
                sessionToken = api.loginPassword(devTok, pw);
                List<ParaApi.TagItem> tags = api.listTags(devTok, sessionToken);
                final String readySession = sessionToken;
                if (destroyed) {
                    api.lockSessionQuietly(devTok, readySession);
                    return;
                }
                mainHandler.post(() -> {
                    if (destroyed || isFinishing()) {
                        lockTokenInBackground(api, devTok, readySession);
                        return;
                    }
                    passwordInput.setText("");
                    activeSessionToken = readySession;
                    showTagPicker(tags);
                });
            } catch (ParaApi.ApiException e) {
                if (sessionToken != null) {
                    api.lockSessionQuietly(devTok, sessionToken);
                }
                runOnUiIfAlive(() -> {
                    showInlinePasswordPrompt(e.getMessage());
                    statusText.setTextColor(0xFFF87171);
                });
            } catch (Exception e) {
                if (sessionToken != null) {
                    api.lockSessionQuietly(devTok, sessionToken);
                }
                runOnUiIfAlive(() -> {
                    showInlinePasswordPrompt("驗證失敗，請重試");
                    statusText.setTextColor(0xFFF87171);
                });
            }
        });
    }

    private void showTagPicker(List<ParaApi.TagItem> tags) {
        spinner.setVisibility(View.GONE);
        statusIcon.setVisibility(View.VISIBLE);
        statusIcon.setText("✓");
        statusIcon.setTextColor(0xFF34A853);
        statusText.setTextColor(0xFFF4F4F5);
        statusText.setText("已送往電腦背景下載");
        addTagsBtn.setVisibility(View.GONE);
        errorActionRow.setVisibility(View.GONE);
        passwordSection.setVisibility(View.GONE);
        tagSection.setVisibility(View.VISIBLE);

        loadedTags.clear();
        selectedTagIds.clear();
        tagFlow.removeAllViews();

        if (tags == null || tags.isEmpty()) {
            // 無可用標籤時立即釋放背景工作階段
            releaseSessionAsync();
            tagHeaderTitle.setText("標籤");
            keepUntaggedBtn.setVisibility(View.GONE);
            tagScroll.setVisibility(View.GONE);
            emptyTagsHint.setVisibility(View.VISIBLE);
            applyTagsBtn.setVisibility(View.GONE);
            emptyCloseBtn.setVisibility(View.VISIBLE);
            return;
        }

        loadedTags.addAll(tags);
        keepUntaggedBtn.setVisibility(View.VISIBLE);
        tagScroll.setVisibility(View.VISIBLE);
        emptyTagsHint.setVisibility(View.GONE);
        emptyCloseBtn.setVisibility(View.GONE);
        applyTagsBtn.setVisibility(View.VISIBLE);

        for (ParaApi.TagItem tag : tags) {
            TextView chip = makePillButton(formatTagChipText(tag), 0xFF18181D, 0xFF2E2E36, 0xFFE4E4E7);
            chip.setEllipsize(TextUtils.TruncateAt.END);
            applyTagChipStyle(chip, false, tag.hasAiRule());
            chip.setOnClickListener(v -> {
                boolean nowSelected;
                if (selectedTagIds.contains(tag.id)) {
                    selectedTagIds.remove(tag.id);
                    nowSelected = false;
                } else {
                    selectedTagIds.add(tag.id);
                    nowSelected = true;
                }
                applyTagChipStyle(chip, nowSelected, tag.hasAiRule());
                updateTagSelectionFooter();
            });
            attachChipHold3s(chip, tag);
            tagFlow.addView(chip);
        }
        updateTagSelectionFooter();
    }

    private String formatTagChipText(ParaApi.TagItem tag) {
        return tag.hasAiRule() ? (tag.name + " · AI") : tag.name;
    }

    private void applyTagChipStyle(TextView chip, boolean selected, boolean hasAiPrompt) {
        if (selected) {
            chip.setBackground(makeRoundedRect(0xFFFFFFFF, 0xFFFFFFFF, dp(999), dp(1)));
            chip.setTextColor(0xFF000000);
        } else if (hasAiPrompt) {
            chip.setBackground(makeRoundedRect(0xFF18202E, 0xFF476999, dp(999), dp(1)));
            chip.setTextColor(0xFFDBEAFE);
        } else {
            chip.setBackground(makeRoundedRect(0xFF18181D, 0xFF2E2E36, dp(999), dp(1)));
            chip.setTextColor(0xFFE4E4E7);
        }
    }

    private void attachChipHold3s(TextView chip, ParaApi.TagItem tag) {
        final float tolerancePx = dp(12);
        final float[] downPos = new float[2];
        final long[] downTime = new long[1];
        final boolean[] triggered = new boolean[1];
        final boolean[] holding = new boolean[1];

        final Runnable visualRunnable = () -> {
            if (!holding[0] || destroyed) return;
            startHoldFeedback(tag.name);
        };
        final Runnable triggerRunnable = () -> {
            if (!holding[0] || destroyed) return;
            holding[0] = false;
            triggered[0] = true;
            stopHoldFeedback();
            vibrateBriefly();
            openInlineAiPromptEditor(tag, chip);
        };

        chip.setOnTouchListener((v, event) -> {
            switch (event.getActionMasked()) {
                case MotionEvent.ACTION_DOWN:
                    downPos[0] = event.getRawX();
                    downPos[1] = event.getRawY();
                    downTime[0] = System.currentTimeMillis();
                    triggered[0] = false;
                    holding[0] = true;
                    mainHandler.postDelayed(visualRunnable, HOLD_VISUAL_DELAY_MS);
                    mainHandler.postDelayed(triggerRunnable, HOLD_PROMPT_MS);
                    return true;
                case MotionEvent.ACTION_MOVE:
                    if (holding[0]) {
                        float dx = event.getRawX() - downPos[0];
                        float dy = event.getRawY() - downPos[1];
                        if (Math.hypot(dx, dy) > tolerancePx) {
                            holding[0] = false;
                            mainHandler.removeCallbacks(visualRunnable);
                            mainHandler.removeCallbacks(triggerRunnable);
                            stopHoldFeedback();
                        }
                    }
                    return false;
                case MotionEvent.ACTION_UP:
                    mainHandler.removeCallbacks(visualRunnable);
                    mainHandler.removeCallbacks(triggerRunnable);
                    stopHoldFeedback();
                    boolean wasHolding = holding[0];
                    holding[0] = false;
                    if (triggered[0]) {
                        return true;
                    }
                    long heldMs = System.currentTimeMillis() - downTime[0];
                    if (wasHolding && heldMs < 380L) {
                        v.performClick();
                    }
                    return true;
                case MotionEvent.ACTION_CANCEL:
                    holding[0] = false;
                    mainHandler.removeCallbacks(visualRunnable);
                    mainHandler.removeCallbacks(triggerRunnable);
                    stopHoldFeedback();
                    return false;
                default:
                    return false;
            }
        });
    }

    private void startHoldFeedback(String tagName) {
        stopHoldFeedback();
        holdFeedbackText.setText("繼續按住以設定「" + tagName + "」AI 提示詞…");
        holdFeedbackFill.setScaleX(0f);
        holdFeedbackWrap.setVisibility(View.VISIBLE);
        holdAnimator = ValueAnimator.ofFloat(0f, 1f);
        holdAnimator.setDuration(HOLD_PROMPT_MS - HOLD_VISUAL_DELAY_MS);
        holdAnimator.setInterpolator(new LinearInterpolator());
        holdAnimator.addUpdateListener(anim -> holdFeedbackFill.setScaleX((Float) anim.getAnimatedValue()));
        holdAnimator.start();
    }

    private void stopHoldFeedback() {
        if (holdAnimator != null) {
            holdAnimator.cancel();
            holdAnimator = null;
        }
        if (holdFeedbackWrap != null) {
            holdFeedbackWrap.setVisibility(View.GONE);
        }
        if (holdFeedbackFill != null) {
            holdFeedbackFill.setScaleX(0f);
        }
    }

    private void vibrateBriefly() {
        try {
            Vibrator vib = null;
            if (Build.VERSION.SDK_INT >= 31) {
                VibratorManager vm = getSystemService(VibratorManager.class);
                if (vm != null) vib = vm.getDefaultVibrator();
            } else {
                vib = getSystemService(Vibrator.class);
            }
            if (vib != null && vib.hasVibrator()) {
                vib.vibrate(VibrationEffect.createOneShot(35L, VibrationEffect.DEFAULT_AMPLITUDE));
            }
        } catch (Exception ignored) {
        }
    }

    private TextView makeRuleFieldLabel(String text, int color) {
        TextView tv = new TextView(this);
        tv.setText(text);
        tv.setTextColor(color);
        tv.setTextSize(TypedValue.COMPLEX_UNIT_SP, 11.5f);
        tv.setTypeface(Typeface.DEFAULT_BOLD);
        tv.setPadding(dp(2), 0, 0, dp(3));
        return tv;
    }

    private LinearLayout.LayoutParams makeRuleInputLp() {
        LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT
        );
        lp.bottomMargin = dp(8);
        return lp;
    }

    private void openInlineAiPromptEditor(ParaApi.TagItem tag, TextView chip) {
        editingPromptTag = tag;
        editingPromptChip = chip;
        tagSection.setVisibility(View.GONE);
        aiPromptSection.setVisibility(View.VISIBLE);
        aiPromptTitle.setText("AI 規則 · " + tag.name);

        // 若僅有舊版單欄 ai_prompt，自動帶入「符合條件」避免遺失原有提示詞
        String initialInc = !TextUtils.isEmpty(tag.aiRuleInclude) ? tag.aiRuleInclude : tag.aiPrompt;
        aiRuleIncludeInput.setText(initialInc == null ? "" : initialInc);
        aiRuleIncludeInput.setSelection(aiRuleIncludeInput.getText().length());
        aiRuleExcludeInput.setText(tag.aiRuleExclude == null ? "" : tag.aiRuleExclude);
        aiRuleNotesInput.setText(tag.aiRuleNotes == null ? "" : tag.aiRuleNotes);
        setRuleEditorEnabled(true);
        aiPromptSaveBtn.setText("儲存規則");
        aiPromptClearBtn.setVisibility(tag.hasAiRule() ? View.VISIBLE : View.GONE);
        aiRuleIncludeInput.requestFocus();
        InputMethodManager imm = getSystemService(InputMethodManager.class);
        if (imm != null) {
            imm.showSoftInput(aiRuleIncludeInput, InputMethodManager.SHOW_IMPLICIT);
        }
    }

    private void setRuleEditorEnabled(boolean enabled) {
        aiRuleIncludeInput.setEnabled(enabled);
        aiRuleExcludeInput.setEnabled(enabled);
        aiRuleNotesInput.setEnabled(enabled);
        aiPromptSaveBtn.setEnabled(enabled);
        aiPromptClearBtn.setEnabled(enabled);
    }

    private void closeInlineAiPromptEditor() {
        hideKeyboard();
        editingPromptTag = null;
        editingPromptChip = null;
        aiPromptSection.setVisibility(View.GONE);
        tagSection.setVisibility(View.VISIBLE);
    }

    private void submitInlineAiRules(String rawInclude, String rawExclude, String rawNotes) {
        final ParaApi.TagItem tag = editingPromptTag;
        final TextView chip = editingPromptChip;
        if (tag == null || TextUtils.isEmpty(activeSessionToken)) {
            closeInlineAiPromptEditor();
            return;
        }
        hideKeyboard();
        setRuleEditorEnabled(false);
        aiPromptSaveBtn.setText("儲存中…");

        final ParaApi api = new ParaApi(vault.getServerUrl());
        final String devTok = deviceToken;
        final String sessTok = activeSessionToken;
        executor.execute(() -> {
            try {
                ParaApi.TagAiRuleResult saved = api.updateTagAiRules(
                        devTok, sessTok, tag.id, rawInclude, rawExclude, rawNotes
                );
                runOnUiIfAlive(() -> {
                    tag.aiRuleInclude = saved.include;
                    tag.aiRuleExclude = saved.exclude;
                    tag.aiRuleNotes = saved.notes;
                    tag.aiPrompt = saved.aiPrompt;
                    if (chip != null) {
                        chip.setText(formatTagChipText(tag));
                        applyTagChipStyle(chip, selectedTagIds.contains(tag.id), tag.hasAiRule());
                    }
                    Toast.makeText(
                            ShareActivity.this,
                            tag.hasAiRule()
                                    ? "已儲存「" + tag.name + "」AI 規則"
                                    : "已清空「" + tag.name + "」AI 規則",
                            Toast.LENGTH_SHORT
                    ).show();
                    closeInlineAiPromptEditor();
                });
            } catch (ParaApi.ApiException e) {
                runOnUiIfAlive(() -> {
                    setRuleEditorEnabled(true);
                    aiPromptSaveBtn.setText("儲存規則");
                    Toast.makeText(ShareActivity.this, e.getMessage(), Toast.LENGTH_SHORT).show();
                });
            } catch (Exception e) {
                runOnUiIfAlive(() -> {
                    setRuleEditorEnabled(true);
                    aiPromptSaveBtn.setText("儲存規則");
                    Toast.makeText(ShareActivity.this, "儲存規則失敗", Toast.LENGTH_SHORT).show();
                });
            }
        });
    }

    private void updateTagSelectionFooter() {
        int count = selectedTagIds.size();
        if (count == 0) {
            tagHeaderTitle.setText("選擇標籤（長按 3 秒設 AI 提示詞）");
            applyTagsBtn.setEnabled(false);
            applyTagsBtn.setBackground(makeRoundedRect(0xFF27272A, 0xFF3F3F46, dp(999), dp(1)));
            applyTagsBtn.setTextColor(0xFF71717A);
        } else {
            tagHeaderTitle.setText("選擇標籤（已選 " + count + " 個）");
            applyTagsBtn.setEnabled(true);
            applyTagsBtn.setBackground(makeRoundedRect(0xFFFFFFFF, 0xFFFFFFFF, dp(999), dp(1)));
            applyTagsBtn.setTextColor(0xFF000000);
        }
    }

    private void onApplyTagsClicked() {
        if (selectedTagIds.isEmpty()) {
            return;
        }
        if (TextUtils.isEmpty(currentJobId) || TextUtils.isEmpty(activeSessionToken)) {
            dismissWithFade();
            return;
        }
        for (int i = 0; i < tagFlow.getChildCount(); i++) {
            tagFlow.getChildAt(i).setEnabled(false);
        }
        applyTagsBtn.setEnabled(false);
        setLoadingState("正在套用標籤…");

        final ParaApi api = new ParaApi(vault.getServerUrl());
        final String devTok = deviceToken;
        final String sessTok = activeSessionToken;
        final String jobId = currentJobId;
        final List<String> chosenIds = new ArrayList<>(selectedTagIds);
        final String fallbackLabel = buildFallbackSelectedLabel(chosenIds);
        activeSessionToken = null;

        executor.execute(() -> {
            try {
                String targetLabel = api.retargetDownloadTags(devTok, sessTok, jobId, chosenIds);
                String displayLabel = TextUtils.isEmpty(targetLabel) ? fallbackLabel : targetLabel;
                runOnUiIfAlive(() -> {
                    setSuccessState("已加標籤：" + displayLabel, false);
                    scheduleAutoDismiss(RETARGET_DONE_DISMISS_MS);
                });
            } catch (ParaApi.ApiException e) {
                runOnUiIfAlive(() -> setErrorState(e.getMessage()));
            } catch (Exception e) {
                runOnUiIfAlive(() -> setErrorState("套用標籤失敗"));
            } finally {
                // 盲投補標籤後立即主動上鎖，不留任何背景工作階段
                api.lockSessionQuietly(devTok, sessTok);
            }
        });
    }

    private String buildFallbackSelectedLabel(List<String> chosenIds) {
        StringBuilder sb = new StringBuilder();
        for (ParaApi.TagItem item : loadedTags) {
            if (chosenIds.contains(item.id)) {
                if (sb.length() > 0) {
                    sb.append("、");
                }
                sb.append(item.name);
            }
        }
        return sb.length() > 0 ? sb.toString() : "無標籤";
    }

    private void setLoadingState(String msg) {
        spinner.setVisibility(View.VISIBLE);
        statusIcon.setVisibility(View.GONE);
        statusText.setTextColor(0xFFF4F4F5);
        statusText.setText(msg);
        addTagsBtn.setVisibility(View.GONE);
        errorActionRow.setVisibility(View.GONE);
        passwordSection.setVisibility(View.GONE);
        tagSection.setVisibility(View.GONE);
        if (aiPromptSection != null) aiPromptSection.setVisibility(View.GONE);
        stopHoldFeedback();
    }

    private void setSuccessState(String msg, boolean showAddTagsBtn) {
        spinner.setVisibility(View.GONE);
        statusIcon.setVisibility(View.VISIBLE);
        statusIcon.setText("✓");
        statusIcon.setTextColor(0xFF34A853);
        statusText.setTextColor(0xFFF4F4F5);
        statusText.setText(msg);
        addTagsBtn.setVisibility(showAddTagsBtn ? View.VISIBLE : View.GONE);
        errorActionRow.setVisibility(View.GONE);
        passwordSection.setVisibility(View.GONE);
        tagSection.setVisibility(View.GONE);
        if (aiPromptSection != null) aiPromptSection.setVisibility(View.GONE);
        stopHoldFeedback();
    }

    private void setErrorState(String msg) {
        cancelAutoDismiss();
        spinner.setVisibility(View.GONE);
        statusIcon.setVisibility(View.VISIBLE);
        statusIcon.setText("!");
        statusIcon.setTextColor(0xFFF87171);
        statusText.setTextColor(0xFFFCA5A5);
        statusText.setText(TextUtils.isEmpty(msg) ? "發生未知錯誤" : msg);
        addTagsBtn.setVisibility(View.GONE);
        passwordSection.setVisibility(View.GONE);
        tagSection.setVisibility(View.GONE);
        if (aiPromptSection != null) aiPromptSection.setVisibility(View.GONE);
        stopHoldFeedback();
        errorActionRow.setVisibility(View.VISIBLE);
    }

    private void scheduleAutoDismiss(long delayMs) {
        cancelAutoDismiss();
        mainHandler.postDelayed(autoDismissRunnable, delayMs);
    }

    private void cancelAutoDismiss() {
        mainHandler.removeCallbacks(autoDismissRunnable);
    }

    private void cancelBioPrompt() {
        BiometricAuthHelper.cancelQuietly(bioCancel);
        bioCancel = null;
    }

    private void releaseSessionAsync() {
        final String sess = activeSessionToken;
        final String dev = deviceToken;
        activeSessionToken = null;
        if (sess == null || sess.isEmpty()) {
            return;
        }
        lockTokenInBackground(new ParaApi(vault.getServerUrl()), dev, sess);
    }

    private void lockTokenInBackground(ParaApi api, String dev, String sess) {
        if (sess == null || sess.isEmpty()) {
            return;
        }
        Thread t = new Thread(() -> api.lockSessionQuietly(dev, sess), "para-share-lock");
        t.setDaemon(true);
        t.start();
    }

    private void dismissWithFade() {
        if (finishing || destroyed) {
            return;
        }
        finishing = true;
        cancelAutoDismiss();
        cancelBioPrompt();
        stopHoldFeedback();
        hideKeyboard();
        releaseSessionAsync();
        cardLayout.animate()
                .alpha(0f)
                .translationY(dp(12))
                .setDuration(180L)
                .withEndAction(this::finishImmediately)
                .start();
    }

    private void finishImmediately() {
        finish();
        if (Build.VERSION.SDK_INT >= 34) {
            overrideActivityTransition(OVERRIDE_TRANSITION_CLOSE, 0, 0);
        } else {
            overridePendingTransition(0, 0);
        }
    }

    private void hideKeyboard() {
        UiKit.hideKeyboard(this, passwordInput);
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

    private TextView makePillButton(String text, int bgColor, int strokeColor, int textColor) {
        return UiKit.makePillButton(this, text, bgColor, strokeColor, textColor);
    }

    private GradientDrawable makeRoundedRect(int fillColor, int strokeColor, int radiusPx, int strokePx) {
        return UiKit.roundedRect(fillColor, strokeColor, radiusPx, strokePx);
    }

    private int dp(int value) {
        return UiKit.dp(this, value);
    }
}
