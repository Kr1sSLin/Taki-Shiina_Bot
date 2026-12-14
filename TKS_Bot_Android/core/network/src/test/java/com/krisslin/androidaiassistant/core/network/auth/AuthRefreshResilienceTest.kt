package com.krisslin.androidaiassistant.core.network.auth

import android.content.SharedPreferences
import com.krisslin.androidaiassistant.core.network.api.AuthApi
import com.krisslin.androidaiassistant.core.network.api.LoginRequest
import com.krisslin.androidaiassistant.core.network.api.RefreshTokenRequest
import com.krisslin.androidaiassistant.core.network.api.TokenResponse
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.runBlocking
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.Protocol
import okhttp3.Request
import okhttp3.Response
import okhttp3.ResponseBody.Companion.toResponseBody
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Assert.fail
import org.junit.Test
import retrofit2.HttpException
import retrofit2.Response as RetrofitResponse
import java.io.IOException
import java.net.SocketTimeoutException
import javax.crypto.AEADBadTagException
import javax.inject.Provider

class AuthRefreshResilienceTest {

    private class FakeAuthApi(
        private var refreshHandler: suspend (RefreshTokenRequest) -> TokenResponse
    ) : AuthApi {
        var refreshCalls = 0

        fun setHandler(handler: suspend (RefreshTokenRequest) -> TokenResponse) {
            refreshHandler = handler
        }

        override suspend fun login(request: LoginRequest): TokenResponse {
            error("login not expected in refresh tests")
        }

        override suspend fun refreshToken(request: RefreshTokenRequest): TokenResponse {
            refreshCalls++
            return refreshHandler(request)
        }
    }

    private class InMemorySharedPreferences(
        initial: Map<String, Any?> = emptyMap(),
        private val readError: (() -> Throwable)? = null
    ) : SharedPreferences {
        private val data = LinkedHashMap<String, Any?>(initial)

        private fun checkReadable() {
            readError?.invoke()?.let { throw it }
        }

        override fun getAll(): MutableMap<String, *> {
            checkReadable()
            return LinkedHashMap(data)
        }

        override fun getString(key: String?, defValue: String?): String? {
            checkReadable()
            return data[key] as? String ?: defValue
        }

        @Suppress("UNCHECKED_CAST")
        override fun getStringSet(key: String?, defValues: MutableSet<String>?): MutableSet<String>? {
            checkReadable()
            return (data[key] as? MutableSet<String>) ?: defValues
        }

        override fun getInt(key: String?, defValue: Int): Int = (data[key] as? Int) ?: defValue
        override fun getLong(key: String?, defValue: Long): Long = (data[key] as? Long) ?: defValue
        override fun getFloat(key: String?, defValue: Float): Float = (data[key] as? Float) ?: defValue
        override fun getBoolean(key: String?, defValue: Boolean): Boolean = (data[key] as? Boolean) ?: defValue
        override fun contains(key: String?): Boolean = data.containsKey(key)

        override fun edit(): SharedPreferences.Editor = object : SharedPreferences.Editor {
            private val pending = LinkedHashMap<String, Any?>()
            private val removals = HashSet<String>()
            private var clearAll = false

            override fun putString(key: String?, value: String?) = apply {
                if (key != null) {
                    removals.remove(key)
                    pending[key] = value
                }
            }

            override fun putStringSet(key: String?, values: MutableSet<String>?) = apply {
                if (key != null) {
                    removals.remove(key)
                    pending[key] = values?.toMutableSet()
                }
            }

            override fun putInt(key: String?, value: Int) = apply { if (key != null) pending[key] = value }
            override fun putLong(key: String?, value: Long) = apply { if (key != null) pending[key] = value }
            override fun putFloat(key: String?, value: Float) = apply { if (key != null) pending[key] = value }
            override fun putBoolean(key: String?, value: Boolean) = apply { if (key != null) pending[key] = value }

            override fun remove(key: String?) = apply {
                if (key != null) {
                    pending.remove(key)
                    removals.add(key)
                }
            }

            override fun clear() = apply {
                clearAll = true
                pending.clear()
                removals.clear()
            }

            override fun commit(): Boolean {
                apply()
                return true
            }

            override fun apply() {
                if (clearAll) data.clear()
                removals.forEach { data.remove(it) }
                pending.forEach { (k, v) ->
                    if (v == null) data.remove(k) else data[k] = v
                }
            }
        }

        override fun registerOnSharedPreferenceChangeListener(
            listener: SharedPreferences.OnSharedPreferenceChangeListener?
        ) = Unit

        override fun unregisterOnSharedPreferenceChangeListener(
            listener: SharedPreferences.OnSharedPreferenceChangeListener?
        ) = Unit
    }

    private fun httpException(code: Int): HttpException {
        val body = """{"error":"http_$code"}""".toResponseBody("application/json".toMediaType())
        return HttpException(RetrofitResponse.error<TokenResponse>(code, body))
    }

    private fun newTokenManager(access: String = "old_access", refresh: String = "old_refresh"): TokenManager {
        val prefs = InMemorySharedPreferences()
        return TokenManager(prefsProvider = { prefs }).apply {
            saveTokens(access, refresh)
        }
    }

    private fun build401Response(
        url: String = "https://example.test/api/v1/chat",
        authHeader: String? = "Bearer old_access",
        priorResponse: Response? = null,
        includeBody: Boolean = true
    ): Response {
        val reqBuilder = Request.Builder().url(url)
        if (authHeader != null) {
            reqBuilder.header("Authorization", authHeader)
        }
        return Response.Builder()
            .request(reqBuilder.build())
            .protocol(Protocol.HTTP_1_1)
            .code(401)
            .message("Unauthorized")
            .apply {
                if (includeBody) {
                    body("{}".toResponseBody("application/json".toMediaType()))
                }
            }
            .priorResponse(priorResponse)
            .build()
    }

    @Test
    fun `transient 502 503 504 refresh failures preserve local tokens and allow later recovery`() = runBlocking {
        for (statusCode in listOf(502, 503, 504)) {
            val tokenManager = newTokenManager()
            val api = FakeAuthApi { throw httpException(statusCode) }
            val repo = AuthRepository(api, tokenManager)

            val refreshed = repo.refreshToken()
            assertNull("HTTP $statusCode should return null", refreshed)
            assertEquals("old_access", tokenManager.getAccessToken())
            assertEquals("old_refresh", tokenManager.getRefreshToken())
            assertTrue(tokenManager.isAuthenticated())
            assertEquals(TokenState.Authenticated("old_access"), repo.tokenState.value)

            api.setHandler { TokenResponse("recovered_access", "recovered_refresh") }
            assertEquals("recovered_access", repo.refreshToken())
            assertEquals("recovered_access", tokenManager.getAccessToken())
            assertEquals("recovered_refresh", tokenManager.getRefreshToken())
        }
    }

    @Test
    fun `io and timeout refresh failures preserve local tokens`() = runBlocking {
        for (error in listOf(IOException("network down"), SocketTimeoutException("read timed out"))) {
            val tokenManager = newTokenManager()
            val api = FakeAuthApi { throw error }
            val repo = AuthRepository(api, tokenManager)

            assertNull(repo.refreshToken())
            assertEquals("old_access", tokenManager.getAccessToken())
            assertEquals("old_refresh", tokenManager.getRefreshToken())
            assertEquals(TokenState.Authenticated("old_access"), repo.tokenState.value)
        }
    }

    @Test
    fun `401 and 403 refresh failures clear local tokens and transition to unauthenticated`() = runBlocking {
        for (statusCode in listOf(401, 403)) {
            val tokenManager = newTokenManager()
            val api = FakeAuthApi { throw httpException(statusCode) }
            val repo = AuthRepository(api, tokenManager)

            assertNull(repo.refreshToken())
            assertNull(tokenManager.getAccessToken())
            assertNull(tokenManager.getRefreshToken())
            assertFalse(tokenManager.isAuthenticated())
            assertEquals(TokenState.Unauthenticated, repo.tokenState.value)
        }
    }

    @Test
    fun `cancellation exception is rethrown without clearing local tokens`() = runBlocking {
        val tokenManager = newTokenManager()
        val api = FakeAuthApi { throw CancellationException("scope cancelled") }
        val repo = AuthRepository(api, tokenManager)

        try {
            repo.refreshToken()
            fail("Expected CancellationException to be rethrown")
        } catch (_: CancellationException) {
            // expected
        }

        assertEquals("old_access", tokenManager.getAccessToken())
        assertEquals("old_refresh", tokenManager.getRefreshToken())
        assertEquals(TokenState.Authenticated("old_access"), repo.tokenState.value)
    }

    @Test
    fun `authenticator reuses updated local token for slow stale request without second refresh`() {
        val tokenManager = newTokenManager(access = "new_access", refresh = "new_refresh")
        val api = FakeAuthApi { TokenResponse("unexpected_rotation", "unexpected_refresh") }
        val repo = AuthRepository(api, tokenManager)
        val authenticator = TokenAuthenticator(Provider { repo })

        val staleResponse = build401Response(authHeader = "Bearer old_access")
        val retriedRequest = authenticator.authenticate(null, staleResponse)

        assertNotNull(retriedRequest)
        assertEquals("Bearer new_access", retriedRequest?.header("Authorization"))
        assertEquals(0, api.refreshCalls)
    }

    @Test
    fun `authenticator refreshes when failed request used current access token`() {
        val tokenManager = newTokenManager(access = "old_access", refresh = "old_refresh")
        val api = FakeAuthApi { TokenResponse("fresh_access", "fresh_refresh") }
        val repo = AuthRepository(api, tokenManager)
        val authenticator = TokenAuthenticator(Provider { repo })

        val response = build401Response(authHeader = "Bearer old_access")
        val retriedRequest = authenticator.authenticate(null, response)

        assertNotNull(retriedRequest)
        assertEquals("Bearer fresh_access", retriedRequest?.header("Authorization"))
        assertEquals(1, api.refreshCalls)
    }

    @Test
    fun `authenticator stops on refresh endpoint or retry limit`() {
        val tokenManager = newTokenManager(access = "new_access", refresh = "new_refresh")
        val api = FakeAuthApi { TokenResponse("fresh_access", "fresh_refresh") }
        val repo = AuthRepository(api, tokenManager)
        val authenticator = TokenAuthenticator(Provider { repo })

        val refresh401 = build401Response(url = "https://example.test/api/v1/auth/refresh", authHeader = "Bearer old_access")
        assertNull(authenticator.authenticate(null, refresh401))

        val first401 = build401Response(authHeader = "Bearer old_access", includeBody = false)
        val second401 = build401Response(authHeader = "Bearer old_access", priorResponse = first401)
        assertNull(authenticator.authenticate(null, second401))
        assertEquals(0, api.refreshCalls)
    }

    @Test
    fun `token manager recovers when encrypted prefs creation throws GeneralSecurityException`() {
        var attempts = 0
        var resetCalls = 0
        val cleanPrefs = InMemorySharedPreferences()

        val manager = TokenManager(
            prefsProvider = {
                attempts++
                if (attempts == 1) throw AEADBadTagException("keystore key invalidated")
                cleanPrefs
            },
            resetCorruptedPrefs = { resetCalls++ }
        )

        assertEquals(1, resetCalls)
        assertEquals(2, attempts)
        assertEquals(TokenState.Unauthenticated, manager.tokenState.value)
        assertNull(manager.getAccessToken())

        manager.saveTokens("rebuilt_access", "rebuilt_refresh")
        assertEquals(TokenState.Authenticated("rebuilt_access"), manager.tokenState.value)
        assertEquals("rebuilt_refresh", manager.getRefreshToken())
    }

    @Test
    fun `token manager recovers when initial read throws SecurityException or IOException`() {
        for (errorFactory in listOf(
            { SecurityException("decryption failed after backup restore") },
            { IOException("corrupted keyset") }
        )) {
            var attempts = 0
            var resetCalls = 0
            val cleanPrefs = InMemorySharedPreferences()

            val manager = TokenManager(
                prefsProvider = {
                    attempts++
                    if (attempts == 1) {
                        InMemorySharedPreferences(readError = errorFactory)
                    } else {
                        cleanPrefs
                    }
                },
                resetCorruptedPrefs = { resetCalls++ }
            )

            assertEquals(1, resetCalls)
            assertEquals(2, attempts)
            assertEquals(TokenState.Unauthenticated, manager.tokenState.value)
            assertFalse(manager.isAuthenticated())
        }
    }
}
