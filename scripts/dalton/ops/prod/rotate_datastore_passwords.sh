#!/usr/bin/env bash
# Everflow production password rotation for PostgreSQL and Redis.
# Default: read-only preflight + plan. Pass --apply during a quiet window to execute.
# Compatible with macOS Bash 3.2 under `set -euo pipefail`.

set -euo pipefail
set -E
{ set +x; set +v; } 2>/dev/null
umask 077

ROTATE_SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROTATE_REPO_ROOT="${DALTON_REPO_ROOT:-$(cd "${ROTATE_SCRIPT_DIR}/../../../.." && pwd)}"
cd "${ROTATE_REPO_ROOT}"

DEPLOY_SCRIPT="${ROTATE_SCRIPT_DIR}/deploy_main.sh"
WAIT_IDLE_SCRIPT="${DALTON_WAIT_IDLE_SCRIPT:-${ROTATE_SCRIPT_DIR}/wait_backend_idle.sh}"
PG_INCR_BACKUP_SCRIPT="${DALTON_PG_INCREMENTAL_BACKUP_SCRIPT:-${ROTATE_SCRIPT_DIR}/pg_incremental_backup.sh}"
CONFIG_BACKUP_SCRIPT="${ROTATE_SCRIPT_DIR}/dalton_config_git_backup.sh"
DOTENV_STRICT_PY="${ROTATE_REPO_ROOT}/scripts/dalton/ops/dotenv_strict.py"

ENV_FILE="${ROTATE_REPO_ROOT}/.env"
OFFSITE_ENV_FILE="${DALTON_OFFSITE_BACKUP_ENV_FILE:-${HOME:-/tmp}/.config/dalton/offsite-backup.env}"
ENV_ARCHIVE_DIR="${HOME:-/tmp}/Backups/dalton/env-rotate"
LAUNCH_AGENTS_DIR="${DALTON_LAUNCH_AGENTS_DIR:-${HOME:-/tmp}/Library/LaunchAgents}"
WATCHDOG_LABEL="com.dalton.backend-watchdog"
WATCHDOG_PLIST="${LAUNCH_AGENTS_DIR}/${WATCHDOG_LABEL}.plist"
RESEARCH_HOST_LABEL="${DALTON_RESEARCH_HOST_LABEL:-com.dalton.research-host}"
RESEARCH_HOST_PLIST="${DALTON_RESEARCH_HOST_PLIST_FILE:-${LAUNCH_AGENTS_DIR}/${RESEARCH_HOST_LABEL}.plist}"
RESEARCH_HOST_ENV_FILE="${DALTON_RESEARCH_HOST_ENV_FILE:-${HOME:-/tmp}/.config/dalton/research-host.env}"
RESEARCH_HOST_PORT="${DALTON_RESEARCH_HOST_PORT:-8951}"
BACKEND_PORT="${BACKEND_PORT:-8000}"
PG_CONTAINER="${DALTON_POSTGRES_CONTAINER:-dalton-langalpha-postgres-1}"
BACKEND_CONTAINER="${DALTON_BACKEND_CONTAINER:-dalton-langalpha-backend-1}"
PG_LOCAL_USER="postgres"

MAX_WAIT_SECONDS="${ROTATE_MAX_WAIT_SECONDS:-600}"
HEALTH_TIMEOUT_S="${ROTATE_HEALTH_TIMEOUT_S:-180}"
HEALTH_POLL_S="${ROTATE_HEALTH_POLL_S:-2}"
BACKUP_RETRY_DELAY_S="${ROTATE_BACKUP_RETRY_DELAY_S:-5}"
APPLY=0
STALE_DS_VARS="DB_PASSWORD REDIS_PASSWORD REDIS_URL POSTGRES_PASSWORD DATABASE_URL DALTON_BACKUP_PG_DSN"

usage() {
  cat <<'EOF'
Usage: rotate_datastore_passwords.sh [--apply] [--max-wait-seconds N]
Uses the repository .env exclusively (set DALTON_REPO_ROOT to override repository root).
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --apply) APPLY=1; shift ;;
    --max-wait-seconds)
      [[ $# -ge 2 ]] || { echo "ERROR: --max-wait-seconds requires an integer" >&2; exit 2; }
      MAX_WAIT_SECONDS="$2"; shift 2 ;;
    --max-wait-seconds=*) MAX_WAIT_SECONDS="${1#--max-wait-seconds=}"; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "ERROR: unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
done

case "${MAX_WAIT_SECONDS}" in
  ''|*[!0-9]*) echo "ERROR: --max-wait-seconds must be a non-negative integer" >&2; exit 2 ;;
esac

[[ -f "${DEPLOY_SCRIPT}" ]] || { echo "ERROR: missing ${DEPLOY_SCRIPT}" >&2; exit 1; }
DALTON_REPO_ROOT="${ROTATE_REPO_ROOT}" \
DALTON_DEPLOY_LIB_ONLY=1 \
DALTON_RESEARCH_HOST_PLIST_FILE="${RESEARCH_HOST_PLIST}" \
DALTON_RESEARCH_HOST_ENV_FILE="${RESEARCH_HOST_ENV_FILE}" \
DALTON_RESEARCH_HOST_PORT="${RESEARCH_HOST_PORT}" \
source "${DEPLOY_SCRIPT}"
unset DALTON_DEPLOY_LIB_ONLY
set -euo pipefail
{ set +x; set +v; } 2>/dev/null

REPO_ROOT="${ROTATE_REPO_ROOT}"
SCRIPT_DIR="${ROTATE_SCRIPT_DIR}"
GUI_DOMAIN="gui/$(id -u)"

IN_PRECHECK=1
ROTATION_COMPLETED=0
ROLLBACK_STARTED=0
SECRET_DIR=""
ENV_BACKUP_PATH=""
GATE_PAUSED=0
GATE_REV=""
WATCHDOG_WAS_LOADED=0
WATCHDOG_STOPPED=0
RESEARCH_HOST_WAS_LOADED=0
RESEARCH_HOST_DRAINED=0
RESEARCH_HOST_STOPPED=0
RESEARCH_HOST_STARTED_IN_STEP8=0
BACKEND_STOPPED=0
PG_PW_CHANGED=0
ENV_REWRITTEN=0
CONTAINERS_RECREATED=0
PROJECT_NAME=""
DB_USER_VAL="postgres"
DB_NAME_VAL="postgres"
REDIS_PORT_VAL="6379"
HAS_PLAINTEXT_REDIS_URL=0
PY_BIN=""

log_step() { printf '%s [rotate-datastore] %s\n' "$(date '+%F %T')" "$*"; }
log_err()  { printf '%s [rotate-datastore] ERROR: %s\n' "$(date '+%F %T')" "$*" >&2; }

compose_unenv() {
  local -a u_args=()
  local v=""
  for v in ${STALE_DS_VARS}; do u_args+=(-u "${v}"); done
  env "${u_args[@]}" docker compose -p "${PROJECT_NAME}" \
    -f "${REPO_ROOT}/docker-compose.yml" \
    -f "${REPO_ROOT}/docker-compose.dalton.yml" \
    --env-file "${ENV_FILE}" "$@"
}

run_py_with_clean_env() {
  local mode="$1"; shift
  "${PY_BIN}" -B - "${mode}" "${DOTENV_STRICT_PY}" "${ENV_FILE}" "${RESEARCH_HOST_ENV_FILE}" "${STALE_DS_VARS}" "$@" <<'PY'
import importlib.util, os, sys
from pathlib import Path

mode, strict_path, env_path, rh_env_path, stale_csv = sys.argv[1:6]
extra = sys.argv[6:]
spec = importlib.util.spec_from_file_location("dotenv_strict", strict_path)
strict = importlib.util.module_from_spec(spec)
spec.loader.exec_module(strict)

env_vals = strict.parse_dotenv_file(Path(env_path))
clean_env = {k: v for k, v in os.environ.items() if k not in set(stale_csv.split())}

if mode == "gate":
    tok = (env_vals.get("INTERNAL_SERVICE_TOKEN") or "").strip()
    if not tok:
        print("missing INTERNAL_SERVICE_TOKEN in .env", file=sys.stderr)
        sys.exit(1)
    clean_env["INTERNAL_SERVICE_TOKEN"] = tok
    os.execvpe(sys.executable, [sys.executable, "-B", "-m", "src.dalton.maintenance_gate", *extra], clean_env)

if mode == "rh_db":
    code = (
        "import os, sys, psycopg\n"
        "from src.dalton.research_host.__main__ import load_shared_and_host_env\n"
        "from src.dalton.pg_config import resolve_pg_dsn\n"
        "env = dict(os.environ)\n"
        "load_shared_and_host_env(env_file=sys.argv[1], repo_env_file=sys.argv[2], environ=env)\n"
        "dsn = resolve_pg_dsn(env=env, default_host='localhost')\n"
        "with psycopg.connect(dsn, connect_timeout=5) as conn:\n"
        "    with conn.cursor() as cur:\n"
        "        cur.execute('SELECT 1')\n"
        "        assert cur.fetchone()[0] == 1\n"
    )
    os.execvpe(sys.executable, [sys.executable, "-B", "-c", code, rh_env_path, env_path], clean_env)

sys.exit(2)
PY
}

alter_pg_password_from_file() {
  "${PY_BIN}" -B - "${PG_CONTAINER}" "${PG_LOCAL_USER}" "${DB_USER_VAL}" "${DB_NAME_VAL}" "$1" <<'PY'
import subprocess, sys

pg_container, local_user, role_name, db_name, pw_file = sys.argv[1:6]
password = open(pw_file, "r", encoding="utf-8").read().rstrip("\r\n")
if not password or "\x00" in password:
    print("refusing empty or NUL-containing password", file=sys.stderr)
    sys.exit(1)

sql = (
    "SET standard_conforming_strings = on;\n"
    "SET log_statement = 'none';\n"
    "SET log_min_duration_statement = -1;\n"
    "SET log_min_error_statement = 'panic';\n"
    f"ALTER ROLE \"{role_name.replace('\"', '\"\"')}\" WITH PASSWORD '{password.replace(chr(39), chr(39) * 2)}';\n"
)
proc = subprocess.run(
    ["docker", "exec", "-i", pg_container, "psql", "-v", "ON_ERROR_STOP=1", "-U", local_user, "-d", db_name],
    input=sql, text=True, capture_output=True, check=False,
)
if proc.returncode != 0:
    print(f"psql ALTER ROLE failed (exit={proc.returncode})", file=sys.stderr)
    sys.exit(proc.returncode)
PY
}

atomic_write_0600() {
  "${PY_BIN}" -B - "$1" "$2" <<'PY'
import os, sys, tempfile

src, dst = sys.argv[1:3]
data = open(src, "rb").read()
d = os.path.dirname(os.path.abspath(dst))
os.makedirs(d, mode=0o700, exist_ok=True)
fd, tmp = tempfile.mkstemp(dir=d, prefix=".env.rotate.", suffix=".tmp")
try:
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "wb") as out:
        out.write(data); out.flush(); os.fsync(out.fileno())
    os.chmod(tmp, 0o600)
    os.replace(tmp, dst)
except Exception:
    try: os.unlink(tmp)
    except OSError: pass
    raise
PY
}

rewrite_env_atomic() {
  "${PY_BIN}" -B - "${DOTENV_STRICT_PY}" "${ENV_FILE}" "${SECRET_DIR}/new_db_pw" "${SECRET_DIR}/new_redis_pw" <<'PY'
import importlib.util, os, re, sys, tempfile
from urllib.parse import quote, urlsplit, urlunsplit

strict_path, env_path, db_pw_file, redis_pw_file = sys.argv[1:5]
spec = importlib.util.spec_from_file_location("dotenv_strict", strict_path)
strict = importlib.util.module_from_spec(spec); spec.loader.exec_module(strict)

new_db_pw = open(db_pw_file, encoding="utf-8").read().rstrip("\r\n")
new_redis_pw = open(redis_pw_file, encoding="utf-8").read().rstrip("\r\n")
assign_re = re.compile(r"^([ \t]*(?:export[ \t]+)?)([A-Za-z_][A-Za-z0-9_]*)([ \t]*=[ \t]*)(.*)$")

def replace_redis_url_pw(raw_val: str, new_pw: str) -> str:
    s = raw_val.strip()
    qc, inner, tail = "", s, ""
    if len(s) >= 2 and s[0] in ("'", '"') and s[0] in s[1:]:
        qc, end = s[0], s.find(s[0], 1)
        inner, tail = s[1:end], s[end + 1:]
    elif " #" in s:
        idx = s.find(" #")
        inner, tail = s[:idx].rstrip(), s[idx:]
    if "${" in inner:
        return raw_val
    p = urlsplit(inner)
    if p.scheme not in ("redis", "rediss") or not p.hostname:
        raise ValueError("unsupported REDIS_URL format")
    user = f"{p.username}:" if p.username is not None else ":"
    host = f"[{p.hostname}]" if ":" in p.hostname else p.hostname
    port = f":{p.port}" if p.port is not None else ""
    out = urlunsplit((p.scheme, f"{user}{quote(new_pw, safe='')}@{host}{port}", p.path, p.query, p.fragment))
    return f"{qc}{out}{qc}{tail}" if qc else f"{out}{tail}"

saw_db = saw_redis = False
out_lines: list[str] = []
for line in open(env_path, encoding="utf-8").read().splitlines(keepends=True):
    eol = "\r\n" if line.endswith("\r\n") else ("\n" if line.endswith("\n") else "")
    body = line[:-len(eol)] if eol else line
    m = assign_re.match(body)
    if m:
        prefix, key, eq, val = m.groups()
        if key == "DB_PASSWORD":
            out_lines.append(f"{prefix}{key}{eq}{new_db_pw}{eol}"); saw_db = True; continue
        if key == "REDIS_PASSWORD":
            out_lines.append(f"{prefix}{key}{eq}{new_redis_pw}{eol}"); saw_redis = True; continue
        if key == "REDIS_URL" and "${" not in val:
            out_lines.append(f"{prefix}{key}{eq}{replace_redis_url_pw(val, new_redis_pw)}{eol}"); continue
    out_lines.append(line)

if not (saw_db and saw_redis):
    print("DB_PASSWORD or REDIS_PASSWORD missing in .env", file=sys.stderr); sys.exit(1)

new_text = "".join(out_lines)
parsed = strict.parse_dotenv_text(new_text)
if parsed.get("DB_PASSWORD") != new_db_pw or parsed.get("REDIS_PASSWORD") != new_redis_pw:
    print("rewritten .env validation mismatch", file=sys.stderr); sys.exit(1)

d = os.path.dirname(os.path.abspath(env_path))
fd, tmp = tempfile.mkstemp(dir=d, prefix=".env.rotate.", suffix=".tmp")
try:
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "wb") as out:
        out.write(new_text.encode("utf-8")); out.flush(); os.fsync(out.fileno())
    os.chmod(tmp, 0o600)
    os.replace(tmp, env_path)
except Exception:
    try: os.unlink(tmp)
    except OSError: pass
    raise
PY
}

generate_secret_files() {
  "${PY_BIN}" -B - "${SECRET_DIR}/new_db_pw" "${SECRET_DIR}/new_redis_pw" <<'PY'
import os, secrets, sys
for path in sys.argv[1:3]:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(secrets.token_hex(32)); fh.flush(); os.fsync(fh.fileno())
PY
}

build_tcp_verify_payload() {
  "${PY_BIN}" -B - "${SECRET_DIR}" "${DB_USER_VAL}" "${DB_NAME_VAL}" "${REDIS_PORT_VAL}" <<'PY'
import json, os, sys
sec_dir, db_user, db_name, redis_port = sys.argv[1:5]
rd = lambda n: open(os.path.join(sec_dir, n), encoding="utf-8").read().rstrip("\r\n")
print(json.dumps({
    "db_host": "postgres", "db_port": 5432, "db_name": db_name, "db_user": db_user,
    "old_db_pw": rd("old_db_pw"), "new_db_pw": rd("new_db_pw"),
    "redis_host": "redis", "redis_port": int(redis_port),
    "old_redis_pw": rd("old_redis_pw"), "new_redis_pw": rd("new_redis_pw"),
}))
PY
}

verify_compose_tcp_auth() {
  local payload="" verify_out=""
  payload="$(build_tcp_verify_payload)"
  local remote_py='
import json, socket, sys, psycopg
cfg = json.loads(sys.stdin.read())
with psycopg.connect(host=cfg["db_host"], port=cfg["db_port"], dbname=cfg["db_name"], user=cfg["db_user"], password=cfg["new_db_pw"], connect_timeout=5) as c:
    with c.cursor() as cur:
        cur.execute("SELECT 1")
        assert cur.fetchone()[0] == 1
try:
    c = psycopg.connect(host=cfg["db_host"], port=cfg["db_port"], dbname=cfg["db_name"], user=cfg["db_user"], password=cfg["old_db_pw"], connect_timeout=5)
    c.close()
    sys.stderr.write("pg_old_auth_still_accepted\n"); sys.exit(1)
except psycopg.OperationalError as exc:
    sqlstate = getattr(exc, "sqlstate", None)
    if sqlstate != "28P01" and "password authentication failed" not in str(exc).lower():
        sys.stderr.write("pg_old_check_not_auth_failure\n"); sys.exit(1)
def redis_auth_ping(host, port, pw):
    enc = lambda s: (b"$" + str(len(s.encode())).encode() + b"\r\n" + s.encode() + b"\r\n")
    with socket.create_connection((host, port), timeout=5) as sock:
        sock.settimeout(5)
        sock.sendall(b"*2\r\n" + enc("AUTH") + enc(pw))
        resp = sock.recv(256).decode("utf-8", errors="replace").strip()
        if resp.startswith("+"):
            sock.sendall(b"*1\r\n$4\r\nPING\r\n")
            return sock.recv(256).decode("utf-8", errors="replace").strip().startswith("+PONG"), "ok"
        low = resp.lower()
        is_auth_err = resp.startswith("-WRONGPASS") or (resp.startswith("-ERR") and any(w in low for w in ("invalid", "wrong", "auth", "password")))
        return False, ("auth_rejected" if is_auth_err else "unexpected_error")
if not redis_auth_ping(cfg["redis_host"], cfg["redis_port"], cfg["new_redis_pw"])[0]:
    sys.stderr.write("redis_new_auth_failed\n"); sys.exit(1)
ok_old, reason_old = redis_auth_ping(cfg["redis_host"], cfg["redis_port"], cfg["old_redis_pw"])
if ok_old or reason_old != "auth_rejected":
    sys.stderr.write(f"redis_old_check_failed:{reason_old}\n"); sys.exit(1)
print("tcp_auth_verified")
'
  if ! verify_out="$(printf '%s' "${payload}" | compose_unenv exec -T backend /app/.venv/bin/python -c "${remote_py}" 2>&1)"; then
    log_err "compose TCP auth verification failed"
    return 1
  fi
  [[ "${verify_out}" == *"tcp_auth_verified"* ]] || { log_err "compose TCP auth verification did not confirm success"; return 1; }
  log_step "TCP auth verified from compose network (Postgres & Redis: new accepted, old rejected)"
}

wait_backend_health() {
  local deadline=$(( $(date +%s) + HEALTH_TIMEOUT_S )) code="000"
  while true; do
    code="$(curl -q -sS --noproxy '*' --max-time 5 -o /dev/null -w '%{http_code}' "http://127.0.0.1:${BACKEND_PORT}/health" 2>/dev/null || echo 000)"
    [[ "${code}" == "200" ]] && { log_step "backend /health ok (HTTP 200)"; return 0; }
    [[ "$(date +%s)" -ge "${deadline}" ]] && { log_err "backend /health failed within ${HEALTH_TIMEOUT_S}s (last HTTP ${code})"; return 1; }
    [[ "${HEALTH_POLL_S}" -gt 0 ]] && sleep "${HEALTH_POLL_S}"
  done
}

verify_research_host_db_connection() {
  if ! run_py_with_clean_env rh_db >/dev/null 2>&1; then
    log_err "research-host DB connection verification failed"
    return 1
  fi
  log_step "research-host DB read-only query (SELECT 1) ok"
}

maintenance_gate_set() {
  local out="" rev=""
  out="$(run_py_with_clean_env gate set --paused "$1" --reason "$2" --operation rotate_datastore_passwords 2>&1)" \
    || { log_err "maintenance_gate set --paused $1 failed"; return 1; }
  rev="$(printf '%s' "${out}" | "${PY_BIN}" -B -c 'import json,sys; print(json.load(sys.stdin).get("revision",""))' 2>/dev/null || true)"
  case "${rev}" in ''|*[!0-9]*) log_err "maintenance_gate returned invalid revision"; return 1 ;; esac
  GATE_REV="${rev}"
}

maintenance_gate_verify() {
  local -a extra=()
  [[ "${2:-0}" == "1" ]] && extra+=(--allow-unavailable)
  run_py_with_clean_env gate verify-container \
    --expected-revision "${GATE_REV}" --expected-paused "$1" \
    --backend-url "http://127.0.0.1:${BACKEND_PORT}" \
    --container-name "${BACKEND_CONTAINER}" \
    ${extra[@]+"${extra[@]}"} >/dev/null 2>&1
}

restore_watchdog_if_needed() {
  if [[ "${WATCHDOG_STOPPED}" == "1" ]]; then
    if _is_launchd_service_loaded "${WATCHDOG_LABEL}"; then
      WATCHDOG_STOPPED=0
      return 0
    fi
    log_step "Restoring watchdog (${WATCHDOG_LABEL})..."
    launchctl bootstrap "${GUI_DOMAIN}" "${WATCHDOG_PLIST}" >/dev/null 2>&1 \
      || { log_err "FAILED to restore watchdog (${WATCHDOG_LABEL})"; return 1; }
    WATCHDOG_STOPPED=0
    log_step "watchdog restored"
  fi
}

restore_research_host_for_rollback() {
  if [[ "${RESEARCH_HOST_STARTED_IN_STEP8}" == "1" ]]; then
    log_step "Rollback: restarting research-host (${RESEARCH_HOST_LABEL}) with restored .env..."
    if _is_launchd_service_loaded "${RESEARCH_HOST_LABEL}"; then
      launchctl kickstart -k "${GUI_DOMAIN}/${RESEARCH_HOST_LABEL}" >/dev/null 2>&1 || return 1
    else
      launchctl bootstrap "${GUI_DOMAIN}" "${RESEARCH_HOST_PLIST}" >/dev/null 2>&1 || return 1
    fi
    RESEARCH_HOST_STARTED_IN_STEP8=0
    RESEARCH_HOST_STOPPED=0
    RESEARCH_HOST_DRAINED=0
    wait_research_host_health "${HEALTH_TIMEOUT_S}" || return 1
    verify_research_host_db_connection
    return
  fi
  if [[ "${RESEARCH_HOST_STOPPED}" == "1" ]] || [[ "${RESEARCH_HOST_DRAINED}" == "1" ]]; then
    if ! _is_launchd_service_loaded "${RESEARCH_HOST_LABEL}"; then
      log_step "Starting research-host (${RESEARCH_HOST_LABEL})..."
      launchctl bootstrap "${GUI_DOMAIN}" "${RESEARCH_HOST_PLIST}" >/dev/null 2>&1 || return 1
      wait_research_host_health "${HEALTH_TIMEOUT_S}" || return 1
      verify_research_host_db_connection || return 1
    elif [[ "${RESEARCH_HOST_DRAINED}" == "1" ]]; then
      log_step "Undraining research-host..."
      undrain_research_host >/dev/null 2>&1 || return 1
    fi
    RESEARCH_HOST_STOPPED=0
    RESEARCH_HOST_DRAINED=0
  fi
}

resume_gate_if_needed() {
  local allow_unavailable="${1:-0}"
  if [[ "${GATE_PAUSED}" == "1" ]]; then
    log_step "Resuming maintenance admission gate..."
    maintenance_gate_set "false" "datastore_password_rotation_complete" || return 1
    maintenance_gate_verify "false" "${allow_unavailable}" \
      || { log_err "maintenance gate container verification after resume failed"; return 1; }
    GATE_PAUSED=0
    log_step "maintenance admission gate resumed (rev=${GATE_REV})"
  fi
}

run_rollback() {
  if [[ "${ROLLBACK_STARTED}" == "1" ]] || [[ "${ROTATION_COMPLETED}" == "1" ]]; then return 0; fi
  ROLLBACK_STARTED=1
  local rb_ok=1 check_backend=0
  log_step "Starting reverse rollback..."

  if [[ "${PG_PW_CHANGED}" == "1" ]]; then
    log_step "Rollback: restoring previous PostgreSQL password..."
    alter_pg_password_from_file "${SECRET_DIR}/old_db_pw" && PG_PW_CHANGED=0 || rb_ok=0
  fi
  if [[ "${ENV_REWRITTEN}" == "1" ]]; then
    log_step "Rollback: restoring .env from 0600 backup..."
    [[ -n "${ENV_BACKUP_PATH}" && -f "${ENV_BACKUP_PATH}" ]] && atomic_write_0600 "${ENV_BACKUP_PATH}" "${ENV_FILE}" \
      && ENV_REWRITTEN=0 || rb_ok=0
  fi
  if [[ "${CONTAINERS_RECREATED}" == "1" ]]; then
    log_step "Rollback: recreating redis and backend..."
    if compose_unenv up -d --no-deps --no-build --force-recreate redis backend >/dev/null 2>&1; then
      CONTAINERS_RECREATED=0; BACKEND_STOPPED=0; check_backend=1
    else
      rb_ok=0
    fi
  elif [[ "${BACKEND_STOPPED}" == "1" ]]; then
    log_step "Rollback: starting backend..."
    if compose_unenv start backend >/dev/null 2>&1; then
      BACKEND_STOPPED=0; check_backend=1
    else
      rb_ok=0
    fi
  fi
  # Backend /health stays 503 until research-host answers, so research-host comes first.
  restore_research_host_for_rollback || rb_ok=0
  [[ "${check_backend}" == "0" ]] || wait_backend_health || rb_ok=0
  resume_gate_if_needed "1" || rb_ok=0
  restore_watchdog_if_needed || rb_ok=0
  [[ "${rb_ok}" == "1" ]] && log_step "Rollback finished cleanly" || log_err "Rollback completed with errors"
}

on_signal() { trap '' INT TERM HUP; log_err "Received SIG$1"; exit "$2"; }
on_exit() {
  local rc=$?
  trap '' INT TERM HUP
  set +e
  if [[ "${IN_PRECHECK}" != "1" ]] && [[ "${ROTATION_COMPLETED}" != "1" ]]; then
    if [[ "${rc}" -ne 0 ]]; then run_rollback
    else resume_gate_if_needed "1" || true; restore_watchdog_if_needed || true; fi
  fi
  [[ -n "${SECRET_DIR}" && -d "${SECRET_DIR}" ]] && rm -rf "${SECRET_DIR}" 2>/dev/null || true
  release_deploy_lock || true
  exit "${rc}"
}
trap 'on_signal INT 130' INT
trap 'on_signal TERM 143' TERM
trap 'on_signal HUP 129' HUP
trap on_exit EXIT

# Step 1: Read-only preflight checks
log_step "Step 1/9: Running preflight checks..."
PY_BIN="$(_resolve_deploy_python)" || exit 1
for b in docker launchctl curl; do command -v "${b}" >/dev/null 2>&1 || { log_err "missing command: ${b}"; exit 1; }; done
for f in "${DOTENV_STRICT_PY}" "${WAIT_IDLE_SCRIPT}" "${PG_INCR_BACKUP_SCRIPT}" "${CONFIG_BACKUP_SCRIPT}"; do
  [[ -f "${f}" ]] || { log_err "missing file: ${f}"; exit 1; }
done
_acquire_deploy_lock || exit 1
[[ ! -L "${ENV_FILE}" && -f "${ENV_FILE}" && -r "${ENV_FILE}" ]] || { log_err ".env must be a readable regular file: ${ENV_FILE}"; exit 1; }
[[ ! -L "${OFFSITE_ENV_FILE}" ]] || { log_err "offsite-backup.env must not be a symlink"; exit 1; }

run_env_precheck() {
  "${PY_BIN}" -B - "${DOTENV_STRICT_PY}" "${ENV_FILE}" "${OFFSITE_ENV_FILE}" <<'PY'
import importlib.util, re, sys
from pathlib import Path
from urllib.parse import urlsplit

strict_path, env_path_s, offsite_path_s = sys.argv[1:4]
spec = importlib.util.spec_from_file_location("dotenv_strict", strict_path)
strict = importlib.util.module_from_spec(spec); spec.loader.exec_module(strict)

try:
    env_vals = strict.parse_dotenv_file(Path(env_path_s))
except strict.DotenvParseError as exc:
    print(f".env strict parse failed: {exc}" + (f" (key={exc.key})" if exc.key else ""), file=sys.stderr); sys.exit(1)

bad_main = [k for k in ("DATABASE_URL", "POSTGRES_PASSWORD", "DALTON_BACKUP_PG_DSN") if k in env_vals]
if bad_main:
    print("refusing rotation: .env contains overriding key(s): " + ", ".join(bad_main), file=sys.stderr); sys.exit(1)
for req in ("DB_PASSWORD", "REDIS_PASSWORD", "INTERNAL_SERVICE_TOKEN"):
    if not (env_vals.get(req) or "").strip():
        print(f"refusing rotation: .env is missing non-empty {req}", file=sys.stderr); sys.exit(1)

off = Path(offsite_path_s)
if off.exists():
    if not off.is_file():
        print(f"offsite-backup.env is not a regular file: {offsite_path_s}", file=sys.stderr); sys.exit(1)
    try:
        off_vals = strict.parse_dotenv_file(off)
    except strict.DotenvParseError as exc:
        print(f"offsite-backup.env strict parse failed: {exc}" + (f" (key={exc.key})" if exc.key else ""), file=sys.stderr); sys.exit(1)
    bad_off = [k for k in ("DB_PASSWORD", "POSTGRES_PASSWORD", "DATABASE_URL", "DALTON_BACKUP_PG_DSN", "REDIS_PASSWORD", "REDIS_URL") if k in off_vals]
    if bad_off:
        print("refusing rotation: offsite-backup.env defines separate DB/Redis key(s): " + ", ".join(bad_off), file=sys.stderr); sys.exit(1)

assign_re = re.compile(r"^[ \t]*(?:export[ \t]+)?REDIS_URL[ \t]*=[ \t]*(.*)$")
plain_redis = "1" if any((m := assign_re.match(l)) and "${" not in m.group(1) for l in Path(env_path_s).read_text(encoding="utf-8").splitlines()) else "0"
redis_port = str(urlsplit(env_vals["REDIS_URL"]).port or 6379) if ("REDIS_URL" in env_vals and "${" not in env_vals["REDIS_URL"]) else "6379"
print(f"{(env_vals.get('DB_USER') or 'postgres').strip() or 'postgres'}\t{(env_vals.get('DB_NAME') or 'postgres').strip() or 'postgres'}\t{redis_port}\t{plain_redis}")
PY
}

PRECHECK_INFO="$(run_env_precheck)" || exit 1
IFS=$'\t' read -r DB_USER_VAL DB_NAME_VAL REDIS_PORT_VAL HAS_PLAINTEXT_REDIS_URL <<< "${PRECHECK_INFO}"
PROJECT_NAME="$(_backend_compose_project_name || true)"
[[ -n "${PROJECT_NAME}" ]] || { log_err "could not determine compose project name"; exit 1; }
compose_unenv config --quiet >/dev/null 2>&1 || { log_err "docker compose config failed (project=${PROJECT_NAME})"; exit 1; }
log_step "Preflight passed (project=${PROJECT_NAME}, db_user=${DB_USER_VAL}, db_name=${DB_NAME_VAL}, plaintext_redis_url=${HAS_PLAINTEXT_REDIS_URL})"

if [[ "${APPLY}" != "1" ]]; then
  cat <<EOF
Dry-run mode (no --apply passed). Nothing was modified.
Plan: pause gate -> wait idle (${MAX_WAIT_SECONDS}s) -> incremental backup + .env archive (0600)
  -> bootout watchdog, drain/bootout research-host, stop backend
  -> secrets.token_hex(32) + ALTER ROLE via local stdin (statement logging off)
  -> atomic .env rewrite (0600) -> recreate redis & backend (postgres untouched)
  -> start research-host + DB SELECT 1 -> backend /health -> compose TCP auth check (new accepted, old auth-rejected)
  -> resume gate + verify container -> restore watchdog [COMMIT POINT] -> incremental & config backups (retry only)
EOF
  exit 0
fi

# Prepare 0700 secret staging directory
SECRET_DIR="$(mktemp -d "${TMPDIR:-/tmp}/dalton-rotate-pw.XXXXXX")"
chmod 700 "${SECRET_DIR}"
"${PY_BIN}" -B - "${DOTENV_STRICT_PY}" "${ENV_FILE}" "${SECRET_DIR}/old_db_pw" "${SECRET_DIR}/old_redis_pw" <<'PY'
import importlib.util, os, sys
from pathlib import Path
spec = importlib.util.spec_from_file_location("dotenv_strict", sys.argv[1])
strict = importlib.util.module_from_spec(spec); spec.loader.exec_module(strict)
vals = strict.parse_dotenv_file(Path(sys.argv[2]))
for path, key in ((sys.argv[3], "DB_PASSWORD"), (sys.argv[4], "REDIS_PASSWORD")):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(vals[key]); fh.flush(); os.fsync(fh.fileno())
PY

_is_launchd_service_loaded "${WATCHDOG_LABEL}" && WATCHDOG_WAS_LOADED=1 || true
_is_launchd_service_loaded "${RESEARCH_HOST_LABEL}" && RESEARCH_HOST_WAS_LOADED=1 || true
IN_PRECHECK=0

# Step 2: Pause admission gate + verify container + wait idle
log_step "Step 2/9: Pausing maintenance admission gate..."
GATE_PAUSED=1
maintenance_gate_set "true" "datastore_password_rotation"
maintenance_gate_verify "true" "0" || { log_err "backend container failed to observe paused gate (rev=${GATE_REV})"; exit 1; }
log_step "Waiting for backend idle (max ${MAX_WAIT_SECONDS}s)..."
DALTON_POSTGRES_CONTAINER="${PG_CONTAINER}" bash "${WAIT_IDLE_SCRIPT}" --max-wait-seconds "${MAX_WAIT_SECONDS}" \
  || { log_err "backend not idle within ${MAX_WAIT_SECONDS}s"; exit 1; }

# Step 3: Incremental backup + .env archive (0600)
log_step "Step 3/9: Pre-rotation incremental backup and .env archive (0600)..."
bash "${PG_INCR_BACKUP_SCRIPT}" --incremental --tag pre-rotate-pw || { log_err "pre-rotation backup failed"; exit 1; }
mkdir -p "${ENV_ARCHIVE_DIR}"; chmod 700 "${ENV_ARCHIVE_DIR}"
ENV_BACKUP_PATH="${ENV_ARCHIVE_DIR}/.env.pre-rotate-$(date -u +%Y%m%d-%H%M%SZ)"
atomic_write_0600 "${ENV_FILE}" "${ENV_BACKUP_PATH}"

# Step 4: Stop watchdog, drain/bootout research-host, stop backend (flags set BEFORE actions)
log_step "Step 4/9: Stopping watchdog, research-host, and backend..."
if [[ "${WATCHDOG_WAS_LOADED}" == "1" ]]; then
  WATCHDOG_STOPPED=1
  launchctl bootout "${GUI_DOMAIN}/${WATCHDOG_LABEL}" >/dev/null 2>&1 || { log_err "failed to bootout watchdog"; exit 1; }
fi
if [[ "${RESEARCH_HOST_WAS_LOADED}" == "1" ]]; then
  RESEARCH_HOST_DRAINED=1
  drain_research_host || { log_err "failed to drain research-host"; exit 1; }
  RESEARCH_HOST_STOPPED=1
  launchctl bootout "${GUI_DOMAIN}/${RESEARCH_HOST_LABEL}" >/dev/null 2>&1 || { log_err "failed to bootout research-host"; exit 1; }
  RESEARCH_HOST_DRAINED=0
fi
BACKEND_STOPPED=1
compose_unenv stop backend >/dev/null 2>&1 || { log_err "failed to stop backend"; exit 1; }

# Step 5: Generate new passwords + ALTER ROLE via local stdin (statement logging off)
log_step "Step 5/9: Generating new passwords and updating PostgreSQL role..."
generate_secret_files
PG_PW_CHANGED=1
alter_pg_password_from_file "${SECRET_DIR}/new_db_pw" || { log_err "failed to update PostgreSQL password"; exit 1; }

# Step 6: Atomically rewrite .env (0600)
log_step "Step 6/9: Rewriting .env atomically (0600)..."
ENV_REWRITTEN=1
rewrite_env_atomic || { log_err "failed to rewrite .env"; exit 1; }

# Step 7: Recreate redis and backend (postgres is NOT recreated)
log_step "Step 7/9: Recreating redis and backend..."
CONTAINERS_RECREATED=1
compose_unenv up -d --no-deps --no-build --force-recreate redis backend >/dev/null 2>&1 \
  || { log_err "failed to recreate redis and backend"; exit 1; }
BACKEND_STOPPED=0

# Step 8: start research-host + DB SELECT 1 -> backend /health (503 without research-host) -> compose TCP auth check
log_step "Step 8/9: Verifying research-host DB, backend /health, and TCP auth..."
if [[ "${RESEARCH_HOST_WAS_LOADED}" == "1" ]]; then
  RESEARCH_HOST_STARTED_IN_STEP8=1
  if ! _is_launchd_service_loaded "${RESEARCH_HOST_LABEL}"; then
    launchctl bootstrap "${GUI_DOMAIN}" "${RESEARCH_HOST_PLIST}" >/dev/null 2>&1 \
      || { log_err "failed to bootstrap research-host"; exit 1; }
  else
    launchctl kickstart -k "${GUI_DOMAIN}/${RESEARCH_HOST_LABEL}" >/dev/null 2>&1 \
      || { log_err "failed to kickstart research-host"; exit 1; }
  fi
  RESEARCH_HOST_STOPPED=0
  RESEARCH_HOST_DRAINED=0
  wait_research_host_health "${HEALTH_TIMEOUT_S}" || { log_err "research-host health check failed"; exit 1; }
  verify_research_host_db_connection || exit 1
fi
wait_backend_health || exit 1
verify_compose_tcp_auth || exit 1

# Step 9: Resume gate (strict container verify) -> restore watchdog [COMMIT POINT]
log_step "Step 9/9: Resuming gate and restoring watchdog..."
resume_gate_if_needed "0" || exit 1
restore_watchdog_if_needed || exit 1
ROTATION_COMPLETED=1
log_step "COMMIT POINT reached: running post-rotation backups (retry only, no rollback)..."

POST_BACKUP_FAILED=0
run_backup_with_retry() {
  local label="$1"; shift
  "$@" >/dev/null 2>&1 && { log_step "Post-rotation ${label} ok"; return 0; }
  log_step "WARN: Post-rotation ${label} failed; retrying after ${BACKUP_RETRY_DELAY_S}s..."
  [[ "${BACKUP_RETRY_DELAY_S}" -gt 0 ]] && sleep "${BACKUP_RETRY_DELAY_S}"
  "$@" >/dev/null 2>&1 && { log_step "Post-rotation ${label} ok on retry"; return 0; }
  log_err "Post-rotation ${label} failed after retry (NOT rolling back)"
  return 1
}
run_backup_with_retry "incremental backup" bash "${PG_INCR_BACKUP_SCRIPT}" --incremental --tag post-rotate-pw || POST_BACKUP_FAILED=1
run_backup_with_retry "config backup" bash "${CONFIG_BACKUP_SCRIPT}" || POST_BACKUP_FAILED=1
[[ "${POST_BACKUP_FAILED}" == "0" ]] || { log_err "Rotation committed, but a post-rotation backup failed."; exit 1; }
log_step "All steps completed successfully."
exit 0
