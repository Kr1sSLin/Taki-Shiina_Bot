package com.krisslin.androidaiassistant.feature.chat

import android.net.Uri
import androidx.lifecycle.ViewModel
import androidx.lifecycle.viewModelScope
import com.krisslin.androidaiassistant.core.database.entity.ChatMessageEntity
import com.krisslin.androidaiassistant.core.database.repository.ContentType
import com.krisslin.androidaiassistant.core.database.repository.MessageRole
import com.krisslin.androidaiassistant.core.database.repository.MessageStatus
import com.krisslin.androidaiassistant.core.network.auth.TokenState
import com.krisslin.androidaiassistant.core.network.ws.IncomingMessage
import com.krisslin.androidaiassistant.core.network.ws.WebSocketEvent
import dagger.hilt.android.lifecycle.HiltViewModel
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.SharedFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asSharedFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch
import java.util.UUID
import javax.inject.Inject

@HiltViewModel
class ChatViewModel @Inject constructor(
    private val storage: ChatStorageGateway,
    private val transport: ChatTransportGateway,
    private val platform: ChatPlatformGateway,
    sessionAssembler: ChatSessionAssembler
) : ViewModel() {

    private val _uiState = MutableStateFlow(ChatUiState())
    val uiState: StateFlow<ChatUiState> = _uiState.asStateFlow()

    private val _sideEffects = MutableSharedFlow<ChatSideEffect>()
    val sideEffects: SharedFlow<ChatSideEffect> = _sideEffects.asSharedFlow()

    private val sessionId: String = "default_session"
    private var manualReconnectPendingFullSync: Boolean = false
    private val sessionRuntime = sessionAssembler.assemble(
        scope = viewModelScope,
        sessionId = sessionId,
        storage = storage,
        transport = transport,
        platform = platform,
        callbacks = ChatSessionRuntimeCallbacks(
            onSyncBalance = ::syncBalanceFromServer,
            onRequestHistorySync = ::syncHistoryFromServer,
            onRequestMemoryFactsSync = ::syncMemoryFactsFromServer,
            onSessionStateChanged = { s ->
                _uiState.update { it.copy(botActivity = s.botActivity, botStage = s.botStage, error = s.error) }
            }
        )
    )
    private val imageAttachmentManager = sessionRuntime.imageAttachmentManager
    private val timelineSynchronizer = sessionRuntime.timelineSynchronizer
    private val coordinator = sessionRuntime.coordinator

    private val frameDispatcher = ChatWebSocketFrameDispatcher(
        gson = transport.gson,
        sink = object : ChatWebSocketFrameDispatcher.Sink {
            override suspend fun onReply(message: IncomingMessage.Reply) = coordinator.handleReply(message)
            override suspend fun onReplyStream(message: IncomingMessage.ReplyStream) = coordinator.handleReplyStream(message)
            override suspend fun onBotError(message: IncomingMessage.BotError) = coordinator.handleBotError(message)
            override suspend fun onMemoryFactCreated(message: IncomingMessage.MemoryFactCreated) =
                timelineSynchronizer.onMemoryFactCreated(message)
            override suspend fun onUserEcho(message: IncomingMessage.UserEcho) = coordinator.handleUserEcho(message)
            override fun onTyping(message: IncomingMessage.Typing) = coordinator.handleTyping(message)
            override fun onPointsChanged(message: IncomingMessage.PointsChanged) = handlePointsChanged(message)
            override fun onLevelChanged(message: IncomingMessage.LevelChanged) = handleLevelChanged(message)
            override fun onStreakWarning(message: IncomingMessage.StreakWarning) = handleStreakWarning(message)
            override fun onMakeupCardChanged(message: IncomingMessage.MakeupCardChanged) = handleMakeupCardChanged(message)
            override suspend fun onAuthExpired() = handleAuthExpired()
        }
    )

    init {
        loadHistoryFromDb()
        observeAuthState()
        observeWebSocketEvents()
        observeLocalProgressCache()
        syncBalanceFromServer()
        syncHistoryFromServer()
        repairOrphanedAttachments()
    }

    private fun observeLocalProgressCache() {
        viewModelScope.launch {
            storage.userProgressRepository.observe().collect { cached ->
                if (cached == null) return@collect
                _uiState.update {
                    it.copy(balance = cached.balance, levelName = cached.levelName, continuousDays = cached.continuousDays)
                }
            }
        }
    }

    private fun repairOrphanedAttachments() {
        viewModelScope.launch { runCatching { imageAttachmentManager.repairOrphans() } }
    }

    private fun loadHistoryFromDb() {
        viewModelScope.launch {
            runCatching { storage.chatRepository.deleteBlankBotMessages() }
            storage.chatRepository.observeMessagesWithAttachments(sessionId, limit = Int.MAX_VALUE).collect { pairs ->
                val uiMessages = pairs.map { (entity, attachments) ->
                    val remote = attachments.filter { it.attachmentId.startsWith("remote_") }
                    val downloaded = remote.filter { it.uploadState == "downloaded" }
                    val local = attachments.filter { !it.attachmentId.startsWith("remote_") }
                    val visible = when {
                        remote.isEmpty() -> local
                        downloaded.size == remote.size -> downloaded
                        local.isNotEmpty() -> local
                        else -> downloaded
                    }
                    entity.toUiModel(visible.map { att ->
                        ChatAttachmentUi(att.attachmentId, att.localUri, att.mimeType, att.fileSize, att.width, att.height)
                    })
                }
                _uiState.update { it.copy(messages = uiMessages) }
            }
        }
    }

    /** Normalizes stale persisted streaming rows on initial entry/resume, never during an active reply. */
    fun onResume() = coordinator.onResume()

    private fun observeAuthState() {
        viewModelScope.launch {
            transport.authRepository.tokenState.collect { state ->
                when (state) {
                    is TokenState.Unauthenticated -> _sideEffects.emit(ChatSideEffect.NavigateToLogin)
                    is TokenState.Authenticated -> coordinator.recoverPendingRequests()
                }
            }
        }
    }

    private fun observeWebSocketEvents() {
        viewModelScope.launch {
            transport.botWebSocketClient.events.collect { event ->
                when (event) {
                    is WebSocketEvent.Connected -> {
                        _uiState.update { it.copy(connectionStatus = ConnectionStatus.CONNECTED) }
                        coordinator.clearError()
                        syncBalanceFromServer()
                        syncHistoryFromServer(force = manualReconnectPendingFullSync)
                        coordinator.recoverPendingRequests()
                        if (manualReconnectPendingFullSync) manualReconnectPendingFullSync = false
                        syncMemoryFactsFromServer()
                        viewModelScope.launch {
                            transport.memoryPermissionSync.flush()
                            timelineSynchronizer.syncMemoryFacts()
                        }
                        coordinator.flushQueuedOutbound()
                    }
                    is WebSocketEvent.Ready -> coordinator.flushQueuedOutbound()
                    is WebSocketEvent.Disconnected -> {
                        _uiState.update { it.copy(connectionStatus = ConnectionStatus.DISCONNECTED) }
                        coordinator.handleConnectionLost()
                    }
                    is WebSocketEvent.Message -> {
                        viewModelScope.launch { frameDispatcher.dispatch(event.text) }
                    }
                    is WebSocketEvent.Failure -> {
                        _uiState.update { it.copy(connectionStatus = ConnectionStatus.DISCONNECTED) }
                        coordinator.setError("连接失败: ${event.throwable.message}")
                        coordinator.handleConnectionLost()
                    }
                }
            }
        }
    }

    fun sendInteraction(itemId: String) {
        val input = _uiState.value.input
        val note = input.trim()
        if (chatInputTooLong(note)) {
            coordinator.setError(INPUT_TOO_LONG_ERROR)
            return
        }
        coordinator.sendInteraction(itemId, note) {
            if (_uiState.value.input == input) _uiState.update { it.copy(input = "") }
        }
    }

    fun dismissLevelCelebration() {
        _uiState.update { it.copy(levelCelebration = null) }
    }

    private fun syncBalanceFromServer() {
        viewModelScope.launch {
            runCatching {
                val envelope = transport.gamificationApi.pointsOverview()
                if (envelope.code == 0) envelope.data?.let { storage.userProgressRepository.applyBalance(it.balance) }
            }
        }
    }

    private fun handlePointsChanged(message: IncomingMessage.PointsChanged) {
        val balance = message.payload.balance ?: message.payload.balanceAfter
        viewModelScope.launch { runCatching { storage.userProgressRepository.applyBalance(balance) } }
    }

    private fun handleLevelChanged(message: IncomingMessage.LevelChanged) {
        val p = message.payload
        viewModelScope.launch {
            runCatching {
                storage.userProgressRepository.applyLevel(
                    p.levelCode, p.levelName, p.continuousDays, p.nextLevelName, p.nextLevelThresholdDays,
                    p.daysToNextLevel, p.highestLevelCode, p.gapDays, p.breakDeadlineDate
                )
            }
        }
        when (p.changeType) {
            "UPGRADE", "RESTORE" -> _uiState.update {
                it.copy(
                    levelCelebration = LevelCelebrationUi(
                        p.changeType ?: "UPGRADE", p.levelName, p.continuousDays, p.nextLevelName, p.daysToNextLevel
                    )
                )
            }
            "RESET" -> _sideEffects.tryEmit(
                ChatSideEffect.ShowToast("连续陪伴中断，等级已重置；积分不受影响，可用补签卡挽回")
            )
            else -> Unit
        }
    }

    private fun handleStreakWarning(message: IncomingMessage.StreakWarning) {
        val p = message.payload
        _sideEffects.tryEmit(
            ChatSideEffect.ShowToast("已经 ${p.gapDays} 天没和立希聊天了，${p.remainingDays} 天后等级会归零")
        )
    }

    private fun handleMakeupCardChanged(message: IncomingMessage.MakeupCardChanged) {
        val p = message.payload
        viewModelScope.launch {
            runCatching { storage.userProgressRepository.applyMakeupCardCount(p.available) }
            if (p.reason == "MONTHLY_GRANT") {
                _sideEffects.tryEmit(ChatSideEffect.ShowToast("本月补签卡已到账，当前可用 ${p.available}/${p.maxAvailable} 张"))
            }
        }
    }

    private suspend fun handleAuthExpired() {
        transport.botWebSocketClient.disconnect()
        val newToken = transport.authRepository.refreshToken()
        if (newToken != null) transport.botWebSocketClient.connect(newToken)
        else _sideEffects.emit(ChatSideEffect.NavigateToLogin)
    }

    fun onInputChange(value: String) {
        _uiState.update { it.copy(input = value) }
    }

    fun onPickImages(uris: List<Uri>) {
        if (uris.isEmpty()) return
        val existing = _uiState.value.selectedImages.toMutableList()
        val picked = uris.take(3 - existing.size).mapNotNull { uri ->
            val result = imageAttachmentManager.createUiAttachment(uri)
            result.error?.let { coordinator.setError(it) }
            result.value
        }
        _uiState.update { it.copy(selectedImages = (existing + picked).take(3)) }
    }

    fun removeSelectedImage(id: String) {
        _uiState.update { it.copy(selectedImages = it.selectedImages.filterNot { image -> image.id == id }) }
    }

    fun clearError() = coordinator.clearError()

    fun clearConversation() {
        viewModelScope.launch {
            coordinator.clearConversation()
            _uiState.update { it.copy(selectedImages = emptyList()) }
            _sideEffects.emit(ChatSideEffect.ShowToast("会话已清空"))
        }
    }

    fun sendText() = sendTextWithId()

    private fun sendTextWithId(originalRequestId: String? = null) {
        val currentState = _uiState.value
        val current = currentState.input.trim()
        val selectedImages = currentState.selectedImages
        if (current.isEmpty() && selectedImages.isEmpty()) return
        if (chatInputTooLong(current)) {
            coordinator.setError(INPUT_TOO_LONG_ERROR)
            return
        }
        coordinator.submitMessage(
            originalRequestId = originalRequestId,
            prepare = {
                val res = imageAttachmentManager.prepare(current, selectedImages)
                res.value to res.error
            },
            onPersisted = {
                if (_uiState.value.input == currentState.input && _uiState.value.selectedImages == selectedImages) {
                    _uiState.update { it.copy(input = "", selectedImages = emptyList()) }
                }
            }
        )
    }

    fun deleteMessage(messageId: String) {
        coordinator.deleteMessage(messageId)
    }

    fun retryMessage(messageId: String) {
        viewModelScope.launch {
            val entity = storage.chatRepository.getMessages(sessionId).firstOrNull {
                it.messageId == messageId || it.messageId == messageId.removePrefix("pending_")
            } ?: return@launch
            if (entity.role != MessageRole.USER) return@launch
            val requestId = entity.messageId.removePrefix("interaction_user_")
            if (entity.status in MessageStatus.awaitingConfirmation || entity.errorCode == "POLL_STATUS") {
                coordinator.handleProcessingBotError(listOf(requestId))
                return@launch
            }
            if (entity.status !in setOf(MessageStatus.ERROR, MessageStatus.NOT_ACCEPTED)) return@launch
            val pending = coordinator.pendingRequest(requestId)
            if (entity.status == MessageStatus.NOT_ACCEPTED && pending == null) return@launch
            if (entity.contentType == ContentType.INTERACTION || entity.messageId.startsWith("interaction_user_")) {
                val request = pending ?: return@launch
                if (entity.status == MessageStatus.NOT_ACCEPTED) coordinator.sendGift(request)
                else {
                    val id = UUID.randomUUID().toString()
                    coordinator.sendGift(request.copy(requestId = id, messageId = "interaction_user_$id"))
                }
                return@launch
            }
            val stored = storage.chatRepository.getAttachmentsByMessageId(entity.messageId)
            val ordered = pending?.attachmentIds?.let { ids ->
                ids.mapNotNull { id -> stored.firstOrNull { it.attachmentId == id } }
            } ?: stored
            if (pending?.attachmentIds != null && ordered.size != pending.attachmentIds.size) {
                coordinator.setError("原图尚未恢复，请同步后再重新发送")
                syncHistoryFromServer(force = true)
                return@launch
            }
            val attachments = ordered.map {
                ChatAttachmentUi(it.attachmentId, it.localUri, it.mimeType, it.fileSize, it.width, it.height)
            }
            if (entity.contentType in setOf(ContentType.IMAGE, ContentType.MIXED) && attachments.isEmpty()) {
                coordinator.setError("原图尚未恢复，请同步后再重新发送")
                syncHistoryFromServer(force = true)
                return@launch
            }
            val sameRequest = entity.status == MessageStatus.NOT_ACCEPTED || entity.errorCode == "RETRY_SAME_REQUEST"
            val restored = if (sameRequest) attachments else attachments.mapNotNull { attachment ->
                val result = imageAttachmentManager.createUiAttachment(Uri.parse(attachment.localUri))
                result.error?.let { coordinator.setError(it) }
                result.value
            }
            if (restored.size != attachments.size) return@launch
            _uiState.update { it.copy(input = entity.content, selectedImages = restored) }
            if (entity.errorCode != "EDIT_INPUT" && entity.errorCode !in ChatErrorPolicy.imageInputErrors) {
                sendTextWithId(if (sameRequest) entity.messageId else null)
            }
        }
    }

    fun reconnect() {
        if (_uiState.value.connectionStatus != ConnectionStatus.CONNECTING) {
            val token = transport.authRepository.getAccessToken() ?: ""
            manualReconnectPendingFullSync = true
            _uiState.update { it.copy(connectionStatus = ConnectionStatus.CONNECTING) }
            transport.botWebSocketClient.connectForced(token)
        }
    }

    override fun onCleared() {
        super.onCleared()
        coordinator.clear()
    }

    private fun syncHistoryFromServer(force: Boolean = false) {
        viewModelScope.launch {
            val result = timelineSynchronizer.syncHistory(force)
            result.notice?.let { coordinator.setError(it) }
            if (!result.success && force) manualReconnectPendingFullSync = true
        }
    }

    private fun syncMemoryFactsFromServer() {
        viewModelScope.launch { timelineSynchronizer.syncMemoryFacts() }
    }

    private fun ChatMessageEntity.toUiModel(attachments: List<ChatAttachmentUi>) = ChatMessageUi(
        id = messageId, role = role,
        content = HistoryImageRestorePolicy.displayContent(content, contentType, attachments.isNotEmpty()),
        contentType = contentType, modelProvider = modelProvider, attachments = attachments,
        timestamp = timestamp, status = status, errorCode = errorCode, isStreaming = status == MessageStatus.STREAMING
    )

    private companion object {
        const val INPUT_TOO_LONG_ERROR = "文字最多 8000 个 Unicode 字符、32 KiB，请编辑后发送"
    }
}
