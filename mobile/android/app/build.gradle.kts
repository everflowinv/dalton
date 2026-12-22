plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

fun escapeBuildConfigString(value: String): String =
    "\"" + value.replace("\\", "\\\\").replace("\"", "\\\"") + "\""

val clientProfile: String = System.getenv("CLIENT_PROFILE")?.trim()?.takeIf { it.isNotEmpty() } ?: "core"
if (!Regex("^[a-z0-9_-]+$").matches(clientProfile)) {
    throw GradleException("Invalid CLIENT_PROFILE '$clientProfile'")
}

val repoRoot = rootProject.projectDir.parentFile.parentFile
val profileFile = file("$repoRoot/config/dalton/clients/$clientProfile.json")
if (!profileFile.isFile) {
    throw GradleException("Missing client profile config: ${profileFile.absolutePath}")
}

val resolved = ClientBuildConfig.resolve(profileFile.readText(Charsets.UTF_8), System.getenv())

android {
    namespace = "io.dalton.shell"
    compileSdk = 36

    defaultConfig {
        applicationId = resolved.appId
        minSdk = 26
        targetSdk = 36
        versionCode = resolved.versionCode
        versionName = resolved.versionName

        manifestPlaceholders["appName"] = resolved.appName
        manifestPlaceholders["networkSecurityConfig"] =
            if (resolved.allowLanHttp) "@xml/network_security_config_lan" else "@xml/network_security_config_strict"

        buildConfigField("String", "FIXED_ORIGIN", escapeBuildConfigString(resolved.fixedOrigin))
        buildConfigField("String", "UPDATE_FEED", escapeBuildConfigString(resolved.updateFeed))
        buildConfigField("boolean", "ALLOW_LAN_HTTP", resolved.allowLanHttp.toString())
    }

    sourceSets {
        getByName("main") {
            res.srcDir("src/${resolved.profile}/res")
        }
    }

    buildFeatures {
        buildConfig = true
    }

    buildTypes {
        release {
            isMinifyEnabled = false
            isShrinkResources = false
            proguardFiles(
                getDefaultProguardFile("proguard-android-optimize.txt"),
                "proguard-rules.pro"
            )
            // Intentionally unsigned: signing is performed separately via sign_android.sh
        }
        debug {
            isMinifyEnabled = false
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    kotlinOptions {
        jvmTarget = "17"
    }

    testOptions {
        unitTests {
            isReturnDefaultValues = true
        }
    }
}

dependencies {
    implementation("androidx.core:core-ktx:1.15.0")
    implementation("androidx.activity:activity-ktx:1.9.3")
    implementation("androidx.webkit:webkit:1.12.1")

    testImplementation("junit:junit:4.13.2")
}
