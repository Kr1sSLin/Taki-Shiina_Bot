package com.krisslin.androidaiassistant.core.network.auth

import com.krisslin.androidaiassistant.core.network.api.AuthApi
import com.krisslin.androidaiassistant.core.network.api.LoginRequest
import com.krisslin.androidaiassistant.core.network.api.RefreshTokenRequest
import android.util.Base64
import org.json.JSONObject
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import retrofit2.HttpException
import javax.inject.Inject
import javax.inject.Singleton

/**
 * AuthRepository 封装认证相关逻辑
 * - 登录、登出
 * - Token 刷新（带并发保护）
 */
@Singleton
class AuthRepository @Inject constructor(
    private val authApi: AuthApi,
    private val tokenManager: TokenManager
) {
    private val refreshMutex = Mutex()
    @Volatile private var lastRefreshAtMs = 0L

    /** 暴露 token 状态供外部观察 */
    val tokenState: StateFlow<TokenState> = tokenManager.tokenState

    /**
     * 登录
     * @return true 表示登录成功
     */
    suspend fun login(username: String, password: String): Result<Unit> {
        return runCatching {
            val deviceId = tokenManager.getOrCreateDeviceId()
            val response = authApi.login(LoginRequest(username, password, deviceId))
            tokenManager.saveTokens(response.accessToken, response.refreshToken)
        }
    }

    /**
     * 登出，清除本地 token
     */
    fun logout() {
        tokenManager.clearTokens()
    }

    /**
     * 刷新 token（并发合并）：等待锁期间别的调用者已经刷新过，就直接复用新 token，
     * 不再重复请求。避免 token 过期时多个观察者各自刷新造成的刷新/重连风暴。
     */
    suspend fun refreshToken(): String? {
        val snapshot = tokenManager.getAccessToken()
        return refreshMutex.withLock {
            val current = tokenManager.getAccessToken()
            if (current != null && current != snapshot) return@withLock current
            if (current != null && System.currentTimeMillis() - lastRefreshAtMs < 2_000L) return@withLock current
            val currentRefreshToken = tokenManager.getRefreshToken() ?: return@withLock null
            try {
                val response = authApi.refreshToken(RefreshTokenRequest(currentRefreshToken))
                tokenManager.saveTokens(response.accessToken, response.refreshToken)
                lastRefreshAtMs = System.currentTimeMillis()
                response.accessToken
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                // 仅在服务端明确判定 refresh token 失效（401/403）时清除本地凭证；
                // 502/503/504、弱网 IOException、超时等暂态故障保留本地 token，避免误踢登出。
                if (e is HttpException && (e.code() == 401 || e.code() == 403)) {
                    tokenManager.clearTokens()
                }
                null
            }
        }
    }

    /**
     * 获取当前 accessToken
     */
    fun getAccessToken(): String? = tokenManager.getAccessToken()

    /** The signed token's subject is used only to scope the local cache. */
    fun getUserId(): String? = runCatching {
        val payload = tokenManager.getAccessToken()?.split('.')?.getOrNull(1) ?: return null
        val decoded = String(Base64.decode(payload, Base64.URL_SAFE or Base64.NO_WRAP), Charsets.UTF_8)
        JSONObject(decoded).optString("sub").takeIf { it.isNotBlank() }
    }.getOrNull()

    /**
     * 判断是否已登录
     */
    fun isLoggedIn(): Boolean = tokenManager.isAuthenticated()
}
