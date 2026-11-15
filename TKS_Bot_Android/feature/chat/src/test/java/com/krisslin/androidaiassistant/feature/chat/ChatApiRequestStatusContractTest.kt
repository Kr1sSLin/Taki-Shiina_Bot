package com.krisslin.androidaiassistant.feature.chat

import com.krisslin.androidaiassistant.core.network.api.ChatApi
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test
import retrofit2.http.GET
import retrofit2.http.Path

/**
 * 对账依赖的 `GET chat/requests/{requestId}` 契约：
 * 路径写错会在运行时静默失败（404 被当成“消息未被接受”），所以用反射在 JVM 单测里钉住注解。
 */
class ChatApiRequestStatusContractTest {
    @Test
    fun `request status endpoint keeps the server contract path`() {
        val method = ChatApi::class.java.declaredMethods.firstOrNull { it.name == "requestStatus" }
            ?: error("ChatApi.requestStatus missing")
        val get = method.getAnnotation(GET::class.java) ?: error("ChatApi.requestStatus is not a GET")
        assertEquals("chat/requests/{requestId}", get.value)
        val pathParams = method.parameterAnnotations
            .flatMap { it.toList() }
            .filterIsInstance<Path>()
            .map { it.value }
        assertTrue("missing @Path(\"requestId\")", pathParams.contains("requestId"))
    }
}
