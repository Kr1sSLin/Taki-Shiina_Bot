package com.krisslin.androidaiassistant.feature.settings

import okhttp3.MediaType.Companion.toMediaType
import okhttp3.ResponseBody.Companion.toResponseBody
import org.junit.Assert.assertEquals
import org.junit.Test
import retrofit2.HttpException
import retrofit2.Response

class CitySaveErrorTest {
    @Test
    fun `server validation message tells user how to correct city`() {
        val body = """{"code":40002,"message":"请输入城市名称，不支持异常标点"}"""
            .toResponseBody("application/json".toMediaType())
        assertEquals("更新失败：请输入城市名称，不支持异常标点", citySaveErrorMessage(HttpException(Response.error<Any>(400, body))))
    }

    @Test
    fun `invalid error body still gives useful city guidance`() {
        val body = "not json".toResponseBody()
        assertEquals("更新失败：城市格式不正确，请输入城市名称，如北京", citySaveErrorMessage(HttpException(Response.error<Any>(400, body))))
    }

    @Test
    fun `network failure remains distinct from invalid input`() {
        assertEquals("更新失败：网络断开", citySaveErrorMessage(java.io.IOException("网络断开")))
    }
}
