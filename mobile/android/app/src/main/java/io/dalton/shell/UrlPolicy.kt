package io.dalton.shell

import java.net.Inet4Address
import java.net.Inet6Address
import java.net.InetAddress
import java.net.URI

enum class NavigationAction {
    ALLOW_IN_WEBVIEW,
    OPEN_EXTERNAL_BROWSER,
    BLOCK,
}

object UrlPolicy {
    private val OAUTH_HOST_HINTS = setOf(
        "accounts.google.com",
        "oauth2.googleapis.com",
        "github.com",
        "login.microsoftonline.com",
        "appleid.apple.com",
    )

    fun normalizeOrigin(raw: String, allowLanHttp: Boolean): String? {
        val trimmed = raw.trim()
        if (trimmed.isEmpty()) return null
        val candidate = if (trimmed.contains("://")) trimmed else "https://$trimmed"
        val uri = try {
            URI(candidate)
        } catch (_: Exception) {
            return null
        }
        val scheme = uri.scheme?.lowercase() ?: return null
        val host = uri.host?.lowercase()?.takeIf { it.isNotBlank() } ?: return null
        if (uri.userInfo != null) return null

        when (scheme) {
            "https" -> Unit
            "http" -> {
                if (!allowLanHttp || !isPrivateOrLoopbackHost(host)) return null
            }
            else -> return null
        }

        val portPart = when {
            uri.port == -1 -> ""
            scheme == "https" && uri.port == 443 -> ""
            scheme == "http" && uri.port == 80 -> ""
            else -> ":${uri.port}"
        }
        val formattedHost = if (host.contains(':') && !host.startsWith("[")) "[$host]" else host
        return "$scheme://$formattedHost$portPart"
    }

    fun isAllowedServerOrigin(raw: String, allowLanHttp: Boolean): Boolean =
        normalizeOrigin(raw, allowLanHttp) != null

    fun isSameOrigin(url: String, serverOrigin: String): Boolean {
        val target = parseHttpUri(url) ?: return false
        val base = parseHttpUri(serverOrigin) ?: return false
        return target.scheme.lowercase() == base.scheme.lowercase() &&
            target.host.lowercase() == base.host.lowercase() &&
            effectivePort(target) == effectivePort(base)
    }

    fun isOAuthUrl(url: String): Boolean {
        val uri = parseHttpUri(url) ?: return false
        val path = uri.path?.lowercase() ?: ""
        val host = uri.host.lowercase()
        val query = uri.rawQuery?.lowercase() ?: ""

        if (path.endsWith("/auth/v1/authorize") && query.contains("redirect_to=")) {
            return true
        }
        if (host in OAUTH_HOST_HINTS) {
            if (host == "accounts.google.com" || host == "oauth2.googleapis.com") return true
            if (path.contains("/oauth") || path.contains("/authorize")) return true
        }
        return false
    }

    fun classifyNavigation(
        url: String,
        serverOrigin: String,
        allowLanHttp: Boolean,
    ): NavigationAction {
        val trimmed = url.trim()
        if (trimmed.isEmpty()) return NavigationAction.BLOCK
        val uri = try {
            URI(trimmed)
        } catch (_: Exception) {
            return NavigationAction.BLOCK
        }
        val scheme = uri.scheme?.lowercase() ?: return NavigationAction.BLOCK
        if (scheme != "http" && scheme != "https") {
            return NavigationAction.BLOCK
        }
        if (uri.host.isNullOrBlank()) return NavigationAction.BLOCK

        if (isOAuthUrl(trimmed)) return NavigationAction.OPEN_EXTERNAL_BROWSER

        if (isSameOrigin(trimmed, serverOrigin)) {
            if (!allowLanHttp && scheme != "https") return NavigationAction.BLOCK
            return NavigationAction.ALLOW_IN_WEBVIEW
        }

        return NavigationAction.OPEN_EXTERNAL_BROWSER
    }

    fun isPrivateOrLoopbackHost(rawHost: String): Boolean {
        val host = rawHost.trim().trim('[', ']').lowercase()
        if (host.isEmpty()) return false
        if (host == "localhost" || host.endsWith(".localhost") || host.endsWith(".local")) return true
        if (host.contains(':')) {
            return isPrivateOrLoopbackIpv6(host)
        }
        // Single-label intranet hostname (no dot, e.g. http://dalton:8000)
        if (!host.contains('.') && Regex("^[a-z0-9-]+$").matches(host)) {
            return true
        }
        val ipv4 = parseIpv4(host) ?: return false
        val b0 = ipv4[0].toInt() and 0xFF
        val b1 = ipv4[1].toInt() and 0xFF
        return b0 == 127 || // loopback
            b0 == 10 || // 10.0.0.0/8
            (b0 == 172 && b1 in 16..31) || // 172.16.0.0/12
            (b0 == 192 && b1 == 168) || // 192.168.0.0/16
            (b0 == 169 && b1 == 254) || // link-local
            (b0 == 100 && b1 in 64..127) // CGNAT / Tailscale
    }

    private fun isPrivateOrLoopbackIpv6(host: String): Boolean {
        val zoneStripped = host.substringBefore('%')
        if (!Regex("^[0-9a-f:.]+$").matches(zoneStripped)) return false
        val addr = try {
            InetAddress.getByName(zoneStripped) as? Inet6Address
        } catch (_: Exception) {
            null
        } ?: return false
        if (addr.isLoopbackAddress || addr.isLinkLocalAddress) return true
        val firstByte = addr.address[0].toInt() and 0xFF
        return (firstByte and 0xFE) == 0xFC // fc00::/7 ULA
    }

    private fun parseIpv4(host: String): ByteArray? {
        val parts = host.split('.')
        if (parts.size != 4) return null
        val bytes = ByteArray(4)
        for (i in 0..3) {
            val v = parts[i].toIntOrNull() ?: return null
            if (v !in 0..255) return null
            bytes[i] = v.toByte()
        }
        return try {
            val addr = InetAddress.getByAddress(bytes)
            if (addr is Inet4Address) bytes else null
        } catch (_: Exception) {
            null
        }
    }

    private fun parseHttpUri(raw: String): URI? {
        val uri = try {
            URI(raw.trim())
        } catch (_: Exception) {
            return null
        }
        val scheme = uri.scheme?.lowercase() ?: return null
        if (scheme != "http" && scheme != "https") return null
        if (uri.host.isNullOrBlank()) return null
        return uri
    }

    private fun effectivePort(uri: URI): Int = when {
        uri.port != -1 -> uri.port
        uri.scheme.equals("https", ignoreCase = true) -> 443
        else -> 80
    }
}
