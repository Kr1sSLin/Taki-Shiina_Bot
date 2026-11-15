import java.net.URI

plugins {
    alias(libs.plugins.android.library)
    alias(libs.plugins.kotlin.android)
    alias(libs.plugins.kotlin.kapt)
    alias(libs.plugins.hilt.android)
}

// Quick Tunnel origins are build inputs, never committed production endpoints.
val devUri = URI(providers.gradleProperty("tksDevOrigin").orElse("https://staging.takishiinabot.top").get())
require(devUri.scheme == "https" && devUri.host != null && devUri.userInfo == null &&
    devUri.rawPath.orEmpty() in listOf("", "/") && devUri.rawQuery == null && devUri.rawFragment == null) {
    "tksDevOrigin must be an HTTPS origin without credentials, path, query or fragment"
}
val devOrigin = "https://${devUri.rawAuthority}"

android {
    namespace = "com.krisslin.androidaiassistant.core.network"
    compileSdk = 34

    defaultConfig {
        minSdk = 26
        buildConfigField("String", "API_BASE_URL", "\"https://takishiinabot.top/api/v1/\"")
        buildConfigField("String", "WS_BASE_URL", "\"wss://takishiinabot.top\"")
    }

    buildTypes {
        debug {
            buildConfigField("String", "API_BASE_URL", "\"$devOrigin/api/v1/\"")
            buildConfigField("String", "WS_BASE_URL", "\"wss://${devUri.rawAuthority}\"")
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    kotlinOptions {
        jvmTarget = "17"
    }

    buildFeatures {
        buildConfig = true
    }
}

dependencies {
    implementation(project(":core:common"))
    implementation(project(":core:database"))
    implementation(libs.androidx.core.ktx)
    implementation(libs.kotlinx.coroutines.android)
    implementation(libs.retrofit)
    implementation(libs.retrofit.gson)
    implementation(libs.okhttp)
    implementation(libs.gson)
    implementation(libs.androidx.security.crypto)
    implementation(libs.hilt.android)
    kapt(libs.hilt.compiler)
    testImplementation("junit:junit:4.13.2")
}

kapt {
    correctErrorTypes = true
}
