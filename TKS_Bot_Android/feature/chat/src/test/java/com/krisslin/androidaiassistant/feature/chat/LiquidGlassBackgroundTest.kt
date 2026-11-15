package com.krisslin.androidaiassistant.feature.chat

import androidx.compose.ui.graphics.Color
import com.krisslin.androidaiassistant.core.ui.takiBackgroundAlpha
import com.krisslin.androidaiassistant.core.ui.takiBackgroundBase
import org.junit.Assert.assertEquals
import org.junit.Test

// 液态玻璃 SVG 设计稿 v2.0：背景 = 底色 + 背景图半透明叠加，聊天页与玻璃取样必须一致
class LiquidGlassBackgroundTest {
    @Test
    fun backgroundMatchesSvgDesign() {
        assertEquals(Color(0xFFF3EDFB), takiBackgroundBase(false))
        assertEquals(Color(0xFF0A0A14), takiBackgroundBase(true))
        assertEquals(0.66f, takiBackgroundAlpha(false))
        assertEquals(0.48f, takiBackgroundAlpha(true))
    }
}
