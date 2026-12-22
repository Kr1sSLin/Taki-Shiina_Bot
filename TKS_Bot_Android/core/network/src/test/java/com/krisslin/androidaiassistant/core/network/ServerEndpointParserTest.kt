package com.krisslin.androidaiassistant.core.network

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class ServerEndpointParserTest {
    @Test
    fun `parses bare domain with https and wss derivation`() {
        val parsed = ServerEndpointParser.parse("takishiinabot.top").getOrThrow()
        assertEquals("https://takishiinabot.top", parsed.origin)
        assertEquals("takishiinabot.top", parsed.displayDomain)
        assertEquals("https://takishiinabot.top/api/v1/", parsed.apiBaseUrl)
        assertEquals("wss://takishiinabot.top", parsed.wsBaseUrl)
        assertEquals("https://takishiinabot.top/healthz", parsed.healthzUrl)
        assertFalse(parsed.isPlaintext)
    }

    @Test
    fun `parses full http url with port and marks plaintext`() {
        val parsed = ServerEndpointParser.parse("http://192.168.1.10:8000/api/v1/").getOrThrow()
        assertEquals("http://192.168.1.10:8000", parsed.origin)
        assertEquals("192.168.1.10:8000", parsed.displayDomain)
        assertEquals("http://192.168.1.10:8000/api/v1/", parsed.apiBaseUrl)
        assertEquals("ws://192.168.1.10:8000", parsed.wsBaseUrl)
        assertTrue(parsed.isPlaintext)
    }

    @Test
    fun `rejects empty or invalid or credentialed urls`() {
        assertTrue(ServerEndpointParser.parse("   ").isFailure)
        assertTrue(ServerEndpointParser.parse("ftp://takishiinabot.top").isFailure)
        assertTrue(ServerEndpointParser.parse("https://user:pass@takishiinabot.top").isFailure)
        assertTrue(ServerEndpointParser.parse("not-a-domain").isFailure)
    }
}
