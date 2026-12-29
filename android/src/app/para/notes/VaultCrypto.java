package app.para.notes;

import android.content.Context;
import android.content.SharedPreferences;
import android.hardware.biometrics.BiometricManager;
import android.security.keystore.KeyGenParameterSpec;
import android.security.keystore.KeyPermanentlyInvalidatedException;
import android.security.keystore.KeyProperties;
import android.util.Base64;

import java.nio.charset.StandardCharsets;
import java.security.GeneralSecurityException;
import java.security.KeyStore;

import javax.crypto.Cipher;
import javax.crypto.KeyGenerator;
import javax.crypto.SecretKey;
import javax.crypto.spec.GCMParameterSpec;

public final class VaultCrypto {
    public static final String DEFAULT_SERVER_URL = "";

    private static final String PREFS_NAME = "para_vault_prefs";
    private static final String KEYSTORE_PROVIDER = "AndroidKeyStore";
    private static final String ALIAS_DEVICE_KEY = "para_device_key";
    private static final String ALIAS_BIO_KEY = "para_bio_key";
    private static final String TRANSFORMATION = "AES/GCM/NoPadding";
    private static final int GCM_TAG_BITS = 128;

    private static final String KEY_SERVER_URL = "server_url";
    private static final String KEY_DEV_CT = "dev_ct";
    private static final String KEY_DEV_IV = "dev_iv";
    private static final String KEY_BIO_CT = "bio_ct";
    private static final String KEY_BIO_IV = "bio_iv";

    private final SharedPreferences prefs;

    public VaultCrypto(Context context) {
        this.prefs = context.getApplicationContext().getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE);
    }

    public String getServerUrl() {
        String raw = prefs.getString(KEY_SERVER_URL, DEFAULT_SERVER_URL);
        return normalizeUrl(raw);
    }

    public void setServerUrl(String url) {
        String normalized = normalizeUrl(url);
        prefs.edit().putString(KEY_SERVER_URL, normalized).commit();
    }

    public static String normalizeUrl(String raw) {
        if (raw == null) {
            return "";
        }
        String trimmed = raw.trim();
        while (trimmed.endsWith("/")) {
            trimmed = trimmed.substring(0, trimmed.length() - 1);
        }
        return trimmed;
    }

    public static boolean isStrongBiometricAvailable(Context context) {
        BiometricManager bm = context.getSystemService(BiometricManager.class);
        if (bm == null) {
            return false;
        }
        return bm.canAuthenticate(BiometricManager.Authenticators.BIOMETRIC_STRONG)
                == BiometricManager.BIOMETRIC_SUCCESS;
    }

    public void saveDeviceToken(String rawDeviceToken) throws GeneralSecurityException {
        if (rawDeviceToken == null || rawDeviceToken.isEmpty()) {
            throw new IllegalArgumentException("Empty device token");
        }
        SecretKey key = getOrCreateDeviceKey();
        Cipher cipher = Cipher.getInstance(TRANSFORMATION);
        cipher.init(Cipher.ENCRYPT_MODE, key);
        byte[] ct = cipher.doFinal(rawDeviceToken.getBytes(StandardCharsets.UTF_8));
        byte[] iv = cipher.getIV();
        prefs.edit()
                .putString(KEY_DEV_CT, Base64.encodeToString(ct, Base64.NO_WRAP))
                .putString(KEY_DEV_IV, Base64.encodeToString(iv, Base64.NO_WRAP))
                .commit();
    }

    public String getDeviceToken() {
        String ctB64 = prefs.getString(KEY_DEV_CT, null);
        String ivB64 = prefs.getString(KEY_DEV_IV, null);
        if (ctB64 == null || ivB64 == null) {
            return null;
        }
        try {
            SecretKey key = loadKey(ALIAS_DEVICE_KEY);
            if (key == null) {
                return null;
            }
            byte[] ct = Base64.decode(ctB64, Base64.NO_WRAP);
            byte[] iv = Base64.decode(ivB64, Base64.NO_WRAP);
            Cipher cipher = Cipher.getInstance(TRANSFORMATION);
            cipher.init(Cipher.DECRYPT_MODE, key, new GCMParameterSpec(GCM_TAG_BITS, iv));
            return new String(cipher.doFinal(ct), StandardCharsets.UTF_8);
        } catch (Exception e) {
            return null;
        }
    }

    public boolean hasDeviceToken() {
        return prefs.contains(KEY_DEV_CT) && prefs.contains(KEY_DEV_IV) && keyExists(ALIAS_DEVICE_KEY);
    }

    public Cipher prepareEncryptBioCipher() {
        try {
            // 先清除舊金鑰，避免先前因新增指紋失效的金鑰阻擋重新綁定
            deleteKeyQuietly(ALIAS_BIO_KEY);
            KeyGenerator kg = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, KEYSTORE_PROVIDER);
            KeyGenParameterSpec spec = new KeyGenParameterSpec.Builder(
                    ALIAS_BIO_KEY,
                    KeyProperties.PURPOSE_ENCRYPT | KeyProperties.PURPOSE_DECRYPT
            )
                    .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
                    .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
                    .setKeySize(256)
                    .setRandomizedEncryptionRequired(true)
                    .setUserAuthenticationRequired(true)
                    .setUserAuthenticationParameters(0, KeyProperties.AUTH_BIOMETRIC_STRONG)
                    .setInvalidatedByBiometricEnrollment(true)
                    .build();
            kg.init(spec);
            SecretKey key = kg.generateKey();
            Cipher cipher = Cipher.getInstance(TRANSFORMATION);
            cipher.init(Cipher.ENCRYPT_MODE, key);
            return cipher;
        } catch (Exception e) {
            return null;
        }
    }

    public void saveEncryptedBioToken(Cipher authedCipher, String rawBioToken) throws GeneralSecurityException {
        if (authedCipher == null || rawBioToken == null || rawBioToken.isEmpty()) {
            throw new IllegalArgumentException("Invalid cipher or biometric token");
        }
        byte[] ct = authedCipher.doFinal(rawBioToken.getBytes(StandardCharsets.UTF_8));
        byte[] iv = authedCipher.getIV();
        prefs.edit()
                .putString(KEY_BIO_CT, Base64.encodeToString(ct, Base64.NO_WRAP))
                .putString(KEY_BIO_IV, Base64.encodeToString(iv, Base64.NO_WRAP))
                .commit();
    }

    public Cipher prepareDecryptBioCipher() {
        String ctB64 = prefs.getString(KEY_BIO_CT, null);
        String ivB64 = prefs.getString(KEY_BIO_IV, null);
        if (ctB64 == null || ivB64 == null) {
            return null;
        }
        try {
            SecretKey key = loadKey(ALIAS_BIO_KEY);
            if (key == null) {
                clearBioToken();
                return null;
            }
            byte[] iv = Base64.decode(ivB64, Base64.NO_WRAP);
            Cipher cipher = Cipher.getInstance(TRANSFORMATION);
            cipher.init(Cipher.DECRYPT_MODE, key, new GCMParameterSpec(GCM_TAG_BITS, iv));
            return cipher;
        } catch (KeyPermanentlyInvalidatedException e) {
            // 系統指紋變更導致硬體金鑰永久作廢，清除舊密文以乾淨退回主密碼
            clearBioToken();
            return null;
        } catch (Exception e) {
            return null;
        }
    }

    public String decryptBioToken(Cipher authedCipher) throws GeneralSecurityException {
        String ctB64 = prefs.getString(KEY_BIO_CT, null);
        if (authedCipher == null || ctB64 == null) {
            throw new GeneralSecurityException("Missing biometric ciphertext");
        }
        byte[] ct = Base64.decode(ctB64, Base64.NO_WRAP);
        return new String(authedCipher.doFinal(ct), StandardCharsets.UTF_8);
    }

    public boolean hasBioToken() {
        return prefs.contains(KEY_BIO_CT) && prefs.contains(KEY_BIO_IV) && keyExists(ALIAS_BIO_KEY);
    }

    public void clearBioToken() {
        prefs.edit()
                .remove(KEY_BIO_CT)
                .remove(KEY_BIO_IV)
                .commit();
        deleteKeyQuietly(ALIAS_BIO_KEY);
    }

    public void clearAll() {
        prefs.edit()
                .remove(KEY_DEV_CT)
                .remove(KEY_DEV_IV)
                .remove(KEY_BIO_CT)
                .remove(KEY_BIO_IV)
                .commit();
        deleteKeyQuietly(ALIAS_DEVICE_KEY);
        deleteKeyQuietly(ALIAS_BIO_KEY);
    }

    private SecretKey getOrCreateDeviceKey() throws GeneralSecurityException {
        SecretKey existing = loadKey(ALIAS_DEVICE_KEY);
        if (existing != null) {
            return existing;
        }
        KeyGenerator kg = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, KEYSTORE_PROVIDER);
        KeyGenParameterSpec spec = new KeyGenParameterSpec.Builder(
                ALIAS_DEVICE_KEY,
                KeyProperties.PURPOSE_ENCRYPT | KeyProperties.PURPOSE_DECRYPT
        )
                .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
                .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
                .setKeySize(256)
                .setRandomizedEncryptionRequired(true)
                .build();
        kg.init(spec);
        return kg.generateKey();
    }

    private SecretKey loadKey(String alias) {
        try {
            KeyStore ks = KeyStore.getInstance(KEYSTORE_PROVIDER);
            ks.load(null);
            if (!ks.containsAlias(alias)) {
                return null;
            }
            return (SecretKey) ks.getKey(alias, null);
        } catch (Exception e) {
            return null;
        }
    }

    private boolean keyExists(String alias) {
        try {
            KeyStore ks = KeyStore.getInstance(KEYSTORE_PROVIDER);
            ks.load(null);
            return ks.containsAlias(alias);
        } catch (Exception e) {
            return false;
        }
    }

    private void deleteKeyQuietly(String alias) {
        try {
            KeyStore ks = KeyStore.getInstance(KEYSTORE_PROVIDER);
            ks.load(null);
            if (ks.containsAlias(alias)) {
                ks.deleteEntry(alias);
            }
        } catch (Exception ignored) {
        }
    }
}
