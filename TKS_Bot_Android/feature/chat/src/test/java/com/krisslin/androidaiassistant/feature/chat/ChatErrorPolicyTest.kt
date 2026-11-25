package com.krisslin.androidaiassistant.feature.chat

import com.google.gson.JsonParser
import com.krisslin.androidaiassistant.core.network.ws.BotErrorPayload
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class ChatErrorPolicyTest {

    // ==================== bot.error 分类 ====================

    @Test
    fun `retryable service unavailable with retry same request stays processing`() {
        val payload = BotErrorPayload(
            errorCode = "SERVICE_UNAVAILABLE",
            message = "服务暂时不可用，请稍后重试",
            retryable = true,
            recoveryAction = "retry_same_request"
        )
        assertEquals(ChatErrorDisposition.PROCESSING, ChatErrorPolicy.classifyBotError(payload))
    }

    @Test
    fun `retryable chat retry and poll status stay processing`() {
        val retry = BotErrorPayload(
            errorCode = "CHAT_RETRY",
            message = "仍在处理，请查询原请求状态",
            retryable = true,
            recoveryAction = "retry_same_request"
        )
        assertEquals(ChatErrorDisposition.PROCESSING, ChatErrorPolicy.classifyBotError(retry))

        val polling = BotErrorPayload(
            errorCode = "INTERNAL_ERROR",
            message = "处理失败，请稍后重试",
            retryable = true,
            recoveryAction = "poll_status"
        )
        assertEquals(ChatErrorDisposition.PROCESSING, ChatErrorPolicy.classifyBotError(polling))
    }

    @Test
    fun `retryable without recovery action is still processing`() {
        val payload = BotErrorPayload(
            errorCode = "SERVICE_UNAVAILABLE",
            message = "服务暂时不可用",
            retryable = true,
            recoveryAction = null
        )
        assertEquals(ChatErrorDisposition.PROCESSING, ChatErrorPolicy.classifyBotError(payload))
    }

    @Test
    fun `poll status alone marks processing even when not retryable`() {
        val payload = BotErrorPayload(
            errorCode = "CHAT_RETRY",
            message = "仍在处理",
            retryable = false,
            recoveryAction = "poll_status"
        )
        assertEquals(ChatErrorDisposition.PROCESSING, ChatErrorPolicy.classifyBotError(payload))
    }

    @Test
    fun `retryable but requiring new request or edit is terminal`() {
        for (action in listOf("resend_new_request", "edit_input")) {
            val payload = BotErrorPayload(
                errorCode = "CHAT_RETRY",
                message = "需要用户操作",
                retryable = true,
                recoveryAction = action
            )
            assertEquals(
                "action=$action",
                ChatErrorDisposition.TERMINAL,
                ChatErrorPolicy.classifyBotError(payload)
            )
        }
    }

    @Test
    fun `legacy terminal errors remain terminal`() {
        val legacy = BotErrorPayload(errorCode = "AI_FAILED_REFUNDED", message = "互动失败，积分已退回")
        assertEquals(ChatErrorDisposition.TERMINAL, ChatErrorPolicy.classifyBotError(legacy))

        val conflict = BotErrorPayload(
            errorCode = "REQUEST_CONFLICT",
            message = "请求标识与已保存内容冲突",
            retryable = false,
            recoveryAction = "edit_input"
        )
        assertEquals(ChatErrorDisposition.TERMINAL, ChatErrorPolicy.classifyBotError(conflict))
    }

    // ==================== 状态接口解析 ====================

    @Test
    fun `request status envelope parses completed failed and processing`() {
        assertEquals(
            RequestStatusDisposition.COMPLETED,
            ChatErrorPolicy.classifyRequestStatus(envelope("""{"status":"completed","requestIds":["r1"]}"""))
        )
        assertEquals(
            RequestStatusDisposition.FAILED,
            ChatErrorPolicy.classifyRequestStatus(envelope("""{"status":"failed","failureCode":40204}"""))
        )
        assertEquals(
            RequestStatusDisposition.PROCESSING,
            ChatErrorPolicy.classifyRequestStatus(envelope("""{"status":"processing","retryable":true}"""))
        )
    }

    @Test
    fun `missing unknown or malformed status stays unknown`() {
        assertEquals(
            RequestStatusDisposition.UNKNOWN,
            ChatErrorPolicy.classifyRequestStatus(envelope("""{"status":"weird"}"""))
        )
        assertEquals(RequestStatusDisposition.UNKNOWN, ChatErrorPolicy.classifyRequestStatus(envelope("{}")))
        assertEquals(RequestStatusDisposition.UNKNOWN, ChatErrorPolicy.classifyRequestStatus(null))
        assertEquals(
            RequestStatusDisposition.UNKNOWN,
            ChatErrorPolicy.classifyRequestStatus(JsonParser.parseString("""{"code":0}""").asJsonObject)
        )
    }

    @Test
    fun `http 404 and 503 are distinguished from other failures`() {
        assertEquals(
            HttpFailureDisposition.NOT_FOUND,
            ChatErrorPolicy.classifyHttpFailure(httpStatus = 404, envelopeCode = 40401)
        )
        assertEquals(HttpFailureDisposition.OTHER, ChatErrorPolicy.classifyHttpFailure(404, null))
        // 代理/网关可能改写 HTTP 状态，业务码仍能识别“请求不存在”。
        assertEquals(
            HttpFailureDisposition.NOT_FOUND,
            ChatErrorPolicy.classifyHttpFailure(httpStatus = 400, envelopeCode = 40401)
        )
        assertEquals(
            HttpFailureDisposition.UNAVAILABLE,
            ChatErrorPolicy.classifyHttpFailure(httpStatus = 503, envelopeCode = null)
        )
        assertEquals(
            HttpFailureDisposition.UNAVAILABLE,
            ChatErrorPolicy.classifyHttpFailure(httpStatus = null, envelopeCode = 50301)
        )
        assertEquals(
            HttpFailureDisposition.OTHER,
            ChatErrorPolicy.classifyHttpFailure(httpStatus = 500, envelopeCode = 5000)
        )
    }

    @Test
    fun `envelope business code is read from any response body`() {
        assertEquals(40401, ChatErrorPolicy.envelopeCode(JsonParser.parseString("""{"code":40401}""").asJsonObject))
        assertEquals(0, ChatErrorPolicy.envelopeCode(JsonParser.parseString("""{"code":0}""").asJsonObject))
        assertNull(ChatErrorPolicy.envelopeCode(JsonParser.parseString("""{"message":"x"}""").asJsonObject))
        assertNull(ChatErrorPolicy.envelopeCode(null))
    }

    // ==================== failed 状态转既有终态展示 ====================

    @Test
    fun `failed status maps to refunded terminal payload`() {
        val status = envelope(
            """{"status":"failed","failureCode":40204,"failureCategory":"generation","refundStatus":"refunded","recoveryAction":"resend_new_request","sources":[{"contentType":"interaction"}]}"""
        )
        val payload = ChatErrorPolicy.failedStatusPayload(status, listOf("r1", "r2"))
        assertEquals("AI_FAILED_REFUNDED", payload.errorCode)
        assertTrue(payload.message.contains("退回"))
        assertEquals("resend_new_request", payload.recoveryAction)
        assertEquals(listOf("r1", "r2"), payload.requestIds)
        assertFalse(payload.retryable!!)
    }

    @Test
    fun `failed status without refund maps to generic failure`() {
        val status = envelope("""{"status":"failed","failureCode":40204,"failureCategory":"generation","refundStatus":"none","sources":[{"contentType":"text"}]}""")
        val payload = ChatErrorPolicy.failedStatusPayload(status, listOf("r1"))
        assertEquals("CHAT_FAILED", payload.errorCode)
        assertEquals("本次回复失败，请重新发送", payload.message)
        // 服务端未给 recoveryAction 时默认要求换新请求重发。
        assertEquals("resend_new_request", payload.recoveryAction)
    }

    @Test
    fun `vision timeout and pending gift refund remain distinct`() {
        val timeout = envelope("""{"status":"failed","failureCategory":"vision_timeout","refundStatus":"none","sources":[{"contentType":"image"}]}""")
        val gift = envelope("""{"status":"failed","failureCategory":"generation","refundStatus":"pending","sources":[{"contentType":"interaction"}]}""")
        assertEquals("VISION_TIMEOUT", ChatErrorPolicy.failedStatusPayload(timeout, listOf("image")).errorCode)
        assertEquals("礼物回复失败，退款确认中", ChatErrorPolicy.failedStatusPayload(gift, listOf("gift")).message)
    }

    @Test
    fun `content rejection and budget cap carry actionable messages`() {
        // 服务端区分了 rejected / budget 后，客户端不能再说“请重新发送”，
        // 否则用户会原样重发并撞上同一个终态。
        val rejected = envelope("""{"status":"failed","failureCategory":"rejected","refundStatus":"none","sources":[{"contentType":"text"}]}""")
        assertTrue(ChatErrorPolicy.failedStatusPayload(rejected, listOf("r1")).message.contains("换个说法"))
        val budget = envelope("""{"status":"failed","failureCategory":"budget","refundStatus":"none","sources":[{"contentType":"text"}]}""")
        assertTrue(ChatErrorPolicy.failedStatusPayload(budget, listOf("r1")).message.contains("分成一条一条发"))
        val checker = envelope("""{"status":"failed","failureCategory":"checker","refundStatus":"none","sources":[{"contentType":"text"}]}""")
        assertTrue(ChatErrorPolicy.failedStatusPayload(checker, listOf("r1")).message.contains("稍后重发"))
    }

    private fun envelope(dataJson: String) =
        JsonParser.parseString("""{"code":0,"message":"ok","data":$dataJson}""").asJsonObject
}
