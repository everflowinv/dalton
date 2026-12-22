#!/usr/bin/env bash
set -euo pipefail

if [[ $# -lt 1 || $# -gt 1 ]]; then
  echo "Usage: $0 <profile>" >&2
  exit 2
fi

PROFILE="$1"
REPO_ROOT="$(cd "$(dirname "$0")/../../.." && pwd)"
PROFILE_JSON="$REPO_ROOT/config/dalton/clients/${PROFILE}.json"
ANDROID_DIR="$REPO_ROOT/mobile/android"

if [[ ! -f "$PROFILE_JSON" ]]; then
  echo "ERROR: Unknown profile '$PROFILE' (missing $PROFILE_JSON)" >&2
  exit 2
fi

if [[ -z "${JAVA_HOME:-}" && -d "/opt/homebrew/opt/openjdk@17/libexec/openjdk.jdk/Contents/Home" ]]; then
  export JAVA_HOME="/opt/homebrew/opt/openjdk@17/libexec/openjdk.jdk/Contents/Home"
elif [[ -z "${JAVA_HOME:-}" && -d "/opt/homebrew/opt/openjdk@17" ]]; then
  export JAVA_HOME="/opt/homebrew/opt/openjdk@17"
fi

if [[ -z "${ANDROID_HOME:-}" && -d "$HOME/Library/Android/sdk" ]]; then
  export ANDROID_HOME="$HOME/Library/Android/sdk"
fi
if [[ -n "${ANDROID_HOME:-}" && -z "${ANDROID_SDK_ROOT:-}" ]]; then
  export ANDROID_SDK_ROOT="$ANDROID_HOME"
fi

if [[ ! -f "$ANDROID_DIR/gradle/wrapper/gradle-wrapper.jar" ]]; then
  echo "ERROR: Missing $ANDROID_DIR/gradle/wrapper/gradle-wrapper.jar" >&2
  echo "Run 'gradle wrapper --gradle-version 8.13' inside mobile/android once first." >&2
  exit 1
fi

export CLIENT_PROFILE="$PROFILE"

echo "Building unsigned release APK for profile '$PROFILE'..."
(
  cd "$ANDROID_DIR"
  ./gradlew :app:assembleRelease
)

APK_PATH="$ANDROID_DIR/app/build/outputs/apk/release/app-release-unsigned.apk"
if [[ ! -f "$APK_PATH" ]]; then
  echo "ERROR: Expected unsigned APK not found at $APK_PATH" >&2
  exit 1
fi

if command -v shasum >/dev/null 2>&1; then
  APK_SHA256="$(shasum -a 256 "$APK_PATH" | awk '{print $1}')"
elif command -v sha256sum >/dev/null 2>&1; then
  APK_SHA256="$(sha256sum "$APK_PATH" | awk '{print $1}')"
else
  echo "ERROR: Neither shasum nor sha256sum found" >&2
  exit 1
fi

echo "APK:    $APK_PATH"
echo "SHA256: $APK_SHA256"
