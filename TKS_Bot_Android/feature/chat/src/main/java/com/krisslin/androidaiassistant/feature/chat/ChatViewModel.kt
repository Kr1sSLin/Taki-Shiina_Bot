package com.krisslin.androidaiassistant.feature.chat

import android.content.Context
import android.net.Uri
import android.os.SystemClock
import androidx.lifecycle.ViewModel
import androidx.lifecycle.viewModelScope
import com.google.gson.Gson
import com.google.gson.JsonObject
import com.google.gson.JsonParser
import com.krisslin.androidaiassistant.core.database.entity.ChatMessageEntity
import com.krisslin.androidaiassistant.core.database.entity.UserFactEntity
import com.krisslin.androidaiassistant.core.database.repository.BotNotificationRepository
import com.krisslin.androidaiassistant.core.database.repository.ChatRepository
import com.krisslin.androidaiassistant.core.database.repository.ContentType
import com.krisslin.androidaiassistant.core.database.repository.MessageRole
import com.krisslin.androidaiassistant.core.database.repository.MessageStatus
import com.krisslin.androidaiassistant.core.database.repository.UserFactRepository
import com.krisslin.androidaiassistant.core.database.repository.ModelProvider
import com.krisslin.androidaiassistant.core.database.repository.UserProgressRepository
import com.krisslin.androidaiassistant.core.network.api.ChatApi
import com.krisslin.androidaiassistant.core.network.api.GamificationApi
import com.krisslin.androidaiassistant.core.network.api.InteractionSendRequest
import com.krisslin.androidaiassistant.core.network.api.InteractionSendData
import com.krisslin.androidaiassistant.core.network.api.MemoryPermissionSync
import com.krisslin.androidaiassistant.core.network.auth.AuthRepository
import com.krisslin.androidaiassistant.core.network.auth.TokenState
import com.krisslin.androidaiassistant.core.network.ws.BotErrorPayload
import com.krisslin.androidaiassistant.core.network.ws.BotWebSocketClient
import com.krisslin.androidaiassistant.core.network.ws.ChatImagePayload
import com.krisslin.androidaiassistant.core.network.ws.ChatMessagePayload
import com.krisslin.androidaiassistant.core.network.ws.ChatMessageRequest
import com.krisslin.androidaiassistant.core.network.ws.IncomingMessage
import com.krisslin.androidaiassistant.core.network.ws.WebSocketEvent
import com.krisslin.androidaiassistant.core.push.ReminderScheduler
import dagger.hilt.android.lifecycle.HiltViewModel
import dagger.hilt.android.qualifiers.ApplicationContext
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineStart
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.SharedFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asSharedFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch
import kotlinx.coroutines.job
import kotlinx.coroutines.withTimeoutOrNull
import retrofit2.HttpException
import java.util.UUID
import java.util.concurrent.ConcurrentHashMap
import javax.inject.Inject


@HiltViewModel
class ChatViewModel @Inject constructor(
    @ApplicationContext private val context: Context,
    private val chatApi: ChatApi,
    private val gamificationApi: GamificationApi,
    private val chatRepository: ChatRepository,
    private val userFactRepository: UserFactRepository,
    private val botNotificationRepository: BotNotificationRepository,
    private val userProgressRepository: UserProgressRepository,
    private val authRepository: AuthRepository,
    private val memoryPermissionSync: MemoryPermissionSync,
    private val botWebSocketClient: BotWebSocketClient,
    private val reminderScheduler: ReminderScheduler,
    private val gson: Gson
) : ViewModel() {

    private val _uiState = MutableStateFlow(ChatUiState())
    val uiState: StateFlow<ChatUiState> = _uiState.asStateFlow()

    private val _sideEffects = MutableSharedFlow<ChatSideEffect>()
    val sideEffects: SharedFlow<ChatSideEffect> = _sideEffects.asSharedFlow()

    private val frameDispatcher = ChatWebSocketFrameDispatcher(
        gson = gson,
        sink = object : ChatWebSocketFrameDispatcher.Sink {
            override suspend fun onReply(message: IncomingMessage.Reply) = handleReply(message)
            override suspend fun onReplyStream(message: IncomingMessage.ReplyStream) = handleReplyStream(message)
            override suspend fun onBotError(message: IncomingMessage.BotError) = handleBotError(message)
            override suspend fun onMemoryFactCreated(message: IncomingMessage.MemoryFactCreated) = handleMemoryFactCreated(message)
            override suspend fun onUserEcho(message: IncomingMessage.UserEcho) = handleUserEcho(message)
            override fun onTyping(message: IncomingMessage.Typing) = handleTyping(message)
            override fun onPointsChanged(message: IncomingMessage.PointsChanged) = handlePointsChanged(message)
            override fun onLevelChanged(message: IncomingMessage.LevelChanged) = handleLevelChanged(message)
            override fun onStreakWarning(message: IncomingMessage.StreakWarning) = handleStreakWarning(message)
            override fun onMakeupCardChanged(message: IncomingMessage.MakeupCardChanged) = handleMakeupCardChanged(message)
            override suspend fun onAuthExpired() = handleAuthExpired()
        }
    )

    // 当前会话 ID
    private val sessionId: String = "default_session"
    private val imageAttachmentManager = ChatImageAttachmentManager(context, chatRepository, sessionId, chatApi)
    private val timelineSynchronizer = ChatTimelineSynchronizer(
        chatApi = chatApi,
        chatRepository = chatRepository,
        userFactRepository = userFactRepository,
        authRepository = authRepository,
        sessionId = sessionId,
        imageAttachmentManager = imageAttachmentManager
    )

    // 流式消息内容缓存: requestId -> 累积内容
    private val streamingContentCache = ConcurrentHashMap<String, StringBuilder>()

    // 流式消息超时任务: requestId -> Job
    private val streamingTimeoutJobs = ConcurrentHashMap<String, Job>()
    private val pendingRequestIds = ConcurrentHashMap.newKeySet<String>()
    private var preparingMessage = false
    private var terminalError: Pair<Set<String>, String>? = null

    // 连接未就绪（token 刷新/重连窗口）时暂存的待发帧：requestId -> 原始 JSON。
    // 就绪后必须用同一 requestId 补发，服务端 accept 幂等去重。
    private val queuedOutbound = ConcurrentHashMap<String, String>()
    // 服务端 404（确认从未收到）后自动同 id 重发，只自动做一次，避免死循环。
    private val autoRetriedRequests = ConcurrentHashMap.newKeySet<String>()

    // “服务端仍在处理”的后台对账任务：requestId -> Job（同一批次共享一个 Job）
    private val reconcileJobs = ConcurrentHashMap<String, Job>()

    // 流式消息处理锁，防止竞态条件
    private val streamingMutex = Mutex()

    // 追踪已收到首帧的 requestId（用于判断是否切换为 TYPING 状态）
    private val receivedFirstChunk = ConcurrentHashMap.newKeySet<String>()

    // 已由 WS 推送落库的回复 id（互动 HTTP 兜底据此避免重复写入）
    private val deliveredBotMessageIds = DeliveredReplyTracker()

    // 流式消息超时时间（毫秒）
    private val streamingTimeoutMs = 150_000L

    private var manualReconnectPendingFullSync: Boolean = false


    init {
        loadHistoryFromDb()
        observeAuthState()
        observeWebSocketEvents()
        observeLocalProgressCache()
        syncBalanceFromServer()
        // 进入聊天页即主动补拉历史，不再只依赖 Connected 事件（该事件可能先于订阅者发出而丢失）
        syncHistoryFromServer()
        repairOrphanedAttachments()
    }

    /**
     * 观察积分/等级本地缓存（PRD §3.1：后端为唯一数据源，本地仅做展示缓存）。
     * 供聊天页顶部的等级/积分入口与离线展示使用，真正的数据以后端返回与 WS 事件为准。
     */
    private fun observeLocalProgressCache() {
        viewModelScope.launch {
            userProgressRepository.observe().collect { cached ->
                if (cached == null) return@collect
                _uiState.update {
                    it.copy(
                        balance = cached.balance,
                        levelName = cached.levelName,
                        continuousDays = cached.continuousDays
                    )
                }
            }
        }
    }

    /**
     * 数据修复：早期版本 markUserMessageSent 用 INSERT OR REPLACE 更新消息，
     * 触发外键 CASCADE 把已保存的附件行删掉，导致历史图片消息没有附件。
     * 启动时把 files/chat_attachments 下未被引用的文件按时间就近匹配回图片消息。
     */
    private fun repairOrphanedAttachments() {
        viewModelScope.launch { runCatching { imageAttachmentManager.repairOrphans() } }
    }

    /**
     * 从 Room 数据库加载历史消息（消息表与附件表联动，附件保存后立即可见）
     */
    private fun loadHistoryFromDb() {
        viewModelScope.launch {
            // 清理历史遗留的空 bot 消息（后端旧版空回复落库的脏数据）
            runCatching { chatRepository.deleteBlankBotMessages() }
            chatRepository.observeMessagesWithAttachments(sessionId, limit = Int.MAX_VALUE).collect { pairs ->
                val uiMessages = pairs.map { (entity, attachments) ->
                    val remote = attachments.filter { it.attachmentId.startsWith("remote_") }
                    val downloaded = remote.filter { it.uploadState == "downloaded" }
                    val local = attachments.filter { !it.attachmentId.startsWith("remote_") }
                    val visibleAttachments = when {
                        remote.isEmpty() -> local
                        downloaded.size == remote.size -> downloaded
                        local.isNotEmpty() -> local
                        else -> downloaded
                    }
                    entity.toUiModel(
                        visibleAttachments.map { att ->
                            ChatAttachmentUi(
                                id = att.attachmentId,
                                localUri = att.localUri,
                                mimeType = att.mimeType,
                                fileSize = att.fileSize,
                                width = att.width,
                                height = att.height
                            )
                        }
                    )
                }
                _uiState.update { it.copy(messages = uiMessages) }
            }
        }
    }

    /** Normalizes stale persisted streaming rows on initial entry/resume, never during an active reply. */
    fun onResume() {
        normalizeHistoryOnResume()
        recoverPendingRequests()
    }

    private fun normalizeHistoryOnResume() {
        viewModelScope.launch {
            streamingMutex.withLock {
                if (!HistoryResumeNormalizationPolicy.shouldNormalize(
                        hasPendingRequests = pendingRequestIds.isNotEmpty(),
                        hasStreamingContent = streamingContentCache.isNotEmpty()
                    )
                ) {
                    return@withLock
                }
                chatRepository.normalizeStreamingMessages(sessionId)
            }
        }
    }

    /**
     * 观察认证状态变化
     */
    private fun observeAuthState() {
        viewModelScope.launch {
            authRepository.tokenState.collect { state ->
                when (state) {
                    is TokenState.Unauthenticated -> {
                        _sideEffects.emit(ChatSideEffect.NavigateToLogin)
                    }
                    is TokenState.Authenticated -> {
                        recoverPendingRequests()
                    }
                }
            }
        }
    }

    /**
     * 观察 WebSocket 事件
     */
    private fun observeWebSocketEvents() {
        viewModelScope.launch {
            botWebSocketClient.events.collect { event ->
                when (event) {
                    is WebSocketEvent.Connected -> {
                        _uiState.update { it.copy(connectionStatus = ConnectionStatus.CONNECTED, error = null) }
                        syncBalanceFromServer()
                        syncHistoryFromServer(force = manualReconnectPendingFullSync)
                        recoverPendingRequests()
                        if (manualReconnectPendingFullSync) {
                            manualReconnectPendingFullSync = false
                        }
                        syncMemoryFactsFromServer()
                        viewModelScope.launch {
                            memoryPermissionSync.flush()
                            timelineSynchronizer.syncMemoryFacts()
                        }
                        flushQueuedOutbound()
                    }
                    is WebSocketEvent.Ready -> {
                        // 服务端已认证当前连接：补发 token 刷新/重连窗口里暂存的消息。
                        flushQueuedOutbound()
                    }
                    is WebSocketEvent.Disconnected -> {
                        _uiState.update { it.copy(connectionStatus = ConnectionStatus.DISCONNECTED) }
                        handleConnectionLost()
                    }
                    is WebSocketEvent.Message -> {
                        handleIncomingMessage(event.text)
                    }
                    is WebSocketEvent.Failure -> {
                        _uiState.update { 
                            it.copy(
                                connectionStatus = ConnectionStatus.DISCONNECTED,
                                error = "连接失败: ${event.throwable.message}"
                            ) 
                        }
                        handleConnectionLost()
                    }
                }
            }
        }
    }

    /**
     * 处理接收到的 WebSocket 消息
     */
    private fun handleIncomingMessage(raw: String) {
        viewModelScope.launch { frameDispatcher.dispatch(raw) }
    }

    /**
     * 处理 Bot 输入状态（可选 stage: "vision" / "generating"）
     */
    private fun handleTyping(message: IncomingMessage.Typing) {
        _uiState.update {
            it.copy(
                botActivity = BotActivityStatus.TYPING,
                botStage = message.payload.stage
            )
        }
    }

    // ==================== 互动礼物 · 积分 · 等级（PRD 4.1 / 4.4 / 4.5） ====================

    /**
     * 发送互动物品（PRD FR-2 / FR-3 / 6.3）。
     *
     * 客户端只做菜单置灰级别的本地校验，最终以后端返回为准；
     * `requestId` 同时作为服务端幂等键（FR-13），重复点击不会重复扣分。
     * 回复优先由 WS 推送展示，此处仅在 WS 断线时用 HTTP 响应兜底落库。
     */
    fun sendInteraction(itemId: String) {
        val input = _uiState.value.input
        val note = input.trim()
        if (chatInputTooLong(note)) {
            _uiState.update { it.copy(error = "文字最多 8000 个 Unicode 字符、32 KiB，请编辑后发送") }
            return
        }
        val id = UUID.randomUUID().toString()
        sendGift(PendingRequest(id, "interaction_user_$id", itemId, note), input)
    }

    private fun sendGift(request: PendingRequest, input: String? = null) {
        val scope = authRepository.chatHistoryScope() ?: return
        val prefix = "$scope:pending_request:"
        val id = request.requestId
        if (!pendingRequestIds.add(id)) return
        val itemId = requireNotNull(request.itemId)
        val note = request.note.orEmpty()
        viewModelScope.launch {
            _uiState.update { it.copy(botActivity = BotActivityStatus.SENDING, error = null) }
            val saved = chatRepository.historyTransaction {
                val existing = chatRepository.getMessage(request.messageId)
                if (existing == null) {
                    if (chatRepository.isLocallyDeleted(scope, request.messageId)) return@historyTransaction false
                    val caption = if (note.isBlank()) "礼物" else "礼物 · $note"
                    chatRepository.saveUserMessage(request.messageId, sessionId, caption, ContentType.INTERACTION)
                } else if (existing.status != MessageStatus.NOT_ACCEPTED) return@historyTransaction false
                chatRepository.putHistoryState(prefix + id, gson.toJson(request))
                chatRepository.setUserRequestStatus(request.messageId, MessageStatus.CONFIRMING)
            }
            if (!saved || prefix != requestPrefix()) {
                pendingRequestIds.remove(id)
                resetBotActivity()
                return@launch
            }

            val envelope = try {
                gamificationApi.interactionSend(
                    request = InteractionSendRequest(itemId, id, note.ifBlank { null })
                )
            } catch (error: CancellationException) {
                throw error
            } catch (_: Exception) {
                null
            }
            if (prefix != requestPrefix()) return@launch
            val data = envelope?.data
            if (envelope?.code == 0 && data?.success == true) {
                if (input != null && _uiState.value.input == input) _uiState.update { it.copy(input = "") }
                userProgressRepository.applyBalance(data.balance)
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
                    BotErrorPayload(code, message, requestIds = ids, timestamp = System.currentTimeMillis(),
                        recoveryAction = data?.recoveryAction, refundStatus = data?.refundStatus,
                        failureCategory = data?.failureCategory),
                    ids
                )
            } else {
                chatRepository.setUserRequestStatus(request.messageId, MessageStatus.CONFIRM_ON_RECONNECT)
                handleProcessingBotError(listOf(id))
            }
            pendingRequestIds.remove(id)
            resetBotActivity()
        }
    }


    /** 关闭升级/等级恢复庆祝弹窗。 */
    fun dismissLevelCelebration() {
        _uiState.update { it.copy(levelCelebration = null) }
    }

    private fun resetBotActivity() {
        _uiState.update {
            it.copy(
                botActivity = if (pendingRequestIds.isEmpty()) BotActivityStatus.IDLE else BotActivityStatus.SENDING,
                botStage = null
            )
        }
    }

    private suspend fun persistInteractionLocally(request: PendingRequest, data: InteractionSendData) {
        val label = listOfNotNull(data.item?.icon, data.item?.name).filter { it.isNotBlank() }.joinToString(" ")
        if (label.isNotBlank()) {
            val note = request.note.orEmpty()
            val content = if (note.isBlank()) label else "$label · $note"
            val timestamp = chatRepository.getMessage(request.messageId)?.timestamp ?: System.currentTimeMillis()
            chatRepository.ifVisible(authRepository.chatHistoryScope(), request.messageId) {
                chatRepository.saveExternalMessage(request.messageId, sessionId, MessageRole.USER, content, timestamp,
                    ContentType.INTERACTION, authoritative = true)
            }
        }
        val reply = data.reply
        val messageId = data.messageId
        val ids = (data.requestIds.orEmpty() + data.mergedRequestIds.orEmpty() + request.requestId).distinct()
        if (!reply.isNullOrBlank() && !messageId.isNullOrBlank()) {
            streamingMutex.withLock {
                if (!deliveredBotMessageIds.contains(messageId)) saveBotReply(messageId, reply)
                finishRequests(ids, balanceAlreadyApplied = true)
            }
        } else {
            chatRepository.setUserRequestStatus(request.messageId, MessageStatus.SYNCING_REPLY)
            handleProcessingBotError(ids)
        }
    }


    private fun syncBalanceFromServer() {
        viewModelScope.launch {
            runCatching {
                val envelope = gamificationApi.pointsOverview()
                if (envelope.code == 0) {
                    envelope.data?.let { userProgressRepository.applyBalance(it.balance) }
                }
            }
        }
    }

    /** 积分变动（PRD FR-11）：以后端为准刷新本地缓存。 */
    private fun handlePointsChanged(message: IncomingMessage.PointsChanged) {
        val payload = message.payload
        val balance = payload.balance ?: payload.balanceAfter
        viewModelScope.launch {
            runCatching { userProgressRepository.applyBalance(balance) }
        }
    }

    /**
     * 等级变化（PRD FR-16 / EDGE-11）。
     * 首次达成为“升级庆祝”，补签回溯挽回为“等级已恢复”，两者文案区分。
     */
    private fun handleLevelChanged(message: IncomingMessage.LevelChanged) {
        val payload = message.payload
        viewModelScope.launch {
            runCatching {
                userProgressRepository.applyLevel(
                    levelCode = payload.levelCode,
                    levelName = payload.levelName,
                    continuousDays = payload.continuousDays,
                    nextLevelName = payload.nextLevelName,
                    nextLevelThresholdDays = payload.nextLevelThresholdDays,
                    daysToNextLevel = payload.daysToNextLevel,
                    highestLevelCode = payload.highestLevelCode,
                    gapDays = payload.gapDays,
                    breakDeadlineDate = payload.breakDeadlineDate
                )
            }
        }
        when (payload.changeType) {
            "UPGRADE", "RESTORE" -> _uiState.update {
                it.copy(
                    levelCelebration = LevelCelebrationUi(
                        changeType = payload.changeType ?: "UPGRADE",
                        levelName = payload.levelName,
                        continuousDays = payload.continuousDays,
                        nextLevelName = payload.nextLevelName,
                        daysToNextLevel = payload.daysToNextLevel
                    )
                )
            }
            "RESET" -> _sideEffects.tryEmit(
                ChatSideEffect.ShowToast("连续陪伴中断，等级已重置；积分不受影响，可用补签卡挽回")
            )
            else -> Unit
        }
    }

    /** 断签提前提醒（PRD FR-18）：应用内提示，本地通知由 WebSocketService 负责。 */
    private fun handleStreakWarning(message: IncomingMessage.StreakWarning) {
        val payload = message.payload
        _sideEffects.tryEmit(
            ChatSideEffect.ShowToast(
                "已经 ${payload.gapDays} 天没和立希聊天了，${payload.remainingDays} 天后等级会归零"
            )
        )
    }

    /** 补签卡库存变动（PRD FR-19 / FR-21）。 */
    private fun handleMakeupCardChanged(message: IncomingMessage.MakeupCardChanged) {
        val payload = message.payload
        viewModelScope.launch {
            runCatching { userProgressRepository.applyMakeupCardCount(payload.available) }
            if (payload.reason == "MONTHLY_GRANT") {
                _sideEffects.tryEmit(
                    ChatSideEffect.ShowToast("本月补签卡已到账，当前可用 ${payload.available}/${payload.maxAvailable} 张")
                )
            }
        }
    }

    /**
     * 处理完整回复（非流式）
     */
    private suspend fun handleReply(message: IncomingMessage.Reply) {
        val requestId = message.requestId ?: return
        val payload = message.payload

        // 收到回复，切换为 TYPING 状态
        _uiState.update { it.copy(botActivity = BotActivityStatus.TYPING, botStage = null) }

        // 取消超时任务
        streamingTimeoutJobs.remove(requestId)?.cancel()
        streamingContentCache.remove(requestId)

        if (payload.content.isNotBlank()) {
            saveBotReply(payload.messageId, payload.content, timestamp = payload.timestamp)
            finishRequests(listOf(requestId))
        }

        // 回复完成，移除 pendingId 并回到 IDLE
        pendingRequestIds.remove(requestId)
        receivedFirstChunk.remove(requestId)
        _uiState.update {
            it.copy(botActivity = if (pendingRequestIds.isEmpty()) BotActivityStatus.IDLE else BotActivityStatus.SENDING, botStage = null)
        }
        syncMemoryFactsFromServer()
    }

    /**
     * 处理流式回复
     */
    private suspend fun handleReplyStream(message: IncomingMessage.ReplyStream) {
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
                        saveBotReply(id, content, payload.contentType ?: ContentType.TEXT,
                            payload.modelProvider ?: ModelProvider.DEEPSEEK, payload.timestamp ?: System.currentTimeMillis())
                        markBotReplyDelivered(id)
                    }
                    return@runCatching
                }
                val pendingMessageId = "pending_$requestId"
                if (payload.done) {
                    // 流式完成
                    streamingTimeoutJobs.remove(requestId)?.cancel()
                    val cachedContent = streamingContentCache.remove(requestId)?.toString()

                    val relatedIds = payload.requestIds?.takeIf { it.isNotEmpty() } ?: listOf(requestId)

                    val finalContent = payload.finalContent ?: cachedContent ?: ""
                    val finalMessageId = payload.messageId ?: "bot_$requestId"
                    val finalTimestamp = payload.timestamp ?: System.currentTimeMillis()

                    // 删除流式占位消息（如果存在）
                    if (cachedContent != null) {
                        chatRepository.deleteMessage(pendingMessageId)
                    }

                    // 保存分条气泡（空内容不落库）
                    if (finalContent.isNotBlank()) {
                        saveBotReply(
                            messageId = finalMessageId,
                            content = finalContent,
                            contentType = payload.contentType ?: ContentType.TEXT,
                            modelProvider = payload.modelProvider ?: ModelProvider.DEEPSEEK,
                            timestamp = finalTimestamp
                        )
                        markBotReplyDelivered(finalMessageId)
                        finishRequests(relatedIds)
                    }

                    payload.timerInstruction?.let { timer ->
                        val scheduleKey = relatedIds.joinToString("_")
                        reminderScheduler.schedule(
                            requestId = scheduleKey.ifBlank { requestId },
                            target = timer.target,
                            text = timer.text
                        )
                    }

                    // 流式完成，回到 IDLE 或保持 SENDING（如有其他待处理消息）
                    _uiState.update {
                        it.copy(botActivity = if (pendingRequestIds.isEmpty()) BotActivityStatus.IDLE else BotActivityStatus.SENDING, botStage = null)
                    }
                    syncMemoryFactsFromServer()
                } else {
                    val localId = pendingRequest(requestId)?.messageId ?: requestId
                    if (chatRepository.getMessage(localId)?.status in setOf(MessageStatus.COMPLETED, MessageStatus.SYNCING_REPLY)) {
                        return@runCatching
                    }
                    // 流式增量
                    val delta = payload.delta
                    if (delta.isNotEmpty()) {
                        // 首帧到达时切换为 TYPING 状态
                        if (receivedFirstChunk.add(requestId)) {
                            _uiState.update { it.copy(botActivity = BotActivityStatus.TYPING, botStage = null) }
                        }

                        // 确保占位消息存在后再追加
                        if (!streamingContentCache.containsKey(requestId)) {
                            val visible = chatRepository.ifVisible(authRepository.chatHistoryScope(), pendingMessageId) {
                                chatRepository.saveBotMessage(
                                    messageId = pendingMessageId, sessionId = sessionId, content = delta, isStreaming = true,
                                    contentType = payload.contentType ?: ContentType.TEXT,
                                    modelProvider = payload.modelProvider ?: ModelProvider.DEEPSEEK
                                )
                            }
                            if (!visible) return@runCatching
                            streamingContentCache[requestId] = StringBuilder(delta)
                        } else {
                            streamingContentCache[requestId]!!.append(delta)
                            chatRepository.appendStreamingContent(pendingMessageId, delta)
                        }
                        resetStreamingTimeout(requestId)
                    }
                }
            }.onFailure { e ->
                android.util.Log.e("ChatViewModel", "Stream handling error: ${e.message}", e)
            }
        }
    }

    /**
     * 处理 Bot 错误。
     *
     * 服务端在“消息已接受、但仍在处理”时也可能下发 bot.error（retryable=true / poll_status）。
     * 这类错误不能直接表现为失败：保留 pending 状态与超时任务，改为后台查询
     * `chat/requests/{requestId}` 对账；只有确认终态失败才显示错误。
     */
    private suspend fun handleBotError(message: IncomingMessage.BotError) {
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
                    // 没有可对账的请求 id（例如全局错误）：退回终态展示，避免把真实错误静默吞掉。
                    applyTerminalBotError(payload, relatedIds)
                } else {
                    if (payload.recoveryAction == ChatErrorPolicy.ACTION_POLL_STATUS) {
                        relatedIds.forEach { id ->
                            chatRepository.setUserRequestStatus(pendingRequest(id)?.messageId ?: id, MessageStatus.AWAITING_REPLY)
                        }
                    }
                    handleProcessingBotError(relatedIds)
                }
            }
            ChatErrorDisposition.TERMINAL -> applyTerminalBotError(payload, relatedIds)
        }
    }

    private data class PendingRequest(
        val requestId: String,
        val messageId: String,
        val itemId: String? = null,
        val note: String? = null,
        val attachmentIds: List<String>? = null
    )

    private fun requestPrefix() = authRepository.chatHistoryScope()?.let { "$it:pending_request:" }

    private suspend fun pendingRequest(requestId: String, prefix: String? = requestPrefix()): PendingRequest? =
        prefix?.let { chatRepository.historyState(it + requestId) }
            ?.let { gson.fromJson(it, PendingRequest::class.java) }

    private fun recoverPendingRequests() = viewModelScope.launch {
        val prefix = requestPrefix() ?: return@launch
        for (record in chatRepository.historyStates(prefix)) {
            if (prefix != requestPrefix()) break
            val request = gson.fromJson(record.value, PendingRequest::class.java)
            val status = chatRepository.getMessage(request.messageId)?.status
            if (status in MessageStatus.awaitingConfirmation) handleProcessingBotError(listOf(request.requestId))
            else if (status == null || status == MessageStatus.COMPLETED) chatRepository.deleteHistoryState(record.key)
        }
    }

    private fun handleProcessingBotError(relatedIds: List<String>) {
        val prefix = requestPrefix() ?: return
        relatedIds.forEach { streamingTimeoutJobs.remove(it)?.cancel() }
        val active = relatedIds.firstNotNullOfOrNull { reconcileJobs[it]?.takeIf(Job::isActive) }
        if (active != null) {
            relatedIds.forEach { id ->
                reconcileJobs.put(id, active)?.takeUnless { it == active }?.cancel()
            }
            return
        }
        val job = viewModelScope.launch(start = CoroutineStart.LAZY) {
            val id = relatedIds.asReversed().firstOrNull { id ->
                chatRepository.getMessage(pendingRequest(id, prefix)?.messageId ?: id)?.let {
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
        val deadline = SystemClock.elapsedRealtime() + RECONCILE_BUDGET_MS
        var networkFailures = 0
        while (SystemClock.elapsedRealtime() < deadline && prefix == requestPrefix()) {
            val current = pendingRequest(requestId, prefix)
            val messageId = current?.messageId ?: requestId
            val message = chatRepository.getMessage(messageId)
            if (message == null || message.status in setOf(MessageStatus.COMPLETED, MessageStatus.NOT_ACCEPTED)) return
            delay(minOf(RECONCILE_INTERVAL_MS, (deadline - SystemClock.elapsedRealtime()).coerceAtLeast(0)))
            val remaining = deadline - SystemClock.elapsedRealtime()
            if (remaining <= 0) break
            val result = try {
                withTimeoutOrNull(remaining) { chatApi.requestStatus(requestId) } ?: break
            } catch (error: CancellationException) {
                throw error
            } catch (error: HttpException) {
                val envelope = runCatching {
                    JsonParser.parseString(error.response()?.errorBody()?.string()).asJsonObject
                }.getOrNull()
                if (prefix != requestPrefix()) return
                if (ChatErrorPolicy.classifyHttpFailure(error.code(), ChatErrorPolicy.envelopeCode(envelope)) == HttpFailureDisposition.NOT_FOUND &&
                    message.status !in setOf(MessageStatus.AWAITING_REPLY, MessageStatus.SYNCING_REPLY, MessageStatus.REFUND_PENDING)
                ) {
                    // 服务端确认「从未收到」：优先用同一 requestId 自动补发一次，
                    // 而不是直接标失败让用户手点重试。
                    if (message.status in setOf(MessageStatus.CONFIRMING, MessageStatus.CONFIRM_ON_RECONNECT) &&
                        autoRetriedRequests.add(requestId) && resendStoredText(requestId)
                    ) {
                        return
                    }
                    if (chatRepository.setUserRequestStatus(messageId, MessageStatus.NOT_ACCEPTED)) {
                        clearReplyPlaceholder(requestId)
                        resetBotActivity()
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
            relatedIds.forEach { id ->
                val other = reconcileJobs.put(id, job)
                if (other != job) other?.cancel()
            }
            when (disposition) {
                RequestStatusDisposition.PROCESSING -> for (id in relatedIds) {
                    chatRepository.setUserRequestStatus(pendingRequest(id, prefix)?.messageId ?: id, MessageStatus.AWAITING_REPLY)
                }
                RequestStatusDisposition.COMPLETED -> {
                    for (id in relatedIds) {
                        chatRepository.setUserRequestStatus(pendingRequest(id, prefix)?.messageId ?: id, MessageStatus.SYNCING_REPLY)
                        clearReplyPlaceholder(id)
                    }
                    val replyId = ChatErrorPolicy.replyMessageId(result)
                    if (replyId == null || !hasStoredReply(replyId)) {
                        val syncBudget = deadline - SystemClock.elapsedRealtime()
                        if (syncBudget > 0) withTimeoutOrNull(syncBudget) { timelineSynchronizer.syncHistory(force = true) }
                    }
                    if (prefix == requestPrefix() && replyId != null && hasStoredReply(replyId)) {
                        finishRequests(relatedIds, prefix, job)
                    }
                    resetBotActivity()
                    return
                }
                RequestStatusDisposition.FAILED -> {
                    if (!applyTerminalBotError(ChatErrorPolicy.failedStatusPayload(result, relatedIds), relatedIds, job)) return
                }
                RequestStatusDisposition.UNKNOWN -> Unit
            }
        }

        if (prefix == requestPrefix()) {
            for (id in reconcileJobs.filterValues { it == job }.keys) {
                val messageId = pendingRequest(id, prefix)?.messageId ?: id
                if (chatRepository.getMessage(messageId)?.status == MessageStatus.CONFIRMING) {
                    chatRepository.setUserRequestStatus(messageId, MessageStatus.CONFIRM_ON_RECONNECT)
                }
                clearReplyPlaceholder(id)
            }
            resetBotActivity()
            syncHistoryFromServer(force = true)
        }
    }

    private suspend fun hasStoredReply(messageId: String): Boolean {
        val scope = authRepository.chatHistoryScope()
        return listOf("${messageId}_0", messageId).any {
            chatRepository.getMessage(it) != null || (scope != null && chatRepository.isLocallyDeleted(scope, it))
        }
    }

    private suspend fun clearReplyPlaceholder(requestId: String) {
        streamingTimeoutJobs.remove(requestId)?.cancel()
        streamingContentCache.remove(requestId)
        receivedFirstChunk.remove(requestId)
        pendingRequestIds.remove(requestId)
        chatRepository.deleteMessage("pending_$requestId")
    }

    private suspend fun applyTerminalBotError(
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
                if (chatRepository.setUserRequestStatus(messageId, MessageStatus.REFUND_PENDING)) {
                    refundPending += requestId
                    clearReplyPlaceholder(requestId)
                }
                continue
            }
            val journalFailure = payload.failureCategory != null ||
                payload.errorCode in setOf("AI_FAILED_REFUNDED", "STORAGE_FAILED_REFUNDED")
            val code = if (journalFailure) {
                ChatErrorPolicy.failureErrorCode(gift, payload.failureCategory, payload.refundStatus)
            } else if (payload.errorCode == "GEMINI_NOT_CONFIGURED") "VISION_UNAVAILABLE" else payload.errorCode
            val message = when {
                journalFailure -> ChatErrorPolicy.failureMessage(gift, payload.refundStatus, payload.failureCategory)
                code == "VISION_UNAVAILABLE" -> "识图暂不可用，请稍后重试"
                else -> payload.message
            }
            val recovery = if (gift || code.startsWith("VISION_")) code else chatRecoveryCode(payload.recoveryAction, code)
            val existing = chatRepository.getMessage(messageId)
            if (existing?.status == MessageStatus.ERROR && existing.errorCode == recovery) continue
            if (!chatRepository.setUserRequestStatus(messageId, MessageStatus.ERROR, recovery)) continue
            if (notice == null || gift) notice = code to message
            if (gift && payload.refundStatus == "refunded") syncBalanceFromServer()
            reconcileJobs.remove(requestId)?.takeUnless { it == currentJob }?.cancel()
            clearReplyPlaceholder(requestId)
        }
        resetBotActivity()
        notice?.let { (code, message) ->
            val banner = "$code: $message"
            terminalError = relatedIds.toSet() to banner
            _uiState.update { it.copy(error = banner) }
            botNotificationRepository.addError(code, message, payload.timestamp)
        }
        if (refundPending.isNotEmpty() && currentJob == null) handleProcessingBotError(refundPending)
        return refundPending.isNotEmpty()
    }

    private suspend fun finishRequests(
        requestIds: Collection<String>,
        prefix: String? = requestPrefix(),
        currentJob: Job? = null,
        balanceAlreadyApplied: Boolean = false
    ) {
        var giftCompleted = false
        for (id in requestIds) {
            val request = pendingRequest(id, prefix)
            val messageId = request?.messageId ?: id
            chatRepository.historyTransaction {
                chatRepository.setUserRequestStatus(messageId, MessageStatus.COMPLETED)
                if (request != null && prefix != null) chatRepository.deleteHistoryState(prefix + id)
            }
            giftCompleted = giftCompleted || request?.itemId != null
            reconcileJobs.remove(id)?.takeUnless { it == currentJob }?.cancel()
            clearReplyPlaceholder(id)
        }
        if (giftCompleted && !balanceAlreadyApplied) syncBalanceFromServer()
        terminalError?.let { (ids, banner) ->
            if (ids.isNotEmpty() && ids.all { it in requestIds }) {
                terminalError = null
                _uiState.update { if (it.error == banner) it.copy(error = null) else it }
            }
        }
    }


    /**
     * 处理多设备回声：本用户从其他设备发出的消息实时落库。
     *
     * 回声本身就是「服务端收到了」的凭证：发送端若已存在同 requestId 的行，
     * saveExternalMessage 会把它从 sending / error 修回 sent（内容与时间戳保留），
     * 不存在则新增。两种情况都幂等。
     */
    private suspend fun handleUserEcho(message: IncomingMessage.UserEcho) {
        val requestId = message.requestId ?: return
        val payload = message.payload
        val messageId = payload.clientMessageId?.takeIf { it.isNotBlank() } ?: requestId
        val content = when {
            payload.content.isNotBlank() -> payload.content
            payload.imageCount > 0 -> "[图片×${payload.imageCount}]"
            else -> return
        }
        val scope = authRepository.chatHistoryScope()
        val visible = chatRepository.ifVisible(scope, messageId) {
            chatRepository.saveExternalMessage(
                messageId = messageId,
                sessionId = sessionId,
                role = MessageRole.USER,
                content = content,
                timestamp = payload.timestamp,
                contentType = HistoryImageRestorePolicy.contentType(content, payload.imageCount),
                modelProvider = if (payload.imageCount > 0) ModelProvider.GEMINI else ModelProvider.DEEPSEEK
            )
            pendingRequest(requestId)?.let {
                chatRepository.setUserRequestStatus(it.messageId, MessageStatus.AWAITING_REPLY)
            }
            if (payload.imageCount > 0) imageAttachmentManager.enqueueHistoryImages(requestId, messageId, payload.imageCount)
        }
        if (visible && payload.imageCount > 0) {
            viewModelScope.launch {
                imageAttachmentManager.retryPendingHistoryImages({ it == messageId }, { scope == authRepository.chatHistoryScope() })
            }
        }
    }

    /**
     * 处理认证过期
     */
    private suspend fun handleAuthExpired() {
        botWebSocketClient.disconnect()

        // 尝试刷新 Token
        val newToken = authRepository.refreshToken()
        if (newToken != null) {
            botWebSocketClient.connect(newToken)
        } else {
            _sideEffects.emit(ChatSideEffect.NavigateToLogin)
        }
    }

    private suspend fun handleConnectionLost() {
        val ids = pendingRequestIds.toList()
        for (id in ids) {
            val messageId = pendingRequest(id)?.messageId ?: id
            if (chatRepository.getMessage(messageId)?.status == MessageStatus.CONFIRMING) {
                chatRepository.setUserRequestStatus(messageId, MessageStatus.CONFIRM_ON_RECONNECT)
            }
            clearReplyPlaceholder(id)
        }
        resetBotActivity()
        recoverPendingRequests()
    }

    private fun resetStreamingTimeout(requestId: String) {
        streamingTimeoutJobs[requestId]?.cancel()
        streamingTimeoutJobs[requestId] = viewModelScope.launch {
            delay(streamingTimeoutMs)
            streamingTimeoutJobs.remove(requestId)
            clearReplyPlaceholder(requestId)
            resetBotActivity()
            handleProcessingBotError(listOf(requestId))
        }
    }


    fun onInputChange(value: String) {
        _uiState.update { it.copy(input = value) }
    }

    fun onPickImages(uris: List<Uri>) {
        if (uris.isEmpty()) return
        val existing = _uiState.value.selectedImages.toMutableList()
        val picked = uris.take(3 - existing.size).mapNotNull { uri ->
            val result = imageAttachmentManager.createUiAttachment(uri)
            result.error?.let { error -> _uiState.update { it.copy(error = error) } }
            result.value
        }
        _uiState.update { it.copy(selectedImages = (existing + picked).take(3)) }
    }

    fun removeSelectedImage(id: String) {
        _uiState.update { it.copy(selectedImages = it.selectedImages.filterNot { image -> image.id == id }) }
    }

    fun clearError() {
        _uiState.update { it.copy(error = null) }
    }

    /**
     * 清空当前会话（仅本地聊天记录，不影响登录态）
     */
    fun clearConversation() {
        viewModelScope.launch {
            streamingTimeoutJobs.values.forEach { it.cancel() }
            streamingTimeoutJobs.clear()
            streamingContentCache.clear()
            pendingRequestIds.clear()
            receivedFirstChunk.clear()
            reconcileJobs.values.forEach { it.cancel() }
            reconcileJobs.clear()

            chatRepository.clearSession(sessionId)
            // 防止清空后立即被历史补拉回灌
            timelineSynchronizer.advanceHistoryCursor(System.currentTimeMillis())

            _uiState.update { it.copy(botActivity = BotActivityStatus.IDLE, botStage = null, error = null, selectedImages = emptyList()) }
            _sideEffects.emit(ChatSideEffect.ShowToast("会话已清空"))
        }
    }

    /**
     * 发送文本消息
     */
    fun sendText() = sendTextWithId()

    private fun sendTextWithId(originalRequestId: String? = null) {
        if (preparingMessage) return
        val currentState = _uiState.value
        val current = currentState.input.trim()
        val selectedImages = currentState.selectedImages
        if (current.isEmpty() && selectedImages.isEmpty()) return
        if (chatInputTooLong(current)) {
            _uiState.update { it.copy(error = "文字最多 8000 个 Unicode 字符、32 KiB，请编辑后发送") }
            return
        }

        val prefix = requestPrefix() ?: return
        val requestId = originalRequestId ?: UUID.randomUUID().toString()
        pendingRequestIds.add(requestId)
        preparingMessage = true
        _uiState.update { it.copy(botActivity = BotActivityStatus.SENDING, error = null) }

        viewModelScope.launch {
            try {
                val preparedResult = imageAttachmentManager.prepare(current, selectedImages)
                val prepared = preparedResult.value
                if (prepared == null) {
                    preparedResult.error?.let { error -> _uiState.update { it.copy(error = error) } }
                    return@launch
                }
                if (prefix != requestPrefix()) return@launch

                val contentType = when {
                    prepared.images.isEmpty() -> ContentType.TEXT
                    prepared.text.isBlank() -> ContentType.IMAGE
                    else -> ContentType.MIXED
                }
                val model = if (prepared.images.isEmpty()) ModelProvider.DEEPSEEK else ModelProvider.GEMINI
                val saved = chatRepository.historyTransaction {
                    val existing = if (originalRequestId != null) chatRepository.getMessage(requestId) else null
                    if (originalRequestId != null && existing?.status != MessageStatus.NOT_ACCEPTED &&
                        existing?.errorCode != "RETRY_SAME_REQUEST"
                    ) return@historyTransaction false
                    chatRepository.saveUserMessage(requestId, sessionId, prepared.text, contentType, model,
                        existing?.timestamp ?: System.currentTimeMillis())
                    chatRepository.saveMessageAttachments(prepared.images.map {
                        com.krisslin.androidaiassistant.core.database.entity.ChatAttachmentEntity(
                            attachmentId = it.ui.id,
                            messageId = requestId,
                            sessionId = sessionId,
                            mimeType = it.ui.mimeType,
                            localUri = it.ui.localUri,
                            fileSize = it.ui.fileSize,
                            width = it.ui.width,
                            height = it.ui.height,
                            uploadState = "local",
                            timestamp = System.currentTimeMillis()
                        )
                    })
                    chatRepository.putHistoryState(prefix + requestId, gson.toJson(PendingRequest(
                        requestId, requestId, attachmentIds = prepared.images.map { it.ui.id }.ifEmpty { null }
                    )))
                    chatRepository.setUserRequestStatus(requestId, MessageStatus.CONFIRMING)
                }
                if (!saved || prefix != requestPrefix()) return@launch
                if (_uiState.value.input == currentState.input && _uiState.value.selectedImages == selectedImages) {
                    _uiState.update { it.copy(input = "", selectedImages = emptyList()) }
                }
                val wsMessage = ChatMessageRequest(
                    requestId = requestId,
                    payload = ChatMessagePayload(
                        messageType = if (prepared.images.isEmpty()) "text" else "image",
                        content = prepared.text.ifBlank { null },
                        images = prepared.images.map { ChatImagePayload(it.ui.mimeType, it.dataBase64, it.ui.localUri) },
                        timestamp = System.currentTimeMillis()
                    )
                )
                val rawFrame = gson.toJson(wsMessage)
                if (botWebSocketClient.isReady() && botWebSocketClient.send(rawFrame)) {
                    resetStreamingTimeout(requestId)
                } else {
                    // 连接尚未通过服务端认证（token 刷新/重连窗口）：先暂存，
                    // Ready 后用同一 requestId 补发。直接写进即将被关闭的连接会丢帧，
                    // 服务端届时查不到该 requestId，客户端只能显示「尚未确认送达」。
                    queuedOutbound[requestId] = rawFrame
                    chatRepository.setUserRequestStatus(requestId, MessageStatus.CONFIRM_ON_RECONNECT)
                    resetStreamingTimeout(requestId)
                }
            } finally {
                preparingMessage = false
                if (!streamingTimeoutJobs.containsKey(requestId)) {
                    pendingRequestIds.remove(requestId)
                    resetBotActivity()
                }
            }
        }
    }

    /**
     * 连接通过服务端认证后，用原始帧补发暂存消息（同一 requestId，服务端幂等去重）。
     */
    private suspend fun flushQueuedOutbound() {
        if (queuedOutbound.isEmpty()) return
        for ((requestId, rawFrame) in queuedOutbound.entries.toList()) {
            if (!botWebSocketClient.isReady() || !botWebSocketClient.send(rawFrame)) return
            queuedOutbound.remove(requestId)
            pendingRequestIds.add(requestId)
            chatRepository.setUserRequestStatus(requestId, MessageStatus.CONFIRMING)
            resetStreamingTimeout(requestId)
        }
    }

    /**
     * 服务端 404（确认从未收到）时，用本地原文 + 同一 requestId 自动补发一次。
     * 只支持纯文字；图片消息保留手动重试（需重新读取本地原图）。
     */
    private suspend fun resendStoredText(requestId: String): Boolean {
        val entity = chatRepository.getMessage(requestId) ?: return false
        if (entity.role != MessageRole.USER || entity.contentType != ContentType.TEXT) return false
        val request = ChatMessageRequest(
            requestId = requestId,
            payload = ChatMessagePayload(
                messageType = "text",
                content = entity.content,
                images = null,
                timestamp = System.currentTimeMillis()
            )
        )
        val rawFrame = gson.toJson(request)
        pendingRequestIds.add(requestId)
        if (!botWebSocketClient.isReady() || !botWebSocketClient.send(rawFrame)) {
            queuedOutbound[requestId] = rawFrame
            chatRepository.setUserRequestStatus(requestId, MessageStatus.CONFIRM_ON_RECONNECT)
            resetStreamingTimeout(requestId)
            return true
        }
        chatRepository.setUserRequestStatus(requestId, MessageStatus.CONFIRMING)
        resetStreamingTimeout(requestId)
        return true
    }


    /**
     * 删除单条消息（仅本地生效，不影响服务器对话记录）
     */
    fun deleteMessage(messageId: String) {
        val scope = authRepository.chatHistoryScope()
        viewModelScope.launch {
            val requestId = messageId.removePrefix("interaction_user_")
            chatRepository.deleteLocally(scope, messageId, requestId)
            streamingTimeoutJobs.remove(requestId)?.cancel()
            streamingContentCache.remove(requestId)
            receivedFirstChunk.remove(requestId)
            if (pendingRequestIds.remove(requestId) && pendingRequestIds.isEmpty()) resetBotActivity()
            reconcileJobs.remove(requestId)?.let { job ->
                val remaining = reconcileJobs.filterValues { it == job }.keys.toList()
                job.cancel()
                if (remaining.isNotEmpty()) handleProcessingBotError(remaining)
            }
        }
    }

    fun retryMessage(messageId: String) {
        viewModelScope.launch {
            val entity = chatRepository.getMessages(sessionId).firstOrNull { it.messageId == messageId || it.messageId == messageId.removePrefix("pending_") }
                ?: return@launch
            if (entity.role != MessageRole.USER) return@launch
            val requestId = entity.messageId.removePrefix("interaction_user_")
            if (entity.status in MessageStatus.awaitingConfirmation || entity.errorCode == "POLL_STATUS") {
                handleProcessingBotError(listOf(requestId))
                return@launch
            }
            if (entity.status !in setOf(MessageStatus.ERROR, MessageStatus.NOT_ACCEPTED)) return@launch
            val pending = pendingRequest(requestId)
            if (entity.status == MessageStatus.NOT_ACCEPTED && pending == null) return@launch
            if (entity.contentType == ContentType.INTERACTION || entity.messageId.startsWith("interaction_user_")) {
                val request = pending ?: return@launch
                if (entity.status == MessageStatus.NOT_ACCEPTED) sendGift(request)
                else {
                    val id = UUID.randomUUID().toString()
                    sendGift(request.copy(requestId = id, messageId = "interaction_user_$id"))
                }
                return@launch
            }
            val stored = chatRepository.getAttachmentsByMessageId(entity.messageId)
            val ordered = pending?.attachmentIds?.let { ids -> ids.mapNotNull { id -> stored.firstOrNull { it.attachmentId == id } } }
                ?: stored
            if (pending?.attachmentIds != null && ordered.size != pending.attachmentIds.size) {
                _uiState.update { it.copy(error = "原图尚未恢复，请同步后再重新发送") }
                syncHistoryFromServer(force = true)
                return@launch
            }
            val attachments = ordered.map {
                ChatAttachmentUi(
                    id = it.attachmentId,
                    localUri = it.localUri,
                    mimeType = it.mimeType,
                    fileSize = it.fileSize,
                    width = it.width,
                    height = it.height
                )
            }
            if (entity.contentType in setOf(ContentType.IMAGE, ContentType.MIXED) && attachments.isEmpty()) {
                _uiState.update { it.copy(error = "原图尚未恢复，请同步后再重新发送") }
                syncHistoryFromServer(force = true)
                return@launch
            }
            val sameRequest = entity.status == MessageStatus.NOT_ACCEPTED || entity.errorCode == "RETRY_SAME_REQUEST"
            val restored = if (sameRequest) attachments else attachments.mapNotNull { attachment ->
                val result = imageAttachmentManager.createUiAttachment(Uri.parse(attachment.localUri))
                result.error?.let { error -> _uiState.update { it.copy(error = error) } }
                result.value
            }
            if (restored.size != attachments.size) return@launch
            _uiState.update { it.copy(input = entity.content, selectedImages = restored) }
            if (entity.errorCode != "EDIT_INPUT" && entity.errorCode !in ChatErrorPolicy.imageInputErrors)
                sendTextWithId(if (sameRequest) entity.messageId else null)
        }
    }

    /**
     * 手动重连
     */
    fun reconnect() {
        if (_uiState.value.connectionStatus != ConnectionStatus.CONNECTING) {
            val token = authRepository.getAccessToken() ?: ""
            manualReconnectPendingFullSync = true
            _uiState.update { it.copy(connectionStatus = ConnectionStatus.CONNECTING) }
            botWebSocketClient.connectForced(token)
        }
    }

    override fun onCleared() {
        super.onCleared()
        streamingTimeoutJobs.values.forEach { it.cancel() }
        streamingTimeoutJobs.clear()
        streamingContentCache.clear()
        pendingRequestIds.clear()
        receivedFirstChunk.clear()
        reconcileJobs.values.forEach { it.cancel() }
        reconcileJobs.clear()
    }


    /**
     * 记录「已由 WS 推送落库」的回复 id：互动走 HTTP 时能据此判断是否还需要兜底写入，
     * 避免 HTTP 兜底用毫秒级新时间戳覆盖 WS 版本（内容相同但会闪一下）。
     */
    private fun markBotReplyDelivered(messageId: String) {
        deliveredBotMessageIds.mark(messageId)
    }

    private suspend fun saveBotReply(
        messageId: String,
        content: String,
        contentType: String = ContentType.TEXT,
        modelProvider: String = ModelProvider.DEEPSEEK,
        timestamp: Long = System.currentTimeMillis()
    ) {
        val scope = authRepository.chatHistoryScope()
        BotReplySegments.create(messageId, content, timestamp).forEach { segment ->
            chatRepository.ifVisible(scope, segment.messageId) {
                chatRepository.saveBotMessage(
                    messageId = segment.messageId, sessionId = sessionId, content = segment.content,
                    contentType = contentType, modelProvider = modelProvider, timestamp = segment.timestamp
                )
            }
        }
    }

    private fun syncHistoryFromServer(force: Boolean = false) {
        viewModelScope.launch {
            val result = timelineSynchronizer.syncHistory(force)
            result.notice?.let { notice -> _uiState.update { it.copy(error = notice) } }
            if (!result.success && force) {
                manualReconnectPendingFullSync = true
            }
        }
    }

    private suspend fun handleMemoryFactCreated(message: IncomingMessage.MemoryFactCreated) {
        timelineSynchronizer.onMemoryFactCreated(message)
    }

    private fun syncMemoryFactsFromServer() {
        viewModelScope.launch { timelineSynchronizer.syncMemoryFacts() }
    }

    private fun ChatMessageEntity.toUiModel(attachments: List<ChatAttachmentUi>) = ChatMessageUi(
        id = messageId,
        role = role,
        content = HistoryImageRestorePolicy.displayContent(content, contentType, attachments.isNotEmpty()),
        contentType = contentType,
        modelProvider = modelProvider,
        attachments = attachments,
        timestamp = timestamp,
        status = status,
        errorCode = errorCode,
        isStreaming = status == MessageStatus.STREAMING
    )

    private companion object {
        /** 对账轮询间隔（毫秒）。 */
        const val RECONCILE_INTERVAL_MS = 2_000L

        /** 对账总预算（毫秒）；持续 PROCESSING 到预算结束会转 POLL_STATUS 非失败提示。 */
        const val RECONCILE_BUDGET_MS = 60_000L

        /** 连续网络失败阈值；超过后转历史同步兜底，避免空转。 */
        const val RECONCILE_MAX_NETWORK_FAILURES = 3
    }
}
