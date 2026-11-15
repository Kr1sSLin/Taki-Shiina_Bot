package com.krisslin.androidaiassistant.feature.chat

import com.google.gson.JsonArray
import com.google.gson.JsonElement
import com.google.gson.JsonObject

data class TimelineHistoryItem(
    val messageId: String,
    val role: String,
    val content: String,
    val timestamp: Long,
    val sourceTimestamp: Long = timestamp,
    val requestId: String? = null,
    val imageCount: Int = 0,
    val historySource: String? = null,
    val sourceMessageId: String = messageId,
    val contentType: String? = null
)

/** Pure parsing/normalization for incremental history reconciliation. */
object TimelineHistoryNormalizer {
    fun normalize(items: JsonArray): List<TimelineHistoryItem> = buildList {
        for (element in items) {
            val item = element.asObjectOrNull() ?: continue
            val messageId = item.stringOrNull("messageId") ?: continue
            val role = item.stringOrNull("role") ?: continue
            val content = item.stringOrNull("content") ?: continue
            val imageCount = item.longOrNull("imageCount")?.takeIf { it in 1L..3L }?.toInt() ?: 0
            if (content.isBlank() && imageCount == 0) continue
            val timestamp = item.longOrNull("timestamp") ?: continue

            if (role == "user") {
                add(
                    TimelineHistoryItem(
                        messageId = messageId,
                        role = role,
                        content = content.ifBlank { "[图片]" },
                        timestamp = timestamp,
                        requestId = item.stringOrNull("requestId"),
                        imageCount = imageCount,
                        historySource = item.stringOrNull("historySource"),
                        contentType = item.stringOrNull("contentType")
                    )
                )
            } else {
                BotReplySegments.create(messageId, content, timestamp).forEach { segment ->
                    add(
                        TimelineHistoryItem(
                            messageId = segment.messageId,
                            role = role,
                            content = segment.content,
                            timestamp = segment.timestamp,
                            sourceTimestamp = timestamp,
                            historySource = item.stringOrNull("historySource"),
                            sourceMessageId = messageId
                        )
                    )
                }
            }
        }
    }
}

internal fun JsonObject.stringOrNull(name: String): String? {
    val value = get(name) ?: return null
    return if (value.isJsonPrimitive) runCatching { value.asString }.getOrNull() else null
}

internal fun JsonObject.longOrNull(name: String): Long? {
    val value = get(name) ?: return null
    return if (value.isJsonPrimitive) runCatching { value.asString.toLongOrNull() }.getOrNull() else null
}

internal fun JsonElement.asObjectOrNull(): JsonObject? = if (isJsonObject) asJsonObject else null
