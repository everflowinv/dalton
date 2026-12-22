import groovy.json.JsonSlurper
import java.net.URI

data class ClientBuildProfile(
    val profile: String,
    val appName: String,
    val appId: String,
    val fixedOrigin: String,
    val updateFeed: String,
    val allowLanHttp: Boolean,
    val versionName: String,
    val versionCode: Int,
)

object ClientBuildConfig {
    fun resolve(rawJson: String, env: Map<String, String> = emptyMap()): ClientBuildProfile {
        @Suppress("UNCHECKED_CAST")
        val map = JsonSlurper().parseText(rawJson) as? Map<String, Any?>
            ?: throw IllegalArgumentException("Client profile JSON must be an object")

        fun jsonStr(key: String): String? =
            (map[key] as? String)?.trim()?.takeIf { it.isNotEmpty() }

        fun envStr(key: String): String? =
            env[key]?.trim()?.takeIf { it.isNotEmpty() }

        val profile = jsonStr("profile")
            ?: throw IllegalArgumentException("Missing 'profile'")
        val appName = jsonStr("appName")
            ?: throw IllegalArgumentException("Missing 'appName'")
        val appId = jsonStr("appId")
            ?: throw IllegalArgumentException("Missing 'appId'")

        val rawFixedOrigin = envStr("CLIENT_FIXED_ORIGIN") ?: jsonStr("fixedOrigin")
        require(rawFixedOrigin != null || map["fixedOriginRequired"] != true) {
            "CLIENT_FIXED_ORIGIN is required when building profile '$profile'"
        }
        // Derive fixed-server & LAN HTTP policy from whether fixedOrigin is set, not profile name.
        val allowLanHttp = rawFixedOrigin == null
        val fixedOrigin = if (rawFixedOrigin != null) {
            normalizeHttpsOrigin(rawFixedOrigin)
                ?: throw IllegalArgumentException(
                    "Invalid fixedOrigin (must be https://): '$rawFixedOrigin'"
                )
        } else {
            ""
        }

        val rawUpdateFeed = envStr("CLIENT_UPDATE_FEED") ?: jsonStr("updateFeed")
        val updateFeed = if (rawUpdateFeed != null) {
            normalizeHttpsUrl(rawUpdateFeed)
                ?: throw IllegalArgumentException(
                    "CLIENT_UPDATE_FEED must be an https:// URL: '$rawUpdateFeed'"
                )
        } else {
            ""
        }

        val versionName = envStr("CLIENT_VERSION") ?: "0.1.0"
        val versionCode = deriveVersionCode(versionName)

        return ClientBuildProfile(
            profile = profile,
            appName = appName,
            appId = appId,
            fixedOrigin = fixedOrigin,
            updateFeed = updateFeed,
            allowLanHttp = allowLanHttp,
            versionName = versionName,
            versionCode = versionCode,
        )
    }

    /** `https://host[:port]` of a fixed server address, or null when it is not one. */
    fun normalizeHttpsOrigin(raw: String): String? {
        val uri = try {
            URI(raw.trim())
        } catch (_: Exception) {
            return null
        }
        val host = uri.host?.lowercase()?.takeIf { it.isNotBlank() } ?: return null
        if (uri.scheme?.lowercase() != "https" || uri.userInfo != null) return null
        val port = if (uri.port == -1 || uri.port == 443) "" else ":${uri.port}"
        return "https://$host$port"
    }

    fun normalizeHttpsUrl(raw: String): String? {
        val trimmed = raw.trim().trimEnd('/')
        if (trimmed.isEmpty()) return null
        val uri = try {
            URI(trimmed)
        } catch (_: Exception) {
            return null
        }
        return if (uri.scheme?.lowercase() == "https" && !uri.host.isNullOrBlank()) trimmed else null
    }

    fun deriveVersionCode(versionName: String): Int {
        val cleaned = versionName.trim().removePrefix("v").substringBefore('-').substringBefore('+')
        val parts = cleaned.split('.')
        require(parts.isNotEmpty() && parts.size <= 3) {
            "Invalid CLIENT_VERSION '$versionName' (expected major.minor.patch)"
        }
        val major = parts[0].toIntOrNull()
            ?: throw IllegalArgumentException("Invalid major version in CLIENT_VERSION '$versionName'")
        val minor = if (parts.size >= 2) {
            parts[1].toIntOrNull()
                ?: throw IllegalArgumentException("Invalid minor version in CLIENT_VERSION '$versionName'")
        } else 0
        val patch = if (parts.size == 3) {
            parts[2].toIntOrNull()
                ?: throw IllegalArgumentException("Invalid patch version in CLIENT_VERSION '$versionName'")
        } else 0
        require(major in 0..2146 && minor in 0..999 && patch in 0..999) {
            "Version component out of range in CLIENT_VERSION '$versionName'"
        }
        return maxOf(1, major * 1_000_000 + minor * 1_000 + patch)
    }
}
