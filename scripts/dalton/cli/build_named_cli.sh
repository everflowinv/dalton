#!/usr/bin/env bash
# Build a named single-file CLI bundle from a clean `git archive <ref> -- cli`
# export, without mutating the working tree.
#
# Usage:
#   scripts/dalton/cli/build_named_cli.sh <identity.json> <output-dir> [git-ref] [file-name]
#
# Release assets: dalton-core (scripts/standalone/cli/identity.json) and
# dalton-everflow (scripts/dalton/cli/identity.everflow.json); users rename the
# file to `dalton` when installing. A build given a file name updates itself from
# the asset of that name on the latest Release.
set -euo pipefail

usage() {
  echo "Usage: $0 <identity.json> <output-dir> [git-ref] [file-name]" >&2
}

if [[ $# -lt 2 || $# -gt 4 ]]; then
  usage
  exit 2
fi

IDENTITY_INPUT="$1"
OUTPUT_INPUT="$2"
GIT_REF="${3:-HEAD}"
NAME="${4:-dalton}"
if [[ ! "$NAME" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]]; then
  echo "ERROR: invalid file name: ${NAME}" >&2
  exit 2
fi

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
  if [[ -n "${4:-}" ]]; then
    node -e 'const fs = require("fs"); const [from, to, updateUrl] = process.argv.slice(1);
      fs.writeFileSync(to, JSON.stringify({ ...JSON.parse(fs.readFileSync(from, "utf8")), updateUrl }));' \
      "$IDENTITY_FILE" "${TMP_DIR}/identity.json" "https://github.com/everflowinv/dalton/releases/latest/download/${NAME}"
    IDENTITY_FILE="${TMP_DIR}/identity.json"
  fi
  node scripts/configure.mjs "$IDENTITY_FILE"
  pnpm install --frozen-lockfile
  pnpm run build
)

BUNDLE="${CLI_DIR}/dist/la.mjs"
if [[ ! -f "$BUNDLE" ]]; then
  echo "ERROR: expected build output not found: ${BUNDLE}" >&2
  exit 1
fi

cp "$BUNDLE" "${OUTPUT_DIR}/${NAME}"
chmod 755 "${OUTPUT_DIR}/${NAME}"

if command -v sha256sum >/dev/null 2>&1; then
  (cd "$OUTPUT_DIR" && sha256sum "$NAME" > "${NAME}.sha256")
else
  (cd "$OUTPUT_DIR" && shasum -a 256 "$NAME" > "${NAME}.sha256")
fi

echo "Built ${OUTPUT_DIR}/${NAME} and ${OUTPUT_DIR}/${NAME}.sha256 from ${GIT_REF} (${COMMIT})"
