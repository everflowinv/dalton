#!/usr/bin/env bash
# Export a review window of Dalton backend logs (backlog 四-3, 2026-10-28).
#
# Reads the backend container's docker logs for the requested window and passes
# everything through scripts/dalton/log_redaction.py, which strips /mcp/<token>
# paths, bearer tokens, and token= pairs before anything is written out.
#
# Usage:
#   scripts/dalton/export_review_window.sh --since '2026-10-27 22:50' [--until '2026-10-27 23:10'] [-o out.txt]
#
# --since/--until accept docker-logs syntax (RFC3339, '2026-10-27T23:00:00',
# or relative like '90m'); the same value is parsed as a plain
# 'YYYY-MM-DD[ HH:MM:SS]' timestamp to drop lines outside the window, and for
# `docker logs` itself it is re-rendered as RFC3339 with the local offset
# (R2a-3): docker rejects '2026-10-27 09:00' with "parsing time … extra text".
#
# Env overrides: DALTON_BACKEND_CONTAINER (default dalton-langalpha-backend-1).
# This script only reads logs and never touches .env, tokens, or the database.
#
# The header names each running version separately (24h review item 22): the
# host repo HEAD, the backend image's id and creation time, and the backend
# container's start time. When the container started later than --since, the
# header says the backend logs only cover after the container start — the
# earlier ones were lost with the container rebuild.

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
REDACTOR="$REPO_ROOT/scripts/dalton/log_redaction.py"
BACKEND_CONTAINER="${DALTON_BACKEND_CONTAINER:-dalton-langalpha-backend-1}"

SINCE=""
UNTIL=""
OUTFILE="dalton-review-window-$(date +%Y%m%d-%H%M%S).txt"
while [[ $# -gt 0 ]]; do
  case "$1" in
    --since) SINCE="${2:?--since needs a value}"; shift 2 ;;
    --until) UNTIL="${2:?--until needs a value}"; shift 2 ;;
    -o|--out) OUTFILE="${2:?-o needs a value}"; shift 2 ;;
    -h|--help) grep '^#' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done
if [[ -z "$SINCE" ]]; then
  echo "usage: $0 --since '<timestamp>' [--until '<timestamp>'] [-o out.txt]" >&2
  exit 2
fi

PYTHON_BIN="${DALTON_PYTHON:-python3}"
command -v "$PYTHON_BIN" >/dev/null 2>&1 || PYTHON_BIN=python3

# Line filtering wants a plain 'YYYY-MM-DD HH:MM:SS' timestamp in local time;
# log_redaction.py --normalize-window parses RFC3339 (Z / offsets), plain
# timestamps, and docker's relative syntax ('2h', '90m'). Any unparseable
# value fails loudly instead of silently exporting the whole log.
if ! plain_since="$("$PYTHON_BIN" "$REDACTOR" --normalize-window "$SINCE")"; then
  echo "error: invalid --since timestamp: $SINCE" >&2
  exit 2
fi
# R2a-3: docker logs takes only RFC3339 (or a relative duration) — 'YYYY-MM-DD
# HH:MM' fails with "extra text", which silently left the backend logs out of
# every export. Re-render with the local offset (DST-aware).
if ! docker_since="$("$PYTHON_BIN" "$REDACTOR" --docker-window "$SINCE")"; then
  echo "error: invalid --since timestamp: $SINCE" >&2
  exit 2
fi
line_window_args=(--since "$plain_since")
if [[ -n "$UNTIL" ]]; then
  if ! plain_until="$("$PYTHON_BIN" "$REDACTOR" --normalize-window "$UNTIL")"; then
    echo "error: invalid --until timestamp: $UNTIL" >&2
    exit 2
  fi
  if ! docker_until="$("$PYTHON_BIN" "$REDACTOR" --docker-window "$UNTIL")"; then
    echo "error: invalid --until timestamp: $UNTIL" >&2
    exit 2
  fi
  line_window_args+=(--until "$plain_until")
fi

TMPDIR_EXPORT="$(mktemp -d)"
trap 'rm -rf "$TMPDIR_EXPORT"' EXIT

emit_redacted() {
  # emit_redacted <label> <command...>: run the command, capture BOTH stdout
  # and stderr (the backend root logger writes to stderr, logging_config.py:184),
  # merge and sort by leading timestamp, and redact into the output under a
  # section header. The command's own errors land in the export (redacted)
  # rather than aborting it.
  local label="$1"; shift
  {
    echo ""
    echo "===== $label ====="
    if "$@" >"$TMPDIR_EXPORT/raw.out" 2>"$TMPDIR_EXPORT/raw.err"; then
      cat "$TMPDIR_EXPORT/raw.out" "$TMPDIR_EXPORT/raw.err" >"$TMPDIR_EXPORT/raw.merged"
      "$PYTHON_BIN" "$REDACTOR" "$TMPDIR_EXPORT/raw.merged" - --sort "${line_window_args[@]}"
    else
      echo "(source unavailable: exit $?)"
      cat "$TMPDIR_EXPORT/raw.out" "$TMPDIR_EXPORT/raw.err" >"$TMPDIR_EXPORT/cmd.err"
      "$PYTHON_BIN" "$REDACTOR" "$TMPDIR_EXPORT/cmd.err" -
    fi
  } >>"$OUTFILE"
}

docker_logs_args=(logs --since "$docker_since")
if [[ -n "$UNTIL" ]]; then
  docker_logs_args+=(--until "$docker_until")
fi
docker_logs_args+=("--timestamps" "$BACKEND_CONTAINER")

commit="$(git -C "$REPO_ROOT" rev-parse HEAD 2>/dev/null || echo unknown)"
image_id="$(docker inspect --format '{{.Image}}' "$BACKEND_CONTAINER" 2>/dev/null || echo unknown)"
image_created="unknown"
if [[ "$image_id" != "unknown" ]]; then
  image_created="$(docker image inspect --format '{{.Created}}' "$image_id" 2>/dev/null || echo unknown)"
fi
container_started="$(docker inspect --format '{{.State.StartedAt}}' "$BACKEND_CONTAINER" 2>/dev/null || echo unknown)"

backend_coverage="$(
  "$PYTHON_BIN" - "$(dirname "$REDACTOR")" "$container_started" "$docker_since" <<'PY' 2>/dev/null
import sys

sys.path.insert(0, sys.argv[1])
from log_redaction import parse_window_timestamp

started, since = sys.argv[2], sys.argv[3]
try:
    started_dt = parse_window_timestamp(started)
    since_dt = parse_window_timestamp(since)
except ValueError:
    print("unknown (container start or window start unreadable)")
    raise SystemExit(0)
if started_dt > since_dt:
    print(
        f"backend logs only cover after {started} (container start); "
        "logs from before that were lost with the container rebuild"
    )
else:
    print(f"full window (container started {started}, before --since)")
PY
)" || backend_coverage="unknown (coverage comparison failed)"

timezone="$(date +%Z%z) ($(readlink /etc/localtime 2>/dev/null || echo '?'))"

{
  echo "Dalton review-window export"
  echo "since: $SINCE"
  echo "until: ${UNTIL:-<open ended>}"
  echo "commit: $commit"
  echo "backend_container: $BACKEND_CONTAINER"
  echo "backend_image_id: $image_id"
  echo "backend_image_created: $image_created"
  echo "backend_container_started: $container_started"
  echo "backend_log_coverage: $backend_coverage"
  echo "timezone: $timezone"
  echo "host: $(hostname)"
  echo "generated: $(date '+%Y-%m-%d %H:%M:%S %Z')"
} >"$OUTFILE"

emit_redacted "backend container logs (docker ${docker_logs_args[*]})" docker "${docker_logs_args[@]}"

echo "wrote $OUTFILE ($(wc -l <"$OUTFILE" | tr -d ' ') lines)" >&2
