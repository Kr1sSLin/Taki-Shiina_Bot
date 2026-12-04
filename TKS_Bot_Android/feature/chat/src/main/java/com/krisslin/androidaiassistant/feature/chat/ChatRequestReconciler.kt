package com.krisslin.androidaiassistant.feature.chat

import com.google.gson.Gson
import com.google.gson.JsonParser
import com.krisslin.androidaiassistant.core.database.repository.ContentType
import com.krisslin.androidaiassistant.core.database.repository.MessageRole
import com.krisslin.androidaiassistant.core.database.repository.MessageStatus
import com.krisslin.androidaiassistant.core.network.api.InteractionSendData
import com.krisslin.androidaiassistant.core.network.api.InteractionSendRequest
import com.krisslin.androidaiassistant.core.network.ws.BotErrorPayload
import com.krisslin.androidaiassistant.core.network.ws.IncomingMessage
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.CoroutineStart
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.job
import kotlinx.coroutines.launch
import kotlinx.coroutines.withTimeoutOrNull
import retrofit2.HttpException
import java.util.concurrent.ConcurrentHashMap

/**
 * 聊天请求后台对账器：承接 pending 恢复、`bot.error` 分类、`poll_status` 对账、
 * 互动送礼 HTTP 兜底落库、终态错误与请求完成结算（纯 Kotlin，零 Android 依赖）。
 */
internal class ChatRequestReconciler(
    private val scope: CoroutineScope,
    private val sessionId: String,
    private val store: ChatMessageStore,
    private val gateway: ChatSessionGateway,
    private val outboundQueue: OutboundQueueContract,
    private val clock: ChatClock,
    private val gson: Gson,
    private val callbacks: Callbacks
) {
    internal interface Callbacks {
        fun cancelStreamingTimeout(requestId: String)
        suspend fun clearReplyPlaceholder(requestId: String)
        fun resetBotActivity()
        fun onSendingStart()
        suspend fun resendStoredText(requestId: String): Boolean
        suspend fun saveGiftFallbackReply(messageId: String, reply: String, finish: suspend () -> Unit)
        fun setError(message: String)
        fun clearErrorIfMatches(banner: String)
    }

    private val reconcileJobs = ConcurrentHashMap<String, Job>()
    private var terminalError: Pair<Set<String>, String>? = null

    fun requestPrefix(): String? = gateway.historyScope()?.let { "$it:pending_request:" }

    suspend fun pendingRequest(requestId: String, prefix: String? = requestPrefix()): PendingRequest? =
        prefix?.let { store.historyState(it + requestId) }?.let { gson.fromJson(it, PendingRequest::class.java) }

    fun recoverPendingRequests(): Job = scope.launch {
        val prefix = requestPrefix() ?: return@launch
        for ((key, value) in store.historyStates(prefix)) {
            if (prefix != requestPrefix()) break
            val request = gson.fromJson(value, PendingRequest::class.java)
            val status = store.getMessage(request.messageId)?.status
            if (status in MessageStatus.awaitingConfirmation) handleProcessingBotError(listOf(request.requestId))
            else if (status == null || status == MessageStatus.COMPLETED) store.deleteHistoryState(key)
        }
    }

    fun sendGift(request: PendingRequest, onAccepted: () -> Unit = {}): Job? {
        val scopeKey = gateway.historyScope() ?: return null
        val prefix = "$scopeKey:pending_request:"
        val id = request.requestId
        if (!outboundQueue.markPending(id)) return null
        val itemId = requireNotNull(request.itemId)
        val note = request.note.orEmpty()
        return scope.launch {
            callbacks.onSendingStart()
            val saved = store.historyTransaction {
                val existing = store.getMessage(request.messageId)
                if (existing == null) {
                    if (store.isLocallyDeleted(scopeKey, request.messageId)) return@historyTransaction false
                    val caption = if (note.isBlank()) "礼物" else "礼物 · $note"
                    store.saveUserMessage(
                        request.messageId, sessionId, caption, ContentType.INTERACTION,
                        timestamp = clock.currentTimeMillis()
                    )
                } else if (existing.status != MessageStatus.NOT_ACCEPTED) return@historyTransaction false
                store.putHistoryState(prefix + id, gson.toJson(request))
                store.setUserRequestStatus(request.messageId, MessageStatus.CONFIRMING)
            }
            if (!saved || prefix != requestPrefix()) {
                outboundQueue.removePending(id)
                callbacks.resetBotActivity()
                return@launch
            }
            val envelope = try {
                gateway.sendInteraction(InteractionSendRequest(itemId, id, note.ifBlank { null }))
            } catch (error: CancellationException) {
                throw error
            } catch (_: Exception) {
                null
            }
            if (prefix != requestPrefix()) {
                outboundQueue.removePending(id)
                callbacks.resetBotActivity()
                return@launch
            }
            val data = envelope?.data
            if (envelope?.code == 0 && data?.success == true) {
                onAccepted()
                gateway.applyBalance(data.balance)
                persistInteractionLocally(request, data)
            } else if (data?.refundStatus in setOf("pending", "refunded") ||
                data?.recoveryAction == ChatErrorPolicy.ACTION_RESEND_NEW_REQUEST ||
                envelope?.code?.let { it in 40200..40203 } == true
            ) {
                val code = data?.errorCode ?: "INTERACTION_REJECTED"
                val message = when (code) {
                    "INSUFFICIENT_POINTS" -> "积分不足，先和立希多聊几句吧"
                    "ITEM_NOT_FOUND" -> "这个物品已经下架了"
                    "INTERACTION_DAILY_LIMIT" -> "今天的送礼次数已用完"
                    else -> ChatErrorPolicy.failureMessage(true, data?.refundStatus)
                }
                val ids = (data?.requestIds.orEmpty() + id).distinct()
                applyTerminalBotError(
                    BotErrorPayload(
                        code, message, requestIds = ids, timestamp = clock.currentTimeMillis(),
                        recoveryAction = data?.recoveryAction, refundStatus = data?.refundStatus,
                        failureCategory = data?.failureCategory
                    ),
                    ids
                )
            } else {
                store.setUserRequestStatus(request.messageId, MessageStatus.CONFIRM_ON_RECONNECT)
                handleProcessingBotError(listOf(id))
            }
            outboundQueue.removePending(id)
            callbacks.resetBotActivity()
        }
    }

    private suspend fun persistInteractionLocally(request: PendingRequest, data: InteractionSendData) {
        val label = listOfNotNull(data.item?.icon, data.item?.name).filter { it.isNotBlank() }.joinToString(" ")
        if (label.isNotBlank()) {
            val note = request.note.orEmpty()
            val content = if (note.isBlank()) label else "$label · $note"
            val timestamp = store.getMessage(request.messageId)?.timestamp ?: clock.currentTimeMillis()
            store.ifVisible(gateway.historyScope(), request.messageId) {
                store.saveExternalMessage(
                    request.messageId, sessionId, MessageRole.USER, content, timestamp,
                    ContentType.INTERACTION, authoritative = true
                )
            }
        }
        val reply = data.reply
        val messageId = data.messageId
        val ids = (data.requestIds.orEmpty() + data.mergedRequestIds.orEmpty() + request.requestId).distinct()
        if (!reply.isNullOrBlank() && !messageId.isNullOrBlank()) {
            callbacks.saveGiftFallbackReply(messageId, reply) {
                finishRequests(ids, balanceAlreadyApplied = true)
            }
        } else {
            store.setUserRequestStatus(request.messageId, MessageStatus.SYNCING_REPLY)
            handleProcessingBotError(ids)
        }
    }

    suspend fun handleBotError(message: IncomingMessage.BotError) {
        val payload = message.payload
        val relatedIds = buildList {
            message.requestId?.let { add(it) }
            addAll(payload.requestIds.orEmpty())
        }.distinct()
        if (relatedIds.isNotEmpty() && payload.failureCategory == null &&
            payload.errorCode in setOf("SERVICE_UNAVAILABLE", "INTERNAL_ERROR")
        ) {
            handleProcessingBotError(relatedIds)
            return
        }
        when (ChatErrorPolicy.classifyBotError(payload)) {
            ChatErrorDisposition.PROCESSING -> {
                if (relatedIds.isEmpty()) {
                    applyTerminalBotError(payload, relatedIds)
                } else {
                    if (payload.recoveryAction == ChatErrorPolicy.ACTION_POLL_STATUS) {
                        relatedIds.forEach { id ->
                            store.setUserRequestStatus(pendingRequest(id)?.messageId ?: id, MessageStatus.AWAITING_REPLY)
                        }
                    }
                    handleProcessingBotError(relatedIds)
                }
            }
            ChatErrorDisposition.TERMINAL -> applyTerminalBotError(payload, relatedIds)
        }
    }

    fun handleProcessingBotError(relatedIds: List<String>) {
        val prefix = requestPrefix() ?: return
        relatedIds.forEach(callbacks::cancelStreamingTimeout)
        val active = relatedIds.firstNotNullOfOrNull { reconcileJobs[it]?.takeIf(Job::isActive) }
        if (active != null) {
            relatedIds.forEach { id -> reconcileJobs.put(id, active)?.takeUnless { it == active }?.cancel() }
            return
        }
        val job = scope.launch(start = CoroutineStart.LAZY) {
            val id = relatedIds.asReversed().firstOrNull { id ->
                store.getMessage(pendingRequest(id, prefix)?.messageId ?: id)?.let {
                    it.status != MessageStatus.COMPLETED
                } == true
            } ?: return@launch
            reconcileProcessingRequest(id, prefix, coroutineContext.job)
        }
        relatedIds.forEach { reconcileJobs[it] = job }
        job.invokeOnCompletion { reconcileJobs.entries.removeIf { it.value == job } }
        job.start()
    }

    private suspend fun reconcileProcessingRequest(requestId: String, prefix: String, job: Job) {
        val deadline = clock.elapsedRealtimeMs() + RECONCILE_BUDGET_MS
        var networkFailures = 0
        while (clock.elapsedRealtimeMs() < deadline && prefix == requestPrefix()) {
            val messageId = pendingRequest(requestId, prefix)?.messageId ?: requestId
            val message = store.getMessage(messageId)
            if (message == null || message.status in setOf(MessageStatus.COMPLETED, MessageStatus.NOT_ACCEPTED)) return
            delay(minOf(RECONCILE_INTERVAL_MS, (deadline - clock.elapsedRealtimeMs()).coerceAtLeast(0)))
            val remaining = deadline - clock.elapsedRealtimeMs()
            if (remaining <= 0) break
            val result = try {
                withTimeoutOrNull(remaining) { gateway.requestStatus(requestId) } ?: break
            } catch (error: CancellationException) {
                throw error
            } catch (error: HttpException) {
                val envelope = runCatching {
                    JsonParser.parseString(error.response()?.errorBody()?.string()).asJsonObject
                }.getOrNull()
                if (prefix != requestPrefix()) return
                if (ChatErrorPolicy.classifyHttpFailure(error.code(), ChatErrorPolicy.envelopeCode(envelope)) ==
                    HttpFailureDisposition.NOT_FOUND &&
                    message.status !in setOf(
                        MessageStatus.AWAITING_REPLY, MessageStatus.SYNCING_REPLY, MessageStatus.REFUND_PENDING
                    )
                ) {
                    if (message.status in setOf(MessageStatus.CONFIRMING, MessageStatus.CONFIRM_ON_RECONNECT) &&
                        outboundQueue.tryConsumeAutoRetry(requestId) && callbacks.resendStoredText(requestId)
                    ) {
                        return
                    }
                    if (store.setUserRequestStatus(messageId, MessageStatus.NOT_ACCEPTED)) {
                        callbacks.clearReplyPlaceholder(requestId)
                        callbacks.resetBotActivity()
                        return
                    }
                }
                if (++networkFailures >= RECONCILE_MAX_NETWORK_FAILURES) break
                continue
            } catch (_: Exception) {
                if (++networkFailures >= RECONCILE_MAX_NETWORK_FAILURES) break
                continue
            }

            if (prefix != requestPrefix()) return
            val disposition = ChatErrorPolicy.classifyRequestStatus(result)
            if (disposition == RequestStatusDisposition.UNKNOWN) {
                if (++networkFailures >= RECONCILE_MAX_NETWORK_FAILURES) break
                continue
            }
            networkFailures = 0
            val relatedIds = ChatErrorPolicy.operationRequestIds(result).ifEmpty { listOf(requestId) }
            relatedIds.forEach { id -> reconcileJobs.put(id, job)?.takeUnless { it == job }?.cancel() }
            when (disposition) {
                RequestStatusDisposition.PROCESSING -> for (id in relatedIds) {
                    store.setUserRequestStatus(pendingRequest(id, prefix)?.messageId ?: id, MessageStatus.AWAITING_REPLY)
                }
                RequestStatusDisposition.COMPLETED -> {
                    for (id in relatedIds) {
                        store.setUserRequestStatus(pendingRequest(id, prefix)?.messageId ?: id, MessageStatus.SYNCING_REPLY)
                        callbacks.clearReplyPlaceholder(id)
                    }
                    val replyId = ChatErrorPolicy.replyMessageId(result)
                    if (replyId == null || !hasStoredReply(replyId)) {
                        val syncBudget = deadline - clock.elapsedRealtimeMs()
                        if (syncBudget > 0) withTimeoutOrNull(syncBudget) { gateway.syncHistory(force = true) }
                    }
                    if (prefix == requestPrefix() && replyId != null && hasStoredReply(replyId)) {
                        finishRequests(relatedIds, prefix, job)
                    }
                    callbacks.resetBotActivity()
                    return
                }
                RequestStatusDisposition.FAILED -> {
                    val failedPayload = ChatErrorPolicy.failedStatusPayload(result, relatedIds)
                    if (!applyTerminalBotError(failedPayload, relatedIds, job)) return
                }
                RequestStatusDisposition.UNKNOWN -> Unit
            }
        }

        if (prefix == requestPrefix()) {
            for (id in reconcileJobs.filterValues { it == job }.keys) {
                val messageId = pendingRequest(id, prefix)?.messageId ?: id
                if (store.getMessage(messageId)?.status == MessageStatus.CONFIRMING) {
                    store.setUserRequestStatus(messageId, MessageStatus.CONFIRM_ON_RECONNECT)
                }
                callbacks.clearReplyPlaceholder(id)
            }
            callbacks.resetBotActivity()
            gateway.requestHistorySync(force = true)
        }
    }

    suspend fun hasStoredReply(messageId: String): Boolean {
        val scopeKey = gateway.historyScope()
        return listOf("${messageId}_0", messageId).any {
            store.getMessage(it) != null || (scopeKey != null && store.isLocallyDeleted(scopeKey, it))
        }
    }

    suspend fun applyTerminalBotError(
        payload: BotErrorPayload,
        relatedIds: List<String>,
        currentJob: Job? = null
    ): Boolean {
        var notice = if (relatedIds.isEmpty()) payload.errorCode to payload.message else null
        val refundPending = mutableListOf<String>()
        for (requestId in relatedIds) {
            val request = pendingRequest(requestId)
            val messageId = request?.messageId ?: requestId
            val gift = request?.itemId != null
            if (gift && payload.refundStatus == "pending") {
                if (store.setUserRequestStatus(messageId, MessageStatus.REFUND_PENDING)) {
                    refundPending += requestId
                    callbacks.clearReplyPlaceholder(requestId)
                }
                continue
            }
            val journalFailure = payload.failureCategory != null ||
                payload.errorCode in setOf("AI_FAILED_REFUNDED", "STORAGE_FAILED_REFUNDED")
            val code = when {
                journalFailure -> ChatErrorPolicy.failureErrorCode(gift, payload.failureCategory, payload.refundStatus)
                payload.errorCode == "GEMINI_NOT_CONFIGURED" -> "VISION_UNAVAILABLE"
                else -> payload.errorCode
            }
            val message = when {
                journalFailure -> ChatErrorPolicy.failureMessage(gift, payload.refundStatus, payload.failureCategory)
                code == "VISION_UNAVAILABLE" -> "识图暂不可用，请稍后重试"
                else -> payload.message
            }
            val recovery = if (gift || code.startsWith("VISION_")) code else chatRecoveryCode(payload.recoveryAction, code)
            val existing = store.getMessage(messageId)
            if (existing?.status == MessageStatus.ERROR && existing.errorCode == recovery) continue
            if (!store.setUserRequestStatus(messageId, MessageStatus.ERROR, recovery)) continue
            if (notice == null || gift) notice = code to message
            if (gift && payload.refundStatus == "refunded") gateway.syncBalanceFromServer()
            reconcileJobs.remove(requestId)?.takeUnless { it == currentJob }?.cancel()
            callbacks.clearReplyPlaceholder(requestId)
        }
        callbacks.resetBotActivity()
        notice?.let { (code, message) ->
            val banner = "$code: $message"
            terminalError = relatedIds.toSet() to banner
            callbacks.setError(banner)
            gateway.addErrorNotification(code, message, payload.timestamp)
        }
        if (refundPending.isNotEmpty() && currentJob == null) handleProcessingBotError(refundPending)
        return refundPending.isNotEmpty()
    }

    suspend fun finishRequests(
        requestIds: Collection<String>,
        prefix: String? = requestPrefix(),
        currentJob: Job? = null,
        balanceAlreadyApplied: Boolean = false
    ) {
        var giftCompleted = false
        for (id in requestIds) {
            val request = pendingRequest(id, prefix)
            val messageId = request?.messageId ?: id
            store.historyTransaction {
                store.setUserRequestStatus(messageId, MessageStatus.COMPLETED)
                if (request != null && prefix != null) store.deleteHistoryState(prefix + id)
            }
            giftCompleted = giftCompleted || request?.itemId != null
            reconcileJobs.remove(id)?.takeUnless { it == currentJob }?.cancel()
            callbacks.clearReplyPlaceholder(id)
        }
        if (giftCompleted && !balanceAlreadyApplied) gateway.syncBalanceFromServer()
        terminalError?.let { (ids, banner) ->
            if (ids.isNotEmpty() && ids.all { it in requestIds }) {
                terminalError = null
                callbacks.clearErrorIfMatches(banner)
            }
        }
    }

    fun onDeletedLocally(requestId: String) {
        reconcileJobs.remove(requestId)?.let { job ->
            val remaining = reconcileJobs.filterValues { it == job }.keys.toList()
            job.cancel()
            if (remaining.isNotEmpty()) handleProcessingBotError(remaining)
        }
    }

    fun clearAll() {
        reconcileJobs.values.forEach { it.cancel() }
        reconcileJobs.clear()
        terminalError = null
    }

    internal companion object {
        const val RECONCILE_INTERVAL_MS = 2_000L
        const val RECONCILE_BUDGET_MS = 60_000L
        const val RECONCILE_MAX_NETWORK_FAILURES = 3
    }
}
