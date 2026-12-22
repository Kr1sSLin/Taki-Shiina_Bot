package com.krisslin.androidaiassistant.feature.chat

import android.content.pm.PackageManager
import android.graphics.BitmapFactory
import android.os.Build
import android.view.ViewTreeObserver
import androidx.activity.compose.BackHandler
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.animation.AnimatedVisibility
import androidx.compose.animation.core.tween
import androidx.compose.animation.expandVertically
import androidx.compose.animation.fadeIn
import androidx.compose.animation.fadeOut
import androidx.compose.animation.shrinkVertically
import androidx.compose.animation.slideInVertically
import androidx.compose.animation.slideOutVertically
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.interaction.MutableInteractionSource
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.WindowInsets
import androidx.compose.foundation.layout.consumeWindowInsets
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.ime
import androidx.compose.foundation.layout.imePadding
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.LazyListState
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.lazy.rememberLazyListState
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.Scaffold
import androidx.compose.material3.SnackbarHost
import androidx.compose.material3.SnackbarHostState
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.runtime.snapshotFlow
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.asImageBitmap
import androidx.compose.ui.layout.boundsInRoot
import androidx.compose.ui.layout.onGloballyPositioned
import androidx.compose.ui.layout.onSizeChanged
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.platform.LocalSoftwareKeyboardController
import androidx.compose.ui.platform.LocalView
import androidx.compose.ui.text.TextRange
import androidx.compose.ui.text.input.TextFieldValue
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.IntSize
import androidx.compose.ui.unit.dp
import androidx.core.content.ContextCompat
import androidx.core.view.ViewCompat
import androidx.core.view.WindowInsetsCompat
import androidx.hilt.navigation.compose.hiltViewModel
import androidx.lifecycle.compose.LifecycleResumeEffect
import com.krisslin.androidaiassistant.core.ui.R as UiR
import com.krisslin.androidaiassistant.core.ui.theme.LocalThemeRevealState
import com.krisslin.androidaiassistant.feature.chat.components.ChatBackground
import com.krisslin.androidaiassistant.feature.chat.components.ChatErrorBanner
import com.krisslin.androidaiassistant.feature.chat.components.DraggableInteractionFab
import com.krisslin.androidaiassistant.feature.chat.components.ImagePreviewDialog
import com.krisslin.androidaiassistant.feature.chat.components.MessageItemWithDeletePopup
import com.krisslin.androidaiassistant.feature.chat.components.SelectedImageStrip

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun ChatRoute(
    viewModel: ChatViewModel = hiltViewModel(),
    targetMessageId: String? = null,
    isDarkMode: Boolean = false,
    bottomNavPadding: Dp = 0.dp,
    onToggleTheme: () -> Unit = {},
    onNavigateToLogin: () -> Unit = {},
    onNavigateToSettings: () -> Unit = {},
    onNavigateToProfile: () -> Unit = {}
) {
    val context = LocalContext.current
    val state by viewModel.uiState.collectAsState()
    val snackbarHostState = remember { SnackbarHostState() }
    val listState = rememberLazyListState()
    var showImagePreview by remember { mutableStateOf<String?>(null) }
    var messageMenuTargetId by remember { mutableStateOf<String?>(null) }
    var showAttachMenu by remember { mutableStateOf(false) }
    var showEmojiMenu by remember { mutableStateOf(false) }

    val layoutStore = remember { LayoutPreferenceStore(context) }
    // 根容器在 root 坐标系中的顶边（一般恒为 0，但不能假设）
    var boxOriginY by remember { mutableStateOf(0f) }
    // 输入条顶边在 root 坐标系中的 Y；-1 表示尚未测量（首帧用兜底值，避免 FAB 被夹到顶部）
    var inputBarTopPx by remember { mutableStateOf(-1f) }

    // 表情面板/附件面板拉起时，按返回键先收起面板而非退出 App
    BackHandler(enabled = showEmojiMenu) {
        showEmojiMenu = false
    }
    BackHandler(enabled = showAttachMenu) {
        showAttachMenu = false
    }
    val revealState = LocalThemeRevealState.current
    val keyboardController = LocalSoftwareKeyboardController.current
    var bgIsDark by remember { mutableStateOf(isDarkMode) }
    var bgScreenSize by remember { mutableStateOf(IntSize.Zero) }
    var inputField by remember { mutableStateOf(TextFieldValue(state.input)) }

    // 外部输入变化（emoji 插入、发送清空）同步回 TextFieldValue，保留光标位置
    LaunchedEffect(state.input) {
        if (inputField.text != state.input) {
            val cursor = inputField.selection.start.coerceAtMost(state.input.length)
            inputField = TextFieldValue(state.input, TextRange(cursor))
        }
    }
    fun currentGalleryAccess() = galleryAccessGranted(Build.VERSION.SDK_INT) {
        ContextCompat.checkSelfPermission(context, it) == PackageManager.PERMISSION_GRANTED
    }
    var hasMediaPermission by remember { mutableStateOf(currentGalleryAccess()) }
    val mediaPermissionLauncher = rememberLauncherForActivityResult(
        contract = ActivityResultContracts.RequestMultiplePermissions()
    ) { hasMediaPermission = currentGalleryAccess() }
    LifecycleResumeEffect(viewModel) {
        viewModel.onResume()
        hasMediaPermission = currentGalleryAccess()
        onPauseOrDispose { }
    }

    LaunchedEffect(revealState.progress) {
        if (revealState.progress >= 1f) {
            bgIsDark = isDarkMode
        }
    }

    val bgBitmap = remember(bgIsDark) {
        BitmapFactory.decodeResource(
            context.resources,
            if (bgIsDark) UiR.drawable.taki_background_night else UiR.drawable.taki_background_day
        ).asImageBitmap()
    }
    val targetBgBitmap = remember(isDarkMode) {
        BitmapFactory.decodeResource(
            context.resources,
            if (isDarkMode) UiR.drawable.taki_background_night else UiR.drawable.taki_background_day
        ).asImageBitmap()
    }

    LaunchedEffect(Unit) {
        viewModel.sideEffects.collect { effect ->
            when (effect) {
                is ChatSideEffect.NavigateToLogin -> onNavigateToLogin()
                is ChatSideEffect.ShowToast -> snackbarHostState.showSnackbar(effect.message)
            }
        }
    }

    var initialScrollDone by rememberSaveable { mutableStateOf(false) }
    var previousMessageCount by rememberSaveable { mutableStateOf(0) }
    var locatedMessageId by rememberSaveable { mutableStateOf<String?>(null) }

    val isImeVisible = rememberIsImeVisible()
    var pendingImeScroll by remember { mutableStateOf(false) }
    var stickToBottom by remember { mutableStateOf(true) }
    var listViewportHeightPx by remember { mutableStateOf(0) }
    var previousListHeightPx by remember { mutableStateOf(0) }
    var wasImeVisible by remember { mutableStateOf(false) }

    // 仅在用户主动滑动或列表已重新贴底时刷新贴底标记，避免键盘弹出压缩可视区时将贴底误判为离开底部
    LaunchedEffect(listState, state.messages.size) {
        snapshotFlow {
            Triple(
                listState.isScrollInProgress,
                listState.firstVisibleItemIndex,
                listState.firstVisibleItemScrollOffset
            )
        }.collect { (inProgress, _, _) ->
            val nearBottom = isChatListNearBottom(listState, state.messages.lastIndex)
            if (inProgress || nearBottom) {
                stickToBottom = nearBottom
            }
        }
    }

    LaunchedEffect(isImeVisible) {
        if (isImeVisible) {
            showEmojiMenu = false
            showAttachMenu = false
        } else {
            pendingImeScroll = false
        }
    }

    LaunchedEffect(isImeVisible, listViewportHeightPx) {
        val imeJustOpened = !wasImeVisible && isImeVisible
        val viewportShrankWithIme = previousListHeightPx > 0 &&
            listViewportHeightPx in 1 until previousListHeightPx &&
            (isImeVisible || pendingImeScroll)
        wasImeVisible = isImeVisible
        previousListHeightPx = listViewportHeightPx

        if ((imeJustOpened || viewportShrankWithIme) && stickToBottom && state.messages.isNotEmpty()) {
            listState.scrollToItem(state.messages.lastIndex)
        }
    }

    // 历史缩略图晚于消息入库，出现时会把原本贴底的末条消息挤出视口。
    val imageRows = remember(state.messages) { state.messages.count { it.attachments.isNotEmpty() } }
    LaunchedEffect(targetMessageId, state.messages.size, state.messages.lastOrNull()?.id, state.messages.lastOrNull()?.content, imageRows) {
        if (state.messages.isEmpty()) return@LaunchedEffect
        val previousCount = previousMessageCount
        previousMessageCount = state.messages.size
        if (targetMessageId == null) locatedMessageId = null
        if (targetMessageId != null && locatedMessageId != targetMessageId) {
            val index = state.messages.indexOfFirst { it.id == targetMessageId || it.id == "${targetMessageId}_0" }
            if (index >= 0) {
                listState.scrollToItem(index)
                stickToBottom = isChatListNearBottom(listState, state.messages.lastIndex)
                locatedMessageId = targetMessageId
                initialScrollDone = true
            }
            return@LaunchedEffect
        }
        if (!initialScrollDone) {
            listState.scrollToItem(state.messages.lastIndex)
            stickToBottom = true
            initialScrollDone = true
        } else {
            // 用更新前的条数判断贴底，避免一次补拉多条后误判为正在翻阅历史。
            val lastVisible = listState.layoutInfo.visibleItemsInfo.lastOrNull()?.index ?: return@LaunchedEffect
            if (lastVisible >= (previousCount - 2).coerceAtLeast(0)) {
                if (state.messages.size - previousCount > 1) listState.scrollToItem(state.messages.lastIndex)
                else listState.animateScrollToItem(state.messages.lastIndex)
                stickToBottom = true
            }
        }
    }

    Box(
        modifier = Modifier
            .fillMaxSize()
            .onSizeChanged { bgScreenSize = it }
            .onGloballyPositioned { boxOriginY = it.boundsInRoot().top }
    ) {
        ChatBackground(
            bitmap = bgBitmap,
            targetBitmap = targetBgBitmap,
            bgIsDark = bgIsDark,
            isDarkMode = isDarkMode
        )
        Scaffold(
            containerColor = Color.Transparent,
            snackbarHost = {
                SnackbarHost(
                    hostState = snackbarHostState,
                    modifier = Modifier.padding(bottom = bottomNavPadding)
                )
            }
        ) { padding ->
            Column(
                modifier = Modifier
                    .fillMaxSize()
                    .padding(padding)
                    .consumeWindowInsets(padding)
                    .imePadding()
                    .padding(bottom = bottomNavPadding.coerceAtLeast(10.dp)),
                verticalArrangement = Arrangement.spacedBy(10.dp)
            ) {
                val statusText = when (state.connectionStatus) {
                    ConnectionStatus.CONNECTING -> "连接中..."
                    ConnectionStatus.CONNECTED -> "在线"
                    ConnectionStatus.DISCONNECTED -> "离线"
                }
                ChatTopBarRow(
                    bgDark = bgIsDark,
                    bgBitmap = bgBitmap,
                    bgScreenSize = bgScreenSize,
                    isDarkMode = isDarkMode,
                    contactName = "Taki Shiina",
                    statusText = statusText,
                    levelName = state.levelName,
                    continuousDays = state.continuousDays,
                    balance = state.balance,
                    onToggleTheme = onToggleTheme,
                    onNavigateToSettings = onNavigateToSettings,
                    onReconnect = viewModel::reconnect,
                    onNavigateToProfile = onNavigateToProfile
                )

                state.error?.let {
                    ChatErrorBanner(error = it, onDismiss = viewModel::clearError)
                }

                LazyColumn(
                    modifier = Modifier
                        .weight(1f)
                        .fillMaxWidth()
                        .padding(horizontal = 20.dp)
                        .onSizeChanged { listViewportHeightPx = it.height },
                    state = listState,
                    contentPadding = PaddingValues(top = 4.dp, bottom = 6.dp),
                    verticalArrangement = Arrangement.spacedBy(10.dp)
                ) {
                    items(state.messages, key = { it.id }) { msg ->
                        MessageItemWithDeletePopup(
                            message = msg,
                            showDeleteMenu = messageMenuTargetId == msg.id,
                            onImageClick = { showImagePreview = it },
                            onRetry = { viewModel.retryMessage(msg.id) },
                            onBubbleClick = { messageMenuTargetId = msg.id },
                            onDismissDeleteMenu = { messageMenuTargetId = null },
                            onDelete = { viewModel.deleteMessage(msg.id) }
                        )
                    }
                }

                if (state.selectedImages.isNotEmpty()) {
                    SelectedImageStrip(
                        images = state.selectedImages,
                        onRemove = viewModel::removeSelectedImage,
                        onPreview = { showImagePreview = it },
                        modifier = Modifier.padding(horizontal = 20.dp)
                    )
                }

                val sendEnabled = (state.input.isNotBlank() || state.selectedImages.isNotEmpty()) &&
                    state.connectionStatus == ConnectionStatus.CONNECTED
                ChatInputBar(
                    bgDark = bgIsDark,
                    bgBitmap = bgBitmap,
                    bgScreenSize = bgScreenSize,
                    input = inputField,
                    onInputChange = { value ->
                        inputField = value
                        viewModel.onInputChange(value.text)
                    },
                    enabled = state.connectionStatus == ConnectionStatus.CONNECTED,
                    canSend = sendEnabled,
                    canAttach = state.connectionStatus == ConnectionStatus.CONNECTED && state.selectedImages.size < 3,
                    onSend = viewModel::sendText,
                    onAttachClick = {
                        showEmojiMenu = false
                        showAttachMenu = !showAttachMenu
                    },
                    onEmojiClick = {
                        showAttachMenu = false
                        keyboardController?.hide()
                        showEmojiMenu = !showEmojiMenu
                    },
                    onInputFocused = {
                        pendingImeScroll = true
                        showEmojiMenu = false
                        showAttachMenu = false
                    },
                    modifier = Modifier
                        .fillMaxWidth()
                        .padding(horizontal = 20.dp)
                        .align(Alignment.CenterHorizontally)
                        // 记录输入条顶边位置：FAB 的 Y 下限 = 输入条顶部 - 16dp，
                        // 底部胶囊导航显示或表情面板展开顶起输入条时，FAB 自动跟随上移
                        .onGloballyPositioned { inputBarTopPx = it.boundsInRoot().top }
                )
                AnimatedVisibility(
                    visible = showEmojiMenu,
                    enter = slideInVertically(initialOffsetY = { it }, animationSpec = tween(300)) +
                        expandVertically(expandFrom = Alignment.Bottom, animationSpec = tween(300)) +
                        fadeIn(animationSpec = tween(250)),
                    exit = slideOutVertically(targetOffsetY = { it }, animationSpec = tween(240)) +
                        shrinkVertically(shrinkTowards = Alignment.Bottom, animationSpec = tween(240)) +
                        fadeOut(animationSpec = tween(180))
                ) {
                    EmojiPickerPanel(
                        onEmojiSelected = { emoji ->
                            val current = inputField
                            val cursor = current.selection.start.coerceIn(0, current.text.length)
                            val newText = current.text.substring(0, cursor) + emoji + current.text.substring(cursor)
                            inputField = TextFieldValue(newText, TextRange(cursor + emoji.length))
                            viewModel.onInputChange(newText)
                        },
                        modifier = Modifier.fillMaxWidth()
                    )
                }
            }
        }

        DraggableInteractionFab(
            containerSize = bgScreenSize,
            inputBarTopPx = inputBarTopPx,
            boxOriginY = boxOriginY,
            bottomNavPadding = bottomNavPadding,
            layoutStore = layoutStore,
            onSendInteraction = { viewModel.sendInteraction(it) },
            modifier = Modifier.align(Alignment.TopStart)
        )
        if (messageMenuTargetId != null) {
            val scrimInteraction = remember { MutableInteractionSource() }
            Box(
                Modifier
                    .fillMaxSize()
                    .background(Color(0xFF0C0816).copy(alpha = 0.22f))
                    .clickable(
                        interactionSource = scrimInteraction,
                        indication = null
                    ) { messageMenuTargetId = null }
            )
        }
    }

    state.levelCelebration?.let { celebration ->
        LevelCelebrationDialog(
            celebration = celebration,
            onDismiss = viewModel::dismissLevelCelebration
        )
    }

    showImagePreview?.let { uri ->
        ImagePreviewDialog(
            uri = uri,
            onDismiss = { showImagePreview = null }
        )
    }

    if (showAttachMenu) {
        MediaPickerSheet(
            isDarkMode = isDarkMode,
            hasPermission = hasMediaPermission,
            existingCount = state.selectedImages.size,
            onRequestPermission = { mediaPermissionLauncher.launch(galleryPermissions(Build.VERSION.SDK_INT)) },
            onDismiss = { showAttachMenu = false },
            onConfirm = { uris ->
                showAttachMenu = false
                if (uris.isNotEmpty()) {
                    viewModel.onPickImages(uris.take(3))
                }
            }
        )
    }
}

@Composable
private fun rememberIsImeVisible(): Boolean {
    val density = LocalDensity.current
    val composeImeVisible = WindowInsets.ime.getBottom(density) > 0
    val view = LocalView.current
    var rootImeVisible by remember { mutableStateOf(false) }
    DisposableEffect(view) {
        val listener = ViewTreeObserver.OnGlobalLayoutListener {
            rootImeVisible = ViewCompat.getRootWindowInsets(view)
                ?.isVisible(WindowInsetsCompat.Type.ime()) == true
        }
        view.viewTreeObserver.addOnGlobalLayoutListener(listener)
        listener.onGlobalLayout()
        onDispose {
            view.viewTreeObserver.removeOnGlobalLayoutListener(listener)
        }
    }
    return composeImeVisible || rootImeVisible
}

private fun isChatListNearBottom(
    listState: LazyListState,
    lastIndex: Int
): Boolean {
    if (lastIndex < 0) return true
    if (!listState.canScrollForward) return true
    val lastVisibleIndex = listState.layoutInfo.visibleItemsInfo.lastOrNull()?.index ?: return false
    return lastVisibleIndex >= lastIndex - 1
}
