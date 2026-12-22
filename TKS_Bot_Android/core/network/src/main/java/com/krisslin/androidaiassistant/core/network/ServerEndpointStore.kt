package com.krisslin.androidaiassistant.core.network

import android.content.Context
import dagger.hilt.android.qualifiers.ApplicationContext
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.withContext
import okhttp3.HttpUrl
import okhttp3.HttpUrl.Companion.toHttpUrl
import okhttp3.HttpUrl.Companion.toHttpUrlOrNull
import okhttp3.OkHttpClient
import okhttp3.Request
import java.net.URI
import java.util.concurrent.TimeUnit
import javax.inject.Inject
import javax.inject.Singleton

/**
 * 规范化后的服务端点配置（主域名 + 推导出的 REST/WS/Healthz 地址）。
 */
data class ParsedServerEndpoint(
    val origin: String,
    val displayDomain: String,
    val apiBaseUrl: String,
    val wsBaseUrl: String,
    val healthzUrl: String,
    val isPlaintext: Boolean
)

/**
 * 纯函数域名/URL 解析器，便于单元测试与实时输入预览复用。
 */
object ServerEndpointParser {
    private val hostRegex = Regex("^[a-zA-Z0-9.-]+$")

    fun parse(raw: String): Result<ParsedServerEndpoint> {
        val trimmed = raw.trim().trimEnd('/')
        if (trimmed.isEmpty()) {
            return Result.failure(IllegalArgumentException("域名不能为空，例如 takishiinabot.top"))
        }
        if (trimmed.any { it.isWhitespace() }) {
            return Result.failure(IllegalArgumentException("域名不能包含空格"))
        }

        val withScheme = when {
            trimmed.startsWith("https://", ignoreCase = true) -> trimmed
            trimmed.startsWith("http://", ignoreCase = true) -> trimmed
            trimmed.startsWith("wss://", ignoreCase = true) -> "https://" + trimmed.substring(6)
            trimmed.startsWith("ws://", ignoreCase = true) -> "http://" + trimmed.substring(5)
            trimmed.contains("://") -> return Result.failure(
                IllegalArgumentException("仅支持域名或 https://、http:// 地址")
            )
            else -> "https://$trimmed"
        }

        val uri = runCatching { URI(withScheme) }.getOrNull()
            ?: return Result.failure(IllegalArgumentException("地址格式不正确，请输入合法域名（如 takishiinabot.top）"))

        val scheme = uri.scheme?.lowercase()
        if (scheme != "https" && scheme != "http") {
            return Result.failure(IllegalArgumentException("仅支持 https:// 或 http://"))
        }
        if (uri.userInfo != null) {
            return Result.failure(IllegalArgumentException("地址中不得包含账号凭据"))
        }
        val host = uri.host?.lowercase()?.trimEnd('.')
            ?: return Result.failure(IllegalArgumentException("无法解析主机名，请检查域名格式"))
        if (!hostRegex.matches(host) || (!host.contains('.') && host != "localhost")) {
            return Result.failure(IllegalArgumentException("请输入有效域名（如 takishiinabot.top）"))
        }
        val port = uri.port
        if (port == 0 || port > 65535) {
            return Result.failure(IllegalArgumentException("端口号超出范围（1-65535）"))
        }

        val defaultPort = if (scheme == "https") 443 else 80
        val authority = if (port > 0 && port != defaultPort) "$host:$port" else host
        val origin = "$scheme://$authority"
        val wsScheme = if (scheme == "http") "ws" else "wss"

        return Result.success(
            ParsedServerEndpoint(
                origin = origin,
                displayDomain = authority,
                apiBaseUrl = "$origin/api/v1/",
                wsBaseUrl = "$wsScheme://$authority",
                healthzUrl = "$origin/healthz",
                isPlaintext = scheme == "http"
            )
        )
    }
}

/**
 * 持久化与分发 Android 端当前服务器域名配置（默认回落到 BuildConfig.API_BASE_URL）。
 */
@Singleton
class ServerEndpointStore @Inject constructor(
    @ApplicationContext context: Context
) {
    private val prefs = context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
    private val compiledDefault: ParsedServerEndpoint =
        ServerEndpointParser.parse(BuildConfig.API_BASE_URL).getOrElse {
            ParsedServerEndpoint(
                origin = "https://takishiinabot.top",
                displayDomain = "takishiinabot.top",
                apiBaseUrl = BuildConfig.API_BASE_URL,
                wsBaseUrl = BuildConfig.WS_BASE_URL,
                healthzUrl = "https://takishiinabot.top/healthz",
                isPlaintext = false
            )
        }

    private val _endpointFlow = MutableStateFlow(loadInitial())
    val endpointFlow: StateFlow<ParsedServerEndpoint> = _endpointFlow.asStateFlow()

    val compiledApiHost: String = BuildConfig.API_BASE_URL.toHttpUrl().host

    private fun loadInitial(): ParsedServerEndpoint {
        val saved = prefs.getString(KEY_ORIGIN, null)
        if (saved.isNullOrBlank()) return compiledDefault
        return ServerEndpointParser.parse(saved).getOrElse { compiledDefault }
    }

    fun current(): ParsedServerEndpoint = _endpointFlow.value

    fun defaultEndpoint(): ParsedServerEndpoint = compiledDefault

    fun isCustom(): Boolean = !prefs.getString(KEY_ORIGIN, null).isNullOrBlank()

    fun currentApiHttpUrl(): HttpUrl =
        current().apiBaseUrl.toHttpUrlOrNull() ?: compiledDefault.apiBaseUrl.toHttpUrl()

    fun save(raw: String): Result<ParsedServerEndpoint> {
        val parsed = ServerEndpointParser.parse(raw).getOrElse { return Result.failure(it) }
        if (parsed.origin.equals(compiledDefault.origin, ignoreCase = true)) {
            prefs.edit().remove(KEY_ORIGIN).apply()
        } else {
            prefs.edit().putString(KEY_ORIGIN, parsed.origin).apply()
        }
        _endpointFlow.value = parsed
        return Result.success(parsed)
    }

    fun resetToDefault(): ParsedServerEndpoint {
        prefs.edit().remove(KEY_ORIGIN).apply()
        _endpointFlow.value = compiledDefault
        return compiledDefault
    }

    /** 请求目标域名 `/healthz`，仅以 HTTP 200 判定连通并返回往返毫秒数。 */
    suspend fun testHealthz(raw: String): Result<Long> = withContext(Dispatchers.IO) {
        val parsed = ServerEndpointParser.parse(raw).getOrElse { return@withContext Result.failure(it) }
        runCatching {
            val probeClient = OkHttpClient.Builder()
                .connectTimeout(10, TimeUnit.SECONDS)
                .readTimeout(10, TimeUnit.SECONDS)
                .writeTimeout(10, TimeUnit.SECONDS)
                .build()
            val req = Request.Builder().url(parsed.healthzUrl).get().build()
            val startNs = System.nanoTime()
            probeClient.newCall(req).execute().use { resp ->
                if (!resp.isSuccessful) {
                    throw IllegalStateException("服务端返回 HTTP ${resp.code}")
                }
            }
            ((System.nanoTime() - startNs) / 1_000_000L).coerceAtLeast(1L)
        }
    }

    companion object {
        private const val PREFS_NAME = "tks_server_endpoint"
        private const val KEY_ORIGIN = "server_origin"
    }
}
