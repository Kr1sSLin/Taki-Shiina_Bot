package com.krisslin.androidaiassistant.feature.chat.components

import androidx.compose.animation.core.Animatable
import androidx.compose.animation.core.FastOutSlowInEasing
import androidx.compose.animation.core.tween
import androidx.compose.foundation.gestures.detectDragGesturesAfterLongPress
import androidx.compose.foundation.layout.offset
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.shape.CircleShape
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
import androidx.compose.ui.unit.Dp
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
internal class FabMetrics(density: Density, bottomNavPadding: Dp = 0.dp) {
    val fabPx = with(density) { FAB_SIZE_DP.dp.toPx() }
    val edgePx = with(density) { FAB_EDGE_DP.dp.toPx() }
    val gapPx = with(density) { FAB_INPUT_GAP_DP.dp.toPx() }
    val minTopPx = with(density) { FAB_MIN_TOP_DP.dp.toPx() }
    val fallbackInputTopPx = with(density) { (FAB_FALLBACK_INPUT_TOP_DP.dp + bottomNavPadding).toPx() }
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

@Composable
internal fun DraggableInteractionFab(
    containerSize: IntSize,
    inputBarTopPx: Float,
    boxOriginY: Float,
    layoutStore: LayoutPreferenceStore,
    onSendInteraction: (String) -> Unit,
    modifier: Modifier = Modifier,
    bottomNavPadding: Dp = 0.dp
) {
    val density = LocalDensity.current
    val fabMetrics = remember(density, bottomNavPadding) { FabMetrics(density, bottomNavPadding) }
    var fabFraction by remember {
        mutableStateOf(Offset(layoutStore.fabFractionX, layoutStore.fabFractionY))
    }
    var isDraggingFab by remember { mutableStateOf(false) }
    val fabHint = remember { Animatable(0f) }

    val latestContainerSize by rememberUpdatedState(containerSize)
    val latestInputBarTopPx by rememberUpdatedState(inputBarTopPx)
    val latestBoxOriginY by rememberUpdatedState(boxOriginY)
    val latestBottomNavPadding by rememberUpdatedState(bottomNavPadding)
    val latestLayoutStore by rememberUpdatedState(layoutStore)

    LaunchedEffect(Unit) {
        if (layoutStore.fabHintShown) return@LaunchedEffect
        layoutStore.markFabHintShown()
        val amp = fabMetrics.hintAmplitudePx
        fabHint.animateTo(amp, tween(560, easing = FastOutSlowInEasing))
        fabHint.animateTo(0f, tween(560, easing = FastOutSlowInEasing))
        fabHint.animateTo(amp * 0.5f, tween(420, easing = FastOutSlowInEasing))
        fabHint.animateTo(0f, tween(420, easing = FastOutSlowInEasing))
    }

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
                    val scale = if (isDraggingFab) 1.08f else 1f
                    scaleX = scale
                    scaleY = scale
                    alpha = if (isDraggingFab) 0.92f else 1f
                    shadowElevation = if (isDraggingFab) 18.dp.toPx() else 8.dp.toPx()
                    shape = CircleShape
                }
                .pointerInput(density.density, density.fontScale) {
                    detectDragGesturesAfterLongPress(
                        onDragStart = { isDraggingFab = true },
                        onDragEnd = {
                            isDraggingFab = false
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
                            val scopeMetrics = FabMetrics(this, latestBottomNavPadding)
                            val limits = fabDragLimits(
                                container = latestContainerSize,
                                inputBarTopPx = latestInputBarTopPx,
                                boxTopPx = latestBoxOriginY,
                                metrics = scopeMetrics
                            )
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
