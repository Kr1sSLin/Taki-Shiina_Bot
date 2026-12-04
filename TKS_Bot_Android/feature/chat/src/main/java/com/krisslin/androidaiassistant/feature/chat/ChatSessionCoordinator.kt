package com.krisslin.androidaiassistant.feature.chat

import com.google.gson.Gson
import com.krisslin.androidaiassistant.core.database.entity.ChatAttachmentEntity
import com.krisslin.androidaiassistant.core.database.repository.ContentType
import com.krisslin.androidaiassistant.core.database.repository.MessageRole
import com.krisslin.androidaiassistant.core.database.repository.MessageStatus
import com.krisslin.androidaiassistant.core.database.repository.ModelProvider
import com.krisslin.androidaiassistant.core.network.ws.ChatImagePayload
import com.krisslin.androidaiassistant.core.network.ws.ChatMessagePayload
import com.krisslin.androidaiassistant.core.network.ws.ChatMessageRequest
import com.krisslin.androidaiassistant.core.network.ws.IncomingMessage
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import java.util.UUID
import java.util.concurrent.ConcurrentHashMap

/**
 * 聊天会话领域协调器：承接流式累积、150s 超时看门狗、多气泡拆分落库、
 * 三路到达幂等去重、消息发送与断连队列补发、多设备回声与清理（纯 Kotlin，零 Android 依赖）。
 */
internal class ChatSessionCoordinator(
    private val scope: CoroutineScope,
    private val sessionId: String,
    private val store: ChatMessageStore,
    private val gateway: ChatSessionGateway,
    private val outboundQueue: OutboundQueueContract,
    private val clock: ChatClock,
    private val gson: Gson,
    private val onStateChanged: (ChatSessionState) -> Unit = {},
    private val idGenerator: () -> String = { UUID.randomUUID().toString() }
) {
    private val _sessionState = MutableStateFlow(ChatSessionState())
    val sessionState: StateFlow<ChatSessionState> = _sessionState.asStateFlow()

    private val streamingContentCache = ConcurrentHashMap<String, StringBuilder>()
    private val streamingTimeoutJobs = ConcurrentHashMap<String, Job>()
    private val streamingMutex = Mutex()
    private val receivedFirstChunk = ConcurrentHashMap.newKeySet<String>()
    private val deliveredBotMessageIds = DeliveredReplyTracker()

    @Volatile
    private var preparingMessage = false

    private val reconciler = ChatRequestReconciler(
        scope, sessionId, store, gateway, outboundQueue, clock, gson,
        callbacks = object : ChatRequestReconciler.Callbacks {
            override fun cancelStreamingTimeout(requestId: String) { streamingTimeoutJobs.remove(requestId)?.cancel() }
            override suspend fun clearReplyPlaceholder(requestId: String) = this@ChatSessionCoordinator.clearReplyPlaceholder(requestId)
            override fun resetBotActivity() = this@ChatSessionCoordinator.resetBotActivity()
            override fun onSendingStart() = updateState { it.copy(botActivity = BotActivityStatus.SENDING, error = null) }
            override suspend fun resendStoredText(requestId: String) = this@ChatSessionCoordinator.resendStoredText(requestId)
            override suspend fun saveGiftFallbackReply(messageId: String, reply: String, finish: suspend () -> Unit) {
                streamingMutex.withLock { saveBotReplyOnce(messageId, reply); finish() }
            }
            override fun setError(message: String) = this@ChatSessionCoordinator.setError(message)
            override fun clearErrorIfMatches(banner: String) = updateState { if (it.error == banner) it.copy(error = null) else it }
        }
    )

    private fun updateState(transform: (ChatSessionState) -> ChatSessionState) {
        _sessionState.update(transform)
        onStateChanged(_sessionState.value)
    }

    fun setError(message: String?) = updateState { it.copy(error = message) }

    fun clearError() = updateState { it.copy(error = null) }

    fun resetBotActivity() = updateState {
        it.copy(
            botActivity = if (!outboundQueue.hasPending()) BotActivityStatus.IDLE else BotActivityStatus.SENDING,
            botStage = null
        )
    }

    fun onResume() {
        scope.launch {
            streamingMutex.withLock {
                if (HistoryResumeNormalizationPolicy.shouldNormalize(
                        hasPendingRequests = outboundQueue.hasPending(),
                        hasStreamingContent = streamingContentCache.isNotEmpty()
                    )
                ) {
                    store.normalizeStreamingMessages(sessionId)
                }
            }
        }
        reconciler.recoverPendingRequests()
    }

    fun recoverPendingRequests(): Job = reconciler.recoverPendingRequests()

    fun handleProcessingBotError(relatedIds: List<String>) = reconciler.handleProcessingBotError(relatedIds)

    suspend fun pendingRequest(requestId: String): PendingRequest? = reconciler.pendingRequest(requestId)

    fun handleTyping(message: IncomingMessage.Typing) = updateState {
        it.copy(botActivity = BotActivityStatus.TYPING, botStage = message.payload.stage)
    }

    suspend fun handleReply(message: IncomingMessage.Reply) {
        val requestId = message.requestId ?: return
        val payload = message.payload
        updateState { it.copy(botActivity = BotActivityStatus.TYPING, botStage = null) }
        streamingTimeoutJobs.remove(requestId)?.cancel()
        streamingContentCache.remove(requestId)
        if (payload.content.isNotBlank()) {
            saveBotReplyOnce(payload.messageId, payload.content, timestamp = payload.timestamp)
            reconciler.finishRequests(listOf(requestId))
        }
        outboundQueue.removePending(requestId)
        receivedFirstChunk.remove(requestId)
        resetBotActivity()
        gateway.requestMemoryFactsSync()
    }

    suspend fun handleReplyStream(message: IncomingMessage.ReplyStream) {
        val payload = message.payload
        val requestId = message.requestId
        streamingMutex.withLock {
            runCatching {
                if (requestId == null) {
                    val id = payload.messageId
                    val content = payload.finalContent
                    if (payload.done && payload.requestIds.isNullOrEmpty() &&
                        payload.messageKind in setOf("proactive", "greeting") &&
                        !id.isNullOrBlank() && !content.isNullOrBlank()
                    ) {
                        saveBotReplyOnce(
                            id, content, payload.contentType ?: ContentType.TEXT,
                            payload.modelProvider ?: ModelProvider.DEEPSEEK,
                            payload.timestamp ?: clock.currentTimeMillis()
                        )
                    }
                    return@runCatching
                }
                val pendingMessageId = "pending_$requestId"
                if (payload.done) {
                    streamingTimeoutJobs.remove(requestId)?.cancel()
                    val cachedContent = streamingContentCache.remove(requestId)?.toString()
                    val relatedIds = payload.requestIds?.takeIf { it.isNotEmpty() } ?: listOf(requestId)
                    val finalContent = payload.finalContent ?: cachedContent ?: ""
                    val finalMessageId = payload.messageId ?: "bot_$requestId"
                    val finalTimestamp = payload.timestamp ?: clock.currentTimeMillis()
                    if (cachedContent != null) store.deleteMessage(pendingMessageId)
                    if (finalContent.isNotBlank()) {
                        saveBotReplyOnce(
                            finalMessageId, finalContent, payload.contentType ?: ContentType.TEXT,
                            payload.modelProvider ?: ModelProvider.DEEPSEEK, finalTimestamp
                        )
                        reconciler.finishRequests(relatedIds)
                    }
                    payload.timerInstruction?.let { timer ->
                        val scheduleKey = relatedIds.joinToString("_").ifBlank { requestId }
                        gateway.scheduleReminder(scheduleKey, timer.target, timer.text)
                    }
                    resetBotActivity()
                    gateway.requestMemoryFactsSync()
                } else {
                    val localId = reconciler.pendingRequest(requestId)?.messageId ?: requestId
                    if (store.getMessage(localId)?.status in setOf(MessageStatus.COMPLETED, MessageStatus.SYNCING_REPLY)) {
                        return@runCatching
                    }
                    val delta = payload.delta
                    if (delta.isNotEmpty()) {
                        if (receivedFirstChunk.add(requestId)) {
                            updateState { it.copy(botActivity = BotActivityStatus.TYPING, botStage = null) }
                        }
                        if (!streamingContentCache.containsKey(requestId)) {
                            val visible = store.ifVisible(gateway.historyScope(), pendingMessageId) {
                                store.saveBotMessage(
                                    pendingMessageId, sessionId, delta, isStreaming = true,
                                    contentType = payload.contentType ?: ContentType.TEXT,
                                    modelProvider = payload.modelProvider ?: ModelProvider.DEEPSEEK,
                                    timestamp = clock.currentTimeMillis()
                                )
                            }
                            if (!visible) return@runCatching
                            streamingContentCache[requestId] = StringBuilder(delta)
                        } else {
                            streamingContentCache[requestId]!!.append(delta)
                            store.appendStreamingContent(pendingMessageId, delta)
                        }
                        resetStreamingTimeout(requestId)
                    }
                }
            }.onFailure { e ->
                if (e is CancellationException) throw e
                gateway.logError("ChatSessionCoordinator", "Stream handling error: ${e.message}", e)
            }
        }
    }

    suspend fun handleBotError(message: IncomingMessage.BotError) = reconciler.handleBotError(message)

    suspend fun handleUserEcho(message: IncomingMessage.UserEcho) {
        val requestId = message.requestId ?: return
        val payload = message.payload
        val messageId = payload.clientMessageId?.takeIf { it.isNotBlank() } ?: requestId
        val content = when {
            payload.content.isNotBlank() -> payload.content
            payload.imageCount > 0 -> "[图片×${payload.imageCount}]"
            else -> return
        }
        val scopeKey = gateway.historyScope()
        val visible = store.ifVisible(scopeKey, messageId) {
            store.saveExternalMessage(
                messageId, sessionId, MessageRole.USER, content, payload.timestamp,
                HistoryImageRestorePolicy.contentType(content, payload.imageCount),
                if (payload.imageCount > 0) ModelProvider.GEMINI else ModelProvider.DEEPSEEK
            )
            reconciler.pendingRequest(requestId)?.let {
                store.setUserRequestStatus(it.messageId, MessageStatus.AWAITING_REPLY)
            }
            if (payload.imageCount > 0) gateway.enqueueHistoryImages(requestId, messageId, payload.imageCount)
        }
        if (visible && payload.imageCount > 0) gateway.launchRetryPendingHistoryImages(messageId, scopeKey)
    }

    fun sendInteraction(itemId: String, note: String, onAccepted: () -> Unit = {}): Job? {
        val id = idGenerator()
        return sendGift(PendingRequest(id, "interaction_user_$id", itemId, note), onAccepted)
    }

    fun sendGift(request: PendingRequest, onAccepted: () -> Unit = {}): Job? =
        reconciler.sendGift(request, onAccepted)

    fun submitMessage(
        originalRequestId: String? = null,
        prepare: suspend () -> Pair<OutgoingPayload?, String?>,
        onPersisted: () -> Unit = {}
    ): Job? {
        if (preparingMessage) return null
        val prefix = reconciler.requestPrefix() ?: return null
        val requestId = originalRequestId ?: idGenerator()
        outboundQueue.markPending(requestId)
        preparingMessage = true
        var ownsPreparing = true
        fun releasePreparing() {
            if (ownsPreparing) {
                ownsPreparing = false
                preparingMessage = false
            }
        }
        updateState { it.copy(botActivity = BotActivityStatus.SENDING, error = null) }
        return scope.launch {
            try {
                val (prepared, prepareError) = prepare()
                if (prepared == null) {
                    prepareError?.let { setError(it) }
                    return@launch
                }
                if (prefix != reconciler.requestPrefix()) return@launch
                persistAndSendPrepared(requestId, prefix, prepared, originalRequestId != null, onPersisted, ::releasePreparing)
            } finally {
                releasePreparing()
                if (!streamingTimeoutJobs.containsKey(requestId)) {
                    outboundQueue.removePending(requestId)
                    resetBotActivity()
                }
            }
        }
    }

    private suspend fun persistAndSendPrepared(
        requestId: String,
        prefix: String,
        prepared: OutgoingPayload,
        isRetrySameRequest: Boolean,
        onPersisted: () -> Unit,
        onReadyToSend: () -> Unit
    ) {
        val contentType = when {
            prepared.images.isEmpty() -> ContentType.TEXT
            prepared.text.isBlank() -> ContentType.IMAGE
            else -> ContentType.MIXED
        }
        val model = if (prepared.images.isEmpty()) ModelProvider.DEEPSEEK else ModelProvider.GEMINI
        val now = clock.currentTimeMillis()
        val saved = store.historyTransaction {
            val existing = if (isRetrySameRequest) store.getMessage(requestId) else null
            if (isRetrySameRequest && existing?.status != MessageStatus.NOT_ACCEPTED &&
                existing?.errorCode != "RETRY_SAME_REQUEST"
            ) return@historyTransaction false
            store.saveUserMessage(requestId, sessionId, prepared.text, contentType, model, existing?.timestamp ?: now)
            store.saveMessageAttachments(prepared.images.map {
                ChatAttachmentEntity(
                    it.ui.id, requestId, sessionId, it.ui.mimeType, it.ui.localUri,
                    it.ui.fileSize, it.ui.width, it.ui.height, "local", timestamp = now
                )
            })
            val pending = PendingRequest(requestId, requestId, attachmentIds = prepared.images.map { it.ui.id }.ifEmpty { null })
            store.putHistoryState(prefix + requestId, gson.toJson(pending))
            store.setUserRequestStatus(requestId, MessageStatus.CONFIRMING)
        }
        if (!saved || prefix != reconciler.requestPrefix()) return
        onPersisted()
        onReadyToSend()
        val payload = ChatMessagePayload(
            messageType = if (prepared.images.isEmpty()) "text" else "image",
            content = prepared.text.ifBlank { null },
            images = prepared.images.map { ChatImagePayload(it.ui.mimeType, it.dataBase64, it.ui.localUri) },
            timestamp = clock.currentTimeMillis()
        )
        sendOrQueueFrame(requestId, gson.toJson(ChatMessageRequest(requestId = requestId, payload = payload)), alreadyConfirming = true)
    }

    suspend fun flushQueuedOutbound() {
        outboundQueue.flush(
            isReady = { gateway.isWebSocketReady() },
            sendFrame = { gateway.sendWebSocketFrame(it) },
            onFlushed = { requestId ->
                outboundQueue.markPending(requestId)
                store.setUserRequestStatus(requestId, MessageStatus.CONFIRMING)
                resetStreamingTimeout(requestId)
            }
        )
    }

    private suspend fun resendStoredText(requestId: String): Boolean {
        val entity = store.getMessage(requestId) ?: return false
        if (entity.role != MessageRole.USER || entity.contentType != ContentType.TEXT) return false
        val payload = ChatMessagePayload(
            messageType = "text", content = entity.content, images = null, timestamp = clock.currentTimeMillis()
        )
        outboundQueue.markPending(requestId)
        sendOrQueueFrame(requestId, gson.toJson(ChatMessageRequest(requestId = requestId, payload = payload)))
        return true
    }

    private suspend fun sendOrQueueFrame(requestId: String, rawFrame: String, alreadyConfirming: Boolean = false) {
        if (gateway.isWebSocketReady() && gateway.sendWebSocketFrame(rawFrame)) {
            if (!alreadyConfirming) store.setUserRequestStatus(requestId, MessageStatus.CONFIRMING)
        } else {
            outboundQueue.enqueue(requestId, rawFrame)
            store.setUserRequestStatus(requestId, MessageStatus.CONFIRM_ON_RECONNECT)
        }
        resetStreamingTimeout(requestId)
    }

    suspend fun handleConnectionLost() {
        for (id in outboundQueue.pendingSnapshot()) {
            val messageId = reconciler.pendingRequest(id)?.messageId ?: id
            if (store.getMessage(messageId)?.status == MessageStatus.CONFIRMING) {
                store.setUserRequestStatus(messageId, MessageStatus.CONFIRM_ON_RECONNECT)
            }
            clearReplyPlaceholder(id)
        }
        resetBotActivity()
        reconciler.recoverPendingRequests()
    }

    fun deleteMessage(messageId: String): Job = scope.launch {
        val scopeKey = gateway.historyScope()
        val requestId = messageId.removePrefix("interaction_user_")
        store.deleteLocally(scopeKey, messageId, requestId)
        streamingTimeoutJobs.remove(requestId)?.cancel()
        streamingContentCache.remove(requestId)
        receivedFirstChunk.remove(requestId)
        val wasPending = requestId in outboundQueue.pendingSnapshot()
        outboundQueue.onDeletedLocally(requestId)
        if (wasPending && !outboundQueue.hasPending()) resetBotActivity()
        reconciler.onDeletedLocally(requestId)
    }

    suspend fun clearConversation() {
        clear()
        store.clearSession(sessionId)
        gateway.advanceHistoryCursor(clock.currentTimeMillis())
        updateState { ChatSessionState() }
    }

    fun clear() {
        streamingTimeoutJobs.values.forEach { it.cancel() }
        streamingTimeoutJobs.clear()
        streamingContentCache.clear()
        outboundQueue.clearAll()
        receivedFirstChunk.clear()
        reconciler.clearAll()
    }

    private fun resetStreamingTimeout(requestId: String) {
        streamingTimeoutJobs[requestId]?.cancel()
        streamingTimeoutJobs[requestId] = scope.launch {
            delay(STREAMING_TIMEOUT_MS)
            streamingTimeoutJobs.remove(requestId)
            clearReplyPlaceholder(requestId)
            resetBotActivity()
            reconciler.handleProcessingBotError(listOf(requestId))
        }
    }

    private suspend fun clearReplyPlaceholder(requestId: String) {
        streamingTimeoutJobs.remove(requestId)?.cancel()
        streamingContentCache.remove(requestId)
        receivedFirstChunk.remove(requestId)
        outboundQueue.removePending(requestId)
        store.deleteMessage("pending_$requestId")
    }

    private suspend fun saveBotReplyOnce(
        messageId: String,
        content: String,
        contentType: String = ContentType.TEXT,
        modelProvider: String = ModelProvider.DEEPSEEK,
        timestamp: Long = clock.currentTimeMillis()
    ) {
        if (deliveredBotMessageIds.contains(messageId)) return
        val scopeKey = gateway.historyScope()
        BotReplySegments.create(messageId, content, timestamp).forEach { segment ->
            store.ifVisible(scopeKey, segment.messageId) {
                store.saveBotMessage(
                    segment.messageId, sessionId, segment.content,
                    contentType = contentType, modelProvider = modelProvider, timestamp = segment.timestamp
                )
            }
        }
        deliveredBotMessageIds.mark(messageId)
    }

    internal companion object {
        const val STREAMING_TIMEOUT_MS = 150_000L
    }
}
