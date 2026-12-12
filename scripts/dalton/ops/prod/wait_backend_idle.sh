#!/bin/bash
# Wait until backend work is idle.
#
# Default (no arguments):
#   Routine-deploy behavior: polls `conversation_threads` (using the shared
#   `backend_busy_threads.sql` query so stale >15m automation threads whose
#   executions are all terminal and have no live response do not block deploy)
#   and `subagent_runs` up to 720 times x 60s, requiring 2 consecutive idle checks.
#
# Maintenance mode (any explicit flag):
#   --max-wait-seconds N     Total wait budget in seconds (default: 600)
#   Always includes claimed `dalton_data_task_slot` & active `dalton_data_task_runs`
#   (host + container tasks) in the 2-consecutive-zero idle check.
#   Every `docker exec psql` and sleep shares one monotonic deadline;
#   returning idle re-checks the deadline first and fails on any overrun.
#   Self-contained fallback when run from recovery-bin/ without backend_busy_threads.sql.

DOCKER_CMD="${DOCKER_BIN:-docker}"
PG_CONTAINER="${WAIT_BACKEND_IDLE_POSTGRES_CONTAINER:-${DALTON_POSTGRES_CONTAINER:-dalton-langalpha-postgres-1}}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
THREAD_BUSY_SQL_FILE="${WAIT_BACKEND_IDLE_SQL_FILE:-${SCRIPT_DIR}/backend_busy_threads.sql}"
# The production entry copies only this script and deploy_main.sh to a temp dir; read the shared
# query from the repo then.
if [ ! -f "$THREAD_BUSY_SQL_FILE" ] && [ -z "${WAIT_BACKEND_IDLE_SQL_FILE:-}" ] && [ -n "${DALTON_REPO_ROOT:-}" ]; then
  THREAD_BUSY_SQL_FILE="${DALTON_REPO_ROOT}/scripts/dalton/ops/prod/backend_busy_threads.sql"
fi

# ---------------------------------------------------------------------------
# Routine no-argument mode (preserve exact existing behavior & output strings)
# ---------------------------------------------------------------------------
if [ "$#" -eq 0 ]; then
  if [ ! -f "$THREAD_BUSY_SQL_FILE" ]; then
    echo "ERROR: missing ${THREAD_BUSY_SQL_FILE}" >&2
    exit 1
  fi
  THREAD_BUSY_SQL="$(tr '\n' ' ' < "$THREAD_BUSY_SQL_FILE" | sed 's/  */ /g; s/^ //; s/ $//')"
  SUBAGENT_BUSY_SQL="SELECT count(*) FROM subagent_runs WHERE status='in_progress'"
  default_rounds="${WAIT_BACKEND_IDLE_MAX_CHECKS:-${WAIT_IDLE_DEFAULT_MAX_ROUNDS:-720}}"
  default_poll_s="${WAIT_BACKEND_IDLE_SLEEP_SECONDS:-${WAIT_IDLE_DEFAULT_POLL_S:-60}}"
  ok=0
  for i in $(seq 1 "$default_rounds"); do
    t=$("$DOCKER_CMD" exec "$PG_CONTAINER" psql -U postgres -d postgres -Atc "$THREAD_BUSY_SQL")
    s=$("$DOCKER_CMD" exec "$PG_CONTAINER" psql -U postgres -d postgres -Atc "$SUBAGENT_BUSY_SQL")
    if [ "$t" = "0" ] && [ "$s" = "0" ]; then ok=$((ok+1)); else ok=0; fi
    if [ $ok -ge 2 ]; then echo "idle after $i min ($(date))"; exit 0; fi
    [ $((i % 30)) -eq 1 ] && echo "$(date '+%T') threads=$t subagents=$s"
    sleep "$default_poll_s"
  done
  echo still_busy; exit 1
fi

# ---------------------------------------------------------------------------
# Maintenance mode
# ---------------------------------------------------------------------------
set -uo pipefail

MAX_WAIT_SECONDS=600
POLL_S="${WAIT_IDLE_POLL_S:-10}"
PY_CMD="${PYTHON_BIN:-python3}"

if [ -f "$THREAD_BUSY_SQL_FILE" ]; then
  MAINT_THREAD_BUSY_SQL="$(tr '\n' ' ' < "$THREAD_BUSY_SQL_FILE" | sed 's/  */ /g; s/^ //; s/ $//')"
else
  MAINT_THREAD_BUSY_SQL="select count(*) from conversation_threads where current_status='in_progress'"
fi

usage() {
  cat <<'EOF'
Usage: wait_backend_idle.sh [--max-wait-seconds N]

Without arguments, runs routine deploy idle wait (720 x 60s) using backend_busy_threads.sql.
With any flag, enters maintenance mode and also waits for claimed dalton_data_task_slot
and active dalton_data_task_runs (host & container tasks) to drain to 0 twice in a row.
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --max-wait-seconds)
      if [ "$#" -lt 2 ]; then
        echo "ERROR: --max-wait-seconds requires an integer value" >&2
        exit 2
      fi
      MAX_WAIT_SECONDS="$2"
      shift 2
      ;;
    --max-wait-seconds=*)
      MAX_WAIT_SECONDS="${1#--max-wait-seconds=}"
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

case "$MAX_WAIT_SECONDS" in
  ''|*[!0-9]*)
    echo "ERROR: --max-wait-seconds must be a non-negative integer (got '$MAX_WAIT_SECONDS')" >&2
    exit 2
    ;;
esac

PYTHONDONTWRITEBYTECODE=1 "$PY_CMD" -B - \
  "$DOCKER_CMD" \
  "$PG_CONTAINER" \
  "$MAX_WAIT_SECONDS" \
  "$POLL_S" \
  "$MAINT_THREAD_BUSY_SQL" <<'PY'
import subprocess
import sys
import time

(
    docker_cmd,
    pg_container,
    max_wait_raw,
    poll_s_raw,
    sql_threads,
) = sys.argv[1:6]

max_wait_seconds = int(max_wait_raw)
try:
    poll_s = float(poll_s_raw)
    if poll_s < 0 or poll_s != poll_s:
        poll_s = 10.0
except ValueError:
    poll_s = 10.0

SQL_THREADS = sql_threads
SQL_SUBAGENTS = "select count(*) from subagent_runs where status='in_progress'"
SQL_DATA_SLOTS = "select count(*) from dalton_data_task_slot where slot_state <> 'idle' or active_run_id is not null"
SQL_DATA_RUNS = "select count(*) from dalton_data_task_runs where status in ('starting', 'running')"

start_mono = time.monotonic()
deadline_mono = start_mono + float(max_wait_seconds)


def remaining_s() -> float:
    return deadline_mono - time.monotonic()


def run_psql_count(sql: str) -> tuple[str, bool]:
    rem = remaining_s()
    if rem <= 0:
        return "err(timeout)", False
    try:
        proc = subprocess.run(
            [docker_cmd, "exec", pg_container, "psql", "-U", "postgres", "-d", "postgres", "-Atc", sql],
            capture_output=True,
            text=True,
            timeout=rem,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return "err(timeout)", False
    except OSError:
        return "err", False
    out = (proc.stdout or "").strip()
    if proc.returncode != 0 or not out.isdigit():
        return "err", False
    return out, True


consecutive_ok = 0
checks = 0
last_t = "err"
last_s = "err"
last_ds = "err"
last_dr = "err"


def fail_still_busy() -> None:
    print(
        f"still_busy (maintenance mode, max_wait={max_wait_seconds}s, checks={checks}) "
        f"threads={last_t} subagents={last_s} data_slots={last_ds} data_runs={last_dr}"
    )
    sys.exit(1)


while True:
    if remaining_s() <= 0:
        fail_still_busy()

    checks += 1
    all_zero = True

    last_t, ok_t = run_psql_count(SQL_THREADS)
    if not ok_t or last_t != "0":
        all_zero = False
    if remaining_s() <= 0:
        fail_still_busy()

    last_s, ok_s = run_psql_count(SQL_SUBAGENTS)
    if not ok_s or last_s != "0":
        all_zero = False
    if remaining_s() <= 0:
        fail_still_busy()

    last_ds, ok_ds = run_psql_count(SQL_DATA_SLOTS)
    if not ok_ds or last_ds != "0":
        all_zero = False
    if remaining_s() <= 0:
        fail_still_busy()

    last_dr, ok_dr = run_psql_count(SQL_DATA_RUNS)
    if not ok_dr or last_dr != "0":
        all_zero = False
    if remaining_s() <= 0:
        fail_still_busy()

    if all_zero:
        consecutive_ok += 1
    else:
        consecutive_ok = 0

    # Re-check deadline BEFORE returning success: any overrun fails closed.
    if remaining_s() <= 0:
        fail_still_busy()

    if consecutive_ok >= 2:
        print(
            f"idle (maintenance mode, checks={checks}) "
            f"threads={last_t} subagents={last_s} data_slots={last_ds} data_runs={last_dr}"
        )
        sys.exit(0)

    rem = remaining_s()
    if rem <= 0:
        fail_still_busy()
    time.sleep(min(poll_s, rem))
PY
