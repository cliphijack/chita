import java.util.Properties

plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

val localProps = Properties().apply {
    val lp = rootProject.file("local.properties")
    if (lp.isFile) {
        lp.inputStream().use { load(it) }
    }
}
val defaultBridgeUrl = localProps.getProperty("CHITA_DEFAULT_BRIDGE_URL", "").trim()

android {
    namespace = "com.cliphijack.chita"
    compileSdk = 34

    defaultConfig {
        applicationId = "com.cliphijack.chita"
        minSdk = 26
        targetSdk = 34
        versionCode = 9
        versionName = "1.8"
        buildConfigField("String", "DEFAULT_BRIDGE_URL", "\"$defaultBridgeUrl\"")
    }

    buildFeatures {
        buildConfig = true
    }

    buildTypes {
        release {
            isMinifyEnabled = false
            proguardFiles(
                getDefaultProguardFile("proguard-android-optimize.txt"),
                "proguard-rules.pro"
            )
        }
        debug {
            isDebuggable = true
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    kotlinOptions {
        jvmTarget = "17"
    }
}

dependencies {
    implementation("androidx.core:core-ktx:1.12.0")
    implementation("androidx.appcompat:appcompat:1.6.1")
    testImplementation("junit:junit:4.13.2")
}
