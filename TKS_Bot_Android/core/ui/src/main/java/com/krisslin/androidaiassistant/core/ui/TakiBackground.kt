package com.krisslin.androidaiassistant.core.ui

import android.graphics.BitmapFactory
import android.graphics.RenderEffect
import android.graphics.Shader
import android.os.Build
import androidx.compose.foundation.Image
import androidx.compose.foundation.background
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
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.ImageBitmap
import androidx.compose.ui.graphics.Shape
import androidx.compose.ui.graphics.asComposeRenderEffect
import androidx.compose.ui.graphics.asImageBitmap
import androidx.compose.ui.graphics.graphicsLayer
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.layout.boundsInWindow
import androidx.compose.ui.layout.onGloballyPositioned
import androidx.compose.ui.layout.onSizeChanged
import androidx.compose.ui.platform.LocalContext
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
fun GlassSurface(shape: Shape, modifier: Modifier = Modifier, content: @Composable BoxScope.() -> Unit) {
    val backdrop = LocalBackdrop.current
    var origin by remember { mutableStateOf(Offset.Zero) }
    val blur = remember {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            RenderEffect.createBlurEffect(28f, 28f, Shader.TileMode.CLAMP).asComposeRenderEffect()
        } else null
    }
    val surface = MaterialTheme.colorScheme.surface
    val dark = backdrop?.dark == true
    Box(modifier.onGloballyPositioned { origin = it.boundsInWindow().topLeft }) {
        Box(Modifier.matchParentSize().clip(shape).graphicsLayer { renderEffect = blur }.drawWithContent {
            if (backdrop != null && blur != null && backdrop.size.width > 0 && backdrop.size.height > 0) {
                val scale = max(backdrop.size.width.toFloat() / backdrop.image.width, backdrop.size.height.toFloat() / backdrop.image.height)
                val cropX = (backdrop.image.width - backdrop.size.width / scale) / 2f
                val cropY = (backdrop.image.height - backdrop.size.height / scale) / 2f
                val x = (cropX + (origin.x - backdrop.origin.x) / scale).roundToInt().coerceIn(0, backdrop.image.width - 1)
                val y = (cropY + (origin.y - backdrop.origin.y) / scale).roundToInt().coerceIn(0, backdrop.image.height - 1)
                val w = (size.width / scale).roundToInt().coerceIn(1, backdrop.image.width - x)
                val h = (size.height / scale).roundToInt().coerceIn(1, backdrop.image.height - y)
                drawRect(takiBackgroundBase(backdrop.dark))
                drawImage(backdrop.image, srcOffset = IntOffset(x, y), srcSize = IntSize(w, h), dstSize = IntSize(size.width.roundToInt(), size.height.roundToInt()), alpha = takiBackgroundAlpha(backdrop.dark))
            }
        })
        Box(Modifier.matchParentSize().clip(shape).drawBehind {
            drawRect(surface.copy(alpha = if (blur == null) 0.96f else if (dark) 0.60f else 0.58f))
            drawRect(Brush.verticalGradient(if (dark) listOf(Color.White.copy(alpha = 0.16f), Color.White.copy(alpha = 0.02f), Color(0xFFA0A0E0).copy(alpha = 0.06f)) else listOf(Color.White.copy(alpha = 0.55f), Color.White.copy(alpha = 0.08f), Color.White.copy(alpha = 0.18f))))
        })
        content()
    }
}
