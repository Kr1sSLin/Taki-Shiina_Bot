package com.krisslin.androidaiassistant.feature.chat

import android.content.pm.PackageManager
import android.graphics.BitmapFactory
import android.os.Build
import android.text.format.DateUtils
import androidx.activity.compose.BackHandler
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.animation.AnimatedVisibility
import androidx.compose.animation.core.Animatable
import androidx.compose.animation.core.FastOutSlowInEasing
import androidx.compose.animation.core.tween
import androidx.compose.animation.expandVertically
import androidx.compose.animation.fadeIn
import androidx.compose.animation.fadeOut
import androidx.compose.animation.shrinkVertically
import androidx.compose.animation.slideInVertically
import androidx.compose.animation.slideOutVertically
import androidx.compose.foundation.Image
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.gestures.detectDragGesturesAfterLongPress
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.offset
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.LazyRow
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.lazy.rememberLazyListState
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Card
import androidx.compose.material3.CardDefaults
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Scaffold
import androidx.compose.material3.SnackbarHost
import androidx.compose.material3.SnackbarHostState
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.lifecycle.compose.LifecycleResumeEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.draw.drawWithContent
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Rect
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.ImageBitmap
import androidx.compose.ui.graphics.Path
import androidx.compose.ui.graphics.asImageBitmap
import androidx.compose.ui.graphics.drawscope.clipPath
import androidx.compose.ui.graphics.drawscope.clipRect
import androidx.compose.ui.graphics.graphicsLayer
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.layout.boundsInRoot
import androidx.compose.ui.layout.onGloballyPositioned
import androidx.compose.ui.layout.onSizeChanged
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.platform.LocalSoftwareKeyboardController
import androidx.compose.ui.res.painterResource
import androidx.compose.ui.text.TextRange
import androidx.compose.ui.text.input.TextFieldValue
import androidx.compose.ui.unit.Density
import androidx.compose.ui.unit.IntOffset
import androidx.compose.ui.unit.IntSize
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.compose.ui.window.Popup
import androidx.compose.ui.window.PopupProperties
import androidx.core.content.ContextCompat
import androidx.hilt.navigation.compose.hiltViewModel
import coil.compose.AsyncImage
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.Send
import androidx.compose.material.icons.filled.Check
import androidx.compose.material.icons.outlined.Delete
import androidx.compose.material.icons.filled.DoneAll
import androidx.compose.material.icons.filled.Refresh
import androidx.compose.material3.Icon
import com.krisslin.androidaiassistant.core.database.repository.MessageStatus
import com.krisslin.androidaiassistant.core.database.repository.ContentType
import com.krisslin.androidaiassistant.core.ui.theme.LocalThemeRevealState
import com.krisslin.androidaiassistant.core.ui.R as UiR
import com.krisslin.androidaiassistant.core.ui.takiBackgroundAlpha
import com.krisslin.androidaiassistant.core.ui.takiBackgroundBase
import com.krisslin.androidaiassistant.feature.interaction.InteractionEntry
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import kotlin.math.roundToInt

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun ChatRoute(
    viewModel: ChatViewModel = hiltViewModel(),
    targetMessageId: String? = null,
    isDarkMode: Boolean = false,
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

    // ===== 变更 2：「+」按钮长按拖动 =====
    // 位置以比例形式持久化（LayoutPreferenceStore），像素偏移由「比例 × 当前可用范围」实时推导，
    // 因此键盘弹出 / 表情面板展开 / 旋转屏导致的容器变化都不需要补偿逻辑。
    val density = LocalDensity.current
    val layoutStore = remember { LayoutPreferenceStore(context) }
    val fabMetrics = remember(density) { FabMetrics(density) }
    var fabFraction by remember {
        mutableStateOf(Offset(layoutStore.fabFractionX, layoutStore.fabFractionY))
    }
    var isDraggingFab by remember { mutableStateOf(false) }
    // 根容器在 root 坐标系中的顶边（一般恒为 0，但不能假设）
    var boxOriginY by remember { mutableStateOf(0f) }
    // 输入条顶边在 root 坐标系中的 Y；-1 表示尚未测量（首帧用兜底值，避免 FAB 被夹到顶部）
    var inputBarTopPx by remember { mutableStateOf(-1f) }
    // 「长按可拖动」引导动画位移量（仅为视觉提示，不写回持久化值）
    val fabHint = remember { Animatable(0f) }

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

    // 变更 2 · 可发现性缓解：首次进聊天页时 FAB 做一次「位移 + 回弹」引导，播完写 flag 不再重播。
    // 用户不知道能长按拖动是这类手势最大的问题，一次性提示成本低且不打扰。
    LaunchedEffect(Unit) {
        if (layoutStore.fabHintShown) return@LaunchedEffect
        layoutStore.markFabHintShown()
        val amp = fabMetrics.hintAmplitudePx
        fabHint.animateTo(amp, tween(560, easing = FastOutSlowInEasing))
        fabHint.animateTo(0f, tween(560, easing = FastOutSlowInEasing))
        fabHint.animateTo(amp * 0.5f, tween(420, easing = FastOutSlowInEasing))
        fabHint.animateTo(0f, tween(420, easing = FastOutSlowInEasing))
    }

    var initialScrollDone by rememberSaveable { mutableStateOf(false) }
    var previousMessageCount by rememberSaveable { mutableStateOf(0) }
    var locatedMessageId by rememberSaveable { mutableStateOf<String?>(null) }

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
                locatedMessageId = targetMessageId
                initialScrollDone = true
            }
            return@LaunchedEffect
        }
        if (!initialScrollDone) {
            listState.scrollToItem(state.messages.lastIndex)
            initialScrollDone = true
        } else {
            // 用更新前的条数判断贴底，避免一次补拉多条后误判为正在翻阅历史。
            val lastVisible = listState.layoutInfo.visibleItemsInfo.lastOrNull()?.index ?: return@LaunchedEffect
            if (lastVisible >= (previousCount - 2).coerceAtLeast(0)) {
                if (state.messages.size - previousCount > 1) listState.scrollToItem(state.messages.lastIndex)
                else listState.animateScrollToItem(state.messages.lastIndex)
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
            snackbarHost = { SnackbarHost(snackbarHostState) }
        ) { padding ->
            Column(
                modifier = Modifier
                    .fillMaxSize()
                    .padding(padding),
                verticalArrangement = Arrangement.spacedBy(12.dp)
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
                Row(
                    modifier = Modifier
                        .fillMaxWidth()
                        .padding(horizontal = 16.dp),
                    horizontalArrangement = Arrangement.SpaceBetween,
                    verticalAlignment = Alignment.CenterVertically
                ) {
                    Text(text = "错误：$it", color = MaterialTheme.colorScheme.error)
                    TextButton(onClick = viewModel::clearError) {
                        Text("关闭")
                    }
                }
            }

            LazyColumn(
                modifier = Modifier
                    .weight(1f)
                    .fillMaxWidth()
                    .padding(horizontal = 20.dp),
                state = listState,
                // 变更 3：顶栏因新增等级胶囊从 56dp 长到约 116dp，给首条消息留出视觉避让。
                // 注意：ChatRoute 的布局是 Column（列表本身在顶栏下方，不存在覆盖），
                // 所以这 48dp 是呼吸留白而非遮挡修复；若觉得空隙过大，删掉这一行即可。
                contentPadding = PaddingValues(top = 4.dp),
                verticalArrangement = Arrangement.spacedBy(8.dp)
            ) {
                items(state.messages, key = { it.id }) { msg ->
                    Box {
                        MessageBubble(
                            message = msg,
                            onImageClick = { showImagePreview = it },
                            onRetry = { viewModel.retryMessage(msg.id) },
                            onBubbleClick = { messageMenuTargetId = msg.id }
                        )
                        if (messageMenuTargetId == msg.id) {
                            Popup(
                                alignment = if (msg.role == "user") Alignment.TopEnd else Alignment.TopStart,
                                offset = IntOffset(0, -with(density) { 48.dp.roundToPx() }),
                                onDismissRequest = { messageMenuTargetId = null },
                                properties = PopupProperties(focusable = true)
                            ) {
                                Row(
                                    modifier = Modifier.width(96.dp).height(48.dp).clip(RoundedCornerShape(24.dp))
                                        .background(MaterialTheme.colorScheme.surface)
                                        .clickable {
                                    messageMenuTargetId = null
                                    viewModel.deleteMessage(msg.id)
                                        }.padding(horizontal = 18.dp),
                                    verticalAlignment = Alignment.CenterVertically,
                                    horizontalArrangement = Arrangement.spacedBy(8.dp)
                                ) {
                                    Icon(Icons.Outlined.Delete, contentDescription = null, tint = Color(0xFFEBA6A6), modifier = Modifier.size(18.dp))
                                    Text("删除", color = MaterialTheme.colorScheme.primary, style = MaterialTheme.typography.labelLarge)
                                }
                            }
                        }
                    }
                }
            }

            if (state.selectedImages.isNotEmpty()) {
                SelectedImageStrip(
                    images = state.selectedImages,
                    onRemove = viewModel::removeSelectedImage,
                    onPreview = { showImagePreview = it },
                    modifier = Modifier.padding(horizontal = 16.dp)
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
                modifier = Modifier
                    .fillMaxWidth()
                    .padding(horizontal = 20.dp)
                    .align(Alignment.CenterHorizontally)
                    // 记录输入条顶边位置：FAB 的 Y 下限 = 输入条顶部 - 16dp，
                    // 表情面板展开会顶起输入条，FAB 会自动跟随上移（缓解「被输入条/表情面板遮挡」）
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
            Spacer(modifier = Modifier.height(8.dp))
        }
    }

        // ===== 互动礼物 · 积分 · 等级（PRD FR-1 / FR-15）=====
        // 等级胶囊已迁至左上角 ChatTopBarRow（变更 3），此处只剩「+」按钮自由浮动。
        // 变更 2：长按进入拖动，松手吸附最近左/右边缘，位置以比例持久化。
        // 用 detectDragGesturesAfterLongPress 而不是 draggable：只有长按 500ms 后才接管手势，
        // 短按仍由 FAB 自身的 onClick 打开互动菜单，两个行为不冲突。
        if (bgScreenSize != IntSize.Zero) {
            InteractionEntry(
                onSend = { item -> viewModel.sendInteraction(item.id) },
                modifier = Modifier
                    .size(48.dp)
                    .align(Alignment.TopStart)
                    .offset {
                        val limits = fabDragLimits(
                            container = bgScreenSize,
                            inputBarTopPx = inputBarTopPx,
                            boxTopPx = boxOriginY,
                            metrics = fabMetrics
                        )
                        val base = limits.toIntOffset(fabFraction)
                        IntOffset(base.x - fabHint.value.roundToInt(), base.y)
                    }
                    .graphicsLayer {
                        // 拖动中的视觉反馈：放大 + 微透明 + 抬升阴影，明确「这东西被拿起来了」
                        val scale = if (isDraggingFab) 1.08f else 1f
                        scaleX = scale
                        scaleY = scale
                        alpha = if (isDraggingFab) 0.90f else 1f
                        shadowElevation = if (isDraggingFab) 18.dp.toPx() else 6.dp.toPx()
                        shape = RoundedCornerShape(16.dp)
                    }
                    .pointerInput(density.density, density.fontScale) {
                        // PointerInputScope 本身是 Density，用当前 scope 换算 dp→px，
                        // 避免闭包捕获到过期的 density；key 只在真实配置变化时重启
                        val scopeMetrics = FabMetrics(this)
                        detectDragGesturesAfterLongPress(
                            onDragStart = { isDraggingFab = true },
                            onDragEnd = {
                                isDraggingFab = false
                                // 松手吸附最近左/右边缘（Y 不吸附，保留用户选择的纵向位置）
                                val snapped = Offset(
                                    x = if (fabFraction.x < 0.5f) 0f else 1f,
                                    y = fabFraction.y
                                )
                                fabFraction = snapped
                                layoutStore.saveFabFraction(snapped.x, snapped.y)
                            },
                            onDragCancel = { isDraggingFab = false },
                            onDrag = { change, delta ->
                                change.consume()
                                val limits = fabDragLimits(
                                    container = bgScreenSize,
                                    inputBarTopPx = inputBarTopPx,
                                    boxTopPx = boxOriginY,
                                    metrics = scopeMetrics
                                )
                                // 像素增量换算成比例增量：范围本身已被夹在安全区内，
                                // 因此 coerceIn(0f, 1f) 就等于把 FAB 夹在 [安全边距, 输入条上方]
                                val spanX = (limits.maxX - limits.minX).coerceAtLeast(1f)
                                val spanY = (limits.maxY - limits.minY).coerceAtLeast(1f)
                                fabFraction = Offset(
                                    x = (fabFraction.x + delta.x / spanX).coerceIn(0f, 1f),
                                    y = (fabFraction.y + delta.y / spanY).coerceIn(0f, 1f)
                                )
                            }
                        )
                    }
            )
        }
        if (messageMenuTargetId != null) {
            Box(Modifier.fillMaxSize().background(Color.Black.copy(alpha = 0.4f)).clickable { messageMenuTargetId = null })
        }
    }

    state.levelCelebration?.let { celebration ->
        LevelCelebrationDialog(
            celebration = celebration,
            onDismiss = viewModel::dismissLevelCelebration
        )
    }

    showImagePreview?.let { uri ->
        AlertDialog(
            onDismissRequest = { showImagePreview = null },
            title = { Text("图片预览") },
            text = {
                AsyncImage(
                    model = uri,
                    contentDescription = "图片预览",
                    modifier = Modifier.fillMaxWidth()
                )
            },
            confirmButton = {
                TextButton(onClick = { showImagePreview = null }) {
                    Text("关闭")
                }
            }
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

// ===== 变更 2：「+」按钮拖动范围 =====

private const val FAB_SIZE_DP = 48f
private const val FAB_EDGE_DP = 20f
private const val FAB_INPUT_GAP_DP = 16f
private const val FAB_MIN_TOP_DP = 96f
private const val FAB_FALLBACK_INPUT_TOP_DP = 68f
private const val FAB_HINT_AMPLITUDE_DP = 26f

/** 预先换算成像素的 FAB 尺寸常量，避免在绘制/手势路径里反复做 dp→px。 */
private class FabMetrics(density: Density) {
    val fabPx = with(density) { FAB_SIZE_DP.dp.toPx() }
    val edgePx = with(density) { FAB_EDGE_DP.dp.toPx() }
    val gapPx = with(density) { FAB_INPUT_GAP_DP.dp.toPx() }
    val minTopPx = with(density) { FAB_MIN_TOP_DP.dp.toPx() }
    val fallbackInputTopPx = with(density) { FAB_FALLBACK_INPUT_TOP_DP.dp.toPx() }
    val hintAmplitudePx = with(density) { FAB_HINT_AMPLITUDE_DP.dp.toPx() }
}

/** FAB 左上角在容器内的可用像素范围（已含全部安全边距）。 */
private class FabDragLimits(
    val minX: Float,
    val maxX: Float,
    val minY: Float,
    val maxY: Float
) {
    fun toIntOffset(fraction: Offset): IntOffset = IntOffset(
        x = (minX + fraction.x * (maxX - minX)).roundToInt(),
        y = (minY + fraction.y * (maxY - minY)).roundToInt()
    )
}

/**
 * 计算 FAB 可停留的像素范围。
 *
 * - X ∈ [20dp, 容器宽 − 56dp − 20dp]：20dp 与改动前的 `padding(end = 20dp)` 一致
 * - Y ∈ [96dp, 输入条顶边 − 16dp − 56dp]：
 *   - 上限 96dp 保证不侵入顶栏（联系人卡 + 等级胶囊约 116dp 高）
 *   - 下限锚定**实测**的输入条顶边，因此表情面板展开顶起输入条时 FAB 会自动跟随上移
 *
 * 输入条尚未测量时用 68dp（输入胶囊 60dp + 尾部 Spacer 8dp）兜底，
 * 避免首帧把 FAB 夹到屏幕顶部而闪一下。
 */
private fun fabDragLimits(
    container: IntSize,
    inputBarTopPx: Float,
    boxTopPx: Float,
    metrics: FabMetrics
): FabDragLimits {
    val minX = metrics.edgePx
    val maxX = (container.width - metrics.fabPx - metrics.edgePx).coerceAtLeast(minX)
    val minY = metrics.minTopPx.coerceAtMost(
        (container.height - metrics.fabPx).coerceAtLeast(0f)
    )
    val inputTopLocal = if (inputBarTopPx > 0f) {
        inputBarTopPx - boxTopPx
    } else {
        container.height - metrics.fallbackInputTopPx
    }
    val maxY = (inputTopLocal - metrics.gapPx - metrics.fabPx).coerceAtLeast(minY)
    return FabDragLimits(minX, maxX, minY, maxY)
}

/**
 * 聊天背景层：底层常驻当前图（bitmap），顶层目标图以切换按钮为圆心圆形扩散。
 *
 * bitmap 与 ChatInputBar 毛玻璃层共享同一 ImageBitmap 与同一裁剪窗口计算，
 * 保证液态玻璃区域与聊天背景逐像素同步；
 * 顶层图先用 clipRect（圆外接矩形）做 scissor 裁剪，再 clipPath 圆，
 * GPU 填充率与圆面积成正比，无需压缩图片分辨率。
 */
@Composable
private fun ChatBackground(
    bitmap: ImageBitmap,
    targetBitmap: ImageBitmap,
    bgIsDark: Boolean,
    isDarkMode: Boolean
) {
    val revealState = LocalThemeRevealState.current
    var bgBoxOrigin by remember { mutableStateOf(Offset.Zero) }
    val circlePath = remember { Path() }

    Box(
        modifier = Modifier
            .fillMaxSize()
            .onGloballyPositioned { bgBoxOrigin = it.boundsInRoot().topLeft }
    ) {
        Image(
            bitmap = bitmap,
            contentDescription = null,
            modifier = Modifier.fillMaxSize().background(takiBackgroundBase(bgIsDark)),
            contentScale = ContentScale.Crop,
            alpha = takiBackgroundAlpha(bgIsDark)
        )
        if (bgIsDark != isDarkMode) {
            Image(
                bitmap = targetBitmap,
                contentDescription = null,
                alpha = takiBackgroundAlpha(isDarkMode),
                modifier = Modifier
                    .fillMaxSize()
                    .drawWithContent {
                        val progress = revealState.progress
                        if (progress <= 0f) return@drawWithContent
                        val rawAnchor = revealState.anchor
                        val anchor = if (rawAnchor != null) {
                            rawAnchor - bgBoxOrigin
                        } else {
                            Offset(size.width.toFloat(), 0f)
                        }
                        val maxRadius = maxOf(
                            (anchor - Offset(0f, 0f)).getDistance(),
                            (anchor - Offset(size.width.toFloat(), 0f)).getDistance(),
                            (anchor - Offset(0f, size.height.toFloat())).getDistance(),
                            (anchor - Offset(size.width.toFloat(), size.height.toFloat())).getDistance()
                        ) + 16f
                        val radius = maxRadius * progress
                        if (radius <= 0f) return@drawWithContent
                        val bounds = Rect(center = anchor, radius = radius)
                        circlePath.reset()
                        circlePath.addOval(bounds)
                        clipRect(bounds.left, bounds.top, bounds.right, bounds.bottom) {
                            clipPath(circlePath) {
                                drawRect(takiBackgroundBase(isDarkMode))
                                this@drawWithContent.drawContent()
                            }
                        }
                    },
                contentScale = ContentScale.Crop
            )
        }
    }
}

@Composable
private fun MessageBubble(
    message: ChatMessageUi,
    onImageClick: (String) -> Unit,
    onRetry: () -> Unit,
    onBubbleClick: () -> Unit
) {
    val isUser = message.role == "user"
    val alignment = if (isUser) Alignment.End else Alignment.Start
    val bubbleColor = if (isUser) {
        MaterialTheme.colorScheme.primaryContainer
    } else {
        MaterialTheme.colorScheme.surface.copy(alpha = 0.96f)
    }

    Column(
        modifier = Modifier.fillMaxWidth(),
        horizontalAlignment = alignment
    ) {
        if (isUser && message.status in setOf(MessageStatus.ERROR, MessageStatus.NOT_ACCEPTED)) {
            Row(verticalAlignment = Alignment.CenterVertically) {
                Box(
                    modifier = Modifier
                        .size(32.dp)
                        .clip(CircleShape)
                        .background(if (message.status == MessageStatus.ERROR) Color(0xFFFFEBEE) else MaterialTheme.colorScheme.surfaceVariant)
                        .clickable(onClick = onRetry),
                    contentAlignment = Alignment.Center
                ) {
                    Icon(
                        imageVector = Icons.Filled.Refresh,
                        contentDescription = if (message.errorCode == "EDIT_INPUT" || message.errorCode in ChatErrorPolicy.imageInputErrors)
                            "编辑后发送" else "重新发送",
                        tint = if (message.status == MessageStatus.ERROR) Color(0xFFF44336) else MaterialTheme.colorScheme.onSurfaceVariant,
                        modifier = Modifier.size(16.dp)
                    )
                }
                Spacer(modifier = Modifier.width(8.dp))
                MessageContent(
                    message = message,
                    isUser = isUser,
                    onImageClick = onImageClick,
                    onBubbleClick = onBubbleClick,
                    onRecover = onRetry,
                    bubbleColor = bubbleColor
                )
            }
        } else {
            MessageContent(
                message = message,
                isUser = isUser,
                onImageClick = onImageClick,
                onBubbleClick = onBubbleClick,
                onRecover = onRetry,
                bubbleColor = bubbleColor
            )
        }
    }
}

@Composable
private fun MessageContent(
    message: ChatMessageUi,
    isUser: Boolean,
    onImageClick: (String) -> Unit,
    onBubbleClick: () -> Unit,
    onRecover: () -> Unit,
    bubbleColor: Color
) {
    // 设计稿气泡：最大宽 270，圆角 20，尾角 6，实色无阴影
    Card(
        modifier = Modifier.widthIn(max = 270.dp).clickable(onClick = onBubbleClick),
        shape = RoundedCornerShape(
            topStart = 20.dp,
            topEnd = 20.dp,
            bottomStart = if (isUser) 20.dp else 6.dp,
            bottomEnd = if (isUser) 6.dp else 20.dp
        ),
        colors = CardDefaults.cardColors(containerColor = bubbleColor),
        elevation = CardDefaults.cardElevation(defaultElevation = 0.dp)
    ) {
        Column(modifier = Modifier.padding(horizontal = 17.dp, vertical = 14.dp)) {
            if (message.attachments.isNotEmpty()) {
                LazyRow(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                    items(message.attachments, key = { it.id }) { attachment ->
                        AsyncImage(
                            model = attachment.localUri,
                            contentDescription = "消息图片",
                            modifier = Modifier
                                .size(120.dp)
                                .clip(RoundedCornerShape(8.dp))
                                .clickable { onImageClick(attachment.localUri) }
                        )
                    }
                }
                Spacer(modifier = Modifier.size(6.dp))
            }
            if (message.content.isNotBlank()) {
                Text(
                    text = message.content.trimEnd('\n'),
                    style = MaterialTheme.typography.bodyMedium.copy(fontSize = 15.sp, lineHeight = 23.sp)
                )
            }
            if (message.isStreaming) {
                Text(
                    text = "▌",
                    style = MaterialTheme.typography.bodyMedium,
                    color = MaterialTheme.colorScheme.primary
                )
            }
            Spacer(modifier = Modifier.size(6.dp))
            if (isUser) {
                Row(
                    modifier = Modifier.align(Alignment.Start),
                    verticalAlignment = Alignment.CenterVertically
                ) {
                    when (message.status) {
                        MessageStatus.SENT, MessageStatus.COMPLETED -> {
                            Icon(
                                imageVector = Icons.Filled.DoneAll,
                                contentDescription = "已送达",
                                tint = Color(0xFF3390EC),
                                modifier = Modifier.size(14.dp)
                            )
                        }
                    }
                    val deliveryLabel = when (message.status) {
                        MessageStatus.SENDING -> "发送中"
                        MessageStatus.CONFIRMING -> "正在确认发送结果"
                        MessageStatus.AWAITING_REPLY -> "已送达 · 等待回复"
                        MessageStatus.SYNCING_REPLY -> "回复同步中"
                        MessageStatus.CONFIRM_ON_RECONNECT -> "连接恢复后继续确认"
                        MessageStatus.NOT_ACCEPTED -> "尚未确认送达，可重试"
                        MessageStatus.REFUND_PENDING -> "退款确认中"
                        MessageStatus.ERROR -> when (message.errorCode) {
                            "AI_FAILED_REFUNDED", "STORAGE_FAILED_REFUNDED" ->
                                if (message.contentType == ContentType.INTERACTION) "积分已退回" else "本次回复失败"
                            "VISION_TIMEOUT" -> "识图超时，可重试"
                            "VISION_UNAVAILABLE" -> "识图暂不可用，可稍后重试"
                            in ChatErrorPolicy.imageInputErrors -> "图片未接收，请编辑后重试"
                            "EDIT_INPUT" -> "消息未接收，请编辑后重试"
                            else -> "本次回复失败"
                        }
                        else -> null
                    }
                    deliveryLabel?.let {
                        Text(
                            it,
                            modifier = if (message.status in MessageStatus.awaitingConfirmation) Modifier.clickable(onClick = onRecover) else Modifier,
                            style = MaterialTheme.typography.labelSmall,
                            color = MaterialTheme.colorScheme.onSurfaceVariant
                        )
                    }
                    Spacer(modifier = Modifier.width(4.dp))
                    Text(
                        text = formatMessageTime(message.timestamp),
                        style = MaterialTheme.typography.labelSmall,
                        color = MaterialTheme.colorScheme.onSurfaceVariant
                    )
                }
            } else {
                Text(
                    text = formatMessageTime(message.timestamp),
                    style = MaterialTheme.typography.labelSmall,
                    color = MaterialTheme.colorScheme.onSurfaceVariant,
                    modifier = Modifier.align(Alignment.End)
                )
            }
        }
    }
}

private fun formatMessageTime(timestamp: Long): String {
    val pattern = if (DateUtils.isToday(timestamp)) "HH:mm" else "MM-dd HH:mm"
    val formatter = SimpleDateFormat(pattern, Locale.getDefault())
    return formatter.format(Date(timestamp))
}

@Composable
private fun SelectedImageStrip(
    images: List<ChatAttachmentUi>,
    onRemove: (String) -> Unit,
    onPreview: (String) -> Unit,
    modifier: Modifier = Modifier
) {
    LazyRow(
        horizontalArrangement = Arrangement.spacedBy(8.dp),
        modifier = modifier
    ) {
        items(images, key = { it.id }) { item ->
            Box {
                AsyncImage(
                    model = item.localUri,
                    contentDescription = "待发送图片",
                    modifier = Modifier
                        .size(84.dp)
                        .clip(RoundedCornerShape(8.dp))
                        .clickable { onPreview(item.localUri) }
                )
                TextButton(
                    onClick = { onRemove(item.id) },
                    modifier = Modifier
                        .align(Alignment.TopEnd)
                        .size(22.dp)
                        .background(Color.Black.copy(alpha = 0.45f), CircleShape)
                ) {
                    Text("×", color = Color.White)
                }
            }
        }
    }
}
