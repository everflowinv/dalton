#!/usr/bin/env bash
set -euo pipefail

usage() {
  echo "Usage: $0 <profile> <mac|win>" >&2
  exit 1
}

if [[ $# -ne 2 ]]; then
  usage
fi

profile="$1"
target="$2"

if [[ -z "${profile}" || ! "${profile}" =~ ^[a-z][a-z0-9-]*$ ]]; then
  echo "[build-desktop] Invalid profile name: '${profile}'" >&2
  exit 1
fi

case "${target}" in
  mac|win) ;;
  *)
    echo "[build-desktop] Target platform must be 'mac' or 'win', got '${target}'" >&2
    exit 1
    ;;
esac

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
profile_file="${repo_root}/config/dalton/clients/${profile}.json"
if [[ ! -f "${profile_file}" ]]; then
  echo "[build-desktop] Profile file not found: ${profile_file}" >&2
  exit 1
fi

export CLIENT_PROFILE="${profile}"
export CLIENT_TARGET_PLATFORM="${target}"

cd "${repo_root}/desktop"

out_dir="dist/${profile}/${target}"
# Checks every required input, so a missing one leaves the last build in place.
node scripts/write-build-config.mjs
rm -rf "${out_dir}"
node scripts/make-icons.mjs
node scripts/make-tray-icons.mjs

shopt -s nullglob
if [[ "${target}" == "mac" ]]; then
  node scripts/build.mjs --mac dmg --arm64 --x64
  artifact_glob=("${out_dir}"/*.dmg "${out_dir}"/*.blockmap "${out_dir}"/*.yml)
else
  node scripts/build.mjs --win nsis --x64
  artifact_glob=("${out_dir}"/*.exe "${out_dir}"/*.blockmap "${out_dir}"/*.yml)
fi

echo "[build-desktop] Artifacts in desktop/${out_dir}/:"
found=0
for f in "${artifact_glob[@]}"; do
  found=1
  name="$(basename "${f}")"
  size_bytes="$(wc -c < "${f}" | tr -d ' ')"
  size_human="$(ls -lh "${f}" | awk '{print $5}')"
  if command -v shasum >/dev/null 2>&1; then
    sha="$(shasum -a 256 "${f}" | awk '{print $1}')"
  else
    sha="$(sha256sum "${f}" | awk '{print $1}')"
  fi
  echo "  ${name}  ${size_human} (${size_bytes} bytes)  sha256:${sha}"
done
if [[ "${found}" -eq 0 ]]; then
  echo "[build-desktop] No output artifacts found in desktop/${out_dir}/" >&2
  exit 1
fi
