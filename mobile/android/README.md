# Android Thin Shell

Minimal Kotlin + Android System WebView wrapper (`minSdk 26`, `targetSdk 36`) with no cross-platform framework and no Google Play Services dependencies. Both profiles (`core` and `everflow`) read from `config/dalton/clients/<profile>.json`.

## Prerequisites

- JDK 17 (e.g. `/opt/homebrew/opt/openjdk@17`)
- Android SDK with platform `android-36` and `build-tools` (e.g. `~/Library/Android/sdk`)
- Gradle wrapper (`8.13`) is already committed under `gradle/wrapper/`.

## Build (unsigned release APK)

```bash
# Core build (user enters server address on first run; LAN http:// and user CAs allowed)
CLIENT_VERSION=0.1.0 \
  scripts/dalton/clients/build_android.sh core

# Everflow build (CLIENT_FIXED_ORIGIN is required and must be https://)
CLIENT_FIXED_ORIGIN=https://app.example.com \
CLIENT_UPDATE_FEED=https://app.example.com/releases \
CLIENT_VERSION=0.1.0 \
  scripts/dalton/clients/build_android.sh everflow
```

Optional environment variables (override the profile JSON when set):
- `CLIENT_FIXED_ORIGIN`: Fixed server origin (`https://...`; required for `everflow`). When present, LAN `http://` is disabled automatically.
- `CLIENT_UPDATE_FEED`: HTTPS base URL hosting the shared `latest.json`.
- `CLIENT_VERSION`: Semantic version string (e.g. `1.2.3`). Integer `versionCode` is derived as `major * 1_000_000 + minor * 1_000 + patch` (minimum `1`).

Outside the error screen, Core users can change the server address by clearing app data in system settings.

The script outputs `mobile/android/app/build/outputs/apk/release/app-release-unsigned.apk` and prints its SHA-256.

## Sign

Signing runs separately via `apksigner`. Passwords are passed via `apksigner`'s `file:` syntax and never appear in CLI arguments or logs; keystore path and alias are read from files referenced by environment variables without logging them:

```bash
ANDROID_KEYSTORE_PATH_FILE=/path/to/keystore_path.txt \
ANDROID_KEYSTORE_PASS_FILE=/path/to/keystore_pass.txt \
ANDROID_KEY_ALIAS_FILE=/path/to/key_alias.txt \
ANDROID_KEY_PASS_FILE=/path/to/key_pass.txt \
  scripts/dalton/clients/sign_android.sh \
  mobile/android/app/build/outputs/apk/release/app-release-unsigned.apk \
  dist/android/app-release.apk
```

## Publish Updates

Upload the signed APK alongside the shared `latest.json` at your HTTPS `CLIENT_UPDATE_FEED` base URL. Android reads the top-level `android` object (`url` may be relative to `latest.json`; if `android` is absent or null, no update is offered):

```json
{
  "android": {
    "versionCode": 1002003,
    "versionName": "1.2.3",
    "url": "app-1.2.3.apk",
    "sha256": "<64-char lowercase hex sha256>",
    "size": 12345678
  }
}
```

Both the feed URL and resolved APK `url` must use `https://`. The app checks at most once every 6 hours while in the foreground (on failure it waits for the next interval or next cold start), verifies SHA-256, optional `size`, package name, version code, and signing certificates before invoking the system installer, and remembers pending installs across settings authorization or process restarts.

## Unit Tests

```bash
cd mobile/android && ./gradlew :buildSrc:test :app:testReleaseUnitTest
```
