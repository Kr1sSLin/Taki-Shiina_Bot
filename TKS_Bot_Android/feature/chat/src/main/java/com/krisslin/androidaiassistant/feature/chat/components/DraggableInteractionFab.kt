package com.krisslin.androidaiassistant.feature.chat.components

import androidx.compose.animation.core.Animatable
import androidx.compose.animation.core.FastOutSlowInEasing
import androidx.compose.animation.core.tween
import androidx.compose.foundation.gestures.detectDragGesturesAfterLongPress
import androidx.compose.foundation.layout.offset
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberUpdatedState
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.graphics.graphicsLayer
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.unit.Density
import androidx.compose.ui.unit.IntOffset
import androidx.compose.ui.unit.IntSize
import androidx.compose.ui.unit.dp
import com.krisslin.androidaiassistant.feature.chat.LayoutPreferenceStore
import com.krisslin.androidaiassistant.feature.interaction.InteractionEntry
import kotlin.math.roundToInt

// ===== 变更 2：「+」按钮拖动范围 =====

private const val FAB_SIZE_DP = 48f
private const val FAB_EDGE_DP = 20f
private const val FAB_INPUT_GAP_DP = 16f
private const val FAB_MIN_TOP_DP = 96f
private const val FAB_FALLBACK_INPUT_TOP_DP = 68f
private const val FAB_HINT_AMPLITUDE_DP = 26f

/** 预先换算成像素的 FAB 尺寸常量，避免在绘制/手势路径里反复做 dp→px。 */
internal class FabMetrics(density: Density) {
    val fabPx = with(density) { FAB_SIZE_DP.dp.toPx() }
    val edgePx = with(density) { FAB_EDGE_DP.dp.toPx() }
    val gapPx = with(density) { FAB_INPUT_GAP_DP.dp.toPx() }
    val minTopPx = with(density) { FAB_MIN_TOP_DP.dp.toPx() }
    val fallbackInputTopPx = with(density) { FAB_FALLBACK_INPUT_TOP_DP.dp.toPx() }
    val hintAmplitudePx = with(density) { FAB_HINT_AMPLITUDE_DP.dp.toPx() }
}

/** FAB 左上角在容器内的可用像素范围（已含全部安全边距）。 */
internal class FabDragLimits(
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
internal fun fabDragLimits(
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
 * 互动礼物浮动「+」按钮：封装首次进入位移回弹引导动画 + 长按拖动与左右边缘吸附持久化。
 *
 * 位置以比例形式持久化（LayoutPreferenceStore），像素偏移由「比例 × 当前可用范围」实时推导，
 * 因此键盘弹出 / 表情面板展开 / 旋转屏导致的容器变化都不需要补偿逻辑。
 */
@Composable
internal fun DraggableInteractionFab(
    containerSize: IntSize,
    inputBarTopPx: Float,
    boxOriginY: Float,
    layoutStore: LayoutPreferenceStore,
    onSendInteraction: (String) -> Unit,
    modifier: Modifier = Modifier
) {
    val density = LocalDensity.current
    val fabMetrics = remember(density) { FabMetrics(density) }
    var fabFraction by remember {
        mutableStateOf(Offset(layoutStore.fabFractionX, layoutStore.fabFractionY))
    }
    var isDraggingFab by remember { mutableStateOf(false) }
    // 「长按可拖动」引导动画位移量（仅为视觉提示，不写回持久化值）
    val fabHint = remember { Animatable(0f) }

    val latestContainerSize by rememberUpdatedState(containerSize)
    val latestInputBarTopPx by rememberUpdatedState(inputBarTopPx)
    val latestBoxOriginY by rememberUpdatedState(boxOriginY)
    val latestLayoutStore by rememberUpdatedState(layoutStore)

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

    // ===== 互动礼物 · 积分 · 等级（PRD FR-1 / FR-15）=====
    // 等级胶囊已迁至左上角 ChatTopBarRow（变更 3），此处只剩「+」按钮自由浮动。
    // 变更 2：长按进入拖动，松手吸附最近左/右边缘，位置以比例持久化。
    // 用 detectDragGesturesAfterLongPress 而不是 draggable：只有长按 500ms 后才接管手势，
    // 短按仍由 FAB 自身的 onClick 打开互动菜单，两个行为不冲突。
    if (containerSize != IntSize.Zero) {
        InteractionEntry(
            onSend = { item -> onSendInteraction(item.id) },
            modifier = modifier
                .size(FAB_SIZE_DP.dp)
                .offset {
                    val limits = fabDragLimits(
                        container = latestContainerSize,
                        inputBarTopPx = latestInputBarTopPx,
                        boxTopPx = latestBoxOriginY,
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
                            latestLayoutStore.saveFabFraction(snapped.x, snapped.y)
                        },
                        onDragCancel = { isDraggingFab = false },
                        onDrag = { change, delta ->
                            change.consume()
                            val limits = fabDragLimits(
                                container = latestContainerSize,
                                inputBarTopPx = latestInputBarTopPx,
                                boxTopPx = latestBoxOriginY,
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
}
