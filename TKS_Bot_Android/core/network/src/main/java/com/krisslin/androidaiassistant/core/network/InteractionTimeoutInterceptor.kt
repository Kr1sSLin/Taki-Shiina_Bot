package com.krisslin.androidaiassistant.core.network

import okhttp3.Interceptor
import okhttp3.Response
import java.util.concurrent.TimeUnit

/** 礼物请求覆盖服务端最长 120 秒轮次；其它接口沿用客户端原超时。 */
class InteractionTimeoutInterceptor : Interceptor {
    override fun intercept(chain: Interceptor.Chain): Response {
        val request = chain.request()
        val waitingChain = if (request.method == "POST" && request.url.encodedPath.endsWith("/interaction/send")) {
            chain.withReadTimeout(130, TimeUnit.SECONDS)
        } else {
            chain
        }
        return waitingChain.proceed(request)
    }
}
