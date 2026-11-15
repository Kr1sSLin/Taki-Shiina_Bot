package com.krisslin.androidaiassistant.feature.history

import org.junit.Assert.assertEquals
import org.junit.Test

class NotificationTimestampTest {
    @Test
    fun `missing and invalid timestamps never display epoch time`() {
        assertEquals("--", formatTimestamp(0))
        assertEquals("--", formatTimestamp(-1))
    }
}
