package com.krisslin.androidaiassistant.core.network.ws

import com.google.gson.Gson
import com.google.gson.JsonParser
import kotlinx.coroutines.Job
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import okio.ByteString
import org.junit.Assert.*
import org.junit.Test
import java.util.concurrent.atomic.AtomicReference

class OkHttpBotWebSocketClientTest {
    @Test fun parsesUnsolicitedReplyWithoutRequestId() {
        val parser = IncomingMessageParser(Gson())
        for (kind in listOf("proactive", "greeting")) {
            val frame = parser.parse(
                """{"type":"chat.reply.stream","payload":{"done":true,"delta":"","messageId":"p1","messageKind":"$kind","requestIds":[],"finalContent":"早。"}}"""
            ) as IncomingMessage.ReplyStream
            assertNull(frame.requestId)
            assertTrue(frame.payload.requestIds.orEmpty().isEmpty())
            assertEquals("p1", frame.payload.messageId)
            assertEquals(kind, frame.payload.messageKind)
        }
    }

    private class Socket : WebSocket {
        val frames = mutableListOf<String>()
        var cancelled = false
        override fun request() = Request.Builder().url("http://127.0.0.1/").build()
        override fun queueSize() = 0L
        override fun send(text: String): Boolean { frames += text; return true }
        override fun send(bytes: ByteString) = true
        override fun close(code: Int, reason: String?) = true
        override fun cancel() { cancelled = true }
    }

    private fun field(client: OkHttpBotWebSocketClient, name: String) =
        client.javaClass.getDeclaredField(name).apply { isAccessible = true }

    private fun listener(client: OkHttpBotWebSocketClient, generation: Long): WebSocketListener =
        client.javaClass.getDeclaredMethod("listener", Long::class.javaPrimitiveType).apply { isAccessible = true }
            .invoke(client, generation) as WebSocketListener

    @Suppress("UNCHECKED_CAST")
    private fun socketRef(client: OkHttpBotWebSocketClient) = field(client, "wsRef").get(client) as AtomicReference<WebSocket?>

    @Test fun matchingPongResetsButStaleCallbacksCannotKeepNewConnectionAlive() {
        val client = OkHttpBotWebSocketClient(OkHttpClient())
        val socket = Socket()
        try {
            socketRef(client).set(socket)
            val current = listener(client, 0)
            val old = listener(client, -1)
            assertTrue(client.heartbeatTick(socket))
            val ping = JsonParser.parseString(socket.frames.last()).asJsonObject.getAsJsonObject("payload").get("timestamp").asLong
            current.onMessage(socket, """{"type":"pong","pingTimestamp":$ping}""")
            repeat(3) { assertTrue(client.heartbeatTick(socket)) }
            old.onMessage(Socket(), """{"type":"pong"}""")
            old.onFailure(Socket(), IllegalStateException("old socket"), null)
            old.onClosed(Socket(), 1006, "old socket")
            current.onMessage(socket, """{"type":"pong","pingTimestamp":-123}""")
            assertSame(socket, socketRef(client).get())
            assertFalse(client.heartbeatTick(socket))
            assertTrue(socket.cancelled)
            assertNull(socketRef(client).get())
        } finally { client.disconnect() }
    }

    @Test fun readinessRequiresAServerFrameAndDropsOnAuthExpired() {
        // 握手成功（onOpen）并不代表已认证：必须收到服务端首帧才算可发送；
        // auth.expired 会把就绪状态打回 false，避免在将被关闭的连接上丢消息。
        val client = OkHttpBotWebSocketClient(OkHttpClient())
        val socket = Socket()
        try {
            socketRef(client).set(socket)
            val current = listener(client, 0)
            assertFalse(client.isReady())
            current.onMessage(socket, """{"type":"pong","timestamp":1}""")
            assertTrue(client.isReady())
            current.onMessage(socket, """{"type":"auth.expired","payload":{"reason":"invalid_token"}}""")
            assertFalse(client.isReady())
        } finally { client.disconnect() }
    }

    @Test fun connectIsDeduplicatedForTheSameLiveToken() {
        val client = OkHttpBotWebSocketClient(OkHttpClient())
        val socket = Socket()
        try {
            field(client, "latestToken").set(client, "shared-token")
            socketRef(client).set(socket)
            client.connect("shared-token") // 已连接且 token 相同：不应重建连接
            assertSame(socket, socketRef(client).get())
            assertFalse(socket.cancelled)
        } finally { client.disconnect() }
    }
}
