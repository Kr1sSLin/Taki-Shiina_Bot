package com.krisslin.androidaiassistant.feature.chat

import android.content.Context
import android.os.SystemClock
import android.util.Log
import com.google.gson.Gson
import com.google.gson.JsonObject
import com.krisslin.androidaiassistant.core.database.entity.ChatAttachmentEntity
import com.krisslin.androidaiassistant.core.database.entity.ChatMessageEntity
import com.krisslin.androidaiassistant.core.database.repository.BotNotificationRepository
import com.krisslin.androidaiassistant.core.database.repository.ChatRepository
import com.krisslin.androidaiassistant.core.database.repository.SyncOutcome
import com.krisslin.androidaiassistant.core.database.repository.UserFactRepository
import com.krisslin.androidaiassistant.core.database.repository.UserProgressRepository
import com.krisslin.androidaiassistant.core.network.api.ApiEnvelope
import com.krisslin.androidaiassistant.core.network.api.ChatApi
import com.krisslin.androidaiassistant.core.network.api.GamificationApi
import com.krisslin.androidaiassistant.core.network.api.InteractionSendData
import com.krisslin.androidaiassistant.core.network.api.InteractionSendRequest
import com.krisslin.androidaiassistant.core.network.api.MemoryPermissionSync
import com.krisslin.androidaiassistant.core.network.auth.AuthRepository
import com.krisslin.androidaiassistant.core.network.ws.BotWebSocketClient
import com.krisslin.androidaiassistant.core.push.ReminderScheduler
import dagger.hilt.android.qualifiers.ApplicationContext
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.launch
import javax.inject.Inject

/** Cohesive persistence dependency bundle injected into [ChatViewModel] (`FR-R3-03`). */
class ChatStorageGateway @Inject constructor(
    val chatRepository: ChatRepository,
    val userFactRepository: UserFactRepository,
    val botNotificationRepository: BotNotificationRepository,
    val userProgressRepository: UserProgressRepository
)

/** Cohesive network & auth dependency bundle injected into [ChatViewModel] (`FR-R3-03`). */
class ChatTransportGateway @Inject constructor(
    val chatApi: ChatApi,
    val gamificationApi: GamificationApi,
    val authRepository: AuthRepository,
    val memoryPermissionSync: MemoryPermissionSync,
    val botWebSocketClient: BotWebSocketClient,
    val gson: Gson
)

/** Cohesive Android platform & WorkManager dependency bundle injected into [ChatViewModel] (`FR-R3-03`). */
class ChatPlatformGateway @Inject constructor(
    @ApplicationContext val context: Context,
    val reminderScheduler: ReminderScheduler
)

/** Production Android clock backed by [SystemClock.elapsedRealtime] and [System.currentTimeMillis]. */
internal object SystemChatClock : ChatClock {
    override fun elapsedRealtimeMs(): Long = SystemClock.elapsedRealtime()
    override fun currentTimeMillis(): Long = System.currentTimeMillis()
}

/** Room-backed implementation of [ChatMessageStore]. */
internal class RoomChatMessageStore(
    private val repo: ChatRepository
) : ChatMessageStore {
    override suspend fun historyState(key: String): String? = repo.historyState(key)
    override suspend fun putHistoryState(key: String, value: String) = repo.putHistoryState(key, value)
    override suspend fun historyStates(prefix: String): List<Pair<String, String>> =
        repo.historyStates(prefix).map { it.key to it.value }
    override suspend fun deleteHistoryState(key: String) = repo.deleteHistoryState(key)
    override suspend fun <T> historyTransaction(block: suspend () -> T): T = repo.historyTransaction(block)
    override suspend fun isLocallyDeleted(scope: String, messageId: String): Boolean =
        repo.isLocallyDeleted(scope, messageId)
    override suspend fun ifVisible(scope: String?, messageId: String, block: suspend () -> Unit): Boolean =
        repo.ifVisible(scope, messageId, block)
    override suspend fun getMessage(messageId: String): ChatMessageEntity? = repo.getMessage(messageId)
    override suspend fun getMessages(sessionId: String, limit: Int): List<ChatMessageEntity> =
        repo.getMessages(sessionId, limit)

    override suspend fun saveUserMessage(
        messageId: String,
        sessionId: String,
        content: String,
        contentType: String,
        modelProvider: String,
        timestamp: Long
    ): ChatMessageEntity = repo.saveUserMessage(messageId, sessionId, content, contentType, modelProvider, timestamp)

    override suspend fun setUserRequestStatus(messageId: String, status: String, errorCode: String?): Boolean =
        repo.setUserRequestStatus(messageId, status, errorCode)

    override suspend fun saveBotMessage(
        messageId: String,
        sessionId: String,
        content: String,
        isStreaming: Boolean,
        contentType: String,
        modelProvider: String,
        timestamp: Long
    ): ChatMessageEntity =
        repo.saveBotMessage(messageId, sessionId, content, isStreaming, contentType, modelProvider, timestamp)

    override suspend fun saveExternalMessage(
        messageId: String,
        sessionId: String,
        role: String,
        content: String,
        timestamp: Long,
        contentType: String,
        modelProvider: String,
        authoritative: Boolean
    ): SyncOutcome = repo.saveExternalMessage(
        messageId, sessionId, role, content, timestamp, contentType, modelProvider, authoritative
    )

    override suspend fun appendStreamingContent(messageId: String, delta: String) =
        repo.appendStreamingContent(messageId, delta)
    override suspend fun deleteMessage(messageId: String) = repo.deleteMessage(messageId)
    override suspend fun deleteLocally(scope: String?, messageId: String, requestId: String) =
        repo.deleteLocally(scope, messageId, requestId)
    override suspend fun normalizeStreamingMessages(sessionId: String) = repo.normalizeStreamingMessages(sessionId)
    override suspend fun clearSession(sessionId: String) = repo.clearSession(sessionId)
    override suspend fun saveMessageAttachments(items: List<ChatAttachmentEntity>) = repo.saveMessageAttachments(items)
    override suspend fun getAttachmentsByMessageId(messageId: String): List<ChatAttachmentEntity> =
        repo.getAttachmentsByMessageId(messageId)
}

/** Production Android bridge implementing [ChatSessionGateway] for [ChatSessionCoordinator]. */
internal class DefaultChatSessionGateway(
    private val scope: CoroutineScope,
    private val storage: ChatStorageGateway,
    private val transport: ChatTransportGateway,
    private val platform: ChatPlatformGateway,
    private val timelineSynchronizer: ChatTimelineSynchronizer,
    private val imageAttachmentManager: ChatImageAttachmentManager,
    private val onSyncBalance: () -> Unit,
    private val onRequestHistorySync: (Boolean) -> Unit,
    private val onRequestMemoryFactsSync: () -> Unit
) : ChatSessionGateway {
    override fun historyScope(): String? = transport.authRepository.chatHistoryScope()

    override suspend fun requestStatus(requestId: String): JsonObject = transport.chatApi.requestStatus(requestId)

    override suspend fun sendInteraction(request: InteractionSendRequest): ApiEnvelope<InteractionSendData> =
        transport.gamificationApi.interactionSend(request = request)

    override suspend fun applyBalance(balance: Int) = storage.userProgressRepository.applyBalance(balance)

    override fun syncBalanceFromServer() = onSyncBalance()

    override suspend fun syncHistory(force: Boolean): HistorySyncResult = timelineSynchronizer.syncHistory(force)

    override fun requestHistorySync(force: Boolean) = onRequestHistorySync(force)

    override fun requestMemoryFactsSync() = onRequestMemoryFactsSync()

    override fun advanceHistoryCursor(timestamp: Long) = timelineSynchronizer.advanceHistoryCursor(timestamp)

    override suspend fun addErrorNotification(code: String, message: String, timestamp: Long) =
        storage.botNotificationRepository.addError(code, message, timestamp)

    override suspend fun enqueueHistoryImages(requestId: String, messageId: String, imageCount: Int) =
        imageAttachmentManager.enqueueHistoryImages(requestId, messageId, imageCount)

    override fun launchRetryPendingHistoryImages(messageId: String, scope: String?) {
        this.scope.launch {
            imageAttachmentManager.retryPendingHistoryImages(
                accepts = { it == messageId },
                stillCurrent = { scope == transport.authRepository.chatHistoryScope() }
            )
        }
    }

    override fun scheduleReminder(requestId: String, target: String, text: String) =
        platform.reminderScheduler.schedule(requestId = requestId, target = target, text = text)

    override fun isWebSocketReady(): Boolean = transport.botWebSocketClient.isReady()

    override fun sendWebSocketFrame(rawJson: String): Boolean = transport.botWebSocketClient.send(rawJson)

    override fun logError(tag: String, message: String, throwable: Throwable) {
        Log.e(tag, message, throwable)
    }
}

/**
 * Assembled per-ViewModel chat session collaborators (`FR-R3-03` / `AC-P3-01`),
 * eliminating hard-coded collaborator construction inside [ChatViewModel].
 */
internal data class ChatSessionRuntime(
    val imageAttachmentManager: ChatImageAttachmentManager,
    val timelineSynchronizer: ChatTimelineSynchronizer,
    val coordinator: ChatSessionCoordinator
)

/** Host callbacks wired from [ChatViewModel] into [ChatSessionRuntimeFactory]. */
internal data class ChatSessionRuntimeCallbacks(
    val onSyncBalance: () -> Unit,
    val onRequestHistorySync: (Boolean) -> Unit,
    val onRequestMemoryFactsSync: () -> Unit,
    val onSessionStateChanged: (ChatSessionState) -> Unit
)

/** Factory contract creating [ChatSessionRuntime]; tests can substitute custom/fake collaborators. */
internal fun interface ChatSessionRuntimeFactory {
    fun create(
        scope: CoroutineScope,
        sessionId: String,
        storage: ChatStorageGateway,
        transport: ChatTransportGateway,
        platform: ChatPlatformGateway,
        callbacks: ChatSessionRuntimeCallbacks
    ): ChatSessionRuntime
}

/** Default production [ChatSessionRuntimeFactory] assembling Room, network, and coordinator collaborators. */
internal object DefaultChatSessionRuntimeFactory : ChatSessionRuntimeFactory {
    override fun create(
        scope: CoroutineScope,
        sessionId: String,
        storage: ChatStorageGateway,
        transport: ChatTransportGateway,
        platform: ChatPlatformGateway,
        callbacks: ChatSessionRuntimeCallbacks
    ): ChatSessionRuntime {
        val imageAttachmentManager = ChatImageAttachmentManager(
            platform.context,
            storage.chatRepository,
            sessionId,
            transport.chatApi
        )
        val timelineSynchronizer = ChatTimelineSynchronizer(
            transport.chatApi,
            storage.chatRepository,
            storage.userFactRepository,
            transport.authRepository,
            sessionId,
            imageAttachmentManager
        )
        val sessionGateway = DefaultChatSessionGateway(
            scope = scope,
            storage = storage,
            transport = transport,
            platform = platform,
            timelineSynchronizer = timelineSynchronizer,
            imageAttachmentManager = imageAttachmentManager,
            onSyncBalance = callbacks.onSyncBalance,
            onRequestHistorySync = callbacks.onRequestHistorySync,
            onRequestMemoryFactsSync = callbacks.onRequestMemoryFactsSync
        )
        val coordinator = ChatSessionCoordinator(
            scope = scope,
            sessionId = sessionId,
            store = RoomChatMessageStore(storage.chatRepository),
            gateway = sessionGateway,
            outboundQueue = OutboundMessageQueue(),
            clock = SystemChatClock,
            gson = transport.gson,
            onStateChanged = callbacks.onSessionStateChanged
        )
        return ChatSessionRuntime(
            imageAttachmentManager = imageAttachmentManager,
            timelineSynchronizer = timelineSynchronizer,
            coordinator = coordinator
        )
    }
}

/**
 * Injectable session runtime assembler for [ChatViewModel] (`FR-R3-03` / `AC-P3-01`).
 * Dagger/Hilt provides the zero-arg `@Inject` constructor automatically without an extra `@Module`,
 * while unit tests may supply a custom [ChatSessionRuntimeFactory] or override [assemble].
 */
open class ChatSessionAssembler internal constructor(
    private val runtimeFactory: ChatSessionRuntimeFactory
) {
    @Inject
    constructor() : this(DefaultChatSessionRuntimeFactory)

    internal open fun assemble(
        scope: CoroutineScope,
        sessionId: String,
        storage: ChatStorageGateway,
        transport: ChatTransportGateway,
        platform: ChatPlatformGateway,
        callbacks: ChatSessionRuntimeCallbacks
    ): ChatSessionRuntime = runtimeFactory.create(
        scope = scope,
        sessionId = sessionId,
        storage = storage,
        transport = transport,
        platform = platform,
        callbacks = callbacks
    )
}
