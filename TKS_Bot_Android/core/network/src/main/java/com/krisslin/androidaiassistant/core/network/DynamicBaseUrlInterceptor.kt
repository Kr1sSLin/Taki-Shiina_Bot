package com.krisslin.androidaiassistant.core.network

import okhttp3.Interceptor
import okhttp3.Response
import javax.inject.Inject
import javax.inject.Singleton

/**
 * 动态域名改写拦截器：将发往编译期默认后端域名的 Retrofit 请求透明切换到
 * [ServerEndpointStore] 当前保存的 scheme/host/port，无需重建 Retrofit 单例。
 */
@Singleton
class DynamicBaseUrlInterceptor @Inject constructor(
    private val serverEndpointStore: ServerEndpointStore
) : Interceptor {
    override fun intercept(chain: Interceptor.Chain): Response {
        val original = chain.request()
        if (!original.url.host.equals(serverEndpointStore.compiledApiHost, ignoreCase = true)) {
            return chain.proceed(original)
        }
        val target = serverEndpointStore.currentApiHttpUrl()
        if (original.url.scheme == target.scheme &&
            original.url.host == target.host &&
            original.url.port == target.port
        ) {
            return chain.proceed(original)
        }
        val rewritten = original.url.newBuilder()
            .scheme(target.scheme)
            .host(target.host)
            .port(target.port)
            .build()
        return chain.proceed(original.newBuilder().url(rewritten).build())
    }
}
