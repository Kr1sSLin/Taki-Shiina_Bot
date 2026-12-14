package com.krisslin.androidaiassistant.core.network

import okhttp3.Call
import okhttp3.Connection
import okhttp3.Interceptor
import okhttp3.OkHttpClient
import okhttp3.Protocol
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import okhttp3.Response
import okhttp3.ResponseBody.Companion.toResponseBody
import org.junit.Assert.assertEquals
import org.junit.Test
import java.util.concurrent.TimeUnit

class InteractionTimeoutInterceptorTest {
    private class RecordingChain(private val input: Request) : Interceptor.Chain {
        var effectiveReadTimeout = 30_000
        override fun request() = input
        override fun connection(): Connection? = null
        override fun call(): Call = OkHttpClient().newCall(input)
        override fun connectTimeoutMillis() = 30_000
        override fun readTimeoutMillis() = effectiveReadTimeout
        override fun writeTimeoutMillis() = 30_000
        override fun withConnectTimeout(timeout: Int, unit: TimeUnit) = this
        override fun withWriteTimeout(timeout: Int, unit: TimeUnit) = this
        override fun withReadTimeout(timeout: Int, unit: TimeUnit): Interceptor.Chain {
            effectiveReadTimeout = unit.toMillis(timeout.toLong()).toInt()
            return this
        }
        override fun proceed(request: Request): Response = Response.Builder()
            .request(request).protocol(Protocol.HTTP_1_1).code(200).message("OK")
            .body("{}".toResponseBody()).build()
    }

    @Test
    fun `gift waits for server deadline instead of failing at thirty seconds`() {
        val request = Request.Builder().url("https://example.test/api/v1/interaction/send")
            .post("{}".toRequestBody()).build()
        val chain = RecordingChain(request)
        InteractionTimeoutInterceptor().intercept(chain).close()
        assertEquals(130_000, chain.effectiveReadTimeout)
    }

    @Test
    fun `http chat post aligns read timeout to 130 seconds`() {
        val request = Request.Builder().url("https://example.test/api/v1/chat")
            .post("{}".toRequestBody()).build()
        val chain = RecordingChain(request)
        InteractionTimeoutInterceptor().intercept(chain).close()
        assertEquals(130_000, chain.effectiveReadTimeout)
    }

    @Test
    fun `other requests retain original timeout`() {
        for ((path, method) in listOf(
            "/api/v1/points/history" to "GET",
            "/api/v1/chat" to "GET",
            "/api/v1/chat/history" to "GET",
            "/api/v1/interaction/send" to "GET",
            "/api/v1/auth/refresh" to "POST"
        )) {
            val request = Request.Builder().url("https://example.test$path")
                .method(method, if (method == "POST") "{}".toRequestBody() else null).build()
            val chain = RecordingChain(request)
            InteractionTimeoutInterceptor().intercept(chain).close()
            assertEquals("$method $path", 30_000, chain.effectiveReadTimeout)
        }
    }
}
