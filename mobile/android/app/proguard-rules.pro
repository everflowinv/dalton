# Minimal keep rules (minify is currently disabled for the thin shell).
-keepclassmembers class * {
    @android.webkit.JavascriptInterface <methods>;
}
