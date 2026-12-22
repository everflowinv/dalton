#!/usr/bin/env bash
set +x
set -euo pipefail

if [[ $# -ne 2 ]]; then
  echo "Usage: $0 <unsigned-apk> <output-apk>" >&2
  exit 2
fi

INPUT_APK="$1"
OUTPUT_APK="$2"

if [[ ! -f "$INPUT_APK" ]]; then
  echo "ERROR: Input APK not found: $INPUT_APK" >&2
  exit 2
fi

# Resolve keystore path and secrets strictly from files pointed to by env vars.
: "${ANDROID_KEYSTORE_PATH_FILE:?Set ANDROID_KEYSTORE_PATH_FILE to a file containing the keystore path}"
: "${ANDROID_KEYSTORE_PASS_FILE:?Set ANDROID_KEYSTORE_PASS_FILE to a file containing the keystore password}"

if [[ ! -r "$ANDROID_KEYSTORE_PATH_FILE" ]]; then
  echo "ERROR: ANDROID_KEYSTORE_PATH_FILE is not readable" >&2
  exit 2
fi
if [[ ! -r "$ANDROID_KEYSTORE_PASS_FILE" ]]; then
  echo "ERROR: ANDROID_KEYSTORE_PASS_FILE is not readable" >&2
  exit 2
fi

KS_PATH="$(head -n 1 "$ANDROID_KEYSTORE_PATH_FILE" | tr -d '\r\n')"
if [[ -z "$KS_PATH" || ! -r "$KS_PATH" ]]; then
  echo "ERROR: Keystore referenced by ANDROID_KEYSTORE_PATH_FILE is missing or unreadable" >&2
  exit 2
fi

SDK_ROOT="${ANDROID_HOME:-${ANDROID_SDK_ROOT:-$HOME/Library/Android/sdk}}"
find_build_tool() {
  local tool="$1"
  if command -v "$tool" >/dev/null 2>&1; then
    command -v "$tool"
    return 0
  fi
  if [[ -d "$SDK_ROOT/build-tools" ]]; then
    local found
    found="$(find "$SDK_ROOT/build-tools" -maxdepth 2 -type f -name "$tool" | sort -V | tail -n 1)"
    if [[ -n "$found" && -x "$found" ]]; then
      echo "$found"
      return 0
    fi
  fi
  return 1
}

APKSIGNER="$(find_build_tool apksigner)" || {
  echo "ERROR: apksigner not found in PATH or $SDK_ROOT/build-tools" >&2
  exit 1
}
ZIPALIGN="$(find_build_tool zipalign || true)"

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

WORK_APK="$INPUT_APK"
if [[ -n "$ZIPALIGN" ]]; then
  WORK_APK="$TMP_DIR/aligned.apk"
  "$ZIPALIGN" -p -f 4 "$INPUT_APK" "$WORK_APK"
fi

# Pass passwords via file: so they never enter process arguments or logs.
SIGN_ARGS=(
  sign
  --ks "$KS_PATH"
  --ks-pass "file:$ANDROID_KEYSTORE_PASS_FILE"
)

if [[ -n "${ANDROID_KEY_PASS_FILE:-}" ]]; then
  if [[ ! -r "$ANDROID_KEY_PASS_FILE" ]]; then
    echo "ERROR: ANDROID_KEY_PASS_FILE is not readable" >&2
    exit 2
  fi
  SIGN_ARGS+=(--key-pass "file:$ANDROID_KEY_PASS_FILE")
fi

if [[ -n "${ANDROID_KEY_ALIAS_FILE:-}" ]]; then
  if [[ ! -r "$ANDROID_KEY_ALIAS_FILE" ]]; then
    echo "ERROR: ANDROID_KEY_ALIAS_FILE is not readable" >&2
    exit 2
  fi
  KEY_ALIAS="$(head -n 1 "$ANDROID_KEY_ALIAS_FILE" | tr -d '\r\n')"
  if [[ -n "$KEY_ALIAS" ]]; then
    SIGN_ARGS+=(--ks-key-alias "$KEY_ALIAS")
  fi
fi

mkdir -p "$(dirname "$OUTPUT_APK")"
SIGN_ARGS+=(--out "$OUTPUT_APK" "$WORK_APK")

"$APKSIGNER" "${SIGN_ARGS[@]}"
"$APKSIGNER" verify "$OUTPUT_APK" >/dev/null

if command -v shasum >/dev/null 2>&1; then
  APK_SHA256="$(shasum -a 256 "$OUTPUT_APK" | awk '{print $1}')"
elif command -v sha256sum >/dev/null 2>&1; then
  APK_SHA256="$(sha256sum "$OUTPUT_APK" | awk '{print $1}')"
else
  echo "ERROR: Neither shasum nor sha256sum found" >&2
  exit 1
fi

echo "SIGNED_APK: $OUTPUT_APK"
echo "SHA256:     $APK_SHA256"
