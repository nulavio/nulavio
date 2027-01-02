// Root of the Nulavio Companion build. Modules: nv1 (protocol library), app (Android).

// The Android Gradle plugin names versions of these libraries that have published advisories. The
// constraints raise them to fixed ones, on the build's own classpath and on the one Android lint runs
// with. None of this is in the APK, whose classpath is app/gradle.lockfile. On each plugin update, drop
// the lines the plugin no longer needs (docs/security/dependency-updates.md).
buildscript {
    val fixedBuildTools =
        listOf(
            "com.google.guava:guava:33.8.0-jre",
            "org.apache.commons:commons-lang3:3.22.0",
            "org.apache.httpcomponents:httpclient:4.5.14",
            "org.bitbucket.b_c:jose4j:0.9.7",
            "org.bouncycastle:bcpkix-jdk18on:1.87",
            "org.bouncycastle:bcprov-jdk18on:1.87",
            "org.jdom:jdom2:2.0.6.1",
            "org.jetbrains.kotlin:kotlin-gradle-plugin:2.4.21",
        )
    extra["fixedBuildTools"] = fixedBuildTools // for the subprojects block below
    dependencies {
        constraints {
            fixedBuildTools.forEach { classpath(it) }
        }
    }
}

plugins {
    id("com.android.application") version "9.5.3" apply false
}

subprojects {
    configurations.matching { it.name == "androidLintTool" }.configureEach {
        (rootProject.extra["fixedBuildTools"] as List<*>).forEach {
            dependencyConstraints.add(project.dependencies.constraints.create(it as String))
        }
    }
}
