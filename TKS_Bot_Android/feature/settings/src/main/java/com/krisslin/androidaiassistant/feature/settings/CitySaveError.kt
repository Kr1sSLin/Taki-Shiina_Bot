package com.krisslin.androidaiassistant.feature.settings

import com.google.gson.JsonParser
import retrofit2.HttpException

internal fun citySaveErrorMessage(error: Throwable): String {
    if (error is HttpException && error.code() == 400) {
        val reason = runCatching {
            error.response()?.errorBody()?.use { body ->
                JsonParser.parseString(body.string()).asJsonObject.get("message")?.asString
            }
        }.getOrNull()?.takeIf { it.isNotBlank() }
            ?: "城市格式不正确，请输入城市名称，如北京"
        return "更新失败：$reason"
    }
    return "更新失败：${error.message ?: "请检查网络后重试"}"
}
