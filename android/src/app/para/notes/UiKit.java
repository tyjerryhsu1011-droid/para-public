package app.para.notes;

import android.app.Activity;
import android.content.Context;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.text.InputType;
import android.util.TypedValue;
import android.view.Gravity;
import android.view.View;
import android.view.ViewGroup;
import android.view.inputmethod.InputMethodManager;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;

public final class UiKit {
    private UiKit() {
    }

    public static int dp(Context ctx, int value) {
        return Math.round(TypedValue.applyDimension(
                TypedValue.COMPLEX_UNIT_DIP, value, ctx.getResources().getDisplayMetrics()
        ));
    }

    public static GradientDrawable roundedRect(int fillColor, int strokeColor, int radiusPx, int strokePx) {
        GradientDrawable d = new GradientDrawable();
        d.setColor(fillColor);
        d.setCornerRadius(radiusPx);
        if (strokePx > 0) {
            d.setStroke(strokePx, strokeColor);
        }
        return d;
    }

    public static TextView makePillButton(Context ctx, String text, int bgColor, int strokeColor, int textColor) {
        TextView btn = new TextView(ctx);
        btn.setText(text);
        btn.setTextColor(textColor);
        btn.setTextSize(TypedValue.COMPLEX_UNIT_SP, 13);
        btn.setTypeface(Typeface.DEFAULT_BOLD);
        btn.setGravity(Gravity.CENTER);
        btn.setSingleLine(true);
        btn.setBackground(roundedRect(bgColor, strokeColor, dp(ctx, 999), dp(ctx, 1)));
        btn.setPadding(dp(ctx, 14), dp(ctx, 8), dp(ctx, 14), dp(ctx, 8));
        btn.setClickable(true);
        return btn;
    }

    public static TextView makeButton(Context ctx, String text, int bgColor, int textColor, float textSp) {
        TextView btn = new TextView(ctx);
        btn.setText(text);
        btn.setTextColor(textColor);
        btn.setTextSize(TypedValue.COMPLEX_UNIT_SP, textSp);
        btn.setTypeface(Typeface.DEFAULT_BOLD);
        btn.setGravity(Gravity.CENTER);
        btn.setBackground(roundedRect(bgColor, bgColor, dp(ctx, 14), 0));
        btn.setClickable(true);
        return btn;
    }

    public static TextView makeFieldLabel(Context ctx, String text) {
        TextView tv = new TextView(ctx);
        tv.setText(text);
        tv.setTextColor(0xFFA1A1AA);
        tv.setTextSize(TypedValue.COMPLEX_UNIT_SP, 12.5f);
        tv.setPadding(dp(ctx, 2), 0, 0, dp(ctx, 6));
        return tv;
    }

    public static EditText makeInput(Context ctx, String hint, int inputType) {
        EditText et = new EditText(ctx);
        et.setHint(hint);
        et.setHintTextColor(0xFF52525B);
        et.setTextColor(0xFFFFFFFF);
        et.setTextSize(TypedValue.COMPLEX_UNIT_SP, 14.5f);
        et.setSingleLine(true);
        et.setInputType(inputType);
        et.setBackground(roundedRect(0xFF111114, 0xFF27272A, dp(ctx, 12), dp(ctx, 1)));
        et.setPadding(dp(ctx, 14), dp(ctx, 12), dp(ctx, 14), dp(ctx, 12));
        return et;
    }

    public static EditText makeMultilineInput(Context ctx, String hint, int minLines, int maxLines, int strokeColor) {
        EditText et = new EditText(ctx);
        et.setHint(hint);
        et.setHintTextColor(0xFF71717A);
        et.setTextColor(0xFFFFFFFF);
        et.setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f);
        et.setGravity(Gravity.TOP | Gravity.START);
        et.setMinLines(minLines);
        et.setMaxLines(maxLines);
        et.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_FLAG_MULTI_LINE);
        et.setBackground(roundedRect(0xFF141418, strokeColor, dp(ctx, 10), dp(ctx, 1)));
        et.setPadding(dp(ctx, 11), dp(ctx, 8), dp(ctx, 11), dp(ctx, 8));
        return et;
    }

    public static LinearLayout.LayoutParams makeFieldInputLp(Context ctx) {
        LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, dp(ctx, 48)
        );
        lp.bottomMargin = dp(ctx, 14);
        return lp;
    }

    public static void hideKeyboard(Activity activity, View fallback) {
        InputMethodManager imm = activity.getSystemService(InputMethodManager.class);
        if (imm == null) {
            return;
        }
        View target = activity.getCurrentFocus();
        if (target == null) {
            target = fallback;
        }
        if (target != null) {
            imm.hideSoftInputFromWindow(target.getWindowToken(), 0);
        }
    }

    public static final class MaxHeightScrollView extends ScrollView {
        private final int maxHeightPx;

        public MaxHeightScrollView(Context ctx, int maxHeightPx) {
            super(ctx);
            this.maxHeightPx = maxHeightPx;
        }

        @Override
        protected void onMeasure(int widthMeasureSpec, int heightMeasureSpec) {
            int bounded = MeasureSpec.makeMeasureSpec(maxHeightPx, MeasureSpec.AT_MOST);
            super.onMeasure(widthMeasureSpec, bounded);
        }
    }

    public static final class FlowLayout extends ViewGroup {
        private final int hGap;
        private final int vGap;

        public FlowLayout(Context ctx, int hGap, int vGap) {
            super(ctx);
            this.hGap = hGap;
            this.vGap = vGap;
        }

        @Override
        protected void onMeasure(int widthMeasureSpec, int heightMeasureSpec) {
            int maxWidth = MeasureSpec.getMode(widthMeasureSpec) == MeasureSpec.UNSPECIFIED
                    ? Integer.MAX_VALUE
                    : MeasureSpec.getSize(widthMeasureSpec) - getPaddingLeft() - getPaddingRight();
            int x = 0;
            int y = 0;
            int rowHeight = 0;
            int count = getChildCount();

            for (int i = 0; i < count; i++) {
                View child = getChildAt(i);
                if (child.getVisibility() == GONE) {
                    continue;
                }
                child.measure(
                        MeasureSpec.makeMeasureSpec(maxWidth, MeasureSpec.AT_MOST),
                        MeasureSpec.makeMeasureSpec(0, MeasureSpec.UNSPECIFIED)
                );
                int cw = child.getMeasuredWidth();
                int ch = child.getMeasuredHeight();
                if (x > 0 && x + cw > maxWidth) {
                    x = 0;
                    y += rowHeight + vGap;
                    rowHeight = 0;
                }
                x += cw + hGap;
                rowHeight = Math.max(rowHeight, ch);
            }
            int totalHeight = y + rowHeight + getPaddingTop() + getPaddingBottom();
            setMeasuredDimension(
                    resolveSize(maxWidth + getPaddingLeft() + getPaddingRight(), widthMeasureSpec),
                    resolveSize(totalHeight, heightMeasureSpec)
            );
        }

        @Override
        protected void onLayout(boolean changed, int l, int t, int r, int b) {
            int maxWidth = (r - l) - getPaddingLeft() - getPaddingRight();
            int x = getPaddingLeft();
            int y = getPaddingTop();
            int rowHeight = 0;
            int count = getChildCount();

            for (int i = 0; i < count; i++) {
                View child = getChildAt(i);
                if (child.getVisibility() == GONE) {
                    continue;
                }
                int cw = child.getMeasuredWidth();
                int ch = child.getMeasuredHeight();
                if (x > getPaddingLeft() && (x - getPaddingLeft()) + cw > maxWidth) {
                    x = getPaddingLeft();
                    y += rowHeight + vGap;
                    rowHeight = 0;
                }
                child.layout(x, y, x + cw, y + ch);
                x += cw + hGap;
                rowHeight = Math.max(rowHeight, ch);
            }
        }
    }
}
