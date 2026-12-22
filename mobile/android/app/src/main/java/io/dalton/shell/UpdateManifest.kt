package io.dalton.shell

import java.net.URI

data class UpdateManifest(
    val versionCode: Int,
    val versionName: String,
    val url: String,
    val sha256: String,
    val size: Long?,
) {
    companion object {
        const val MANIFEST_FILENAME = "latest.json"
        private val SHA256_REGEX = Regex("^[0-9a-fA-F]{64}$")

        /**
         * Parses shared `latest.json` and reads the top-level `android` object.
         * Returns null when `android` is absent or null (meaning no Android update).
         */
        fun parse(rawJson: String, manifestUrl: String? = null): UpdateManifest? {
            val root = SimpleJson.parseObject(rawJson)
            if (!root.containsKey("android") || root["android"] == null) {
                return null
            }
            val map = root["android"] as? Map<*, *>
                ?: throw IllegalArgumentException("'android' must be a JSON object")

            val versionCodeNum = map["versionCode"] as? Number
                ?: throw IllegalArgumentException("Missing or invalid 'versionCode'")
            val versionCode = versionCodeNum.toInt()
            require(versionCode > 0 && versionCodeNum.toLong() == versionCode.toLong()) {
                "'versionCode' must be a positive integer"
            }

            val versionName = (map["versionName"] as? String)?.trim()
                ?.takeIf { it.isNotEmpty() }
                ?: throw IllegalArgumentException("Missing or empty 'versionName'")

            val rawUrl = (map["url"] as? String)?.trim()
                ?.takeIf { it.isNotEmpty() }
                ?: throw IllegalArgumentException("Missing or empty 'url'")
            val resolvedUrl = resolveUrl(rawUrl, manifestUrl)
            require(isHttpsUrl(resolvedUrl)) { "Update 'url' must use https://" }

            val sha256 = (map["sha256"] as? String)?.trim()?.lowercase()
                ?: throw IllegalArgumentException("Missing 'sha256'")
            require(SHA256_REGEX.matches(sha256)) {
                "Update 'sha256' must be 64 hex characters"
            }

            val sizeNum = map["size"] as? Number
            val size = if (sizeNum != null) {
                val parsed = sizeNum.toLong()
                require(parsed > 0L) { "Update 'size' must be a positive integer" }
                parsed
            } else {
                null
            }

            return UpdateManifest(
                versionCode = versionCode,
                versionName = versionName,
                url = resolvedUrl,
                sha256 = sha256,
                size = size,
            )
        }

        fun resolveUrl(rawUrl: String, manifestUrl: String?): String {
            val trimmed = rawUrl.trim()
            val parsed = try {
                URI(trimmed)
            } catch (_: Exception) {
                return trimmed
            }
            if (parsed.isAbsolute) return trimmed
            if (manifestUrl.isNullOrBlank()) return trimmed
            return try {
                URI(manifestUrl.trim()).resolve(trimmed).toString()
            } catch (_: Exception) {
                trimmed
            }
        }

        fun isHttpsUrl(raw: String): Boolean {
            val uri = try {
                URI(raw.trim())
            } catch (_: Exception) {
                return false
            }
            return uri.scheme.equals("https", ignoreCase = true) && !uri.host.isNullOrBlank()
        }
    }
}
