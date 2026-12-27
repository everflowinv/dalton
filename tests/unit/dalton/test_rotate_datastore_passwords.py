"""Unit tests for scripts/dalton/ops/prod/rotate_datastore_passwords.sh using fake commands."""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
_REAL_ROTATE = _REPO_ROOT / "scripts/dalton/ops/prod/rotate_datastore_passwords.sh"
_REAL_DEPLOY = _REPO_ROOT / "scripts/dalton/ops/prod/deploy_main.sh"
_REAL_DOTENV_STRICT = _REPO_ROOT / "scripts/dalton/ops/dotenv_strict.py"

OLD_DB_PW = "OLD_DB_SECRET_987654321"
OLD_REDIS_PW = "OLD_REDIS_SECRET_123456789"
SERVICE_TOKEN = "FAKE_INTERNAL_SERVICE_TOKEN_42"
ADMIN_TOKEN = "FAKE_RESEARCH_HOST_TOKEN_XYZ"
STALE_KEYS = (
    "DB_PASSWORD",
    "REDIS_PASSWORD",
    "REDIS_URL",
    "POSTGRES_PASSWORD",
    "DATABASE_URL",
    "DALTON_BACKUP_PG_DSN",
)


def _write_exec(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)
    return path


def _setup_sandbox(
    tmp_path: Path,
    *,
    env_text: str | None = None,
    offsite_env_text: str | None = None,
) -> dict[str, Path]:
    repo = tmp_path / "repo"
    prod = repo / "scripts/dalton/ops/prod"
    ops = repo / "scripts/dalton/ops"
    prod.mkdir(parents=True)
    ops.mkdir(parents=True, exist_ok=True)

    shutil.copy2(_REAL_ROTATE, prod / "rotate_datastore_passwords.sh")
    shutil.copy2(_REAL_DEPLOY, prod / "deploy_main.sh")
    shutil.copy2(_REAL_DOTENV_STRICT, ops / "dotenv_strict.py")
    (repo / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
    (repo / "docker-compose.dalton.yml").write_text("services: {}\n", encoding="utf-8")
    (repo / ".venv").symlink_to(_REPO_ROOT / ".venv")

    # Fake src.dalton.maintenance_gate + research_host DB check helper inside temp repo.
    pkg = repo / "src/dalton"
    rh_pkg = pkg / "research_host"
    rh_pkg.mkdir(parents=True)
    (repo / "src/__init__.py").write_text("", encoding="utf-8")
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (rh_pkg / "__init__.py").write_text("", encoding="utf-8")

    state_file = tmp_path / "state/events.jsonl"
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text("", encoding="utf-8")
    rev_file = tmp_path / "state/gate_rev.txt"
    rev_file.write_text("0", encoding="utf-8")
    loaded_file = tmp_path / "state/loaded.json"
    loaded_file.write_text(
        json.dumps(["com.dalton.backend-watchdog", "com.dalton.research-host"]),
        encoding="utf-8",
    )

    (pkg / "maintenance_gate.py").write_text(
        """
import json, os, sys
from pathlib import Path

log_path = Path(os.environ["FAKE_EVENTS_LOG"])
rev_path = Path(os.environ["FAKE_GATE_REV_FILE"])
stale = [k for k in ("DB_PASSWORD", "REDIS_PASSWORD", "REDIS_URL", "POSTGRES_PASSWORD", "DATABASE_URL", "DALTON_BACKUP_PG_DSN") if k in os.environ]
has_tok = os.environ.get("INTERNAL_SERVICE_TOKEN") == os.environ.get("FAKE_EXPECT_SERVICE_TOKEN")

def record(item):
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(item) + "\\n")

args = sys.argv[1:]
cmd = args[0] if args else ""
if cmd == "set":
    paused = args[args.index("--paused") + 1] == "true"
    rev = int(rev_path.read_text().strip() or "0") + 1
    rev_path.write_text(str(rev))
    record({"tool": "gate", "cmd": "set", "paused": paused, "rev": rev, "has_service_token": has_tok, "stale_env": stale})
    if not has_tok or stale:
        sys.exit(1)
    print(json.dumps({"revision": rev, "paused": paused}))
    sys.exit(0)
elif cmd == "verify-container":
    exp_rev = int(args[args.index("--expected-revision") + 1])
    exp_paused = args[args.index("--expected-paused") + 1] == "true"
    record({"tool": "gate", "cmd": "verify", "rev": exp_rev, "paused": exp_paused, "has_service_token": has_tok, "stale_env": stale})
    if not has_tok or stale:
        sys.exit(1)
    if os.environ.get("FAKE_FAIL_STEP") == "gate_verify_resume" and not exp_paused:
        print(json.dumps({"status": "mismatch"}))
        sys.exit(1)
    print(json.dumps({"status": "verified"}))
    sys.exit(0)
sys.exit(2)
""",
        encoding="utf-8",
    )

    # Fake research_host DB check modules (used by run_py_with_clean_env rh_db and deploy_main token reader)
    (rh_pkg / "__main__.py").write_text(
        """
import json, os
from pathlib import Path
def load_shared_and_host_env(*, env_file=None, repo_env_file=None, environ=None):
    target = os.environ if environ is None else environ
    loaded = []
    for cand in (repo_env_file, env_file):
        if cand and Path(cand).is_file():
            loaded.append(Path(cand))
            for line in Path(cand).read_text(encoding="utf-8").splitlines():
                s = line.strip()
                if s and not s.startswith("#") and "=" in s:
                    k, v = s.split("=", 1)
                    target[k.strip()] = v.strip().strip('"').strip("'")
    return loaded
""",
        encoding="utf-8",
    )
    (pkg / "pg_config.py").write_text(
        "def resolve_pg_dsn(*, env=None, default_host='localhost'): return env['DB_PASSWORD']\n",
        encoding="utf-8",
    )
    # Shadow psycopg inside fake repo so rh_db never opens a socket
    fake_psycopg = repo / "psycopg.py"
    fake_psycopg.write_text(
        f"""
import json, os
OLD_DB_PW = {OLD_DB_PW!r}
class _Cur:
    def __init__(self, password): self.password = password
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def execute(self, sql):
        event = {{"tool": "rh_db_check", "sql": sql, "uses_old_password": self.password == OLD_DB_PW}}
        with open(os.environ["FAKE_EVENTS_LOG"], "a", encoding="utf-8") as fh:
            fh.write(json.dumps(event) + "\\n")
        if os.environ.get("FAKE_FAIL_STEP") == "rh_db_fail" and self.password != OLD_DB_PW:
            raise RuntimeError("db auth failed")
    def fetchone(self): return (1,)
class _Conn:
    def __init__(self, password): self.password = password
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def cursor(self): return _Cur(self.password)
def connect(dsn, connect_timeout=5): return _Conn(dsn)
""",
        encoding="utf-8",
    )

    home = tmp_path / "home"
    cfg_dir = home / ".config/dalton"
    launch_dir = home / "Library/LaunchAgents"
    archive_dir = home / "Backups/dalton/env-rotate"
    lock_file = home / "Library/Logs/Dalton/deploy_main.lock"
    cfg_dir.mkdir(parents=True)
    launch_dir.mkdir(parents=True)
    lock_file.parent.mkdir(parents=True)

    (launch_dir / "com.dalton.backend-watchdog.plist").write_text("<plist/>", encoding="utf-8")
    (launch_dir / "com.dalton.research-host.plist").write_text("<plist/>", encoding="utf-8")
    (cfg_dir / "research-host.env").write_text(
        f"DALTON_RESEARCH_ADMIN_TOKEN={ADMIN_TOKEN}\n",
        encoding="utf-8",
    )
    if offsite_env_text is not None:
        (cfg_dir / "offsite-backup.env").write_text(offsite_env_text, encoding="utf-8")

    env_file = repo / ".env"
    if env_text is None:
        env_text = (
            "COMPOSE_PROJECT_NAME=dalton-langalpha\n"
            "DB_USER=postgres\n"
            "DB_NAME=postgres\n"
            f"DB_PASSWORD={OLD_DB_PW}\n"
            f"REDIS_PASSWORD={OLD_REDIS_PW}\n"
            f"INTERNAL_SERVICE_TOKEN={SERVICE_TOKEN}\n"
        )
    env_file.write_text(env_text, encoding="utf-8")
    env_file.chmod(0o600)

    _write_exec(
        prod / "wait_backend_idle.sh",
        f"""#!/usr/bin/env bash
"{sys.executable}" - "$@" <<'PY'
import json, os, sys
from pathlib import Path
with Path(os.environ["FAKE_EVENTS_LOG"]).open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"tool": "wait_idle", "argv": sys.argv[1:]}}) + "\\n")
if os.environ.get("FAKE_FAIL_STEP") == "wait_idle":
    sys.exit(1)
sys.exit(0)
PY
""",
    )
    _write_exec(
        prod / "pg_incremental_backup.sh",
        f"""#!/usr/bin/env bash
"{sys.executable}" - "$@" <<'PY'
import json, os, sys
from pathlib import Path
tag = sys.argv[sys.argv.index("--tag") + 1] if "--tag" in sys.argv else ""
with Path(os.environ["FAKE_EVENTS_LOG"]).open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"tool": "pg_incr_backup", "tag": tag}}) + "\\n")
fail = os.environ.get("FAKE_FAIL_STEP", "")
if (fail == "pre_backup" and tag == "pre-rotate-pw") or (fail == "post_backups" and tag == "post-rotate-pw"):
    sys.exit(1)
sys.exit(0)
PY
""",
    )
    _write_exec(
        prod / "dalton_config_git_backup.sh",
        f"""#!/usr/bin/env bash
"{sys.executable}" - "$@" <<'PY'
import json, os, sys
from pathlib import Path
with Path(os.environ["FAKE_EVENTS_LOG"]).open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"tool": "config_backup"}}) + "\\n")
if os.environ.get("FAKE_FAIL_STEP") == "post_backups":
    sys.exit(1)
sys.exit(0)
PY
""",
    )

    bin_dir = tmp_path / "fake_bin"
    bin_dir.mkdir()
    argv_log = tmp_path / "state/argv.jsonl"
    argv_log.write_text("", encoding="utf-8")
    pg_pw_file = tmp_path / "state/pg_current_pw.txt"
    pg_pw_file.write_text(OLD_DB_PW, encoding="utf-8")

    # Fake docker
    _write_exec(
        bin_dir / "docker",
        f"""#!{sys.executable}
import json, os, re, signal, sys
from pathlib import Path

args = sys.argv[1:]
events = Path(os.environ["FAKE_EVENTS_LOG"])
argv_log = Path(os.environ["FAKE_ARGV_LOG"])
pg_pw_file = Path(os.environ["FAKE_PG_PW_FILE"])
fail = os.environ.get("FAKE_FAIL_STEP", "")

def log_event(obj):
    with events.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(obj) + "\\n")

with argv_log.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"cmd": "docker", "argv": args}}) + "\\n")

if args[:1] == ["inspect"]:
    print("dalton-langalpha")
    sys.exit(0)

if args[:1] == ["compose"]:
    rest = args[1:]
    i = 0
    while i < len(rest):
        if rest[i] in ("-p", "-f", "--env-file"):
            i += 2
        else:
            break
    sub = rest[i:]
    if sub[:1] == ["config"]:
        log_event({{"tool": "compose", "cmd": "config"}})
        sys.exit(1 if fail == "compose_config" else 0)
    if sub[:1] == ["stop"]:
        log_event({{"tool": "compose", "cmd": "stop", "services": sub[1:]}})
        if fail == "sigint_stop_backend":
            os.kill(os.getppid(), signal.SIGINT)
            sys.exit(130)
        sys.exit(0)
    if sub[:1] == ["start"]:
        log_event({{"tool": "compose", "cmd": "start", "services": sub[1:]}})
        sys.exit(0)
    if sub[:1] == ["up"]:
        services = [x for x in sub[1:] if not x.startswith("-")]
        log_event({{
            "tool": "compose",
            "cmd": "up",
            "flags": [x for x in sub[1:] if x.startswith("-")],
            "services": services,
            "stale_env": [k for k in {STALE_KEYS!r} if k in os.environ],
        }})
        sys.exit(0)
    if sub[:1] == ["exec"]:
        cfg = json.loads(sys.stdin.read())
        remote_code = sub[sub.index("-c") + 1] if "-c" in sub else ""
        checks_auth_err = "28P01" in remote_code and "auth_rejected" in remote_code
        log_event({{
            "tool": "compose",
            "cmd": "tcp_verify",
            "checks_auth_err": checks_auth_err,
            "pg_matches_new": pg_pw_file.read_text() == cfg["new_db_pw"],
        }})
        if fail == "tcp_verify":
            print("pg_old_check_not_auth_failure", file=sys.stderr)
            sys.exit(1)
        if pg_pw_file.read_text() != cfg["new_db_pw"]:
            sys.exit(1)
        print("tcp_auth_verified")
        sys.exit(0)

if args[:2] == ["exec", "-i"] and "psql" in args:
    sql = sys.stdin.read()
    has_stmt = "SET log_statement = 'none';" in sql
    has_err_stmt = "SET log_min_error_statement = 'panic';" in sql
    m = re.search(r"ALTER ROLE \\"[^\\"]+\\" WITH PASSWORD '((?:''|[^'])*)';", sql)
    if not m or not has_stmt or not has_err_stmt:
        sys.stderr.write("missing log guards or ALTER ROLE\\n")
        sys.exit(1)
    new_pw = m.group(1).replace("''", "'")
    pg_pw_file.write_text(new_pw)
    log_event({{"tool": "pg_alter_role", "log_statement_none": has_stmt, "log_min_error_panic": has_err_stmt}})
    sys.exit(0)

sys.exit(0)
""",
    )

    # Stateful fake launchctl (tracks loaded services for print / bootout / bootstrap / kickstart)
    _write_exec(
        bin_dir / "launchctl",
        f"""#!{sys.executable}
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
events = Path(os.environ["FAKE_EVENTS_LOG"])
loaded_path = Path(os.environ["FAKE_LOADED_FILE"])
loaded = set(json.loads(loaded_path.read_text(encoding="utf-8")))

with Path(os.environ["FAKE_ARGV_LOG"]).open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"cmd": "launchctl", "argv": args}}) + "\\n")

cmd = args[0] if args else ""
if cmd == "print":
    label = args[1].rsplit("/", 1)[-1]
    sys.exit(0 if label in loaded else 1)
if cmd == "bootout":
    label = args[1].rsplit("/", 1)[-1]
    loaded.discard(label)
    loaded_path.write_text(json.dumps(sorted(loaded)), encoding="utf-8")
elif cmd == "bootstrap":
    plist = args[2]
    label = Path(plist).stem
    loaded.add(label)
    loaded_path.write_text(json.dumps(sorted(loaded)), encoding="utf-8")
with events.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"tool": "launchctl", "argv": args}}) + "\\n")
sys.exit(0)
""",
    )

    # Fake curl
    _write_exec(
        bin_dir / "curl",
        f"""#!{sys.executable}
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
url = args[-1] if args else ""
stdin_hdr = sys.stdin.read() if "@-" in args else ""
with Path(os.environ["FAKE_EVENTS_LOG"]).open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"tool": "curl", "url": url}}) + "\\n")
with Path(os.environ["FAKE_ARGV_LOG"]).open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"cmd": "curl", "argv": args}}) + "\\n")

if url.endswith("/admin/health"):
    print(json.dumps({{
        "ok": True,
        "status": "ok",
        "draining": False,
        "in_flight": 0,
        "probes": {{
            "guidepoint": {{"owner_lock_held": True, "standby": False}},
            "alphaengine": {{"owner_lock_held": True, "standby": False}},
        }},
    }}))
    sys.exit(0)
if url.endswith("/health"):
    # The real backend answers 503 while research-host is down.
    loaded = json.loads(Path(os.environ["FAKE_LOADED_FILE"]).read_text(encoding="utf-8"))
    print("200" if any("research-host" in label for label in loaded) else "503", end="")
    sys.exit(0)
if url.endswith("/admin/drain"):
    if "POST" in args:
        print(json.dumps({{"ok": True, "draining": True, "in_flight": 0}}) + "\\n200", end="")
    else:
        print(json.dumps({{"ok": True, "draining": False, "in_flight": 0}}) + "\\n200", end="")
    sys.exit(0)
print("200", end="")
sys.exit(0)
""",
    )

    return {
        "repo": repo,
        "script": prod / "rotate_datastore_passwords.sh",
        "env_file": env_file,
        "home": home,
        "bin_dir": bin_dir,
        "events": state_file,
        "gate_rev_file": rev_file,
        "loaded_file": loaded_file,
        "argv_log": argv_log,
        "pg_pw_file": pg_pw_file,
        "lock_file": lock_file,
        "archive_dir": archive_dir,
    }


def _run_rotate(
    sb: dict[str, Path],
    args: list[str],
    *,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "PATH": f"{sb['bin_dir']}:{os.environ['PATH']}",
        "HOME": str(sb["home"]),
        "DALTON_REPO_ROOT": str(sb["repo"]),
        "DALTON_DEPLOY_LOCK_FILE": str(sb["lock_file"]),
        "DALTON_LAUNCH_AGENTS_DIR": str(sb["home"] / "Library/LaunchAgents"),
        "DALTON_RESEARCH_HOST_ENV_FILE": str(sb["home"] / ".config/dalton/research-host.env"),
        "DALTON_OFFSITE_BACKUP_ENV_FILE": str(sb["home"] / ".config/dalton/offsite-backup.env"),
        "ROTATE_HEALTH_POLL_S": "0",
        "ROTATE_HEALTH_TIMEOUT_S": "5",
        "ROTATE_BACKUP_RETRY_DELAY_S": "0",
        "FAKE_EVENTS_LOG": str(sb["events"]),
        "FAKE_GATE_REV_FILE": str(sb["gate_rev_file"]),
        "FAKE_LOADED_FILE": str(sb["loaded_file"]),
        "FAKE_ARGV_LOG": str(sb["argv_log"]),
        "FAKE_PG_PW_FILE": str(sb["pg_pw_file"]),
        "FAKE_EXPECT_SERVICE_TOKEN": SERVICE_TOKEN,
        "DB_PASSWORD": "STALE_SHELL_DB_PASSWORD",
        "REDIS_PASSWORD": "STALE_SHELL_REDIS_PASSWORD",
        "REDIS_URL": "redis://:STALE_SHELL_REDIS_PASSWORD@redis:6379/0",
        "DATABASE_URL": "postgresql://stale/stale",
        "POSTGRES_PASSWORD": "STALE",
        "DALTON_BACKUP_PG_DSN": "postgresql://stale/backup",
        **(extra_env or {}),
    }
    return subprocess.run(
        ["bash", str(sb["script"]), *args],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )


def _read_events(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _parse_simple_env(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def test_env_file_flag_removed_and_dry_run_modifies_nothing(tmp_path: Path) -> None:
    sb = _setup_sandbox(tmp_path)
    bad = _run_rotate(sb, ["--env-file", str(sb["env_file"])])
    assert bad.returncode == 2
    assert "unknown argument: --env-file" in bad.stderr

    before = sb["env_file"].read_bytes()
    res = _run_rotate(sb, [])
    assert res.returncode == 0, res.stdout + res.stderr
    assert "Dry-run mode" in res.stdout
    assert sb["env_file"].read_bytes() == before
    assert sb["pg_pw_file"].read_text() == OLD_DB_PW
    assert not sb["archive_dir"].exists()


def test_preflight_failures_stop_before_any_change(tmp_path: Path) -> None:
    # Forbidden keys, missing INTERNAL_SERVICE_TOKEN, malformed .env, offsite creds
    cases = [
        ("DATABASE_URL", f"DB_PASSWORD={OLD_DB_PW}\nREDIS_PASSWORD={OLD_REDIS_PW}\nINTERNAL_SERVICE_TOKEN={SERVICE_TOKEN}\nDATABASE_URL=secret_url\n", "DATABASE_URL"),
        ("POSTGRES_PASSWORD", f"DB_PASSWORD={OLD_DB_PW}\nREDIS_PASSWORD={OLD_REDIS_PW}\nINTERNAL_SERVICE_TOKEN={SERVICE_TOKEN}\nPOSTGRES_PASSWORD=secret_pw\n", "POSTGRES_PASSWORD"),
        ("DALTON_BACKUP_PG_DSN", f"DB_PASSWORD={OLD_DB_PW}\nREDIS_PASSWORD={OLD_REDIS_PW}\nINTERNAL_SERVICE_TOKEN={SERVICE_TOKEN}\nDALTON_BACKUP_PG_DSN=secret_dsn\n", "DALTON_BACKUP_PG_DSN"),
        ("missing_service_token", f"DB_PASSWORD={OLD_DB_PW}\nREDIS_PASSWORD={OLD_REDIS_PW}\n", "INTERNAL_SERVICE_TOKEN"),
    ]
    for label, text, expected in cases:
        sb = _setup_sandbox(tmp_path / label, env_text="COMPOSE_PROJECT_NAME=dalton-langalpha\n" + text)
        res = _run_rotate(sb, ["--apply"])
        assert res.returncode != 0
        assert expected in res.stderr
        assert "secret_" not in res.stdout + res.stderr
        assert _read_events(sb["events"]) == []

    sb_off = _setup_sandbox(tmp_path / "bad_offsite", offsite_env_text="REDIS_PASSWORD=OFFSITE_SECRET\n")
    res_off = _run_rotate(sb_off, ["--apply"])
    assert res_off.returncode != 0
    assert "REDIS_PASSWORD" in res_off.stderr
    assert "OFFSITE_SECRET" not in res_off.stdout + res_off.stderr
    assert _read_events(sb_off["events"]) == []


def test_apply_happy_path_order_clean_gate_env_and_secret_hygiene(tmp_path: Path) -> None:
    env_text = (
        "COMPOSE_PROJECT_NAME=dalton-langalpha\n"
        "DB_USER=postgres\n"
        "DB_NAME=postgres\n"
        f"DB_PASSWORD={OLD_DB_PW}\n"
        f"REDIS_PASSWORD={OLD_REDIS_PW}\n"
        f"REDIS_URL=redis://:{OLD_REDIS_PW}@redis:6379/2\n"
        f"INTERNAL_SERVICE_TOKEN={SERVICE_TOKEN}\n"
    )
    sb = _setup_sandbox(tmp_path, env_text=env_text)
    res = _run_rotate(sb, ["--apply", "--max-wait-seconds", "12"])
    assert res.returncode == 0, res.stdout + res.stderr

    assert stat.S_IMODE(sb["env_file"].stat().st_mode) == 0o600
    new_env = _parse_simple_env(sb["env_file"])
    new_db_pw = new_env["DB_PASSWORD"]
    new_redis_pw = new_env["REDIS_PASSWORD"]
    assert re.fullmatch(r"[0-9a-f]{64}", new_db_pw)
    assert re.fullmatch(r"[0-9a-f]{64}", new_redis_pw)
    assert new_env["REDIS_URL"] == f"redis://:{new_redis_pw}@redis:6379/2"
    assert sb["pg_pw_file"].read_text() == new_db_pw

    # Secret hygiene: no secret in output or argv
    combined = res.stdout + res.stderr + sb["argv_log"].read_text(encoding="utf-8")
    for secret in (OLD_DB_PW, OLD_REDIS_PW, new_db_pw, new_redis_pw, SERVICE_TOKEN, ADMIN_TOKEN):
        assert secret not in combined

    events = _read_events(sb["events"])
    # Maintenance gate received INTERNAL_SERVICE_TOKEN and NO stale DB/Redis vars
    gate_events = [e for e in events if e.get("tool") == "gate"]
    assert gate_events and all(e["has_service_token"] is True and e["stale_env"] == [] for e in gate_events)

    # Step 5 disables both log_statement and log_min_error_statement
    pg_ev = next(e for e in events if e.get("tool") == "pg_alter_role")
    assert pg_ev["log_statement_none"] is True
    assert pg_ev["log_min_error_panic"] is True

    # Step 8 order: research-host first (backend /health needs it) -> /health -> TCP auth check -> gate resume -> watchdog
    idx_up = next(i for i, e in enumerate(events) if e.get("tool") == "compose" and e.get("cmd") == "up")
    idx_health = next(i for i in range(idx_up, len(events)) if events[i].get("tool") == "curl" and events[i]["url"].endswith(":8000/health"))
    idx_tcp = next(i for i, e in enumerate(events) if e.get("tool") == "compose" and e.get("cmd") == "tcp_verify")
    idx_rh_db = next(i for i in range(idx_up, len(events)) if events[i].get("tool") == "rh_db_check")
    idx_gate_open = next(i for i, e in enumerate(events) if e.get("tool") == "gate" and e.get("cmd") == "set" and e.get("paused") is False)
    idx_wd_start = next(i for i, e in enumerate(events) if e.get("tool") == "launchctl" and e["argv"][:1] == ["bootstrap"] and "backend-watchdog" in e["argv"][2])
    assert (events[idx_rh_db]["sql"], events[idx_rh_db]["uses_old_password"]) == ("SELECT 1", False)
    assert idx_up < idx_rh_db < idx_health < idx_tcp < idx_gate_open < idx_wd_start
    assert events[idx_up]["services"] == ["redis", "backend"]
    assert events[idx_up]["stale_env"] == []
    assert events[idx_tcp]["checks_auth_err"] is True


def test_sigint_during_backend_stop_rolls_back_and_restores_services(tmp_path: Path) -> None:
    sb = _setup_sandbox(tmp_path)
    before = sb["env_file"].read_bytes()
    res = _run_rotate(sb, ["--apply"], extra_env={"FAKE_FAIL_STEP": "sigint_stop_backend"})
    assert res.returncode != 0
    assert sb["env_file"].read_bytes() == before
    assert sb["pg_pw_file"].read_text() == OLD_DB_PW
    events = _read_events(sb["events"])
    assert any(e.get("tool") == "compose" and e.get("cmd") == "start" and e.get("services") == ["backend"] for e in events)
    assert any(e.get("tool") == "launchctl" and e["argv"][:1] == ["bootstrap"] and "research-host" in e["argv"][2] for e in events)
    assert any(e.get("tool") == "gate" and e.get("cmd") == "set" and e.get("paused") is False for e in events)
    assert any(e.get("tool") == "launchctl" and e["argv"][:1] == ["bootstrap"] and "backend-watchdog" in e["argv"][2] for e in events)


def test_research_host_verify_failure_kickstarts_research_host_on_rollback(tmp_path: Path) -> None:
    sb = _setup_sandbox(tmp_path)
    before = sb["env_file"].read_bytes()
    res = _run_rotate(sb, ["--apply"], extra_env={"FAKE_FAIL_STEP": "rh_db_fail"})
    assert res.returncode != 0
    assert sb["pg_pw_file"].read_text() == OLD_DB_PW
    assert sb["env_file"].read_bytes() == before

    events = _read_events(sb["events"])
    alters = [i for i, e in enumerate(events) if e.get("tool") == "pg_alter_role"]
    ups = [i for i, e in enumerate(events) if e.get("tool") == "compose" and e.get("cmd") == "up"]
    assert len(alters) == 2 and len(ups) == 2
    rb_kickstart = next(
        i for i in range(ups[1], len(events))
        if events[i].get("tool") == "launchctl"
        and events[i]["argv"][:2] == ["kickstart", "-k"]
        and "research-host" in events[i]["argv"][2]
    )
    rb_rh_health = next(
        i for i in range(rb_kickstart, len(events))
        if events[i].get("tool") == "curl" and events[i]["url"].endswith("/admin/health")
    )
    rb_db = next(i for i in range(rb_rh_health, len(events)) if events[i].get("tool") == "rh_db_check")
    assert (events[rb_db]["sql"], events[rb_db]["uses_old_password"]) == ("SELECT 1", True)
    assert alters[1] < ups[1] < rb_kickstart < rb_rh_health


def test_resume_gate_container_verify_failure_does_not_commit(tmp_path: Path) -> None:
    sb = _setup_sandbox(tmp_path)
    res = _run_rotate(sb, ["--apply"], extra_env={"FAKE_FAIL_STEP": "gate_verify_resume"})
    assert res.returncode != 0
    assert "COMMIT POINT reached" not in res.stdout
    assert "All steps completed successfully" not in res.stdout
    events = _read_events(sb["events"])
    assert not any(e.get("tool") == "pg_incr_backup" and e.get("tag") == "post-rotate-pw" for e in events)


def test_post_commit_backup_failure_retries_without_rollback(tmp_path: Path) -> None:
    sb = _setup_sandbox(tmp_path)
    res = _run_rotate(sb, ["--apply"], extra_env={"FAKE_FAIL_STEP": "post_backups"})
    assert res.returncode != 0
    new_env = _parse_simple_env(sb["env_file"])
    assert new_env["DB_PASSWORD"] != OLD_DB_PW
    assert sb["pg_pw_file"].read_text() == new_env["DB_PASSWORD"]
    events = _read_events(sb["events"])
    assert len([e for e in events if e.get("tool") == "pg_alter_role"]) == 1
    assert len([e for e in events if e.get("tool") == "pg_incr_backup" and e.get("tag") == "post-rotate-pw"]) == 2
    assert len([e for e in events if e.get("tool") == "config_backup"]) == 2
