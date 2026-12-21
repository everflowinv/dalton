#!/usr/bin/env bash
# Build a named single-file CLI bundle from a clean `git archive <ref> -- cli`
# export, without mutating the working tree.
#
# Usage:
#   scripts/dalton/cli/build_named_cli.sh <identity.json> <output-dir> [git-ref]
set -euo pipefail

usage() {
  echo "Usage: $0 <identity.json> <output-dir> [git-ref]" >&2
}

if [[ $# -lt 2 || $# -gt 3 ]]; then
  usage
  exit 2
fi

IDENTITY_INPUT="$1"
OUTPUT_INPUT="$2"
GIT_REF="${3:-HEAD}"

if [[ ! -f "$IDENTITY_INPUT" ]]; then
  echo "ERROR: identity file not found: ${IDENTITY_INPUT}" >&2
  exit 1
fi
if [[ -z "$OUTPUT_INPUT" ]]; then
  echo "ERROR: output directory must not be empty" >&2
  exit 2
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../../.." && pwd)"
IDENTITY_FILE="$(cd "$(dirname "$IDENTITY_INPUT")" && pwd)/$(basename "$IDENTITY_INPUT")"

if ! COMMIT="$(git -C "$REPO_ROOT" rev-parse --verify "${GIT_REF}^{commit}" 2>/dev/null)"; then
  echo "ERROR: invalid git ref: ${GIT_REF}" >&2
  exit 1
fi

mkdir -p "$OUTPUT_INPUT"
OUTPUT_DIR="$(cd "$OUTPUT_INPUT" && pwd)"

TMP_DIR="$(mktemp -d)"
cleanup() {
  rm -rf "$TMP_DIR"
}
trap cleanup EXIT

git -C "$REPO_ROOT" archive --format=tar "$COMMIT" -- cli | tar -xf - -C "$TMP_DIR"

CLI_DIR="${TMP_DIR}/cli"
if [[ ! -f "${CLI_DIR}/scripts/configure.mjs" ]]; then
  echo "ERROR: exported cli/ is missing scripts/configure.mjs" >&2
  exit 1
fi

(
  cd "$CLI_DIR"
  # The identity file alone decides the default server baked into the build.
  unset DALTON_CLI_DEFAULT_SERVER
  node scripts/configure.mjs "$IDENTITY_FILE"
  pnpm install --frozen-lockfile
  pnpm run build
)

BUNDLE="${CLI_DIR}/dist/la.mjs"
if [[ ! -f "$BUNDLE" ]]; then
  echo "ERROR: expected build output not found: ${BUNDLE}" >&2
  exit 1
fi

cp "$BUNDLE" "${OUTPUT_DIR}/dalton"
chmod 755 "${OUTPUT_DIR}/dalton"

if command -v sha256sum >/dev/null 2>&1; then
  (cd "$OUTPUT_DIR" && sha256sum dalton > dalton.sha256)
else
  (cd "$OUTPUT_DIR" && shasum -a 256 dalton > dalton.sha256)
fi

echo "Built ${OUTPUT_DIR}/dalton and ${OUTPUT_DIR}/dalton.sha256 from ${GIT_REF} (${COMMIT})"
