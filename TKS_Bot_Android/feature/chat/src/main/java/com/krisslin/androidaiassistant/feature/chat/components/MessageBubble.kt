package com.krisslin.androidaiassistant.feature.chat.components

import android.content.ClipData
import android.content.ClipboardManager
import android.content.Context
import android.text.format.DateUtils
import android.widget.Toast
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.lazy.LazyRow
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.outlined.Undo
import androidx.compose.material.icons.filled.DoneAll
import androidx.compose.material.icons.filled.Refresh
import androidx.compose.material.icons.outlined.ContentCopy
import androidx.compose.material.icons.outlined.Delete
import androidx.compose.material3.Icon
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.remember
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.draw.drawBehind
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.graphicsLayer
import androidx.compose.ui.graphics.vector.ImageVector
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.IntOffset
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.compose.ui.window.Popup
import androidx.compose.ui.window.PopupProperties
import coil.compose.AsyncImage
import com.krisslin.androidaiassistant.core.database.repository.MessageStatus
import com.krisslin.androidaiassistant.core.ui.ElevatedGlassSurface
import com.krisslin.androidaiassistant.core.ui.isTakiDarkTheme
import com.krisslin.androidaiassistant.core.ui.takiFresnelBorderBrush
import com.krisslin.androidaiassistant.feature.chat.ChatErrorPolicy
import com.krisslin.androidaiassistant.feature.chat.ChatMessageUi
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

@Composable
internal fun MessageItemWithDeletePopup(
    message: ChatMessageUi,
    showDeleteMenu: Boolean,
    onImageClick: (String) -> Unit,
    onRetry: () -> Unit,
    onBubbleClick: () -> Unit,
    onDismissDeleteMenu: () -> Unit,
    onDelete: () -> Unit
) {
    val density = LocalDensity.current
    val context = LocalContext.current
    val dark = isTakiDarkTheme()
    val isUser = message.role == "user"

    Box {
        MessageBubble(
            message = message,
            onImageClick = onImageClick,
            onRetry = onRetry,
            onBubbleClick = onBubbleClick
        )
        if (showDeleteMenu) {
            Popup(
                alignment = if (isUser) Alignment.TopEnd else Alignment.TopStart,
                offset = IntOffset(0, -with(density) { 58.dp.roundToPx() }),
                onDismissRequest = onDismissDeleteMenu,
                properties = PopupProperties(focusable = true)
            ) {
                val dividerColor = if (dark) {
                    Color.White.copy(alpha = 0.14f)
                } else {
                    Color(0xFF7C5CB0).copy(alpha = 0.18f)
                }
                val dangerColor = if (dark) Color(0xFFFF7382) else Color(0xFFD64252)

                Box(modifier = Modifier.padding(6.dp)) {
                    ElevatedGlassSurface(
                        shape = RoundedCornerShape(23.dp),
                        elevation = 12.dp
                    ) {
                        Row(
                            modifier = Modifier
                                .height(46.dp)
                                .padding(horizontal = 6.dp),
                            verticalAlignment = Alignment.CenterVertically
                        ) {
                            PopupActionItem(
                                icon = Icons.Outlined.ContentCopy,
                                label = "复制",
                                tint = MaterialTheme.colorScheme.onSurface,
                                onClick = {
                                    val clipboard = context.getSystemService(Context.CLIPBOARD_SERVICE) as ClipboardManager
                                    clipboard.setPrimaryClip(
                                        ClipData.newPlainText("message", message.content.trimEnd('\n'))
                                    )
                                    onDismissDeleteMenu()
                                    Toast.makeText(context, "已复制", Toast.LENGTH_SHORT).show()
                                }
                            )
                            Box(
                                modifier = Modifier
                                    .width(1.dp)
                                    .height(18.dp)
                                    .background(dividerColor)
                            )
                            if (isUser) {
                                PopupActionItem(
                                    icon = Icons.AutoMirrored.Outlined.Undo,
                                    label = "撤回",
                                    tint = MaterialTheme.colorScheme.primary,
                                    onClick = {
                                        onDismissDeleteMenu()
                                        Toast.makeText(context, "撤回消息功能即将上线", Toast.LENGTH_SHORT).show()
                                    }
                                )
                                Box(
                                    modifier = Modifier
                                        .width(1.dp)
                                        .height(18.dp)
                                        .background(dividerColor)
                                )
                            }
                            PopupActionItem(
                                icon = Icons.Outlined.Delete,
                                label = "删除",
                                tint = dangerColor,
                                onClick = {
                                    onDismissDeleteMenu()
                                    onDelete()
                                }
                            )
                        }
                    }
                }
            }
        }
    }
}

@Composable
private fun PopupActionItem(
    icon: ImageVector,
    label: String,
    tint: Color,
    onClick: () -> Unit
) {
    Row(
        modifier = Modifier
            .height(38.dp)
            .clip(RoundedCornerShape(19.dp))
            .clickable(onClick = onClick)
            .padding(horizontal = 12.dp),
        verticalAlignment = Alignment.CenterVertically,
        horizontalArrangement = Arrangement.spacedBy(5.dp)
    ) {
        Icon(
            imageVector = icon,
            contentDescription = label,
            tint = tint,
            modifier = Modifier.size(16.dp)
        )
        Text(
            text = label,
            color = tint,
            fontSize = 13.sp,
            fontWeight = FontWeight.SemiBold,
            maxLines = 1
        )
    }
}

@Composable
internal fun MessageBubble(
    message: ChatMessageUi,
    onImageClick: (String) -> Unit,
    onRetry: () -> Unit,
    onBubbleClick: () -> Unit
) {
    val isUser = message.role == "user"
    val alignment = if (isUser) Alignment.End else Alignment.Start

    Column(
        modifier = Modifier.fillMaxWidth(),
        horizontalAlignment = alignment
    ) {
        if (isUser && message.status in setOf(MessageStatus.ERROR, MessageStatus.NOT_ACCEPTED)) {
            val retryShape = CircleShape
            val retryDesc = if (message.errorCode == "EDIT_INPUT" || message.errorCode in ChatErrorPolicy.imageInputErrors) {
                "编辑后发送"
            } else {
                "重新发送"
            }
            Row(verticalAlignment = Alignment.CenterVertically) {
                Box(
                    modifier = Modifier
                        .size(36.dp)
                        .graphicsLayer {
                            shadowElevation = 8.dp.toPx()
                            shape = retryShape
                            ambientShadowColor = Color(0xFFC81D35).copy(alpha = 0.45f)
                            spotShadowColor = Color(0xFFF23850).copy(alpha = 0.55f)
                        }
                        .clip(retryShape)
                        .background(
                            Brush.linearGradient(
                                colors = listOf(Color(0xFFF23850), Color(0xFFC81D35))
                            )
                        )
                        .border(1.5.dp, Color.White.copy(alpha = 0.88f), retryShape)
                        .clickable(onClick = onRetry),
                    contentAlignment = Alignment.Center
                ) {
                    Icon(
                        imageVector = Icons.Filled.Refresh,
                        contentDescription = retryDesc,
                        tint = Color.White,
                        modifier = Modifier.size(18.dp)
                    )
                }
                Spacer(modifier = Modifier.width(8.dp))
                MessageContent(
                    message = message,
                    isUser = isUser,
                    onImageClick = onImageClick,
                    onBubbleClick = onBubbleClick,
                    onRecover = onRetry
                )
            }
        } else {
            MessageContent(
                message = message,
                isUser = isUser,
                onImageClick = onImageClick,
                onBubbleClick = onBubbleClick,
                onRecover = onRetry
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
    onRecover: () -> Unit
) {
    val dark = isTakiDarkTheme()
    val bubbleShape = RoundedCornerShape(
        topStart = 20.dp,
        topEnd = 20.dp,
        bottomStart = if (isUser) 20.dp else 6.dp,
        bottomEnd = if (isUser) 6.dp else 20.dp
    )
    val bubbleBrush = remember(isUser, dark) {
        Brush.linearGradient(
            colors = if (isUser) {
                if (dark) {
                    listOf(
                        Color(0xFF7056C2).copy(alpha = 0.88f),
                        Color(0xFF4F3B96).copy(alpha = 0.84f)
                    )
                } else {
                    listOf(
                        Color(0xFF8863C4).copy(alpha = 0.91f),
                        Color(0xFF6C4AA8).copy(alpha = 0.87f)
                    )
                }
            } else {
                if (dark) {
                    listOf(
                        Color(0xFF262344).copy(alpha = 0.86f),
                        Color(0xFF17162C).copy(alpha = 0.80f)
                    )
                } else {
                    listOf(
                        Color.White.copy(alpha = 0.88f),
                        Color(0xFFF7F2FF).copy(alpha = 0.80f)
                    )
                }
            }
        )
    }
    val rimBrush = remember(isUser, dark) {
        if (isUser) {
            Brush.linearGradient(
                colors = listOf(
                    Color.White.copy(alpha = if (dark) 0.34f else 0.50f),
                    Color(0xFFD6C2FA).copy(alpha = 0.24f),
                    Color.White.copy(alpha = 0.16f)
                )
            )
        } else {
            takiFresnelBorderBrush(dark, emphasized = false)
        }
    }
    val primaryTextColor = if (isUser) Color(0xFFFDFBFF) else MaterialTheme.colorScheme.onSurface
    val metaTextColor = if (isUser) Color.White.copy(alpha = 0.78f) else MaterialTheme.colorScheme.onSurfaceVariant

    Box(
        modifier = Modifier
            .widthIn(max = 274.dp)
            .graphicsLayer {
                shadowElevation = 5.dp.toPx()
                shape = bubbleShape
                ambientShadowColor = if (dark) Color.Black.copy(alpha = 0.34f) else Color(0xFF422874).copy(alpha = 0.14f)
                spotShadowColor = if (dark) Color.Black.copy(alpha = 0.44f) else Color(0xFF422874).copy(alpha = 0.20f)
            }
            .clip(bubbleShape)
            .background(bubbleBrush)
            .drawBehind {
                drawRect(
                    brush = Brush.verticalGradient(
                        colors = listOf(
                            Color.White.copy(alpha = if (isUser) 0.26f else if (dark) 0.22f else 0.72f),
                            Color.Transparent
                        )
                    ),
                    topLeft = Offset.Zero,
                    size = Size(size.width, 2.5.dp.toPx())
                )
            }
            .border(1.dp, rimBrush, bubbleShape)
            .clickable(onClick = onBubbleClick)
    ) {
        Column(modifier = Modifier.padding(horizontal = 16.dp, vertical = 12.dp)) {
            if (message.attachments.isNotEmpty()) {
                LazyRow(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                    items(message.attachments, key = { it.id }) { attachment ->
                        AsyncImage(
                            model = attachment.localUri,
                            contentDescription = "消息图片",
                            modifier = Modifier
                                .size(120.dp)
                                .clip(RoundedCornerShape(10.dp))
                                .border(
                                    width = 1.dp,
                                    color = Color.White.copy(alpha = 0.38f),
                                    shape = RoundedCornerShape(10.dp)
                                )
                                .clickable { onImageClick(attachment.localUri) }
                        )
                    }
                }
                Spacer(modifier = Modifier.size(6.dp))
            }
            if (message.content.isNotBlank()) {
                Text(
                    text = message.content.trimEnd('\n'),
                    color = primaryTextColor,
                    style = MaterialTheme.typography.bodyMedium.copy(fontSize = 15.sp, lineHeight = 22.5.sp)
                )
            }
            if (message.isStreaming) {
                Text(
                    text = "▌",
                    style = MaterialTheme.typography.bodyMedium,
                    color = if (isUser) Color.White else MaterialTheme.colorScheme.primary
                )
            }
            Spacer(modifier = Modifier.size(5.dp))
            if (isUser) {
                Row(
                    modifier = Modifier.align(Alignment.End),
                    verticalAlignment = Alignment.CenterVertically
                ) {
                    when (message.status) {
                        MessageStatus.SENT, MessageStatus.COMPLETED -> {
                            Icon(
                                imageVector = Icons.Filled.DoneAll,
                                contentDescription = "已送达",
                                tint = Color(0xFFB5E2FF),
                                modifier = Modifier.size(14.dp)
                            )
                            Spacer(modifier = Modifier.width(3.dp))
                        }
                    }
                    val deliveryLabel = when (message.status) {
                        MessageStatus.SENDING -> "发送中"
                        MessageStatus.CONFIRMING -> "正在确认发送结果"
                        MessageStatus.AWAITING_REPLY -> "已送达 · 等待回复"
                        MessageStatus.SYNCING_REPLY -> "回复同步中"
                        MessageStatus.CONFIRM_ON_RECONNECT -> "连接恢复后继续确认"
                        MessageStatus.REFUND_PENDING -> "退款确认中"
                        MessageStatus.NOT_ACCEPTED, MessageStatus.ERROR -> null
                        else -> null
                    }
                    deliveryLabel?.let {
                        Text(
                            it,
                            modifier = if (message.status in MessageStatus.awaitingConfirmation) {
                                Modifier.clickable(onClick = onRecover)
                            } else {
                                Modifier
                            },
                            style = MaterialTheme.typography.labelSmall,
                            color = metaTextColor
                        )
                        Spacer(modifier = Modifier.width(4.dp))
                    }
                    Text(
                        text = formatMessageTime(message.timestamp),
                        style = MaterialTheme.typography.labelSmall,
                        color = metaTextColor
                    )
                }
            } else {
                Text(
                    text = formatMessageTime(message.timestamp),
                    style = MaterialTheme.typography.labelSmall,
                    color = metaTextColor,
                    modifier = Modifier.align(Alignment.End)
                )
            }
        }
    }
}

internal fun formatMessageTime(timestamp: Long): String {
    val pattern = if (DateUtils.isToday(timestamp)) "HH:mm" else "MM-dd HH:mm"
    val formatter = SimpleDateFormat(pattern, Locale.getDefault())
    return formatter.format(Date(timestamp))
}
