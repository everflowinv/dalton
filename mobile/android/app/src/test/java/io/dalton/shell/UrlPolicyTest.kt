package io.dalton.shell

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class UrlPolicyTest {
    private val server = "https://app.example.com"

    @Test
    fun normalizeOrigin_enforcesHttpsForFixedServer() {
        assertEquals("https://app.example.com", UrlPolicy.normalizeOrigin("https://app.example.com/", allowLanHttp = false))
        assertEquals("https://app.example.com", UrlPolicy.normalizeOrigin("HTTPS://APP.EXAMPLE.COM:443/chat", allowLanHttp = false))
        assertEquals("https://app.example.com:8443", UrlPolicy.normalizeOrigin("https://app.example.com:8443", allowLanHttp = false))
        assertNull(UrlPolicy.normalizeOrigin("http://app.example.com", allowLanHttp = false))
        assertNull(UrlPolicy.normalizeOrigin("http://192.168.1.10:8000", allowLanHttp = false))
        assertNull(UrlPolicy.normalizeOrigin("javascript:alert(1)", allowLanHttp = false))
    }

    @Test
    fun normalizeOrigin_allowsLanHttpForCoreOnly() {
        assertEquals("http://192.168.1.10:8000", UrlPolicy.normalizeOrigin("http://192.168.1.10:8000/", allowLanHttp = true))
        assertEquals("http://10.0.0.5", UrlPolicy.normalizeOrigin("http://10.0.0.5:80", allowLanHttp = true))
        assertEquals("http://172.16.4.2:3000", UrlPolicy.normalizeOrigin("http://172.16.4.2:3000", allowLanHttp = true))
        assertEquals("http://localhost:5173", UrlPolicy.normalizeOrigin("http://localhost:5173", allowLanHttp = true))
        assertEquals("http://nas.local:8080", UrlPolicy.normalizeOrigin("http://nas.local:8080", allowLanHttp = true))
        assertEquals("http://127.0.0.1:8000", UrlPolicy.normalizeOrigin("http://127.0.0.1:8000", allowLanHttp = true))
        assertNull(UrlPolicy.normalizeOrigin("http://app.example.com", allowLanHttp = true))
        assertNull(UrlPolicy.normalizeOrigin("http://8.8.8.8:8000", allowLanHttp = true))
    }

    @Test
    fun isPrivateOrLoopbackHost_distinguishesPublicDomainsFromIpv6() {
        assertFalse(UrlPolicy.isPrivateOrLoopbackHost("fc2.com"))
        assertFalse(UrlPolicy.isPrivateOrLoopbackHost("fd.example.com"))
        assertFalse(UrlPolicy.isPrivateOrLoopbackHost("fe80.example.com"))
        assertFalse(UrlPolicy.isPrivateOrLoopbackHost("2001:4860:4860::8888"))
        assertNull(UrlPolicy.normalizeOrigin("http://fc2.com", allowLanHttp = true))
        assertNull(UrlPolicy.normalizeOrigin("http://fd.example.com", allowLanHttp = true))
        assertNull(UrlPolicy.normalizeOrigin("http://[2001:4860:4860::8888]:8000", allowLanHttp = true))

        assertTrue(UrlPolicy.isPrivateOrLoopbackHost("::1"))
        assertTrue(UrlPolicy.isPrivateOrLoopbackHost("fe80::1"))
        assertTrue(UrlPolicy.isPrivateOrLoopbackHost("fc00::1"))
        assertTrue(UrlPolicy.isPrivateOrLoopbackHost("fd12:3456:789a::1"))
        assertEquals("http://[::1]:8000", UrlPolicy.normalizeOrigin("http://[::1]:8000/", allowLanHttp = true))
        assertEquals(
            "http://[fd12:3456:789a::1]:8000",
            UrlPolicy.normalizeOrigin("http://[fd12:3456:789a::1]:8000", allowLanHttp = true),
        )
    }

    @Test
    fun classifyNavigation_keepsSameOriginAndSendsOthersExternal() {
        assertEquals(
            NavigationAction.ALLOW_IN_WEBVIEW,
            UrlPolicy.classifyNavigation("https://app.example.com/workspaces/1", server, allowLanHttp = false),
        )
        assertEquals(
            NavigationAction.ALLOW_IN_WEBVIEW,
            UrlPolicy.classifyNavigation("https://app.example.com:443/settings", server, allowLanHttp = false),
        )
        assertEquals(
            NavigationAction.OPEN_EXTERNAL_BROWSER,
            UrlPolicy.classifyNavigation("https://docs.example.org/guide", server, allowLanHttp = false),
        )
        assertEquals(
            NavigationAction.OPEN_EXTERNAL_BROWSER,
            UrlPolicy.classifyNavigation("https://app.example.com:8443/other", server, allowLanHttp = false),
        )
        assertEquals(
            NavigationAction.OPEN_EXTERNAL_BROWSER,
            UrlPolicy.classifyNavigation("https://app.example.com/auth/v1/authorize?provider=google&redirect_to=https://app.example.com/callback", server, allowLanHttp = false),
        )
        assertEquals(
            NavigationAction.OPEN_EXTERNAL_BROWSER,
            UrlPolicy.classifyNavigation("https://accounts.google.com/o/oauth2/v2/auth?client_id=x", server, allowLanHttp = false),
        )
        assertEquals(
            NavigationAction.BLOCK,
            UrlPolicy.classifyNavigation("file:///etc/passwd", server, allowLanHttp = false),
        )
        assertEquals(
            NavigationAction.BLOCK,
            UrlPolicy.classifyNavigation("javascript:alert(1)", server, allowLanHttp = false),
        )
        assertEquals(
            NavigationAction.BLOCK,
            UrlPolicy.classifyNavigation("intent://evil/#Intent;end", server, allowLanHttp = false),
        )
        assertFalse(UrlPolicy.isSameOrigin("https://app.example.com.evil.com/a", server))
        assertTrue(UrlPolicy.isSameOrigin("https://APP.example.com/a", server))
    }
}
