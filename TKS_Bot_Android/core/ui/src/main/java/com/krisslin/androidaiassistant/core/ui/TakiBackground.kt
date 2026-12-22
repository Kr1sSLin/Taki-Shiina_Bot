package com.krisslin.androidaiassistant.core.ui

import android.graphics.BitmapFactory
import android.graphics.RenderEffect
import android.graphics.Shader
import android.os.Build
import androidx.compose.foundation.Image
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.BoxScope
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.material3.MaterialTheme
import androidx.compose.runtime.Composable
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.runtime.staticCompositionLocalOf
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.draw.drawBehind
import androidx.compose.ui.draw.drawWithContent
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.ImageBitmap
import androidx.compose.ui.graphics.Shape
import androidx.compose.ui.graphics.asComposeRenderEffect
import androidx.compose.ui.graphics.asImageBitmap
import androidx.compose.ui.graphics.graphicsLayer
import androidx.compose.ui.graphics.luminance
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.layout.boundsInWindow
import androidx.compose.ui.layout.onGloballyPositioned
import androidx.compose.ui.layout.onSizeChanged
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.IntOffset
import androidx.compose.ui.unit.IntSize
import androidx.compose.ui.unit.dp
import kotlin.math.max
import kotlin.math.roundToInt

private data class Backdrop(val image: ImageBitmap, val size: IntSize, val origin: Offset, val dark: Boolean)
// 设计稿：背景 = 底色 + 背景图半透明叠加（日 0.66 / 夜 0.48）
fun takiBackgroundBase(dark: Boolean) = if (dark) Color(0xFF0A0A14) else Color(0xFFF3EDFB)
fun takiBackgroundAlpha(dark: Boolean) = if (dark) 0.48f else 0.66f
private val LocalBackdrop = staticCompositionLocalOf<Backdrop?> { null }

@Composable
fun isTakiDarkTheme(): Boolean =
    LocalBackdrop.current?.dark ?: (MaterialTheme.colorScheme.background.luminance() < 0.5f)

fun takiFresnelBorderBrush(dark: Boolean, emphasized: Boolean = false): Brush =
    Brush.linearGradient(
        colors = if (dark) {
            if (emphasized) {
                listOf(
                    Color.White.copy(alpha = 0.36f),
                    Color(0xFFA99EF0).copy(alpha = 0.28f),
                    Color.White.copy(alpha = 0.14f)
                )
            } else {
                listOf(
                    Color.White.copy(alpha = 0.26f),
                    Color(0xFFA0A0E0).copy(alpha = 0.18f),
                    Color.White.copy(alpha = 0.10f)
                )
            }
        } else {
            if (emphasized) {
                listOf(
                    Color.White.copy(alpha = 0.92f),
                    Color(0xFFCBB6EE).copy(alpha = 0.52f),
                    Color.White.copy(alpha = 0.68f)
                )
            } else {
                listOf(
                    Color.White.copy(alpha = 0.84f),
                    Color(0xFFD2C0F0).copy(alpha = 0.38f),
                    Color.White.copy(alpha = 0.54f)
                )
            }
        }
    )

@Composable
fun TakiBackground(isDark: Boolean, content: @Composable BoxScope.() -> Unit) {
    val context = LocalContext.current
    val image = remember(isDark) {
        BitmapFactory.decodeResource(context.resources, if (isDark) R.drawable.taki_background_night else R.drawable.taki_background_day).asImageBitmap()
    }
    var size by remember { mutableStateOf(IntSize.Zero) }
    var origin by remember { mutableStateOf(Offset.Zero) }
    Box(Modifier.fillMaxSize().onSizeChanged { size = it }.onGloballyPositioned { origin = it.boundsInWindow().topLeft }) {
        Image(bitmap = image, contentDescription = null, modifier = Modifier.fillMaxSize().background(takiBackgroundBase(isDark)), contentScale = ContentScale.Crop, alpha = takiBackgroundAlpha(isDark))
        CompositionLocalProvider(LocalBackdrop provides Backdrop(image, size, origin, isDark)) { content() }
    }
}

@Composable
fun GlassSurface(
    shape: Shape,
    modifier: Modifier = Modifier,
    elevated: Boolean = false,
    elevation: Dp = if (elevated) 12.dp else 6.dp,
    borderWidth: Dp = if (elevated) 1.15.dp else 1.dp,
    content: @Composable BoxScope.() -> Unit
) {
    val backdrop = LocalBackdrop.current
    var origin by remember { mutableStateOf(Offset.Zero) }
    val blur = remember {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            RenderEffect.createBlurEffect(28f, 28f, Shader.TileMode.CLAMP).asComposeRenderEffect()
        } else null
    }
    val dark = backdrop?.dark ?: (MaterialTheme.colorScheme.background.luminance() < 0.5f)
    val hasBackdropBlur = backdrop != null && blur != null
    val borderBrush = remember(dark, elevated) { takiFresnelBorderBrush(dark, elevated) }

    Box(
        modifier
            .onGloballyPositioned { origin = it.boundsInWindow().topLeft }
            .graphicsLayer {
                shadowElevation = elevation.toPx()
                this.shape = shape
                ambientShadowColor = if (dark) Color.Black.copy(alpha = 0.36f) else Color(0xFF3E266C).copy(alpha = 0.14f)
                spotShadowColor = if (dark) Color.Black.copy(alpha = 0.48f) else Color(0xFF3E266C).copy(alpha = 0.20f)
            }
            .clip(shape)
    ) {
        Box(
            Modifier
                .matchParentSize()
                .clip(shape)
                .graphicsLayer { renderEffect = blur }
                .drawWithContent {
                    if (backdrop != null && blur != null && backdrop.size.width > 0 && backdrop.size.height > 0) {
                        val scale = max(
                            backdrop.size.width.toFloat() / backdrop.image.width,
                            backdrop.size.height.toFloat() / backdrop.image.height
                        )
                        val cropX = (backdrop.image.width - backdrop.size.width / scale) / 2f
                        val cropY = (backdrop.image.height - backdrop.size.height / scale) / 2f
                        val x = (cropX + (origin.x - backdrop.origin.x) / scale).roundToInt().coerceIn(0, backdrop.image.width - 1)
                        val y = (cropY + (origin.y - backdrop.origin.y) / scale).roundToInt().coerceIn(0, backdrop.image.height - 1)
                        val w = (size.width / scale).roundToInt().coerceIn(1, backdrop.image.width - x)
                        val h = (size.height / scale).roundToInt().coerceIn(1, backdrop.image.height - y)
                        drawRect(takiBackgroundBase(backdrop.dark))
                        drawImage(
                            backdrop.image,
                            srcOffset = IntOffset(x, y),
                            srcSize = IntSize(w, h),
                            dstSize = IntSize(size.width.roundToInt(), size.height.roundToInt()),
                            alpha = takiBackgroundAlpha(backdrop.dark)
                        )
                    }
                }
        )
        Box(
            Modifier
                .matchParentSize()
                .clip(shape)
                .drawBehind {
                    val baseColors = if (!hasBackdropBlur) {
                        if (dark) {
                            listOf(Color(0xFF24213E).copy(alpha = 0.94f), Color(0xFF151428).copy(alpha = 0.91f))
                        } else {
                            listOf(Color.White.copy(alpha = 0.95f), Color(0xFFF5EFFD).copy(alpha = 0.92f))
                        }
                    } else if (dark) {
                        if (elevated) {
                            listOf(
                                Color(0xFF282546).copy(alpha = 0.78f),
                                Color(0xFF151428).copy(alpha = 0.62f),
                                Color(0xFF211E3A).copy(alpha = 0.72f)
                            )
                        } else {
                            listOf(
                                Color(0xFF221F3C).copy(alpha = 0.68f),
                                Color(0xFF131224).copy(alpha = 0.54f),
                                Color(0xFF1C1A32).copy(alpha = 0.62f)
                            )
                        }
                    } else {
                        if (elevated) {
                            listOf(
                                Color.White.copy(alpha = 0.82f),
                                Color(0xFFFAF6FF).copy(alpha = 0.66f),
                                Color(0xFFEEE4FC).copy(alpha = 0.74f)
                            )
                        } else {
                            listOf(
                                Color.White.copy(alpha = 0.74f),
                                Color(0xFFFAF6FF).copy(alpha = 0.56f),
                                Color(0xFFEFE6FC).copy(alpha = 0.64f)
                            )
                        }
                    }
                    drawRect(
                        brush = Brush.linearGradient(
                            colors = baseColors,
                            start = Offset.Zero,
                            end = Offset(size.width, size.height)
                        )
                    )
                    drawRect(
                        brush = Brush.linearGradient(
                            colors = listOf(
                                Color.White.copy(alpha = if (dark) 0.12f else 0.40f),
                                Color.Transparent,
                                Color.Transparent
                            ),
                            start = Offset(size.width * 0.12f, size.height * 0.04f),
                            end = Offset(size.width * 0.78f, size.height)
                        )
                    )
                    val topLip = 3.dp.toPx()
                    drawRect(
                        brush = Brush.verticalGradient(
                            colors = listOf(
                                Color.White.copy(alpha = if (dark) 0.26f else 0.76f),
                                Color.Transparent
                            )
                        ),
                        topLeft = Offset.Zero,
                        size = Size(size.width, topLip)
                    )
                    val bottomLip = 3.5.dp.toPx()
                    drawRect(
                        brush = Brush.verticalGradient(
                            colors = listOf(
                                Color.Transparent,
                                if (dark) Color(0xFFA99EF0).copy(alpha = 0.12f) else Color(0xFF8A68C4).copy(alpha = 0.12f)
                            )
                        ),
                        topLeft = Offset(0f, (size.height - bottomLip).coerceAtLeast(0f)),
                        size = Size(size.width, bottomLip)
                    )
                }
        )
        Box(Modifier.matchParentSize().border(borderWidth, borderBrush, shape))
        content()
    }
}

/**
 * 悬浮层（Popup / Dialog / ModalBottomSheet 等独立子窗口）专用高可读液态玻璃容器：
 * 具备对角冰晶折射底色、顶部镜面唇边高光、菲涅尔对角渐变描边与柔和悬浮层次。
 */
@Composable
fun ElevatedGlassSurface(
    shape: Shape,
    modifier: Modifier = Modifier,
    elevation: Dp = 14.dp,
    borderWidth: Dp = 1.15.dp,
    content: @Composable BoxScope.() -> Unit
) {
    val dark = isTakiDarkTheme()
    val borderBrush = remember(dark) { takiFresnelBorderBrush(dark, emphasized = true) }
    Box(
        modifier = modifier
            .graphicsLayer {
                shadowElevation = elevation.toPx()
                this.shape = shape
                ambientShadowColor = if (dark) Color.Black.copy(alpha = 0.48f) else Color(0xFF3E266C).copy(alpha = 0.18f)
                spotShadowColor = if (dark) Color.Black.copy(alpha = 0.62f) else Color(0xFF3E266C).copy(alpha = 0.26f)
            }
            .clip(shape)
            .drawBehind {
                val baseColors = if (dark) {
                    listOf(
                        Color(0xFF282546).copy(alpha = 0.93f),
                        Color(0xFF17152B).copy(alpha = 0.89f),
                        Color(0xFF221F3C).copy(alpha = 0.91f)
                    )
                } else {
                    listOf(
                        Color.White.copy(alpha = 0.95f),
                        Color(0xFFF8F3FF).copy(alpha = 0.90f),
                        Color(0xFFEEE4FC).copy(alpha = 0.92f)
                    )
                }
                drawRect(
                    brush = Brush.linearGradient(
                        colors = baseColors,
                        start = Offset.Zero,
                        end = Offset(size.width, size.height)
                    )
                )
                drawRect(
                    brush = Brush.linearGradient(
                        colors = listOf(
                            Color.White.copy(alpha = if (dark) 0.14f else 0.46f),
                            Color.Transparent,
                            Color.Transparent
                        ),
                        start = Offset(size.width * 0.10f, 0f),
                        end = Offset(size.width * 0.75f, size.height)
                    )
                )
                val topLip = 3.dp.toPx()
                drawRect(
                    brush = Brush.verticalGradient(
                        colors = listOf(
                            Color.White.copy(alpha = if (dark) 0.30f else 0.82f),
                            Color.Transparent
                        )
                    ),
                    topLeft = Offset.Zero,
                    size = Size(size.width, topLip)
                )
            }
            .border(borderWidth, borderBrush, shape),
        content = content
    )
}
