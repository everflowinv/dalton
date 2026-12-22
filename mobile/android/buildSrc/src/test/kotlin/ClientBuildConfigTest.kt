import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Test

class ClientBuildConfigTest {
    private val coreJson = """
        {
          "profile": "core",
          "appName": "Dalton",
          "appId": "io.dalton.core",
          "fixedOrigin": null,
          "updateFeed": "https://app.example.com/releases/core"
        }
    """.trimIndent()

    private val customFixedJson = """
        {
          "profile": "custom",
          "appName": "Custom",
          "appId": "com.example.custom",
          "fixedOrigin": "https://app.example.com/",
          "updateFeed": null
        }
    """.trimIndent()

    @Test
    fun resolve_derivesAllowLanHttpFromFixedOriginPresence() {
        val openCfg = ClientBuildConfig.resolve(coreJson, emptyMap())
        assertTrue(openCfg.allowLanHttp)
        assertEquals("", openCfg.fixedOrigin)
        assertEquals("https://app.example.com/releases/core", openCfg.updateFeed)
        assertEquals(1_000, openCfg.versionCode)

        val fixedCfg = ClientBuildConfig.resolve(customFixedJson, emptyMap())
        assertFalse(fixedCfg.allowLanHttp)
        assertEquals("https://app.example.com", fixedCfg.fixedOrigin)
        assertEquals("", fixedCfg.updateFeed)

        val envFixed = ClientBuildConfig.resolve(
            coreJson,
            mapOf(
                "CLIENT_FIXED_ORIGIN" to "https://app.example.com:443/chat",
                "CLIENT_UPDATE_FEED" to "https://cdn.example.com/feed/",
                "CLIENT_VERSION" to "1.2.3",
            ),
        )
        assertFalse(envFixed.allowLanHttp)
        assertEquals("https://app.example.com", envFixed.fixedOrigin)
        assertEquals("https://cdn.example.com/feed", envFixed.updateFeed)
        assertEquals(1_002_003, envFixed.versionCode)
    }

    @Test(expected = IllegalArgumentException::class)
    fun resolve_rejectsHttpFixedOrigin() {
        ClientBuildConfig.resolve(
            coreJson,
            mapOf("CLIENT_FIXED_ORIGIN" to "http://app.example.com"),
        )
    }

    @Test
    fun resolve_requiresFixedOriginWhenProfileDeclaresIt() {
        val declared = coreJson.replace("\"fixedOrigin\": null", "\"fixedOriginRequired\": true")
        assertThrows(IllegalArgumentException::class.java) {
            ClientBuildConfig.resolve(declared, mapOf("CLIENT_FIXED_ORIGIN" to "  "))
        }
        val cfg = ClientBuildConfig.resolve(declared, mapOf("CLIENT_FIXED_ORIGIN" to "https://app.example.com:8443"))
        assertEquals("https://app.example.com:8443", cfg.fixedOrigin)
    }

    @Test
    fun deriveVersionCode_handlesValidVersions() {
        assertEquals(1, ClientBuildConfig.deriveVersionCode("0.0.0"))
        assertEquals(1_000, ClientBuildConfig.deriveVersionCode("0.1.0"))
        assertEquals(1_002_003, ClientBuildConfig.deriveVersionCode("v1.2.3-rc.1"))
        assertEquals(2_010_000, ClientBuildConfig.deriveVersionCode("2.10"))
    }

    @Test(expected = IllegalArgumentException::class)
    fun deriveVersionCode_rejectsNonNumeric() {
        ClientBuildConfig.deriveVersionCode("1.x.0")
    }
}
