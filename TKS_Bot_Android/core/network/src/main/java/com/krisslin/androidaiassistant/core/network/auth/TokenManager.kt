package com.krisslin.androidaiassistant.core.network.auth

import android.content.Context
import android.content.SharedPreferences
import androidx.security.crypto.EncryptedSharedPreferences
import androidx.security.crypto.MasterKeys
import dagger.hilt.android.qualifiers.ApplicationContext
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import java.io.IOException
import java.security.GeneralSecurityException
import java.security.KeyStore
import java.util.UUID
import javax.inject.Inject
import javax.inject.Singleton

/** Token 状态：用于观察当前认证状态 */
sealed interface TokenState {
    data object Unauthenticated : TokenState
    data class Authenticated(val accessToken: String) : TokenState
}

/**
 * TokenManager 使用 EncryptedSharedPreferences 安全存储 token。
 * 初始化解密异常时清理损坏的 auth_prefs 与 Keystore 密钥并重建存储，平滑回退至 Unauthenticated。
 */
@Singleton
class TokenManager internal constructor(
    prefsProvider: () -> SharedPreferences,
    resetCorruptedPrefs: () -> Unit = {}
) {
    @Inject
    constructor(@ApplicationContext context: Context) : this(
        prefsProvider = { createEncryptedPrefs(context) },
        resetCorruptedPrefs = { resetEncryptedStore(context) }
    )

    private val prefs: SharedPreferences = openPrefsWithRecovery(prefsProvider, resetCorruptedPrefs)
    private val _tokenState = MutableStateFlow<TokenState>(loadInitialState())
    val tokenState: StateFlow<TokenState> = _tokenState.asStateFlow()

    private fun openPrefsWithRecovery(
        prefsProvider: () -> SharedPreferences,
        resetCorruptedPrefs: () -> Unit
    ): SharedPreferences {
        return try {
            prefsProvider().also(::verifyReadable)
        } catch (e: Exception) {
            if (!isRecoverableCryptoError(e)) throw e
            resetCorruptedPrefs()
            prefsProvider().also(::verifyReadable)
        }
    }

    private fun verifyReadable(target: SharedPreferences) {
        target.getString(KEY_ACCESS_TOKEN, null)
        target.getString(KEY_REFRESH_TOKEN, null)
        target.getString(KEY_DEVICE_ID, null)
    }

    private fun isRecoverableCryptoError(error: Throwable): Boolean {
        var current: Throwable? = error
        while (current != null) {
            if (current is GeneralSecurityException || current is SecurityException || current is IOException) {
                return true
            }
            val next = current.cause
            current = if (next === current) null else next
        }
        return false
    }

    private fun loadInitialState(): TokenState {
        val accessToken = prefs.getString(KEY_ACCESS_TOKEN, null)
        return if (accessToken.isNullOrBlank()) TokenState.Unauthenticated else TokenState.Authenticated(accessToken)
    }

    fun getAccessToken(): String? = prefs.getString(KEY_ACCESS_TOKEN, null)

    fun getRefreshToken(): String? = prefs.getString(KEY_REFRESH_TOKEN, null)

    fun getOrCreateDeviceId(): String {
        val existing = prefs.getString(KEY_DEVICE_ID, null)
        if (!existing.isNullOrBlank()) return existing
        val newId = "device_${UUID.randomUUID()}"
        prefs.edit().putString(KEY_DEVICE_ID, newId).apply()
        return newId
    }

    fun saveTokens(accessToken: String, refreshToken: String) {
        prefs.edit()
            .putString(KEY_ACCESS_TOKEN, accessToken)
            .putString(KEY_REFRESH_TOKEN, refreshToken)
            .apply()
        _tokenState.value = TokenState.Authenticated(accessToken)
    }

    fun clearTokens() {
        prefs.edit()
            .remove(KEY_ACCESS_TOKEN)
            .remove(KEY_REFRESH_TOKEN)
            .apply()
        _tokenState.value = TokenState.Unauthenticated
    }

    fun isAuthenticated(): Boolean = getAccessToken() != null

    companion object {
        private const val PREFS_NAME = "auth_prefs"
        private const val ANDROID_KEYSTORE = "AndroidKeyStore"
        private const val KEY_ACCESS_TOKEN = "access_token"
        private const val KEY_REFRESH_TOKEN = "refresh_token"
        private const val KEY_DEVICE_ID = "device_id"

        @Suppress("DEPRECATION")
        private fun createEncryptedPrefs(context: Context): SharedPreferences {
            val masterKeyAlias = MasterKeys.getOrCreate(MasterKeys.AES256_GCM_SPEC)
            return EncryptedSharedPreferences.create(
                PREFS_NAME,
                masterKeyAlias,
                context,
                EncryptedSharedPreferences.PrefKeyEncryptionScheme.AES256_SIV,
                EncryptedSharedPreferences.PrefValueEncryptionScheme.AES256_GCM
            )
        }

        @Suppress("DEPRECATION")
        private fun resetEncryptedStore(context: Context) {
            runCatching { context.deleteSharedPreferences(PREFS_NAME) }
            runCatching {
                val keyStore = KeyStore.getInstance(ANDROID_KEYSTORE).apply { load(null) }
                val alias = MasterKeys.AES256_GCM_SPEC.keystoreAlias
                if (keyStore.containsAlias(alias)) {
                    keyStore.deleteEntry(alias)
                }
            }
        }
    }
}
