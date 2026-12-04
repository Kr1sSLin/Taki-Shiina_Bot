package com.krisslin.androidaiassistant.feature.chat.components

import androidx.compose.foundation.Image
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.drawWithContent
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Rect
import androidx.compose.ui.graphics.ImageBitmap
import androidx.compose.ui.graphics.Path
import androidx.compose.ui.graphics.drawscope.clipPath
import androidx.compose.ui.graphics.drawscope.clipRect
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.layout.boundsInRoot
import androidx.compose.ui.layout.onGloballyPositioned
import com.krisslin.androidaiassistant.core.ui.takiBackgroundAlpha
import com.krisslin.androidaiassistant.core.ui.takiBackgroundBase
import com.krisslin.androidaiassistant.core.ui.theme.LocalThemeRevealState

/**
 * 聊天背景层：底层常驻当前图（bitmap），顶层目标图以切换按钮为圆心圆形扩散。
 *
 * bitmap 与 ChatInputBar 毛玻璃层共享同一 ImageBitmap 与同一裁剪窗口计算，
 * 保证液态玻璃区域与聊天背景逐像素同步；
 * 顶层图先用 clipRect（圆外接矩形）做 scissor 裁剪，再 clipPath 圆，
 * GPU 填充率与圆面积成正比，无需压缩图片分辨率。
 */
@Composable
internal fun ChatBackground(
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
            modifier = Modifier
                .fillMaxSize()
                .background(takiBackgroundBase(bgIsDark)),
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
