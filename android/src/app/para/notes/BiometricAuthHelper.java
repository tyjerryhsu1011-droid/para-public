package app.para.notes;

import android.app.Activity;
import android.hardware.biometrics.BiometricManager;
import android.hardware.biometrics.BiometricPrompt;
import android.os.CancellationSignal;

import javax.crypto.Cipher;

public final class BiometricAuthHelper {
    public interface Callback {
        void onSucceeded(Cipher authedCipher);
        void onError(int errorCode, CharSequence errString);
        void onNegative();
    }

    private BiometricAuthHelper() {
    }

    public static CancellationSignal authenticate(
            Activity activity,
            Cipher cipher,
            String title,
            String subtitle,
            String negativeLabel,
            Callback callback
    ) {
        CancellationSignal cancel = new CancellationSignal();
        BiometricPrompt prompt = new BiometricPrompt.Builder(activity)
                .setTitle(title)
                .setSubtitle(subtitle)
                .setAllowedAuthenticators(BiometricManager.Authenticators.BIOMETRIC_STRONG)
                .setConfirmationRequired(false)
                .setNegativeButton(negativeLabel, activity.getMainExecutor(), (dialog, which) -> callback.onNegative())
                .build();

        prompt.authenticate(
                new BiometricPrompt.CryptoObject(cipher),
                cancel,
                activity.getMainExecutor(),
                new BiometricPrompt.AuthenticationCallback() {
                    @Override
                    public void onAuthenticationSucceeded(BiometricPrompt.AuthenticationResult result) {
                        Cipher authed = (result != null && result.getCryptoObject() != null && result.getCryptoObject().getCipher() != null)
                                ? result.getCryptoObject().getCipher()
                                : cipher;
                        callback.onSucceeded(authed);
                    }

                    @Override
                    public void onAuthenticationError(int errorCode, CharSequence errString) {
                        callback.onError(errorCode, errString);
                    }
                }
        );
        return cancel;
    }

    public static void cancelQuietly(CancellationSignal signal) {
        if (signal == null) {
            return;
        }
        try {
            signal.cancel();
        } catch (Exception ignored) {
        }
    }
}
