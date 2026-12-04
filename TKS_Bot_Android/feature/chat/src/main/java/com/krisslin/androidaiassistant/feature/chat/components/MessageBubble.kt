package com.krisslin.androidaiassistant.feature.chat.components

import android.text.format.DateUtils
import androidx.compose.foundation.background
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
import androidx.compose.material.icons.filled.DoneAll
import androidx.compose.material.icons.filled.Refresh
import androidx.compose.material.icons.outlined.Delete
import androidx.compose.material3.Card
import androidx.compose.material3.CardDefaults
import androidx.compose.material3.Icon
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.unit.IntOffset
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.compose.ui.window.Popup
import androidx.compose.ui.window.PopupProperties
import coil.compose.AsyncImage
import com.krisslin.androidaiassistant.core.database.repository.ContentType
import com.krisslin.androidaiassistant.core.database.repository.MessageStatus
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
    Box {
        MessageBubble(
            message = message,
            onImageClick = onImageClick,
            onRetry = onRetry,
            onBubbleClick = onBubbleClick
        )
        if (showDeleteMenu) {
            Popup(
                alignment = if (message.role == "user") Alignment.TopEnd else Alignment.TopStart,
                offset = IntOffset(0, -with(density) { 48.dp.roundToPx() }),
                onDismissRequest = onDismissDeleteMenu,
                properties = PopupProperties(focusable = true)
            ) {
                Row(
                    modifier = Modifier
                        .width(96.dp)
                        .height(48.dp)
                        .clip(RoundedCornerShape(24.dp))
                        .background(MaterialTheme.colorScheme.surface)
                        .clickable {
                            onDismissDeleteMenu()
                            onDelete()
                        }
                        .padding(horizontal = 18.dp),
                    verticalAlignment = Alignment.CenterVertically,
                    horizontalArrangement = Arrangement.spacedBy(8.dp)
                ) {
                    Icon(
                        imageVector = Icons.Outlined.Delete,
                        contentDescription = null,
                        tint = Color(0xFFEBA6A6),
                        modifier = Modifier.size(18.dp)
                    )
                    Text(
                        text = "删除",
                        color = MaterialTheme.colorScheme.primary,
                        style = MaterialTheme.typography.labelLarge
                    )
                }
            }
        }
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
                        .background(
                            if (message.status == MessageStatus.ERROR) Color(0xFFFFEBEE)
                            else MaterialTheme.colorScheme.surfaceVariant
                        )
                        .clickable(onClick = onRetry),
                    contentAlignment = Alignment.Center
                ) {
                    Icon(
                        imageVector = Icons.Filled.Refresh,
                        contentDescription = if (message.errorCode == "EDIT_INPUT" || message.errorCode in ChatErrorPolicy.imageInputErrors)
                            "编辑后发送" else "重新发送",
                        tint = if (message.status == MessageStatus.ERROR) Color(0xFFF44336)
                        else MaterialTheme.colorScheme.onSurfaceVariant,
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
        modifier = Modifier
            .widthIn(max = 270.dp)
            .clickable(onClick = onBubbleClick),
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
                            modifier = if (message.status in MessageStatus.awaitingConfirmation) {
                                Modifier.clickable(onClick = onRecover)
                            } else {
                                Modifier
                            },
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

internal fun formatMessageTime(timestamp: Long): String {
    val pattern = if (DateUtils.isToday(timestamp)) "HH:mm" else "MM-dd HH:mm"
    val formatter = SimpleDateFormat(pattern, Locale.getDefault())
    return formatter.format(Date(timestamp))
}
