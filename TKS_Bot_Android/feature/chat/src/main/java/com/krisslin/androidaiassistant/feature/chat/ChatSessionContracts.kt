package com.krisslin.androidaiassistant.feature.chat

import com.google.gson.JsonObject
import com.krisslin.androidaiassistant.core.database.entity.ChatAttachmentEntity
import com.krisslin.androidaiassistant.core.database.entity.ChatMessageEntity
import com.krisslin.androidaiassistant.core.database.repository.ContentType
import com.krisslin.androidaiassistant.core.database.repository.ModelProvider
import com.krisslin.androidaiassistant.core.database.repository.SyncOutcome
import com.krisslin.androidaiassistant.core.network.api.ApiEnvelope
import com.krisslin.androidaiassistant.core.network.api.InteractionSendData
import com.krisslin.androidaiassistant.core.network.api.InteractionSendRequest

/**
 * Pure-Kotlin monotonic + wall clock port so [ChatSessionCoordinator] and [ChatRequestReconciler]
 * execute deterministically under `StandardTestDispatcher` without touching `android.os.SystemClock`.
 */
internal interface ChatClock {
    fun elapsedRealtimeMs(): Long
    fun currentTimeMillis(): Long
}

/** Persisted client-side pending operation metadata stored in `history_sync_state`. */
internal data class PendingRequest(
    val requestId: String,
    val messageId: String,
    val itemId: String? = null,
    val note: String? = null,
    val attachmentIds: List<String>? = null
)

/** Domain session state projected synchronously into [ChatUiState]. */
internal data class ChatSessionState(
    val botActivity: BotActivityStatus = BotActivityStatus.IDLE,
    val botStage: String? = null,
    val error: String? = null
)

/** Pure-Kotlin storage port decoupling session coordination from Room / Android runtime. */
internal interface ChatMessageStore {
    suspend fun historyState(key: String): String?
    suspend fun putHistoryState(key: String, value: String)
    suspend fun historyStates(prefix: String): List<Pair<String, String>>
    suspend fun deleteHistoryState(key: String)
    suspend fun <T> historyTransaction(block: suspend () -> T): T
    suspend fun isLocallyDeleted(scope: String, messageId: String): Boolean
    suspend fun ifVisible(scope: String?, messageId: String, block: suspend () -> Unit): Boolean
    suspend fun getMessage(messageId: String): ChatMessageEntity?
    suspend fun getMessages(sessionId: String, limit: Int = 300): List<ChatMessageEntity>

    suspend fun saveUserMessage(
        messageId: String,
        sessionId: String,
        content: String,
        contentType: String = ContentType.TEXT,
        modelProvider: String = ModelProvider.DEEPSEEK,
        timestamp: Long
    ): ChatMessageEntity

    suspend fun setUserRequestStatus(messageId: String, status: String, errorCode: String? = null): Boolean

    suspend fun saveBotMessage(
        messageId: String,
        sessionId: String,
        content: String,
        isStreaming: Boolean = false,
        contentType: String = ContentType.TEXT,
        modelProvider: String = ModelProvider.DEEPSEEK,
        timestamp: Long
    ): ChatMessageEntity

    suspend fun saveExternalMessage(
        messageId: String,
        sessionId: String,
        role: String,
        content: String,
        timestamp: Long,
        contentType: String = ContentType.TEXT,
        modelProvider: String = ModelProvider.DEEPSEEK,
        authoritative: Boolean = false
    ): SyncOutcome

    suspend fun appendStreamingContent(messageId: String, delta: String)
    suspend fun deleteMessage(messageId: String)
    suspend fun deleteLocally(scope: String?, messageId: String, requestId: String)
    suspend fun normalizeStreamingMessages(sessionId: String)
    suspend fun clearSession(sessionId: String)
    suspend fun saveMessageAttachments(items: List<ChatAttachmentEntity>)
    suspend fun getAttachmentsByMessageId(messageId: String): List<ChatAttachmentEntity>
}

/** Pure-Kotlin network, notification, timeline, reminder, and transport port for [ChatSessionCoordinator]. */
internal interface ChatSessionGateway {
    fun historyScope(): String?
    suspend fun requestStatus(requestId: String): JsonObject
    suspend fun sendInteraction(request: InteractionSendRequest): ApiEnvelope<InteractionSendData>
    suspend fun applyBalance(balance: Int)
    fun syncBalanceFromServer()
    suspend fun syncHistory(force: Boolean): HistorySyncResult
    fun requestHistorySync(force: Boolean)
    fun requestMemoryFactsSync()
    fun advanceHistoryCursor(timestamp: Long)
    suspend fun addErrorNotification(code: String, message: String, timestamp: Long)
    suspend fun enqueueHistoryImages(requestId: String, messageId: String, imageCount: Int)
    fun launchRetryPendingHistoryImages(messageId: String, scope: String?)
    fun scheduleReminder(requestId: String, target: String, text: String)
    fun isWebSocketReady(): Boolean
    fun sendWebSocketFrame(rawJson: String): Boolean
    fun logError(tag: String, message: String, throwable: Throwable)
}

/**
 * Frozen contract for [OutboundMessageQueue] (`FR-R3-02`):
 * encapsulates reconnect-window staging, pending request tracking, single 404 auto-retry,
 * and local deletion tombstone protection against message resurrection.
 */
internal interface OutboundQueueContract {
    fun enqueue(requestId: String, rawFrame: String)
    fun removeQueued(requestId: String): Boolean
    fun hasQueued(): Boolean
    fun queuedCount(): Int
    fun queuedIds(): List<String>

    suspend fun flush(
        isReady: () -> Boolean,
        sendFrame: (String) -> Boolean,
        onFlushed: suspend (requestId: String) -> Unit
    ): List<String>

    fun markPending(requestId: String): Boolean
    fun removePending(requestId: String): Boolean
    fun hasPending(): Boolean
    fun pendingSnapshot(): List<String>
    fun tryConsumeAutoRetry(requestId: String): Boolean
    fun isDeletedLocally(requestId: String): Boolean
    fun onDeletedLocally(requestId: String): Boolean
    fun clearAll()
}
