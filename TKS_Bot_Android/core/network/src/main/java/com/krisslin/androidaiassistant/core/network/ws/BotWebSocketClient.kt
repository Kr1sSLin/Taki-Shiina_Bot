package com.krisslin.androidaiassistant.core.network.ws

import kotlinx.coroutines.flow.Flow

interface BotWebSocketClient {
    fun connect(token: String)

    /** 手动重连：忽略「同 token 已连接」的去重，强制新建连接。 */
    fun connectForced(token: String) = connect(token)

    /**
     * 连接是否已通过服务端认证、可以安全发送业务帧。
     *
     * 默认 true 以保持既有实现/测试桩的行为；[OkHttpBotWebSocketClient] 会覆盖为
     * 「收到首帧服务端消息（非 auth.expired）后才算就绪」，避免在握手成功但认证
     * 失败被关闭的窗口里丢消息。
     */
    fun isReady(): Boolean = true

    fun disconnect()
    fun send(rawJson: String): Boolean
    val events: Flow<WebSocketEvent>
}

sealed interface WebSocketEvent {
    data object Connected : WebSocketEvent

    /** 已通过服务端认证，可以开始发送/补发业务帧。 */
    data object Ready : WebSocketEvent
    data object Disconnected : WebSocketEvent
    data class Message(val text: String) : WebSocketEvent
    data class Failure(val throwable: Throwable, val statusCode: Int? = null) : WebSocketEvent
}
