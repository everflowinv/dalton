#!/usr/bin/env python3
"""Everflow production operations probe for mail shadow streak & mail switchover drain.

Subcommands:
  - ``drain``: polls PostgreSQL ``automation_executions`` (waiting on all unsettled
    ``pending``, ``waiting``, and ``running`` executions, plus host prepare locks
    ``locks/prepare_<period>.lock`` + ``locks/execution_<id>.lock`` +
    ``state/research-images/worker.lock`` for ``--target mail``) until idle, exiting 2
    on timeout and 1 if lock files or host config cannot be read.
  - ``mail-shadow-streak``: accounts consecutive green market-digest shadow shifts
    against live cron schedules and execution terminal states.

Never prints or logs OAuth tokens, refresh tokens, client secrets, or message contents.
"""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import sys
import time
from typing import Any, Literal

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from psycopg.conninfo import conninfo_to_dict  # noqa: E402

DRAIN_TIMEOUT_EXIT_CODE = 2
_UNSETTLED_EXECUTION_STATUSES: tuple[str, ...] = ("pending", "waiting", "running")


def _make_check(
    name: str,
    status: Literal["passed", "failed", "skipped"],
    reason: str,
    **details: Any,
) -> dict[str, Any]:
    """Build a uniform probe sub-check entry (never includes secrets)."""
    entry: dict[str, Any] = {
        "name": name,
        "status": status,
        "ok": status != "failed",
        "reason": reason,
    }
    if details:
        entry["details"] = details
    return entry


class MailLockCheckError(RuntimeError):
    """Raised when mail prepare config, host service config, or lock files cannot be read or validated."""


class DeploymentEnvFileError(RuntimeError):
    """Raised when an explicitly specified deployment env file cannot be read or parsed."""


_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def extract_database_name(database_url: str) -> str:
    """Extract the effective database name from a PostgreSQL URI or libpq conninfo string.

    Uses ``psycopg.conninfo.conninfo_to_dict`` so query parameters such as
    ``?dbname=...`` override the URL path exactly as libpq does.
    """
    raw = str(database_url or "").strip()
    if not raw:
        return ""
    try:
        parsed = conninfo_to_dict(raw)
    except Exception:
        return ""
    return str(parsed.get("dbname") or "").strip()


@asynccontextmanager
async def open_probe_db_pool() -> AsyncIterator[Any]:
    """Ensure the shared psycopg AsyncConnectionPool is open for probe DB queries, closing if opened here."""
    from src.server.database.pool import get_or_create_pool

    pool = get_or_create_pool()
    opened_here = False
    if pool.closed:
        await pool.open()
        opened_here = True
    try:
        yield pool
    finally:
        if opened_here:
            await pool.close()


def _configured_pool_database_name() -> str:
    from src.server.database.pool import get_db_connection_string

    return extract_database_name(get_db_connection_string())


def _probe_flock_state(path: Path) -> bool:
    """Return True if an exclusive flock is currently held on ``path``."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise MailLockCheckError(f"cannot stat lock file {path.name}: {exc}") from exc

    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise MailLockCheckError(f"lock path is not a regular file: {path.name}")

    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise MailLockCheckError(f"cannot read lock file {path.name}: {exc}") from exc
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        except OSError as exc:
            raise MailLockCheckError(f"cannot inspect flock on {path.name}: {exc}") from exc
        else:
            fcntl.flock(fd, fcntl.LOCK_UN)
            return False
    finally:
        os.close(fd)


def _parse_quoted_env_value(val: str, *, path: Path, lineno: int, strict: bool) -> str:
    quote = val[0]
    close_idx = -1
    escaped = False
    for idx in range(1, len(val)):
        ch = val[idx]
        if quote == '"' and escaped:
            escaped = False
            continue
        if quote == '"' and ch == "\\":
            escaped = True
            continue
        if ch == quote:
            close_idx = idx
            break
    if close_idx == -1:
        if strict:
            raise ValueError(f"unterminated quote in env file at {path}:{lineno}")
        return val
    trailing = val[close_idx + 1 :].strip()
    if trailing and not trailing.startswith("#"):
        if strict:
            raise ValueError(
                f"invalid trailing characters after quoted value in env file at {path}:{lineno}"
            )
        return val
    return val[1:close_idx]


def _read_simple_env_file(path: Path, *, strict: bool = False) -> dict[str, str]:
    """Read simple ``KEY=VALUE`` lines from a regular env file without following symlinks."""
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise OSError(f"env file is not a regular file: {path}")
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags)
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            raise OSError(f"env file is not a regular file: {path}")
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            raw_bytes = fh.read()
    finally:
        if fd >= 0:
            os.close(fd)
    text = raw_bytes.decode("utf-8")
    out: dict[str, str] = {}
    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            if strict:
                raise ValueError(f"invalid env file syntax at {path}:{lineno}: missing '='")
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if not key or (strict and not _ENV_KEY_RE.match(key)):
            if strict:
                raise ValueError(f"invalid env file key at {path}:{lineno}")
            continue
        if val and val[0] in ("'", '"'):
            val = _parse_quoted_env_value(val, path=path, lineno=lineno, strict=strict)
        out[key] = val
    return out


def load_deployment_env(
    *,
    env_file: Path | None = None,
    environ: dict[str, str] | None = None,
) -> dict[str, str]:
    """Load deployment ``.env`` values into ``environ`` using ``setdefault`` semantics.

    Already-exported process environment variables and explicit CLI flags always take
    precedence over the deployment ``.env`` file (Batch 1 leftover fix).

    When an env file is explicitly specified (via ``env_file`` / ``--env-file`` or
    ``DALTON_ENV_FILE``), any read or parse failure raises ``DeploymentEnvFileError``
    instead of falling back to the current process environment.
    """
    target_env = os.environ if environ is None else environ
    is_explicit = False
    if env_file is not None:
        raw_explicit = str(env_file).strip()
        if not raw_explicit:
            raise DeploymentEnvFileError("explicit --env-file path is empty")
        is_explicit = True
        candidate = Path(raw_explicit).expanduser()
    else:
        raw_env_var = str(target_env.get("DALTON_ENV_FILE") or "").strip()
        if raw_env_var:
            is_explicit = True
            candidate = Path(raw_env_var).expanduser()
        else:
            candidate = REPO_ROOT / ".env"

    if is_explicit:
        try:
            loaded = _read_simple_env_file(candidate, strict=True)
        except (OSError, UnicodeError, ValueError) as exc:
            raise DeploymentEnvFileError(
                f"cannot load deployment env file {candidate}: {exc}"
            ) from exc
    else:
        try:
            loaded = _read_simple_env_file(candidate)
        except (OSError, UnicodeError, ValueError):
            return {}
    applied: dict[str, str] = {}
    for key, val in loaded.items():
        if key not in target_env or not str(target_env.get(key) or "").strip():
            target_env[key] = val
            applied[key] = val
    return applied


def _read_host_env_file(path: Path) -> dict[str, str]:
    """Read simple ``KEY=VALUE`` lines from a research-host env file without following symlinks."""
    try:
        return _read_simple_env_file(path)
    except (OSError, UnicodeError, ValueError) as exc:
        raise MailLockCheckError(f"cannot read host env file {path}: {exc}") from exc


def _load_research_host_env(*, host_env_file: Path | None = None) -> dict[str, str]:
    """Load host service env settings from ``--host-env-file``, ``DALTON_RESEARCH_HOST_ENV_FILE``,
    or ``~/.config/dalton/research-host.env`` when present.
    """
    raw_env_file = (
        str(host_env_file).strip()
        if host_env_file is not None
        else os.getenv("DALTON_RESEARCH_HOST_ENV_FILE", "").strip()
    )
    env_file_explicit = bool(raw_env_file)
    env_path = (
        Path(raw_env_file).expanduser()
        if env_file_explicit
        else Path.home() / ".config" / "dalton" / "research-host.env"
    )
    try:
        os.lstat(env_path)
    except FileNotFoundError:
        if env_file_explicit:
            raise MailLockCheckError(f"host env file not found: {env_path}") from None
        return {}
    except OSError as exc:
        if env_file_explicit:
            raise MailLockCheckError(f"cannot access host env file {env_path}: {exc}") from exc
        return {}
    return _read_host_env_file(env_path)


def _resolve_host_path_setting(
    *,
    explicit_path: Path | None,
    env_key: str,
    host_env: Mapping[str, str],
    require_absolute: bool = True,
) -> Path | None:
    """Resolve one path setting from explicit CLI arg, research-host env file, and process env."""
    if explicit_path is not None:
        explicit = Path(explicit_path).expanduser()
        if require_absolute and not explicit.is_absolute():
            raise MailLockCheckError(f"{env_key} must be an absolute path")
        return explicit

    raw_from_file = str(host_env.get(env_key) or "").strip()
    from_env_file: Path | None = None
    if raw_from_file:
        cand = Path(raw_from_file).expanduser()
        if require_absolute and not cand.is_absolute():
            raise MailLockCheckError(f"host env {env_key} must be an absolute path")
        from_env_file = cand

    raw_from_proc = os.getenv(env_key, "").strip()
    from_proc: Path | None = None
    if raw_from_proc:
        cand = Path(raw_from_proc).expanduser()
        if require_absolute and not cand.is_absolute():
            raise MailLockCheckError(f"{env_key} must be an absolute path")
        from_proc = cand

    if from_env_file is not None and from_proc is not None:
        if from_env_file.resolve() != from_proc.resolve():
            raise MailLockCheckError(
                f"host env {env_key} does not match process {env_key}"
            )
        return from_env_file
    return from_env_file or from_proc


def resolve_mail_prepare_state_root(
    *,
    prepare_config_path: Path | None = None,
    state_root: Path | None = None,
    host_env_file: Path | None = None,
) -> Path:
    """Resolve the authoritative market-digest prepare state directory from CLI, research-host env, or process env."""
    host_env = (
        {}
        if (prepare_config_path is not None and state_root is not None)
        else _load_research_host_env(host_env_file=host_env_file)
    )
    cfg_path = _resolve_host_path_setting(
        explicit_path=prepare_config_path,
        env_key="DALTON_MARKET_DIGEST_PREPARE_CONFIG",
        host_env=host_env,
        require_absolute=False,
    )
    resolved_from_arg = _resolve_host_path_setting(
        explicit_path=state_root,
        env_key="DALTON_MARKET_DIGEST_STATE_ROOT",
        host_env=host_env,
        require_absolute=True,
    )

    resolved_from_cfg: Path | None = None
    if cfg_path is not None:
        if cfg_path.is_symlink() or not cfg_path.is_file():
            raise MailLockCheckError(f"prepare config not found or invalid: {cfg_path}")
        try:
            from scripts.dalton.market_digest_inputs import load_prepare_config

            loaded = load_prepare_config(config_path=cfg_path)
            resolved_from_cfg = Path(loaded.state_root)
        except Exception:
            try:
                parsed = json.loads(cfg_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, json.JSONDecodeError) as exc:
                raise MailLockCheckError(f"cannot read prepare config: {exc}") from exc
            if not isinstance(parsed, dict) or not isinstance(parsed.get("state_root"), str):
                raise MailLockCheckError("prepare config is missing string 'state_root'")
            raw_sr = parsed["state_root"].strip()
            if not raw_sr or not Path(raw_sr).is_absolute():
                raise MailLockCheckError("prepare config 'state_root' must be an absolute path")
            resolved_from_cfg = Path(raw_sr)

    if resolved_from_cfg is not None and resolved_from_arg is not None:
        if resolved_from_cfg.resolve() != resolved_from_arg.resolve():
            raise MailLockCheckError(
                "prepare config state_root does not match DALTON_MARKET_DIGEST_STATE_ROOT"
            )
        chosen = resolved_from_cfg
    else:
        chosen = resolved_from_cfg or resolved_from_arg

    if chosen is None:
        raise MailLockCheckError(
            "market-digest prepare state_root is not configured "
            "(set DALTON_MARKET_DIGEST_PREPARE_CONFIG or DALTON_MARKET_DIGEST_STATE_ROOT "
            "in research-host.env or environment)"
        )
    if chosen.is_symlink():
        raise MailLockCheckError("market-digest state_root must not be a symlink")
    return chosen


def resolve_mail_research_home(
    *,
    research_home: Path | None = None,
    host_env_file: Path | None = None,
) -> Path:
    """Resolve ``DALTON_RESEARCH_HOME`` from actual host service config for ``worker.lock`` checks."""
    if research_home is not None:
        explicit = Path(research_home).expanduser()
        if explicit.is_symlink():
            raise MailLockCheckError("research_home must not be a symlink")
        if not explicit.is_absolute():
            raise MailLockCheckError("research_home must be an absolute path")
        return explicit

    host_env = _load_research_host_env(host_env_file=host_env_file)
    resolved = _resolve_host_path_setting(
        explicit_path=None,
        env_key="DALTON_RESEARCH_HOME",
        host_env=host_env,
        require_absolute=True,
    )
    chosen = resolved or (
        Path.home() / "Library" / "Application Support" / "Everflow" / "research"
    )
    if chosen.is_symlink():
        raise MailLockCheckError("research_home must not be a symlink")
    return chosen


def check_mail_host_locks(
    state_root: Path,
    *,
    research_home: Path | None = None,
    host_env_file: Path | None = None,
) -> list[str]:
    """Return names of currently held mail prepare/execution and image worker lock files."""
    if state_root.is_symlink():
        raise MailLockCheckError("state_root must not be a symlink")

    lock_dir = state_root / "locks"
    candidates: list[Path] = []
    if lock_dir.is_symlink():
        raise MailLockCheckError("locks directory must not be a symlink")
    if lock_dir.exists():
        if not lock_dir.is_dir():
            raise MailLockCheckError("locks path is not a directory")
        try:
            entries = sorted(lock_dir.iterdir(), key=lambda p: p.name)
        except OSError as exc:
            raise MailLockCheckError(f"cannot list locks directory: {exc}") from exc

        seen_paths: set[Path] = set()
        for fixed_name in ("prepare_AM.lock", "prepare_PM.lock"):
            fixed = lock_dir / fixed_name
            seen_paths.add(fixed)
            candidates.append(fixed)
        for entry in entries:
            name = entry.name
            if (name.startswith("prepare_") or name.startswith("execution_")) and name.endswith(
                ".lock"
            ):
                if entry not in seen_paths:
                    seen_paths.add(entry)
                    candidates.append(entry)

    held: list[str] = []
    for lock_path in candidates:
        if _probe_flock_state(lock_path):
            held.append(str(lock_path.relative_to(state_root)))

    effective_home = resolve_mail_research_home(
        research_home=research_home,
        host_env_file=host_env_file,
    )
    state_sub = effective_home / "state"
    images_sub = state_sub / "research-images"
    for parent_dir in (effective_home, state_sub, images_sub):
        try:
            st = os.lstat(parent_dir)
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise MailLockCheckError(f"cannot inspect {parent_dir.name}: {exc}") from exc
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise MailLockCheckError(
                f"research images lock parent is not a directory: {parent_dir.name}"
            )

    worker_lock = images_sub / "worker.lock"
    if _probe_flock_state(worker_lock):
        held.append(str(worker_lock.relative_to(effective_home)))

    return held


async def _count_running_executions(
    automation_ids: Sequence[str],
    *,
    conn: Any = None,
) -> int:
    from psycopg.rows import dict_row

    from src.server.database.pool import get_db_connection

    ids = [str(aid).strip() for aid in automation_ids if str(aid).strip()]
    if not ids:
        return 0
    async with get_db_connection(conn) as owned:
        async with owned.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT COUNT(*)::int AS running_count
                FROM automation_executions
                WHERE automation_id = ANY(%s::uuid[])
                  AND status = ANY(%s::text[])
                """,
                (ids, list(_UNSETTLED_EXECUTION_STATUSES)),
            )
            row = await cur.fetchone()
            return int(row["running_count"]) if row else 0


# ---------------------------------------------------------------------------
# Switchover drain (drain)
# ---------------------------------------------------------------------------


async def run_drain(
    *,
    target: str,
    automation_ids: Sequence[str],
    wait_seconds: int = 600,
    poll_interval: float = 5.0,
    prepare_config_path: Path | None = None,
    state_root: Path | None = None,
    research_home: Path | None = None,
    host_env_file: Path | None = None,
    count_running_fn: Any = None,
    check_locks_fn: Any = None,
) -> tuple[int, dict[str, Any]]:
    """Poll until target mail automation executions (and mail prepare + image worker locks) drain, or exit 2 on timeout."""
    ids = [str(aid).strip() for aid in automation_ids if str(aid).strip()]
    if not ids:
        return 1, {
            "ok": False,
            "command": "drain",
            "target": target,
            "error": "no target automation IDs configured",
            "checks": [
                _make_check("drain_automation_ids", "failed", "未配置目标自动化任务 ID")
            ],
        }

    db_name = _configured_pool_database_name()
    resolved_state_root: Path | None = None
    resolved_research_home: Path | None = None
    if check_locks_fn is None:
        try:
            resolved_state_root = resolve_mail_prepare_state_root(
                prepare_config_path=prepare_config_path,
                state_root=state_root,
                host_env_file=host_env_file,
            )
            resolved_research_home = resolve_mail_research_home(
                research_home=research_home,
                host_env_file=host_env_file,
            )
        except MailLockCheckError as exc:
            return 1, {
                "ok": False,
                "command": "drain",
                "target": target,
                "database_name": db_name,
                "drained": False,
                "error": str(exc),
                "checks": [
                    _make_check("host_mail_locks_idle", "failed", f"宿主机锁配置不可读：{exc}")
                ],
            }

    counter = count_running_fn or _count_running_executions
    deadline = time.monotonic() + max(0.0, float(wait_seconds))
    sleep_s = max(0.05, float(poll_interval))
    running_count = 0
    active_locks: list[str] = []

    def _build_drain_checks(rc_count: int, locks: list[str]) -> list[dict[str, Any]]:
        return [
            _make_check(
                "automation_executions_idle",
                "passed" if rc_count == 0 else "failed",
                "在途自动化执行已全部结案（pending/waiting/running 合计 0）"
                if rc_count == 0
                else f"排空超时，仍有 {rc_count} 条自动化执行未结案（pending/waiting/running）；"
                "保持自动化暂停，等其结案后重跑 drain（退出码 2）",
                running_count=rc_count,
            ),
            _make_check(
                "host_mail_locks_idle",
                "passed" if not locks else "failed",
                "宿主机晨晚报准备锁与图片工作锁均已空闲"
                if not locks
                else f"排空超时，仍有活跃宿主机锁：{', '.join(locks)}",
                active_locks=list(locks),
            ),
        ]

    async def _poll_loop() -> tuple[int, dict[str, Any]]:
        nonlocal running_count, active_locks
        while True:
            running_count = int(await counter(ids))
            try:
                if check_locks_fn is not None:
                    active_locks = list(check_locks_fn(resolved_state_root or research_home))
                else:
                    assert resolved_state_root is not None
                    assert resolved_research_home is not None
                    active_locks = list(
                        check_mail_host_locks(
                            resolved_state_root,
                            research_home=resolved_research_home,
                            host_env_file=host_env_file,
                        )
                    )
            except MailLockCheckError as exc:
                return 1, {
                    "ok": False,
                    "command": "drain",
                    "target": target,
                    "database_name": db_name,
                    "drained": False,
                    "error": str(exc),
                    "checks": [
                        _make_check(
                            "automation_executions_idle",
                            "passed" if running_count == 0 else "failed",
                            "在途自动化执行已全部结案（pending/waiting/running 合计 0）"
                            if running_count == 0
                            else f"当前仍有 {running_count} 条自动化执行运行中",
                            running_count=running_count,
                        ),
                        _make_check(
                            "host_mail_locks_idle",
                            "failed",
                            f"宿主机锁文件检查失败：{exc}",
                        ),
                    ],
                }

            if running_count == 0 and not active_locks:
                return 0, {
                    "ok": True,
                    "command": "drain",
                    "target": target,
                    "database_name": db_name,
                    "drained": True,
                    "automation_ids": list(ids),
                    "running_count": 0,
                    "active_locks": [],
                    "checks": _build_drain_checks(0, []),
                }
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return DRAIN_TIMEOUT_EXIT_CODE, {
                    "ok": False,
                    "command": "drain",
                    "target": target,
                    "database_name": db_name,
                    "drained": False,
                    "automation_ids": list(ids),
                    "running_count": running_count,
                    "active_locks": active_locks,
                    "checks": _build_drain_checks(running_count, active_locks),
                }
            await asyncio.sleep(min(sleep_s, remaining))

    if count_running_fn is None:
        async with open_probe_db_pool():
            return await _poll_loop()
    return await _poll_loop()


def _resolve_drain_automation_ids(explicit: Sequence[str] | None) -> list[str]:
    if explicit:
        return [s.strip() for s in explicit if s and s.strip()]
    ids: list[str] = []
    for key in (
        "DALTON_MARKET_DIGEST_AM_AUTOMATION_ID",
        "DALTON_MARKET_DIGEST_PM_AUTOMATION_ID",
    ):
        val = os.getenv(key, "").strip()
        if val:
            ids.append(val)
    return ids


async def run_mail_shadow_streak_check(
    *,
    required: int = 6,
    ingest_backend: str | None = None,
    as_of: datetime | None = None,
    holiday_dates: Sequence[str] = (),
    research_home: Path | None = None,
    host_env_file: Path | None = None,
    conn: Any = None,
) -> tuple[int, dict[str, Any]]:
    """Evaluate consecutive green shadow shifts using live DB cron schedules & execution outcomes."""
    from datetime import timedelta as _timedelta

    from plugins.dalton_data.backend.database.market_digest import (
        load_market_digest_shift_schedules_and_outcomes,
    )

    eff_as_of = as_of if as_of is not None else datetime.now(UTC)
    if eff_as_of.tzinfo is None:
        eff_as_of = eff_as_of.replace(tzinfo=UTC)
    data_root = resolve_mail_research_home(
        research_home=research_home,
        host_env_file=host_env_file,
    )
    lookback_since = eff_as_of - _timedelta(days=max(28, int(required) * 5))

    async def _query() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        return await load_market_digest_shift_schedules_and_outcomes(
            since=lookback_since,
            conn=conn,
        )

    if conn is None:
        async with open_probe_db_pool():
            schedules, outcomes = await _query()
    else:
        schedules, outcomes = await _query()

    runtime_scripts = str(
        (Path(__file__).resolve().parents[3] / "scripts" / "dalton" / "research_runtime" / "scripts").resolve()
    )
    if runtime_scripts not in sys.path:
        sys.path.insert(0, runtime_scripts)
    import feishu_mail_ingest as fmi

    if not schedules:
        return 1, {
            "ok": False,
            "error": "no_active_market_digest_schedules",
            "data_root": str(data_root),
            "as_of": eff_as_of.isoformat(),
            "consecutive_green": 0,
            "required": int(required),
            "rules_version": int(fmi.SHADOW_COMPARE_RULES_VERSION),
            "ready_for_cutover": False,
            "schedules": [],
            "shifts": [],
        }

    streak = fmi.count_consecutive_green_shadow_shifts(
        data_root,
        required=int(required),
        schedules=schedules,
        as_of=eff_as_of,
        holiday_dates=list(holiday_dates),
        execution_outcomes=outcomes,
        ingest_backend=(str(ingest_backend).strip() or None) if ingest_backend else None,
        min_rules_version=fmi.SHADOW_COMPARE_RULES_VERSION,
    )
    payload = {
        "ok": True,
        "data_root": str(data_root),
        "as_of": eff_as_of.isoformat(),
        "rules_version": int(fmi.SHADOW_COMPARE_RULES_VERSION),
        "schedules": schedules,
        **streak,
    }
    return (0 if streak.get("ready_for_cutover") else 2), payload


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Mail migration shadow streak & switchover drain CLI (Everflow ops).",
        # The --env-file pre-scan only knows full option names; abbreviations must not slip past it.
        allow_abbrev=False,
    )
    parser.add_argument(
        "--env-file",
        default="",
        help="Optional deployment .env file to load before reading defaults (process env & CLI flags take precedence).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_drain = sub.add_parser(
        "drain",
        help="Poll until target mail automation executions (pending/waiting/running) and host locks finish (exits 2 on timeout).",
    )
    p_drain.add_argument("--target", choices=("mail",), required=True)
    p_drain.add_argument("--wait-seconds", type=int, default=600)
    p_drain.add_argument("--poll-interval", type=float, default=5.0)
    p_drain.add_argument("--automation-id", action="append", default=[])
    p_drain.add_argument("--prepare-config", default="")
    p_drain.add_argument("--state-root", default="")
    p_drain.add_argument("--research-home", default="")
    p_drain.add_argument(
        "--host-env-file", default=os.getenv("DALTON_RESEARCH_HOST_ENV_FILE", "")
    )

    p_streak = sub.add_parser(
        "mail-shadow-streak",
        help="Account consecutive green market-digest shadow shifts against live cron schedules and execution terminal states (exits 0 when ready, 2 when not yet ready).",
    )
    p_streak.add_argument("--required", type=int, default=6)
    p_streak.add_argument("--backend", default="")
    p_streak.add_argument("--as-of", default="", help="Optional ISO-8601 timestamp (defaults to now UTC).")
    p_streak.add_argument("--holiday", action="append", default=[], help="Off-day date YYYY-MM-DD (repeatable).")
    p_streak.add_argument("--research-home", default="")
    p_streak.add_argument(
        "--host-env-file", default=os.getenv("DALTON_RESEARCH_HOST_ENV_FILE", "")
    )

    return parser


def _extract_cli_env_file(argv: Sequence[str] | None) -> Path | None:
    tokens = list(sys.argv[1:] if argv is None else argv)
    found: Path | None = None
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == "--":
            break
        if tok == "--env-file":
            if idx + 1 >= len(tokens):
                raise DeploymentEnvFileError("explicit --env-file requires a path")
            val = tokens[idx + 1].strip()
            if not val or val == "--":
                raise DeploymentEnvFileError("explicit --env-file path is empty")
            found = Path(val).expanduser()
            idx += 2
            continue
        if tok.startswith("--env-file="):
            val = tok.split("=", 1)[1].strip()
            if not val:
                raise DeploymentEnvFileError("explicit --env-file path is empty")
            found = Path(val).expanduser()
            idx += 1
            continue
        idx += 1
    return found


def main(argv: Sequence[str] | None = None) -> int:
    # Load shared deployment .env BEFORE parsing defaults so DB_* and mail automation IDs
    # are populated without overriding already-exported shell env vars or explicit CLI flags.
    try:
        load_deployment_env(env_file=_extract_cli_env_file(argv))
    except DeploymentEnvFileError as exc:
        err_msg = str(exc)
        print(err_msg, file=sys.stderr)
        print(
            json.dumps(
                {
                    "ok": False,
                    "error_code": "env_file_load_failed",
                    "error": err_msg,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 1
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "drain":
        ids = _resolve_drain_automation_ids(args.automation_id)
        prep_cfg = Path(args.prepare_config).expanduser() if args.prepare_config else None
        sr = Path(args.state_root).expanduser() if args.state_root else None
        home = Path(args.research_home).expanduser() if args.research_home else None
        henv = Path(args.host_env_file).expanduser() if args.host_env_file else None
        code, payload = asyncio.run(
            run_drain(
                target=args.target,
                automation_ids=ids,
                wait_seconds=args.wait_seconds,
                poll_interval=args.poll_interval,
                prepare_config_path=prep_cfg,
                state_root=sr,
                research_home=home,
                host_env_file=henv,
            )
        )
    elif args.command == "mail-shadow-streak":
        home = Path(args.research_home).expanduser() if args.research_home else None
        henv = Path(args.host_env_file).expanduser() if args.host_env_file else None
        as_of_dt: datetime | None = None
        if str(args.as_of or "").strip():
            as_of_dt = datetime.fromisoformat(str(args.as_of).strip().replace("Z", "+00:00"))
        code, payload = asyncio.run(
            run_mail_shadow_streak_check(
                required=int(args.required),
                ingest_backend=str(args.backend or "").strip() or None,
                as_of=as_of_dt,
                holiday_dates=list(args.holiday or []),
                research_home=home,
                host_env_file=henv,
            )
        )
    else:
        code, payload = 1, {"ok": False, "error": f"unknown command: {args.command}"}

    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
