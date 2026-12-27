#!/usr/bin/env bash
# Everflow Colima VM wrapper around scripts/standalone/sandbox_firewall.sh.
#
# Installs and runs sandbox egress rules inside the Colima VM via `colima ssh`,
# allowing host gateway ports 8000, 8951, 8962, and 9000 on 192.168.5.2, and
# installs a systemd unit bound to docker.service (PartOf + After).

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="${DALTON_REPO_ROOT:-$(cd "${SCRIPT_DIR}/../../../.." && pwd)}"
FW_SCRIPT="${REPO_ROOT}/scripts/standalone/sandbox_firewall.sh"
COLIMA_CMD="${COLIMA_BIN:-colima}"

HOST_IP="192.168.5.2"
ALLOW_PORTS=(8000 8951 8962 9000)
IFACE="br-langalpha"
REMOTE_SCRIPT_PATH="/usr/local/sbin/sandbox_firewall.sh"
REMOTE_UNIT_PATH="/etc/systemd/system/sandbox-firewall.service"
EXPECT_MODE=""

usage() {
  cat <<'EOF'
Usage: sandbox_firewall_colima.sh {observe|apply|check|remove} [--iface <ifname>] [--expect-mode observe|apply]
EOF
}

if [[ $# -lt 1 ]]; then
  usage >&2
  exit 2
fi

ACTION=""
case "$1" in
  observe|apply|check|remove)
    ACTION="$1"
    shift
    ;;
  -h|--help)
    usage
    exit 0
    ;;
  *)
    echo "ERROR: unknown action '$1' (expected observe, apply, check, or remove)" >&2
    usage >&2
    exit 2
    ;;
esac

while [[ $# -gt 0 ]]; do
  case "$1" in
    --iface)
      if [[ $# -lt 2 ]]; then
        echo "ERROR: --iface requires an interface name" >&2
        exit 2
      fi
      IFACE="$2"
      shift 2
      ;;
    --iface=*)
      IFACE="${1#--iface=}"
      shift
      ;;
    --expect-mode)
      if [[ $# -lt 2 ]]; then
        echo "ERROR: --expect-mode requires observe or apply" >&2
        exit 2
      fi
      EXPECT_MODE="$2"
      shift 2
      ;;
    --expect-mode=*)
      EXPECT_MODE="${1#--expect-mode=}"
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "ERROR: unknown argument: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

case "${IFACE}" in
  *[!A-Za-z0-9_.:-]*|"")
    echo "ERROR: invalid interface name: ${IFACE}" >&2
    exit 2
    ;;
esac

if [[ ! -f "${FW_SCRIPT}" ]]; then
  echo "ERROR: missing ${FW_SCRIPT}" >&2
  exit 1
fi

ALLOW_ARGS=()
ALLOW_STR=""
for port in "${ALLOW_PORTS[@]}"; do
  ALLOW_ARGS+=(--allow "${HOST_IP}:${port}")
  ALLOW_STR="${ALLOW_STR} --allow ${HOST_IP}:${port}"
done

case "${ACTION}" in
  observe|apply)
    UNIT_CONTENT="$(cat <<EOF
[Unit]
Description=Sandbox egress firewall rules
After=docker.service
PartOf=docker.service
Requires=docker.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=${REMOTE_SCRIPT_PATH} ${ACTION} --iface ${IFACE}${ALLOW_STR}

[Install]
WantedBy=docker.service multi-user.target
EOF
)"
    "${COLIMA_CMD}" ssh -- sudo sh -c "cat > ${REMOTE_SCRIPT_PATH} && chmod 0755 ${REMOTE_SCRIPT_PATH}" < "${FW_SCRIPT}"
    printf '%s\n' "${UNIT_CONTENT}" | "${COLIMA_CMD}" ssh -- sudo sh -c "cat > ${REMOTE_UNIT_PATH} && chmod 0644 ${REMOTE_UNIT_PATH}"
    "${COLIMA_CMD}" ssh -- sudo systemctl daemon-reload
    "${COLIMA_CMD}" ssh -- sudo systemctl enable sandbox-firewall.service
    "${COLIMA_CMD}" ssh -- sudo systemctl restart sandbox-firewall.service
    ;;
  check)
    CHECK_ARGS=(check --iface "${IFACE}" "${ALLOW_ARGS[@]}")
    if [[ -n "${EXPECT_MODE}" ]]; then
      CHECK_ARGS+=(--expect-mode "${EXPECT_MODE}")
    fi
    "${COLIMA_CMD}" ssh -- sudo bash -s -- "${CHECK_ARGS[@]}" < "${FW_SCRIPT}"
    ;;
  remove)
    "${COLIMA_CMD}" ssh -- sudo systemctl stop sandbox-firewall.service || true
    "${COLIMA_CMD}" ssh -- sudo bash -s -- remove --iface "${IFACE}" < "${FW_SCRIPT}"
    "${COLIMA_CMD}" ssh -- sudo rm -f "${REMOTE_SCRIPT_PATH}"
    ;;
esac
