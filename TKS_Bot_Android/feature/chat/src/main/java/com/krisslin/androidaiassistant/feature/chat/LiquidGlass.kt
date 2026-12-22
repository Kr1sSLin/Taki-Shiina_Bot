package com.krisslin.androidaiassistant.feature.chat

import com.krisslin.androidaiassistant.core.ui.takiBackgroundAlpha
import com.krisslin.androidaiassistant.core.ui.takiBackgroundBase
import com.krisslin.androidaiassistant.core.ui.takiFresnelBorderBrush
import android.graphics.RenderEffect
import android.graphics.Shader
import android.os.Build
import androidx.compose.foundation.border
import androidx.compose.foundation.layout.Box
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.draw.drawBehind
import androidx.compose.ui.draw.drawWithContent
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Rect
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.ImageBitmap
import androidx.compose.ui.graphics.Shape
import androidx.compose.ui.graphics.asComposeRenderEffect
import androidx.compose.ui.graphics.graphicsLayer
import androidx.compose.ui.layout.boundsInRoot
import androidx.compose.ui.layout.onGloballyPositioned
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.IntOffset
import androidx.compose.ui.unit.IntSize
import androidx.compose.ui.unit.dp
import kotlin.math.max
import kotlin.math.roundToInt

/** 与 Image(ContentScale.Crop) 完全一致的背景图居中裁剪窗口 */
internal fun backgroundCropRect(
    imgWidth: Int,
    imgHeight: Int,
    canvasWidth: Int,
    canvasHeight: Int
): Rect {
    val scale = max(
        canvasWidth.toFloat() / imgWidth,
        canvasHeight.toFloat() / imgHeight
    )
    val srcW = canvasWidth / scale
    val srcH = canvasHeight / scale
    val srcX = (imgWidth - srcW) / 2f
    val srcY = (imgHeight - srcH) / 2f
    return Rect(srcX, srcY, srcX + srcW, srcY + srcH)
}

/**
 * Liquid Glass 容器：与聊天背景逐像素同步的三层液态玻璃面板（Rev.3）。
 *
 * - 模糊层：RenderEffect(CLAMP) 实时模糊与聊天背景逐像素对齐的手绘背景采样
 * - 折射层：135° 三段紫晶/黑曜冰雾渐变 + 对角焦散光泽带 + 顶部 3dp 镜面高光唇边 + 底部曲率内暗边
 * - 边缘层：菲涅尔对角镜面渐变描边（可由调用方覆盖，如输入框聚焦紫晶流光描边）
 */
@Composable
fun LiquidGlassContainer(
    bgDark: Boolean,
    bgBitmap: ImageBitmap,
    bgScreenSize: IntSize,
    shape: Shape,
    modifier: Modifier = Modifier,
    borderBrush: Brush? = null,
    borderWidth: Dp = 1.1.dp,
    content: @Composable androidx.compose.foundation.layout.BoxScope.() -> Unit
) {
    var containerOrigin by remember { mutableStateOf(Offset.Zero) }
    val isDark = bgDark
    val glassColors = if (isDark) {
        listOf(
            Color(0xFF262344).copy(alpha = 0.74f),
            Color(0xFF141326).copy(alpha = 0.56f),
            Color(0xFF201D3A).copy(alpha = 0.66f)
        )
    } else {
        listOf(
            Color.White.copy(alpha = 0.78f),
            Color(0xFFFAF6FF).copy(alpha = 0.58f),
            Color(0xFFEEE4FC).copy(alpha = 0.68f)
        )
    }
    val fallbackColors = if (isDark) {
        listOf(Color(0xFF23203E).copy(alpha = 0.95f), Color(0xFF151428).copy(alpha = 0.92f))
    } else {
        listOf(Color.White.copy(alpha = 0.95f), Color(0xFFF4EEFD).copy(alpha = 0.92f))
    }
    val glossColor = if (isDark) Color.White.copy(alpha = 0.14f) else Color.White.copy(alpha = 0.48f)
    val topGlowColor = if (isDark) Color.White.copy(alpha = 0.28f) else Color.White.copy(alpha = 0.80f)
    val bottomShadowColor = if (isDark) Color(0xFFA99EF0).copy(alpha = 0.12f) else Color(0xFF8A68C4).copy(alpha = 0.13f)
    val defaultRimBrush = remember(isDark) { takiFresnelBorderBrush(isDark, emphasized = true) }

    val blurEffect = remember {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            RenderEffect.createBlurEffect(28f, 28f, Shader.TileMode.CLAMP).asComposeRenderEffect()
        } else {
            null
        }
    }

    Box(
        modifier = modifier
            .onGloballyPositioned { containerOrigin = it.boundsInRoot().topLeft }
    ) {
        Box(
            modifier = Modifier
                .matchParentSize()
                .clip(shape)
                .graphicsLayer { renderEffect = blurEffect }
                .drawWithContent {
                    if (blurEffect != null && bgScreenSize.width > 0 && bgScreenSize.height > 0) {
                        val crop = backgroundCropRect(
                            imgWidth = bgBitmap.width,
                            imgHeight = bgBitmap.height,
                            canvasWidth = bgScreenSize.width,
                            canvasHeight = bgScreenSize.height
                        )
                        if (crop.width > 0f && crop.height > 0f) {
                            val scale = crop.width / bgScreenSize.width
                            val srcX = (crop.left + containerOrigin.x * scale).roundToInt()
                                .coerceIn(0, (bgBitmap.width - 1).coerceAtLeast(0))
                            val srcY = (crop.top + containerOrigin.y * scale).roundToInt()
                                .coerceIn(0, (bgBitmap.height - 1).coerceAtLeast(0))
                            val srcW = (size.width * scale).roundToInt()
                                .coerceIn(1, (bgBitmap.width - srcX).coerceAtLeast(1))
                            val srcH = (size.height * scale).roundToInt()
                                .coerceIn(1, (bgBitmap.height - srcY).coerceAtLeast(1))
                            drawRect(takiBackgroundBase(bgDark))
                            drawImage(
                                alpha = takiBackgroundAlpha(bgDark),
                                image = bgBitmap,
                                srcOffset = IntOffset(srcX, srcY),
                                srcSize = IntSize(srcW, srcH),
                                dstOffset = IntOffset.Zero,
                                dstSize = IntSize(
                                    width = size.width.roundToInt(),
                                    height = size.height.roundToInt()
                                )
                            )
                        }
                    }
                }
        )

        Box(
            modifier = Modifier
                .matchParentSize()
                .clip(shape)
                .drawBehind {
                    drawRect(
                        brush = Brush.linearGradient(
                            colors = if (blurEffect == null) fallbackColors else glassColors,
                            start = Offset.Zero,
                            end = Offset(size.width, size.height)
                        )
                    )
                    drawRect(
                        brush = Brush.linearGradient(
                            colors = listOf(
                                glossColor,
                                Color.Transparent,
                                Color.Transparent
                            ),
                            start = Offset(size.width * 0.12f, size.height * 0.04f),
                            end = Offset(size.width * 0.76f, size.height)
                        )
                    )
                    drawRect(
                        brush = Brush.verticalGradient(
                            colors = listOf(
                                topGlowColor,
                                Color.Transparent
                            )
                        ),
                        topLeft = Offset.Zero,
                        size = Size(size.width, 3.dp.toPx())
                    )
                    drawRect(
                        brush = Brush.verticalGradient(
                            colors = listOf(
                                Color.Transparent,
                                bottomShadowColor
                            )
                        ),
                        topLeft = Offset(0f, (size.height - 3.5.dp.toPx()).coerceAtLeast(0f)),
                        size = Size(size.width, 3.5.dp.toPx())
                    )
                }
        )

        Box(
            modifier = Modifier
                .matchParentSize()
                .border(borderWidth, borderBrush ?: defaultRimBrush, shape)
        )

        content()
    }
}
