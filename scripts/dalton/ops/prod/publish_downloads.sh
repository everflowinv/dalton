#!/usr/bin/env bash
# Publish client installers and update manifests into var/dalton/downloads/,
# which the edge serves at /downloads/.
#
# Usage:
#   scripts/dalton/ops/prod/publish_downloads.sh <artifacts-dir> <version> [dest-dir]
#
# Installers go in first and latest.json last, so a manifest never names a file
# that is not there yet. A published file name is cached for a year, so the same
# name with other bytes is refused: build a new version instead. Old versions stay.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../../.." && pwd)"
SRC_DIR="${1:-}"
VERSION="${2:-}"
DEST_DIR="${3:-${REPO_ROOT}/var/dalton/downloads}"

if [ ! -d "$SRC_DIR" ] || [ -z "$VERSION" ]; then
  echo "usage: publish_downloads.sh <artifacts-dir> <version> [dest-dir]" >&2
  exit 1
fi
if ! [[ "$VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
  echo "ERROR: invalid version '${VERSION}' (expected X.Y.Z)" >&2
  exit 1
fi

mkdir -p "${DEST_DIR}/versions"
# Beside the served folder: same disk, so each move is atomic, and never served.
STAGE_DIR="$(mktemp -d "${DEST_DIR%/}.staging.XXXXXX")"
trap 'rm -rf "$STAGE_DIR"' EXIT

while IFS= read -r -d '' file; do
  base="$(basename "$file")"
  if [[ "$base" != latest*.yml && "$base" != *"$VERSION"* ]]; then
    echo "ERROR: artifact filename '${base}' does not contain version '${VERSION}'" >&2
    exit 1
  fi
  if [ -e "${STAGE_DIR}/${base}" ]; then
    echo "ERROR: duplicate artifact filename '${base}' in ${SRC_DIR}" >&2
    exit 1
  fi
  cp -- "$file" "${STAGE_DIR}/${base}"
  if [[ "$base" != latest*.yml && -e "${DEST_DIR}/${base}" ]] && ! cmp -s "${STAGE_DIR}/${base}" "${DEST_DIR}/${base}"; then
    echo "ERROR: '${base}' already exists in ${DEST_DIR} with different content" >&2
    exit 1
  fi
done < <(find "$SRC_DIR" -type f \( -name '*.dmg' -o -name '*.exe' -o -name '*.blockmap' -o -name '*.apk' \
  -o -name latest-mac.yml -o -name latest.yml \) -print0)

# Refuses a folder with no installer.
node "${REPO_ROOT}/desktop/scripts/make-release-index.mjs" "$STAGE_DIR" "$VERSION" --extended >/dev/null

find "$STAGE_DIR" -type f -exec chmod 0644 {} +
# A loop, since find reports success when an -exec mv fails: stop before any list names a missing file.
while IFS= read -r -d '' file; do
  mv -f -- "$file" "$DEST_DIR/"
done < <(find "$STAGE_DIR" -maxdepth 1 -type f ! -name 'latest*' -print0)
while IFS= read -r -d '' file; do
  mv -f -- "$file" "$DEST_DIR/"
done < <(find "$STAGE_DIR" -maxdepth 1 -type f -name 'latest*.yml' -print0)
mv -f -- "${STAGE_DIR}/versions/${VERSION}.json" "${DEST_DIR}/versions/"
mv -f -- "${STAGE_DIR}/latest.json" "$DEST_DIR/"
echo "[publish] ${VERSION} is live in ${DEST_DIR}"
