package com.krisslin.androidaiassistant.feature.chat

import com.google.gson.JsonObject
import com.krisslin.androidaiassistant.core.network.ws.BotErrorPayload

/** 服务端错误的处理取向：PROCESSING 表示服务端已接受、仍在处理，不能展示为失败。 */
internal enum class ChatErrorDisposition { PROCESSING, TERMINAL }

/** `GET chat/requests/{requestId}` 返回的权威请求状态。 */
internal enum class RequestStatusDisposition { COMPLETED, FAILED, PROCESSING, UNKNOWN }

/** 请求状态接口的 HTTP 层结果：404=请求从未被接受，503=暂时不可用，其余=未知错误。 */
internal enum class HttpFailureDisposition { NOT_FOUND, UNAVAILABLE, OTHER }

/**
 * 纯 Kotlin 的错误分类策略（不依赖 Android / 协程，可直接 JVM 单测）。
 *
 * 背景：服务端可能把“已接受、仍在处理”的批次以 bot.error(SERVICE_UNAVAILABLE / CHAT_RETRY,
 * retryable=true, recoveryAction=retry_same_request|poll_status) 下发。这类错误若直接标成失败，
 * 就会出现「先报失败、随后 bot 正常回复」的假失败；展示层必须转为后台对账。
 */
internal object ChatErrorPolicy {
    const val ACTION_RESEND_NEW_REQUEST = "resend_new_request"
    const val ACTION_EDIT_INPUT = "edit_input"
    const val ACTION_POLL_STATUS = "poll_status"
    const val ACTION_RETRY_SAME_REQUEST = "retry_same_request"

    /** 服务端状态接口信封中的业务码：请求不存在 / 服务暂不可用。 */
    const val ENVELOPE_REQUEST_NOT_FOUND = 40401
    const val ENVELOPE_SERVICE_UNAVAILABLE = 50301

    const val FALLBACK_FAILURE_CODE = "CHAT_FAILED"

    val imageInputErrors = setOf("VISION_INVALID_MIME", "VISION_INVALID_BASE64", "VISION_IMAGE_TOO_LARGE", "VISION_IMAGE_COUNT_EXCEEDED")

    /** 对账预算耗尽后的非失败提示：消息仍在服务端处理中，可稍后从历史中查看。 */
    const val POLLING_NOTICE_MESSAGE = "消息仍在处理中，可稍后在历史中查看"

    private val terminalRecoveryActions = setOf(ACTION_RESEND_NEW_REQUEST, ACTION_EDIT_INPUT)

    /**
     * PROCESSING：可重试/仍在处理，转后台对账，不标气泡失败、不弹横幅。
     * TERMINAL：确认不可自动恢复，沿用既有终态展示（气泡错误 + 横幅 + 通知 + 既有错误码映射）。
     */
    fun classifyBotError(payload: BotErrorPayload): ChatErrorDisposition {
        val action = payload.recoveryAction
        // 明确要求“换一条新请求 / 改输入”的重试不是处理中，仍按终态展示并交给用户操作。
        if (payload.retryable == true && action !in terminalRecoveryActions) {
            return ChatErrorDisposition.PROCESSING
        }
        if (action == ACTION_POLL_STATUS) return ChatErrorDisposition.PROCESSING
        return ChatErrorDisposition.TERMINAL
    }

    /** 解析状态接口信封 `{code:0,data:{status:...}}`；缺失/未知状态按 UNKNOWN 处理（继续轮询）。 */
    fun classifyRequestStatus(envelope: JsonObject?): RequestStatusDisposition {
        val operation = envelope.dataObjectOrNull() ?: return RequestStatusDisposition.UNKNOWN
        return when (operation.stringOrNull("status")) {
            "completed" -> RequestStatusDisposition.COMPLETED
            "failed" -> RequestStatusDisposition.FAILED
            "processing" -> RequestStatusDisposition.PROCESSING
            else -> RequestStatusDisposition.UNKNOWN
        }
    }

    /** 从状态接口的任意响应（含 HTTP 错误 body）中读取业务码。 */
    fun envelopeCode(envelope: JsonObject?): Int? = envelope.intOrNull("code")

    /**
     * HTTP 层失败分类。404 / 40401 表示请求未被服务端接受（可用同一 requestId 幂等重试）；
     * 503 / 50301 只是暂时不可用，后台继续对账即可；其余按网络/未知异常处理。
     */
    fun classifyHttpFailure(httpStatus: Int?, envelopeCode: Int?): HttpFailureDisposition = when {
        envelopeCode == ENVELOPE_REQUEST_NOT_FOUND -> HttpFailureDisposition.NOT_FOUND
        httpStatus == 503 || envelopeCode == ENVELOPE_SERVICE_UNAVAILABLE -> HttpFailureDisposition.UNAVAILABLE
        else -> HttpFailureDisposition.OTHER
    }

    fun recoveryAction(status: JsonObject?): String? =
        status.dataObjectOrNull()?.stringOrNull("recoveryAction")

    fun operationRequestIds(status: JsonObject?): List<String> =
        status.dataObjectOrNull()?.get("requestIds")?.takeIf { it.isJsonArray }?.asJsonArray?.mapNotNull {
            it.takeIf { id -> id.isJsonPrimitive && id.asJsonPrimitive.isString }?.asString
        }.orEmpty()

    fun replyMessageId(status: JsonObject?): String? = status.dataObjectOrNull()?.stringOrNull("replyMessageId")

    /** FAILED 状态对应的既有错误码字符串（用于气泡映射与错误通知标题）。 */
    fun isGiftOperation(operation: JsonObject?): Boolean =
        operation?.get("sources")?.takeIf { it.isJsonArray }?.asJsonArray?.any {
            it.asObjectOrNull()?.stringOrNull("contentType") == "interaction"
        } == true

    fun failureErrorCode(gift: Boolean, category: String?, refundStatus: String?): String =
        when {
            !gift && category == "vision_timeout" -> "VISION_TIMEOUT"
            !gift && category == "vision_unavailable" -> "VISION_UNAVAILABLE"
            !gift -> FALLBACK_FAILURE_CODE
            refundStatus == "refunded" && category == "storage" -> "STORAGE_FAILED_REFUNDED"
            refundStatus == "refunded" -> "AI_FAILED_REFUNDED"
            category == "rejected" -> "INTERACTION_REJECTED"
            else -> "INTERACTION_FAILED"
        }

    fun failureMessage(gift: Boolean, refundStatus: String?, category: String? = null): String = when {
        !gift && category == "vision_timeout" -> "识图超时，请重试"
        !gift && category == "vision_unavailable" -> "识图暂不可用，请稍后重试"
        // 服务端已区分失败原因：给出可操作提示，避免用户原样重发进死循环。
        !gift && category == "rejected" -> "这次回复没通过内容校验，换个说法再发一次"
        !gift && category == "budget" -> "这一轮要改的地方太多，分成一条一条发"
        !gift && category == "checker" -> "审核暂时不可用，请稍后重发"
        !gift -> "本次回复失败，请重新发送"
        refundStatus == "refunded" -> "礼物回复失败，积分已退回"
        refundStatus == "pending" -> "礼物回复失败，退款确认中"
        else -> "礼物回复失败"
    }

    /** 把状态接口的 failed 结果转换成既有终态展示所需的 bot.error 负载。 */
    fun failedStatusPayload(status: JsonObject?, relatedIds: List<String>): BotErrorPayload {
        val operation = status.dataObjectOrNull()
        val gift = isGiftOperation(operation)
        val category = operation?.stringOrNull("failureCategory")
        val refundStatus = operation?.stringOrNull("refundStatus")
        return BotErrorPayload(
            errorCode = failureErrorCode(gift, category, refundStatus),
            message = failureMessage(gift, refundStatus, category),
            requestIds = relatedIds,
            timestamp = System.currentTimeMillis(),
            retryable = false,
            recoveryAction = operation?.stringOrNull("recoveryAction") ?: ACTION_RESEND_NEW_REQUEST,
            refundStatus = refundStatus,
            failureCategory = category
        )
    }

    private fun JsonObject?.dataObjectOrNull(): JsonObject? = this?.get("data")?.asObjectOrNull()

    private fun JsonObject?.intOrNull(name: String): Int? {
        val value = this?.get(name) ?: return null
        if (!value.isJsonPrimitive) return null
        return runCatching { value.asInt }.getOrNull()
    }
}
