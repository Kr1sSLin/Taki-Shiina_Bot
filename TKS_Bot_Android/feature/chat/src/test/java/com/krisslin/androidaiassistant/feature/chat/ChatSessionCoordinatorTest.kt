package com.krisslin.androidaiassistant.feature.chat

import com.google.gson.Gson
import com.google.gson.JsonObject
import com.google.gson.JsonParser
import com.krisslin.androidaiassistant.core.database.entity.ChatAttachmentEntity
import com.krisslin.androidaiassistant.core.database.entity.ChatMessageEntity
import com.krisslin.androidaiassistant.core.database.repository.MessageRole
import com.krisslin.androidaiassistant.core.database.repository.MessageStatus
import com.krisslin.androidaiassistant.core.database.repository.SyncOutcome
import com.krisslin.androidaiassistant.core.network.api.ApiEnvelope
import com.krisslin.androidaiassistant.core.network.api.InteractionSendData
import com.krisslin.androidaiassistant.core.network.api.InteractionSendRequest
import com.krisslin.androidaiassistant.core.network.ws.IncomingMessage
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.test.*
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.ResponseBody.Companion.toResponseBody
import org.junit.Assert.*
import org.junit.Test
import retrofit2.HttpException
import retrofit2.Response

@OptIn(ExperimentalCoroutinesApi::class)
class ChatSessionCoordinatorTest {

    private val gson = Gson()
    private val sessionId = "default_session"

    @Test
    fun queuesOutboundWhenSocketNotReadyAndFlushesSameRequestIdOnReady() = runTest(StandardTestDispatcher()) {
        val env = createEnv(ids = listOf("req-queue-1"))
        env.gateway.wsReady = false

        env.coordinator.submitMessage(prepare = { OutgoingPayload("你好立希", emptyList()) to null })
        runCurrent()

        assertTrue(env.gateway.sentFrames.isEmpty())
        assertEquals(listOf("req-queue-1"), env.outboundQueue.queuedIds())
        assertEquals(MessageStatus.CONFIRM_ON_RECONNECT, env.store.getMessage("req-queue-1")?.status)

        env.gateway.wsReady = true
        env.coordinator.flushQueuedOutbound()
        runCurrent()

        assertFalse(env.outboundQueue.hasQueued())
        assertEquals(1, env.gateway.sentFrames.size)
        val frame = JsonParser.parseString(env.gateway.sentFrames.single()).asJsonObject
        assertEquals("req-queue-1", frame["requestId"].asString)
        assertEquals("你好立希", frame.getAsJsonObject("payload")["content"].asString)
        assertEquals(MessageStatus.CONFIRMING, env.store.getMessage("req-queue-1")?.status)

        env.coordinator.clear()
    }

    @Test
    fun streamingTimeoutFiresAt150SecondsAndTransitionsToPollStatus() = runTest(StandardTestDispatcher()) {
        val env = createEnv(ids = listOf("req-stream-1"))

        env.coordinator.submitMessage(prepare = { OutgoingPayload("在吗", emptyList()) to null })
        runCurrent()
        env.dispatch("""{"type":"chat.reply.stream","requestId":"req-stream-1","payload":{"delta":"嗯，","done":false}}""")
        runCurrent()

        assertEquals(MessageStatus.STREAMING, env.store.getMessage("pending_req-stream-1")?.status)
        assertEquals("嗯，", env.store.getMessage("pending_req-stream-1")?.content)
        assertEquals(BotActivityStatus.TYPING, env.coordinator.sessionState.value.botActivity)

        advanceTimeBy(ChatSessionCoordinator.STREAMING_TIMEOUT_MS - 1L)
        runCurrent()
        assertEquals(MessageStatus.STREAMING, env.store.getMessage("pending_req-stream-1")?.status)
        assertEquals(BotActivityStatus.TYPING, env.coordinator.sessionState.value.botActivity)
        assertTrue(env.gateway.statusRequests.isEmpty())

        env.gateway.requestStatusHandler = { id ->
            json("""{"code":0,"data":{"status":"completed","requestIds":["$id"],"replyMessageId":"reply-timeout-1"}}""")
        }
        env.gateway.syncHistoryHandler = {
            env.store.saveBotMessage("reply-timeout-1_0", sessionId, "对账恢复的回复", timestamp = env.clock.currentTimeMillis())
            HistorySyncResult(success = true)
        }

        advanceTimeBy(1L)
        runCurrent()
        assertNull(env.store.getMessage("pending_req-stream-1"))
        assertEquals(BotActivityStatus.IDLE, env.coordinator.sessionState.value.botActivity)

        advanceTimeBy(ChatRequestReconciler.RECONCILE_INTERVAL_MS)
        runCurrent()
        assertEquals(listOf("req-stream-1"), env.gateway.statusRequests)
        assertEquals(MessageStatus.COMPLETED, env.store.getMessage("req-stream-1")?.status)
        assertEquals("对账恢复的回复", env.store.getMessage("reply-timeout-1_0")?.content)

        env.coordinator.clear()
    }

    @Test
    fun threeWayDeliveryIsIdempotentAndDeletedMessageNeverResurrects() = runTest(StandardTestDispatcher()) {
        val env = createEnv(ids = listOf("gift-1"))
        val httpGate = CompletableDeferred<ApiEnvelope<InteractionSendData>>()
        env.gateway.interactionHandler = { httpGate.await() }

        env.coordinator.sendInteraction("coffee", "请喝咖啡")
        runCurrent()
        assertEquals(MessageStatus.CONFIRMING, env.store.getMessage("interaction_user_gift-1")?.status)

        env.dispatch(
            """{"type":"chat.reply.stream","requestId":"gift-1","payload":{"done":true,"messageId":"msg","finalContent":"第一行\n第二行","requestIds":["gift-1"],"timestamp":1700000010000}}"""
        )
        runCurrent()

        assertEquals("第一行", env.store.getMessage("msg_0")?.content)
        assertEquals("第二行", env.store.getMessage("msg_1")?.content)
        assertEquals(MessageStatus.COMPLETED, env.store.getMessage("interaction_user_gift-1")?.status)
        val botWritesAfterWs = env.store.saveBotMessageCalls

        val fallback = InteractionSendData(
            success = true, balance = 88, reply = "HTTP兜底不应覆盖", messageId = "msg", requestIds = listOf("gift-1")
        )
        httpGate.complete(ApiEnvelope(0, "ok", fallback, null))
        runCurrent()

        assertEquals(botWritesAfterWs, env.store.saveBotMessageCalls)
        assertEquals("第一行", env.store.getMessage("msg_0")?.content)
        assertEquals("第二行", env.store.getMessage("msg_1")?.content)
        assertEquals(88, env.gateway.balanceApplied)

        val proactiveFrame =
            """{"type":"chat.reply.stream","payload":{"done":true,"messageId":"pro-1","messageKind":"proactive","finalContent":"早。","requestIds":[]}}"""
        env.dispatch(proactiveFrame)
        env.dispatch(proactiveFrame)
        runCurrent()

        assertEquals(1, env.store.getMessages(sessionId).count { it.messageId == "pro-1_0" })
        assertEquals(botWritesAfterWs + 1, env.store.saveBotMessageCalls)

        env.store.deleteLocally(env.gateway.scope, "deleted-msg_0", "deleted-msg")
        env.dispatch(
            """{"type":"chat.reply.stream","payload":{"done":true,"messageId":"deleted-msg","messageKind":"proactive","finalContent":"不应复活","requestIds":[]}}"""
        )
        runCurrent()
        assertNull(env.store.getMessage("deleted-msg_0"))

        env.coordinator.clear()
    }

    @Test
    fun pollStatus404AutoResendsTextOnceAndNeverAutoResendsImages() = runTest(StandardTestDispatcher()) {
        val env = createEnv(ids = listOf("req-txt-404", "req-img-404"))
        env.gateway.requestStatusHandler = { throw http404() }

        env.coordinator.submitMessage(prepare = { OutgoingPayload("纯文本重试", emptyList()) to null })
        runCurrent()
        assertEquals(1, env.gateway.sentFrames.size)

        env.coordinator.handleProcessingBotError(listOf("req-txt-404"))
        advanceTimeBy(ChatRequestReconciler.RECONCILE_INTERVAL_MS)
        runCurrent()

        assertEquals(2, env.gateway.sentFrames.size)
        assertEquals("req-txt-404", json(env.gateway.sentFrames.last())["requestId"].asString)
        assertEquals(MessageStatus.CONFIRMING, env.store.getMessage("req-txt-404")?.status)

        // 重发后的第二次 150s 超时触发第二次 poll_status -> 404，直接落 NOT_ACCEPTED 不死循环
        advanceTimeBy(ChatSessionCoordinator.STREAMING_TIMEOUT_MS + ChatRequestReconciler.RECONCILE_INTERVAL_MS)
        runCurrent()

        assertEquals(2, env.gateway.sentFrames.size)
        assertEquals(MessageStatus.NOT_ACCEPTED, env.store.getMessage("req-txt-404")?.status)

        val imagePayload = OutgoingPayload(
            "", listOf(OutgoingImage(ChatAttachmentUi("att-1", "file:///photo.jpg", "image/jpeg", 128L), "AQID"))
        )
        env.coordinator.submitMessage(prepare = { imagePayload to null })
        runCurrent()
        assertEquals(3, env.gateway.sentFrames.size)

        env.coordinator.handleProcessingBotError(listOf("req-img-404"))
        advanceTimeBy(ChatRequestReconciler.RECONCILE_INTERVAL_MS)
        runCurrent()

        assertEquals(3, env.gateway.sentFrames.size)
        assertEquals(MessageStatus.NOT_ACCEPTED, env.store.getMessage("req-img-404")?.status)

        env.coordinator.clear()
    }

    @Test
    fun botErrorClassificationHandlesProcessingReconcileAndTerminalFailure() = runTest(StandardTestDispatcher()) {
        val env = createEnv(ids = listOf("req-proc-1", "req-term-1"))

        env.coordinator.submitMessage(prepare = { OutgoingPayload("处理中测试", emptyList()) to null })
        runCurrent()

        var pollCount = 0
        env.gateway.requestStatusHandler = { id ->
            if (++pollCount == 1) json("""{"code":0,"data":{"status":"processing","requestIds":["$id"]}}""")
            else json("""{"code":0,"data":{"status":"completed","requestIds":["$id"],"replyMessageId":"proc-reply-1"}}""")
        }
        env.gateway.syncHistoryHandler = {
            env.store.saveBotMessage("proc-reply-1_0", sessionId, "后台收敛成功", timestamp = env.clock.currentTimeMillis())
            HistorySyncResult(success = true)
        }

        env.dispatch(
            """{"type":"bot.error","requestId":"req-proc-1","payload":{"errorCode":"MODEL_BUSY","message":"仍在处理","retryable":true,"recoveryAction":"poll_status","timestamp":1700000001000}}"""
        )
        runCurrent()

        assertEquals(MessageStatus.AWAITING_REPLY, env.store.getMessage("req-proc-1")?.status)
        assertNull(env.coordinator.sessionState.value.error)
        assertTrue(env.gateway.errorNotifications.isEmpty())

        advanceTimeBy(ChatRequestReconciler.RECONCILE_INTERVAL_MS)
        runCurrent()
        assertEquals(MessageStatus.AWAITING_REPLY, env.store.getMessage("req-proc-1")?.status)
        assertNull(env.coordinator.sessionState.value.error)

        advanceTimeBy(ChatRequestReconciler.RECONCILE_INTERVAL_MS)
        runCurrent()
        assertEquals(MessageStatus.COMPLETED, env.store.getMessage("req-proc-1")?.status)
        assertNull(env.coordinator.sessionState.value.error)
        assertTrue(env.gateway.errorNotifications.isEmpty())

        env.coordinator.submitMessage(prepare = { OutgoingPayload("终态失败测试", emptyList()) to null })
        runCurrent()
        env.dispatch(
            """{"type":"bot.error","requestId":"req-term-1","payload":{"errorCode":"INVALID_INPUT","message":"输入非法","retryable":false,"recoveryAction":"edit_input","timestamp":1700000002000}}"""
        )
        runCurrent()

        assertEquals(MessageStatus.ERROR, env.store.getMessage("req-term-1")?.status)
        assertEquals("INVALID_INPUT: 输入非法", env.coordinator.sessionState.value.error)
        assertEquals("INVALID_INPUT: 输入非法", env.projectedStates.last().error)
        assertEquals(listOf("INVALID_INPUT" to "输入非法"), env.gateway.errorNotifications)

        env.coordinator.clear()
    }

    @Test
    fun immediateBackToBackSubmitDuringFrameSendIsNotDropped() = runTest(StandardTestDispatcher()) {
        val env = createEnv(ids = listOf("req-first", "req-second"))
        var triggeredSecond = false
        env.gateway.onFrameSent = {
            if (!triggeredSecond) {
                triggeredSecond = true
                assertNotNull(env.coordinator.submitMessage(prepare = { OutgoingPayload("紧接第二条", emptyList()) to null }))
            }
        }
        env.coordinator.submitMessage(prepare = { OutgoingPayload("第一条", emptyList()) to null })
        runCurrent()

        assertEquals(listOf("req-first", "req-second"), env.gateway.sentFrames.map { json(it)["requestId"].asString })
        assertEquals(1, env.store.setStatusCalls["req-first"])
        env.coordinator.clear()
    }

    private fun json(raw: String): JsonObject = JsonParser.parseString(raw).asJsonObject

    private fun http404(): HttpException = HttpException(
        Response.error<Any>(404, """{"code":40401}""".toResponseBody("application/json".toMediaType()))
    )

    private fun TestScope.createEnv(ids: List<String>): TestEnv {
        val store = FakeChatMessageStore()
        val gateway = FakeChatSessionGateway()
        val outboundQueue = OutboundMessageQueue()
        val clock = TestClock(testScheduler)
        val projectedStates = mutableListOf<ChatSessionState>()
        val queue = ArrayDeque(ids)
        val coordinator = ChatSessionCoordinator(
            backgroundScope, sessionId, store, gateway, outboundQueue, clock, gson,
            onStateChanged = { projectedStates += it },
            idGenerator = { queue.removeFirst() }
        )
        val dispatcher = ChatWebSocketFrameDispatcher(
            gson = gson,
            sink = object : ChatWebSocketFrameDispatcher.Sink {
                override suspend fun onReply(message: IncomingMessage.Reply) = coordinator.handleReply(message)
                override suspend fun onReplyStream(message: IncomingMessage.ReplyStream) = coordinator.handleReplyStream(message)
                override suspend fun onBotError(message: IncomingMessage.BotError) = coordinator.handleBotError(message)
                override suspend fun onMemoryFactCreated(message: IncomingMessage.MemoryFactCreated) = Unit
                override suspend fun onUserEcho(message: IncomingMessage.UserEcho) = coordinator.handleUserEcho(message)
                override fun onTyping(message: IncomingMessage.Typing) = coordinator.handleTyping(message)
                override fun onPointsChanged(message: IncomingMessage.PointsChanged) = Unit
                override fun onLevelChanged(message: IncomingMessage.LevelChanged) = Unit
                override fun onStreakWarning(message: IncomingMessage.StreakWarning) = Unit
                override fun onMakeupCardChanged(message: IncomingMessage.MakeupCardChanged) = Unit
                override suspend fun onAuthExpired() = Unit
            }
        )
        return TestEnv(coordinator, dispatcher, store, gateway, outboundQueue, clock, projectedStates)
    }

    private class TestEnv(
        val coordinator: ChatSessionCoordinator,
        private val dispatcher: ChatWebSocketFrameDispatcher,
        val store: FakeChatMessageStore,
        val gateway: FakeChatSessionGateway,
        val outboundQueue: OutboundMessageQueue,
        val clock: TestClock,
        val projectedStates: MutableList<ChatSessionState>
    ) {
        suspend fun dispatch(rawJson: String) = dispatcher.dispatch(rawJson)
    }

    private class TestClock(private val scheduler: TestCoroutineScheduler) : ChatClock {
        override fun elapsedRealtimeMs(): Long = scheduler.currentTime
        override fun currentTimeMillis(): Long = 1_700_000_000_000L + scheduler.currentTime
    }

    private class FakeChatMessageStore : ChatMessageStore {
        private val messages = LinkedHashMap<String, ChatMessageEntity>()
        private val attachments = LinkedHashMap<String, MutableList<ChatAttachmentEntity>>()
        private val historyStatesMap = LinkedHashMap<String, String>()
        private val deletedIds = HashSet<String>()
        var saveBotMessageCalls = 0
        val setStatusCalls = LinkedHashMap<String, Int>()

        override suspend fun historyState(key: String): String? = historyStatesMap[key]
        override suspend fun putHistoryState(key: String, value: String) { historyStatesMap[key] = value }
        override suspend fun historyStates(prefix: String): List<Pair<String, String>> =
            historyStatesMap.entries.filter { it.key.startsWith(prefix) }.map { it.key to it.value }
        override suspend fun deleteHistoryState(key: String) { historyStatesMap.remove(key) }
        override suspend fun <T> historyTransaction(block: suspend () -> T): T = block()
        override suspend fun isLocallyDeleted(scope: String, messageId: String): Boolean = "$scope|$messageId" in deletedIds
        override suspend fun ifVisible(scope: String?, messageId: String, block: suspend () -> Unit): Boolean {
            if (scope != null && isLocallyDeleted(scope, messageId)) return false
            block()
            return true
        }
        override suspend fun getMessage(messageId: String): ChatMessageEntity? = messages[messageId]
        override suspend fun getMessages(sessionId: String, limit: Int): List<ChatMessageEntity> =
            messages.values.filter { it.sessionId == sessionId }.take(limit)

        override suspend fun saveUserMessage(
            messageId: String, sessionId: String, content: String, contentType: String,
            modelProvider: String, timestamp: Long
        ): ChatMessageEntity = ChatMessageEntity(
            messageId = messageId, sessionId = sessionId, role = MessageRole.USER, messageType = "text",
            contentType = contentType, modelProvider = modelProvider, content = content,
            status = MessageStatus.CONFIRMING, timestamp = timestamp
        ).also { messages[messageId] = it }

        override suspend fun setUserRequestStatus(messageId: String, status: String, errorCode: String?): Boolean {
            setStatusCalls[messageId] = (setStatusCalls[messageId] ?: 0) + 1
            val current = messages[messageId] ?: return false
            if (current.role != MessageRole.USER || current.status == MessageStatus.COMPLETED) return false
            if (current.status == MessageStatus.SYNCING_REPLY && status != MessageStatus.COMPLETED) return false
            if (current.status in setOf(MessageStatus.AWAITING_REPLY, MessageStatus.REFUND_PENDING) &&
                status in setOf(MessageStatus.NOT_ACCEPTED, MessageStatus.CONFIRM_ON_RECONNECT, MessageStatus.CONFIRMING)
            ) return false
            messages[messageId] = current.copy(status = status, errorCode = errorCode)
            return true
        }

        override suspend fun saveBotMessage(
            messageId: String, sessionId: String, content: String, isStreaming: Boolean,
            contentType: String, modelProvider: String, timestamp: Long
        ): ChatMessageEntity {
            saveBotMessageCalls++
            return ChatMessageEntity(
                messageId = messageId, sessionId = sessionId, role = MessageRole.BOT, messageType = "text",
                contentType = contentType, modelProvider = modelProvider, content = content,
                status = if (isStreaming) MessageStatus.STREAMING else MessageStatus.COMPLETED, timestamp = timestamp
            ).also { messages[messageId] = it }
        }

        override suspend fun saveExternalMessage(
            messageId: String, sessionId: String, role: String, content: String, timestamp: Long,
            contentType: String, modelProvider: String, authoritative: Boolean
        ): SyncOutcome {
            val existing = messages[messageId]
            messages[messageId] = existing?.copy(content = content, contentType = contentType) ?: ChatMessageEntity(
                messageId = messageId, sessionId = sessionId, role = role, messageType = "text", contentType = contentType,
                modelProvider = modelProvider, content = content, status = MessageStatus.COMPLETED, timestamp = timestamp
            )
            return enumValues<SyncOutcome>().first()
        }

        override suspend fun appendStreamingContent(messageId: String, delta: String) {
            messages[messageId]?.let { messages[messageId] = it.copy(content = it.content + delta) }
        }
        override suspend fun deleteMessage(messageId: String) { messages.remove(messageId) }
        override suspend fun deleteLocally(scope: String?, messageId: String, requestId: String) {
            if (scope != null) {
                deletedIds += "$scope|$messageId"
                historyStatesMap.remove("$scope:pending_request:$requestId")
            }
            messages.remove(messageId)
            attachments.remove(messageId)
        }
        override suspend fun normalizeStreamingMessages(sessionId: String) {
            messages.replaceAll { _, e ->
                if (e.sessionId == sessionId && e.status == MessageStatus.STREAMING) e.copy(status = MessageStatus.COMPLETED) else e
            }
        }
        override suspend fun clearSession(sessionId: String) { messages.entries.removeIf { it.value.sessionId == sessionId } }
        override suspend fun saveMessageAttachments(items: List<ChatAttachmentEntity>) {
            items.forEach { attachments.getOrPut(it.messageId) { mutableListOf() }.add(it) }
        }
        override suspend fun getAttachmentsByMessageId(messageId: String): List<ChatAttachmentEntity> =
            attachments[messageId].orEmpty()
    }

    private class FakeChatSessionGateway : ChatSessionGateway {
        var scope: String? = "https://example.test|user-1"
        var wsReady: Boolean = true
        var wsSendResult: Boolean = true
        val sentFrames = mutableListOf<String>()
        val statusRequests = mutableListOf<String>()
        val errorNotifications = mutableListOf<Pair<String, String>>()
        var balanceApplied: Int? = null
        var onFrameSent: ((String) -> Unit)? = null
        var requestStatusHandler: suspend (String) -> JsonObject = { error("unexpected requestStatus: $it") }
        var interactionHandler: suspend (InteractionSendRequest) -> ApiEnvelope<InteractionSendData> =
            { error("unexpected sendInteraction: $it") }
        var syncHistoryHandler: suspend (Boolean) -> HistorySyncResult = { HistorySyncResult(success = true) }

        override fun historyScope(): String? = scope
        override suspend fun requestStatus(requestId: String): JsonObject {
            statusRequests += requestId
            return requestStatusHandler(requestId)
        }
        override suspend fun sendInteraction(request: InteractionSendRequest) = interactionHandler(request)
        override suspend fun applyBalance(balance: Int) { balanceApplied = balance }
        override fun syncBalanceFromServer() = Unit
        override suspend fun syncHistory(force: Boolean) = syncHistoryHandler(force)
        override fun requestHistorySync(force: Boolean) = Unit
        override fun requestMemoryFactsSync() = Unit
        override fun advanceHistoryCursor(timestamp: Long) = Unit
        override suspend fun addErrorNotification(code: String, message: String, timestamp: Long) {
            errorNotifications += code to message
        }
        override suspend fun enqueueHistoryImages(requestId: String, messageId: String, imageCount: Int) = Unit
        override fun launchRetryPendingHistoryImages(messageId: String, scope: String?) = Unit
        override fun scheduleReminder(requestId: String, target: String, text: String) = Unit
        override fun isWebSocketReady(): Boolean = wsReady
        override fun sendWebSocketFrame(rawJson: String): Boolean {
            if (!wsSendResult) return false
            sentFrames += rawJson
            onFrameSent?.invoke(rawJson)
            return true
        }
        override fun logError(tag: String, message: String, throwable: Throwable) = Unit
    }
}
