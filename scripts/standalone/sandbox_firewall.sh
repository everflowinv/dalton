#!/usr/bin/env bash
# Generic Docker sandbox egress firewall manager for Linux hosts.
#
# Does not read .env and contains no product-specific names or addresses.
#
# Usage:
#   sandbox_firewall.sh {observe|apply|check|remove} --iface <ifname> [--allow ip:port ...]
#
# Rule order inside SANDBOX-EGRESS (jumped at position 1 of DOCKER-USER and INPUT):
#   1. Established/related connections allowed
#   2. Explicit --allow ip:port entries allowed (-p tcp -m conntrack --ctorigdst <ip> --ctorigdstport <port>)
#   3. Same-bridge traffic returns to Docker's own rules (-o <iface>), which keep any inter-container isolation
#   4. Private / link-local / CGNAT ranges rejected (or rate-limited LOG in observe mode):
#      169.254.0.0/16, 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16, 100.64.0.0/10
#   5. Everything else returns to caller chain (allowed)
# DNS is handled by Docker's embedded resolver; no separate exception is added.

set -euo pipefail

CHAIN="SANDBOX-EGRESS"
IPTABLES_CMD="${IPTABLES_BIN:-iptables}"
IPTABLES_RESTORE_CMD="${IPTABLES_RESTORE_BIN:-iptables-restore}"
SYSTEMCTL_CMD="${SYSTEMCTL_BIN:-systemctl}"
UNIT_PATH="${SYSTEMD_UNIT_PATH:-/etc/systemd/system/sandbox-firewall.service}"
DENY_CIDRS="169.254.0.0/16 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 100.64.0.0/10"
LOG_PREFIX="sandbox-egress-deny: "

MODE=""
IFACE=""
EXPECT_MODE=""
ALLOW_LIST=()

usage() {
  cat <<'EOF'
Usage: sandbox_firewall.sh {observe|apply|check|remove} --iface <ifname> [--allow ip:port ...] [--expect-mode observe|apply]

Actions:
  observe   Install rules with rate-limited LOG instead of REJECT (non-blocking)
  apply     Install rules with REJECT on restricted IPv4 CIDRs
  check     Verify DOCKER-USER and INPUT jumps are at position 1, rules match, and print counters
  remove    Remove jumps, custom chain, and systemd boot unit (if present)
EOF
}

if [[ $# -lt 1 ]]; then
  usage >&2
  exit 2
fi

case "$1" in
  observe|apply|check|remove)
    MODE="$1"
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
    --allow)
      if [[ $# -lt 2 ]]; then
        echo "ERROR: --allow requires ip:port" >&2
        exit 2
      fi
      ALLOW_LIST+=("$2")
      shift 2
      ;;
    --allow=*)
      ALLOW_LIST+=("${1#--allow=}")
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

if [[ -z "${IFACE}" ]]; then
  echo "ERROR: --iface <ifname> is required" >&2
  exit 2
fi

case "${IFACE}" in
  *[!A-Za-z0-9_.:-]*|"")
    echo "ERROR: invalid interface name: ${IFACE}" >&2
    exit 2
    ;;
esac

if [[ -n "${EXPECT_MODE}" ]] && [[ "${EXPECT_MODE}" != "observe" ]] && [[ "${EXPECT_MODE}" != "apply" ]]; then
  echo "ERROR: invalid --expect-mode '${EXPECT_MODE}' (expected observe or apply)" >&2
  exit 2
fi

validate_allow_entry() {
  local entry="$1"
  local ip="" port="" octet=""
  case "${entry}" in
    *:*) ;;
    *)
      echo "ERROR: invalid --allow entry '${entry}' (expected ipv4:port)" >&2
      exit 2
      ;;
  esac
  ip="${entry%%:*}"
  port="${entry#*:}"
  if [[ "${port}" == *:* ]] || [[ -z "${ip}" ]] || [[ -z "${port}" ]]; then
    echo "ERROR: invalid --allow entry '${entry}' (expected ipv4:port)" >&2
    exit 2
  fi
  case "${port}" in
    ''|*[!0-9]*)
      echo "ERROR: invalid port in --allow '${entry}'" >&2
      exit 2
      ;;
  esac
  if [[ "${port}" -lt 1 ]] || [[ "${port}" -gt 65535 ]]; then
    echo "ERROR: port out of range in --allow '${entry}'" >&2
    exit 2
  fi
  local old_ifs="${IFS}"
  IFS='.'
  set -- ${ip}
  IFS="${old_ifs}"
  if [[ $# -ne 4 ]]; then
    echo "ERROR: invalid IPv4 address in --allow '${entry}'" >&2
    exit 2
  fi
  for octet in "$1" "$2" "$3" "$4"; do
    case "${octet}" in
      ''|*[!0-9]*)
        echo "ERROR: invalid IPv4 octet in --allow '${entry}'" >&2
        exit 2
        ;;
    esac
    if [[ "$((10#${octet}))" -lt 0 ]] || [[ "$((10#${octet}))" -gt 255 ]]; then
      echo "ERROR: IPv4 octet out of range in --allow '${entry}'" >&2
      exit 2
    fi
  done
}

if [[ "${#ALLOW_LIST[@]}" -gt 0 ]]; then
  for allow_item in "${ALLOW_LIST[@]}"; do
    validate_allow_entry "${allow_item}"
  done
fi

ipt() {
  "${IPTABLES_CMD}" -w "$@"
}

require_docker_user_chain() {
  if ! ipt -n -L DOCKER-USER >/dev/null 2>&1; then
    echo "ERROR: iptables chain 'DOCKER-USER' does not exist. Start Docker (with iptables management enabled) before running sandbox_firewall.sh." >&2
    exit 1
  fi
}

delete_jump_rules() {
  local parent="$1"
  while ipt -C "${parent}" -i "${IFACE}" -j "${CHAIN}" >/dev/null 2>&1; do
    ipt -D "${parent}" -i "${IFACE}" -j "${CHAIN}"
  done
}

build_expected_rules() {
  local target_mode="$1"
  local entry="" ip="" port="" cidr=""
  printf '%s\n' "-A ${CHAIN} -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT"
  if [[ "${#ALLOW_LIST[@]}" -gt 0 ]]; then
    for entry in "${ALLOW_LIST[@]}"; do
      ip="${entry%%:*}"
      port="${entry#*:}"
      printf '%s\n' "-A ${CHAIN} -p tcp -m conntrack --ctorigdst ${ip} --ctorigdstport ${port} -j ACCEPT"
    done
  fi
  # Same-bridge traffic: Docker decides (ACCEPT here would bypass enable_icc=false)
  printf '%s\n' "-A ${CHAIN} -o ${IFACE} -j RETURN"
  for cidr in ${DENY_CIDRS}; do
    if [[ "${target_mode}" == "observe" ]]; then
      printf '%s\n' "-A ${CHAIN} -d ${cidr} -m limit --limit 10/min --limit-burst 20 -j LOG --log-prefix \"${LOG_PREFIX}\""
    else
      printf '%s\n' "-A ${CHAIN} -d ${cidr} -j REJECT --reject-with icmp-port-unreachable"
    fi
  done
  printf '%s\n' "-A ${CHAIN} -j RETURN"
}

apply_rules() {
  local target_mode="$1"
  require_docker_user_chain

  # Atomically flush and replace SANDBOX-EGRESS using the exact same ruleset text as check.
  {
    printf '%s\n' "*filter"
    printf '%s\n' ":${CHAIN} - [0:0]"
    build_expected_rules "${target_mode}"
    printf '%s\n' "COMMIT"
  } | "${IPTABLES_RESTORE_CMD}" -w --noflush

  # Idempotently place jump rules at position 1 of DOCKER-USER and INPUT.
  delete_jump_rules DOCKER-USER
  ipt -I DOCKER-USER 1 -i "${IFACE}" -j "${CHAIN}"

  delete_jump_rules INPUT
  ipt -I INPUT 1 -i "${IFACE}" -j "${CHAIN}"

  echo "OK: sandbox firewall ${target_mode} applied (chain=${CHAIN}, iface=${IFACE})"
}

check_first_jump() {
  local parent="$1"
  local rules_out="" first_rule="" expected_rule="-A ${parent} -i ${IFACE} -j ${CHAIN}"
  if ! rules_out="$(ipt -S "${parent}" 2>/dev/null)"; then
    echo "FAIL: cannot read chain ${parent}" >&2
    return 1
  fi
  first_rule="$(printf '%s\n' "${rules_out}" | grep "^-A ${parent} " | head -n 1 || true)"
  if [[ "${first_rule}" != "${expected_rule}" ]]; then
    echo "FAIL: ${parent} rule 1 mismatch (expected '${expected_rule}', got '${first_rule:-<none>}')" >&2
    return 1
  fi
  return 0
}

check_rules() {
  require_docker_user_chain

  local ok=1
  if ! check_first_jump DOCKER-USER; then
    ok=0
  fi
  if ! check_first_jump INPUT; then
    ok=0
  fi

  if ! ipt -n -L "${CHAIN}" >/dev/null 2>&1; then
    echo "FAIL: chain ${CHAIN} does not exist" >&2
    exit 1
  fi

  local actual_raw="" expected_mode="${EXPECT_MODE:-apply}" expected_raw=""
  # Some iptables versions print a /32 after --ctorigdst.
  actual_raw="$(ipt -S "${CHAIN}" | grep "^-A ${CHAIN} " | sed 's#\(--ctorigdst [0-9.]*\)/32#\1#' || true)"
  expected_raw="$(build_expected_rules "${expected_mode}")"

  local matched_mode=""
  if [[ "${actual_raw}" == "${expected_raw}" ]]; then
    matched_mode="${expected_mode}"
  else
    echo "FAIL: ${CHAIN} rules do not match expected ${expected_mode} ruleset" >&2
    echo "--- expected (${expected_mode}) ---" >&2
    printf '%s\n' "${expected_raw}" >&2
    echo "--- actual ---" >&2
    printf '%s\n' "${actual_raw}" >&2
    ok=0
  fi

  echo "=== ${CHAIN} hit counters ==="
  ipt -L "${CHAIN}" -n -v --line-numbers || ok=0

  if [[ "${ok}" != "1" ]]; then
    exit 1
  fi
  echo "OK: sandbox firewall check passed (mode=${matched_mode}, chain=${CHAIN}, iface=${IFACE})"
}

remove_rules() {
  if ipt -n -L DOCKER-USER >/dev/null 2>&1; then
    delete_jump_rules DOCKER-USER
  fi
  if ipt -n -L INPUT >/dev/null 2>&1; then
    delete_jump_rules INPUT
  fi
  if ipt -n -L "${CHAIN}" >/dev/null 2>&1; then
    ipt -F "${CHAIN}"
    ipt -X "${CHAIN}"
  fi
  if [[ -f "${UNIT_PATH}" ]]; then
    local unit_name=""
    unit_name="$(basename "${UNIT_PATH}")"
    if command -v "${SYSTEMCTL_CMD}" >/dev/null 2>&1; then
      "${SYSTEMCTL_CMD}" disable "${unit_name}" >/dev/null 2>&1 || true
    fi
    rm -f "${UNIT_PATH}"
    if command -v "${SYSTEMCTL_CMD}" >/dev/null 2>&1; then
      "${SYSTEMCTL_CMD}" daemon-reload >/dev/null 2>&1 || true
    fi
  fi
  echo "OK: sandbox firewall removed (chain=${CHAIN}, iface=${IFACE})"
}

case "${MODE}" in
  observe|apply)
    apply_rules "${MODE}"
    ;;
  check)
    check_rules
    ;;
  remove)
    remove_rules
    ;;
esac
