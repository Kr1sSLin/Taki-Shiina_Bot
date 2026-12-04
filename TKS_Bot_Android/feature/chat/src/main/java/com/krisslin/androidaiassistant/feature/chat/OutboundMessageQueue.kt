package com.krisslin.androidaiassistant.feature.chat

import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.ensureActive

/**
 * 重连 / Token 刷新窗口的纯 Kotlin 待发消息队列与在途请求状态管理器。
 *
 * - `queuedOutbound`：按入队 FIFO 顺序暂存 `requestId -> rawFrame`，连接就绪后幂等补发；
 * - `pendingRequestIds`：追踪已发出但尚未确认终态的在途请求；
 * - `autoRetriedRequests`：服务端 404 确认未收到时，限制同一 `requestId` 最多自动重发一次；
 * - `locallyDeletedRequestIds`：本地已删除消息墓碑，阻止重连或补发时复活/重发。
 */
internal class OutboundMessageQueue : OutboundQueueContract {
    private val lock = Any()
    private val queuedOutbound = LinkedHashMap<String, String>()
    private val pendingRequestIds = LinkedHashSet<String>()
    private val autoRetriedRequests = LinkedHashSet<String>()
    private val locallyDeletedRequestIds = LinkedHashSet<String>()

    override fun enqueue(requestId: String, rawFrame: String) {
        synchronized(lock) {
            if (requestId in locallyDeletedRequestIds) {
                return
            }
            queuedOutbound[requestId] = rawFrame
        }
    }

    override fun removeQueued(requestId: String): Boolean = synchronized(lock) {
        queuedOutbound.remove(requestId) != null
    }

    override fun hasQueued(): Boolean = synchronized(lock) {
        queuedOutbound.isNotEmpty()
    }

    override fun queuedCount(): Int = synchronized(lock) {
        queuedOutbound.size
    }

    override fun queuedIds(): List<String> = synchronized(lock) {
        queuedOutbound.keys.toList()
    }

    override suspend fun flush(
        isReady: () -> Boolean,
        sendFrame: (String) -> Boolean,
        onFlushed: suspend (requestId: String) -> Unit
    ): List<String> {
        val flushedIds = mutableListOf<String>()
        while (true) {
            currentCoroutineContext().ensureActive()
            val sentRequestId = synchronized(lock) {
                val nextEntry = peekNextEligibleEntryLocked() ?: return@synchronized null
                if (!isReady()) {
                    return@synchronized null
                }
                val (requestId, rawFrame) = nextEntry
                if (!sendFrame(rawFrame)) {
                    return@synchronized null
                }
                queuedOutbound.remove(requestId)
                markPendingLocked(requestId)
                requestId
            } ?: break

            flushedIds.add(sentRequestId)
            onFlushed(sentRequestId)
        }
        return flushedIds
    }

    override fun markPending(requestId: String): Boolean = synchronized(lock) {
        markPendingLocked(requestId)
    }

    override fun removePending(requestId: String): Boolean = synchronized(lock) {
        pendingRequestIds.remove(requestId)
    }

    override fun hasPending(): Boolean = synchronized(lock) {
        pendingRequestIds.isNotEmpty()
    }

    override fun pendingSnapshot(): List<String> = synchronized(lock) {
        pendingRequestIds.toList()
    }

    override fun tryConsumeAutoRetry(requestId: String): Boolean = synchronized(lock) {
        if (requestId in locallyDeletedRequestIds) {
            return@synchronized false
        }
        autoRetriedRequests.add(requestId)
    }

    override fun isDeletedLocally(requestId: String): Boolean = synchronized(lock) {
        requestId in locallyDeletedRequestIds
    }

    override fun onDeletedLocally(requestId: String): Boolean = synchronized(lock) {
        locallyDeletedRequestIds.add(requestId)
        queuedOutbound.remove(requestId)
        autoRetriedRequests.remove(requestId)
        pendingRequestIds.remove(requestId)
    }

    override fun clearAll() {
        synchronized(lock) {
            queuedOutbound.clear()
            pendingRequestIds.clear()
            autoRetriedRequests.clear()
            locallyDeletedRequestIds.clear()
        }
    }

    private fun markPendingLocked(requestId: String): Boolean {
        if (requestId in locallyDeletedRequestIds) {
            return false
        }
        return pendingRequestIds.add(requestId)
    }

    private fun peekNextEligibleEntryLocked(): Pair<String, String>? {
        val iterator = queuedOutbound.entries.iterator()
        while (iterator.hasNext()) {
            val entry = iterator.next()
            if (entry.key in locallyDeletedRequestIds) {
                iterator.remove()
                continue
            }
            return entry.key to entry.value
        }
        return null
    }
}
