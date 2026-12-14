package com.krisslin.androidaiassistant.core.network

import okhttp3.Interceptor
import okhttp3.Response
import java.util.concurrent.TimeUnit

/** 礼物与 HTTP 聊天请求覆盖服务端最长 120 秒轮次（130s 超时）；其它接口沿用客户端原超时。 */
class InteractionTimeoutInterceptor : Interceptor {
    override fun intercept(chain: Interceptor.Chain): Response {
        val request = chain.request()
        val path = request.url.encodedPath
        val waitingChain = if (
            request.method == "POST" &&
            (path.endsWith("/interaction/send") || path.endsWith("/chat"))
        ) {
            chain.withReadTimeout(130, TimeUnit.SECONDS)
        } else {
            chain
        }
        return waitingChain.proceed(request)
    }
}
