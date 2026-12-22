package io.dalton.shell

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Test

class UpdateManifestTest {
    private val validSha = "a".repeat(64)
    private val manifestUrl = "https://app.example.com/releases/latest.json"

    @Test
    fun parse_readsAndroidObjectAndRelativeUrl() {
        val raw = """
            {
              "mac": { "version": "1.2.3" },
              "android": {
                "versionCode": 1002003,
                "versionName": "1.2.3",
                "url": "app-1.2.3.apk",
                "sha256": "${validSha.uppercase()}",
                "size": 12345678
              }
            }
        """.trimIndent()
        val manifest = UpdateManifest.parse(raw, manifestUrl)
        assertNotNull(manifest)
        assertEquals(1_002_003, manifest!!.versionCode)
        assertEquals("1.2.3", manifest.versionName)
        assertEquals("https://app.example.com/releases/app-1.2.3.apk", manifest.url)
        assertEquals(validSha, manifest.sha256)
        assertEquals(12345678L, manifest.size)
    }

    @Test
    fun parse_returnsNullWhenAndroidAbsent() {
        assertNull(UpdateManifest.parse("""{ "mac": { "version": "1.2.3" } }""", manifestUrl))
        assertNull(UpdateManifest.parse("""{ "android": null }""", manifestUrl))
    }

    @Test(expected = IllegalArgumentException::class)
    fun parse_rejectsHttpApkUrl() {
        val raw = """
            {
              "android": {
                "versionCode": 2,
                "versionName": "0.2.0",
                "url": "http://app.example.com/app.apk",
                "sha256": "$validSha"
              }
            }
        """.trimIndent()
        UpdateManifest.parse(raw, manifestUrl)
    }

    @Test(expected = IllegalArgumentException::class)
    fun parse_rejectsBadSha256() {
        val raw = """
            {
              "android": {
                "versionCode": 2,
                "versionName": "0.2.0",
                "url": "https://app.example.com/app.apk",
                "sha256": "deadbeef"
              }
            }
        """.trimIndent()
        UpdateManifest.parse(raw, manifestUrl)
    }
}
