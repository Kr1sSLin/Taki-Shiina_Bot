package com.krisslin.androidaiassistant.feature.chat

import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.coroutines.test.StandardTestDispatcher
import kotlinx.coroutines.test.advanceTimeBy
import kotlinx.coroutines.test.advanceUntilIdle
import kotlinx.coroutines.test.runCurrent
import kotlinx.coroutines.test.runTest
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

@OptIn(ExperimentalCoroutinesApi::class)
class OutboundMessageQueueTest {

    @Test
    fun enqueueAndFlush_preservesFifoOrderAndIdempotentRequestIdAcrossReconnectWindow() {
        val dispatcher = StandardTestDispatcher()
        runTest(dispatcher) {
            val queue: OutboundQueueContract = OutboundMessageQueue()
            var isReady = false
            val sentFrames = mutableListOf<String>()
            val flushedCallbacks = mutableListOf<String>()

            queue.enqueue("req-1", """{"request_id":"req-1","text":"first-v1"}""")
            queue.enqueue("req-2", """{"request_id":"req-2","text":"second"}""")
            queue.enqueue("req-1", """{"request_id":"req-1","text":"first-v2"}""")
            queue.enqueue("req-3", """{"request_id":"req-3","text":"third"}""")

            assertTrue(queue.hasQueued())
            assertEquals(3, queue.queuedCount())
            assertEquals(listOf("req-1", "req-2", "req-3"), queue.queuedIds())

            // 连接未就绪时补发必须为空且保留待发队列
            val beforeReady = queue.flush(
                isReady = { isReady },
                sendFrame = { frame ->
                    sentFrames.add(frame)
                    true
                },
                onFlushed = { flushedCallbacks.add(it) }
            )
            assertTrue(beforeReady.isEmpty())
            assertTrue(sentFrames.isEmpty())
            assertEquals(listOf("req-1", "req-2", "req-3"), queue.queuedIds())

            // 模拟 Token 刷新与重连延迟窗口（虚拟时钟推进）
            var flushedAfterReconnect: List<String> = emptyList()
            launch {
                delay(3_000L)
                isReady = true
                flushedAfterReconnect = queue.flush(
                    isReady = { isReady },
                    sendFrame = { frame ->
                        sentFrames.add(frame)
                        true
                    },
                    onFlushed = { requestId ->
                        delay(100L)
                        flushedCallbacks.add(requestId)
                    }
                )
            }

            advanceTimeBy(2_999L)
            runCurrent()
            assertTrue(sentFrames.isEmpty())
            assertEquals(3, queue.queuedCount())

            advanceUntilIdle()

            assertEquals(listOf("req-1", "req-2", "req-3"), flushedAfterReconnect)
            assertEquals(listOf("req-1", "req-2", "req-3"), flushedCallbacks)
            assertEquals(
                listOf(
                    """{"request_id":"req-1","text":"first-v2"}""",
                    """{"request_id":"req-2","text":"second"}""",
                    """{"request_id":"req-3","text":"third"}"""
                ),
                sentFrames
            )
            assertFalse(queue.hasQueued())
            assertEquals(0, queue.queuedCount())
            assertTrue(queue.hasPending())
            assertEquals(listOf("req-1", "req-2", "req-3"), queue.pendingSnapshot())
        }
    }

    @Test
    fun flush_stopsImmediatelyWhenSendFrameReturnsFalseAndResumesOnNextReady() {
        val dispatcher = StandardTestDispatcher()
        runTest(dispatcher) {
            val queue = OutboundMessageQueue()
            queue.enqueue("req-1", "frame-1")
            queue.enqueue("req-2", "frame-2")
            queue.enqueue("req-3", "frame-3")

            val sent = mutableListOf<String>()
            val flushedCallbacks = mutableListOf<String>()
            var failOnFrame2 = true

            val firstPass = queue.flush(
                isReady = { true },
                sendFrame = { frame ->
                    if (failOnFrame2 && frame == "frame-2") {
                        false
                    } else {
                        sent.add(frame)
                        true
                    }
                },
                onFlushed = { flushedCallbacks.add(it) }
            )

            assertEquals(listOf("req-1"), firstPass)
            assertEquals(listOf("frame-1"), sent)
            assertEquals(listOf("req-1"), flushedCallbacks)
            assertEquals(listOf("req-2", "req-3"), queue.queuedIds())
            assertEquals(listOf("req-1"), queue.pendingSnapshot())

            // 连接恢复后继续按原 FIFO 顺序补发剩余项
            failOnFrame2 = false
            val secondPass = queue.flush(
                isReady = { true },
                sendFrame = { frame ->
                    sent.add(frame)
                    true
                },
                onFlushed = { flushedCallbacks.add(it) }
            )

            assertEquals(listOf("req-2", "req-3"), secondPass)
            assertEquals(listOf("frame-1", "frame-2", "frame-3"), sent)
            assertEquals(listOf("req-1", "req-2", "req-3"), flushedCallbacks)
            assertFalse(queue.hasQueued())
            assertEquals(listOf("req-1", "req-2", "req-3"), queue.pendingSnapshot())
        }
    }

    @Test
    fun flush_stopsImmediatelyWhenConnectionDropsMidFlush() {
        val dispatcher = StandardTestDispatcher()
        runTest(dispatcher) {
            val queue = OutboundMessageQueue()
            queue.enqueue("req-1", "frame-1")
            queue.enqueue("req-2", "frame-2")
            queue.enqueue("req-3", "frame-3")

            var isReady = true
            val sent = mutableListOf<String>()

            val firstPass = queue.flush(
                isReady = { isReady },
                sendFrame = { frame ->
                    sent.add(frame)
                    true
                },
                onFlushed = { requestId ->
                    if (requestId == "req-1") {
                        isReady = false
                    }
                }
            )

            assertEquals(listOf("req-1"), firstPass)
            assertEquals(listOf("frame-1"), sent)
            assertEquals(listOf("req-2", "req-3"), queue.queuedIds())
            assertEquals(listOf("req-1"), queue.pendingSnapshot())

            isReady = true
            val secondPass = queue.flush(
                isReady = { isReady },
                sendFrame = { frame ->
                    sent.add(frame)
                    true
                },
                onFlushed = {}
            )

            assertEquals(listOf("req-2", "req-3"), secondPass)
            assertEquals(listOf("frame-1", "frame-2", "frame-3"), sent)
            assertFalse(queue.hasQueued())
        }
    }

    @Test
    fun autoRetry_allowsOnlySingleAutomaticResendPerRequestIdAfter404() {
        val dispatcher = StandardTestDispatcher()
        runTest(dispatcher) {
            val queue = OutboundMessageQueue()
            queue.enqueue("req-404", "frame-404")

            val sent = mutableListOf<String>()
            queue.flush(
                isReady = { true },
                sendFrame = { frame ->
                    sent.add(frame)
                    true
                },
                onFlushed = {}
            )
            assertEquals(listOf("req-404"), queue.pendingSnapshot())

            // 第一次收到 404：允许自动重发一次
            assertTrue(queue.removePending("req-404"))
            assertTrue(queue.tryConsumeAutoRetry("req-404"))
            queue.enqueue("req-404", "frame-404")
            val retried = queue.flush(
                isReady = { true },
                sendFrame = { frame ->
                    sent.add(frame)
                    true
                },
                onFlushed = {}
            )
            assertEquals(listOf("req-404"), retried)
            assertEquals(2, sent.size)

            // 第二次仍收到 404：拒绝再次自动重发，防止死循环
            assertTrue(queue.removePending("req-404"))
            assertFalse(queue.tryConsumeAutoRetry("req-404"))
            assertFalse(queue.tryConsumeAutoRetry("req-404"))

            // 其他 requestId 的自动重发配额互不干扰
            assertTrue(queue.tryConsumeAutoRetry("req-other"))
            assertFalse(queue.tryConsumeAutoRetry("req-other"))
        }
    }

    @Test
    fun onDeletedLocally_removesQueuedAndPendingAndPreventsResurrection() {
        val dispatcher = StandardTestDispatcher()
        runTest(dispatcher) {
            val queue = OutboundMessageQueue()

            // 场景 1：仅在待发队列中（尚未发出）的消息被本地删除
            queue.enqueue("img-queued", "frame-img-queued")
            assertFalse(queue.onDeletedLocally("img-queued"))
            assertTrue(queue.isDeletedLocally("img-queued"))
            assertFalse(queue.hasQueued())
            assertFalse(queue.hasPending())

            // 删除后再次入队、标记在途、消费 404 重发配额均必须被拒绝
            queue.enqueue("img-queued", "frame-img-queued-retry")
            assertFalse(queue.hasQueued())
            assertFalse(queue.markPending("img-queued"))
            assertFalse(queue.hasPending())
            assertFalse(queue.tryConsumeAutoRetry("img-queued"))

            // 场景 2：已在途（pending）的消息被本地删除
            assertTrue(queue.markPending("img-pending"))
            assertFalse(queue.markPending("img-pending"))
            assertTrue(queue.onDeletedLocally("img-pending"))
            assertFalse(queue.onDeletedLocally("img-pending"))
            assertTrue(queue.isDeletedLocally("img-pending"))
            assertFalse(queue.hasPending())
            assertFalse(queue.tryConsumeAutoRetry("img-pending"))
            queue.enqueue("img-pending", "frame-img-pending")

            // 正常未删除消息仍可正常补发
            queue.enqueue("msg-alive", "frame-alive")
            val sent = mutableListOf<String>()
            val flushed = queue.flush(
                isReady = { true },
                sendFrame = { frame ->
                    sent.add(frame)
                    true
                },
                onFlushed = {}
            )
            assertEquals(listOf("msg-alive"), flushed)
            assertEquals(listOf("frame-alive"), sent)
        }
    }

    @Test
    fun flush_skipsMessageDeletedLocallyDuringSuspendedOnFlushedWithoutDeadlock() {
        val dispatcher = StandardTestDispatcher()
        runTest(dispatcher) {
            val queue = OutboundMessageQueue()
            queue.enqueue("req-1", "frame-1")
            queue.enqueue("req-2", "frame-2")
            queue.enqueue("req-3", "frame-3")

            val sent = mutableListOf<String>()
            var flushedResult: List<String> = emptyList()

            val flushJob = launch {
                flushedResult = queue.flush(
                    isReady = { true },
                    sendFrame = { frame ->
                        sent.add(frame)
                        true
                    },
                    onFlushed = { requestId ->
                        // 验证 onFlushed 在锁外运行且当前项已出队并进入 pending
                        assertFalse(requestId in queue.queuedIds())
                        assertTrue(requestId in queue.pendingSnapshot())
                        delay(500L)
                    }
                )
            }

            // 仅执行当前调度使 req-1 发出并在 onFlushed 中挂起
            runCurrent()
            assertEquals(listOf("frame-1"), sent)
            assertEquals(listOf("req-2", "req-3"), queue.queuedIds())

            // 在 onFlushed 挂起期间本地删除 req-2，不得死锁且 req-2 绝不被发送
            assertFalse(queue.onDeletedLocally("req-2"))
            assertTrue(queue.isDeletedLocally("req-2"))

            advanceUntilIdle()
            assertTrue(flushJob.isCompleted)
            assertEquals(listOf("req-1", "req-3"), flushedResult)
            assertEquals(listOf("frame-1", "frame-3"), sent)
            assertEquals(listOf("req-1", "req-3"), queue.pendingSnapshot())
            assertFalse(queue.hasQueued())
        }
    }

    @Test
    fun concurrentFlushCalls_sendEachQueuedMessageAtMostOnceInOrder() {
        val dispatcher = StandardTestDispatcher()
        runTest(dispatcher) {
            val queue = OutboundMessageQueue()
            queue.enqueue("req-1", "frame-1")
            queue.enqueue("req-2", "frame-2")
            queue.enqueue("req-3", "frame-3")

            val sent = mutableListOf<String>()
            var resultA: List<String> = emptyList()
            var resultB: List<String> = emptyList()

            launch {
                resultA = queue.flush(
                    isReady = { true },
                    sendFrame = { frame ->
                        sent.add(frame)
                        true
                    },
                    onFlushed = { delay(200L) }
                )
            }
            launch {
                resultB = queue.flush(
                    isReady = { true },
                    sendFrame = { frame ->
                        sent.add(frame)
                        true
                    },
                    onFlushed = { delay(200L) }
                )
            }

            advanceUntilIdle()

            assertEquals(listOf("frame-1", "frame-2", "frame-3"), sent)
            assertEquals(3, resultA.size + resultB.size)
            assertEquals(setOf("req-1", "req-2", "req-3"), (resultA + resultB).toSet())
            assertFalse(queue.hasQueued())
            assertEquals(listOf("req-1", "req-2", "req-3"), queue.pendingSnapshot())
        }
    }

    @Test
    fun removeQueuedAndClearAll_manageQueueStateAndResetAllInternalSets() {
        val dispatcher = StandardTestDispatcher()
        runTest(dispatcher) {
            val queue = OutboundMessageQueue()
            queue.enqueue("req-1", "frame-1")
            queue.enqueue("req-2", "frame-2")

            // removeQueued 仅移出队列，不记录本地删除墓碑
            assertTrue(queue.removeQueued("req-1"))
            assertFalse(queue.removeQueued("req-1"))
            assertFalse(queue.isDeletedLocally("req-1"))
            queue.enqueue("req-1", "frame-1-again")
            assertEquals(listOf("req-2", "req-1"), queue.queuedIds())

            assertTrue(queue.markPending("req-pending"))
            assertTrue(queue.tryConsumeAutoRetry("req-retried"))
            assertFalse(queue.onDeletedLocally("req-deleted"))

            // clearAll 清空所有集合（包括墓碑与自动重发记录）
            queue.clearAll()

            assertFalse(queue.hasQueued())
            assertEquals(0, queue.queuedCount())
            assertTrue(queue.queuedIds().isEmpty())
            assertFalse(queue.hasPending())
            assertTrue(queue.pendingSnapshot().isEmpty())
            assertFalse(queue.isDeletedLocally("req-deleted"))
            assertTrue(queue.tryConsumeAutoRetry("req-retried"))
            assertTrue(queue.tryConsumeAutoRetry("req-deleted"))

            queue.enqueue("req-deleted", "frame-fresh-session")
            assertEquals(listOf("req-deleted"), queue.queuedIds())
        }
    }
}
