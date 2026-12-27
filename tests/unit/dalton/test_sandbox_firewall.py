"""Unit tests for sandbox_firewall.sh, sandbox_firewall_colima.sh, and deploy_main.sh hook."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
_FW_SCRIPT = _REPO_ROOT / "scripts/standalone/sandbox_firewall.sh"
_COLIMA_SCRIPT = _REPO_ROOT / "scripts/dalton/ops/prod/sandbox_firewall_colima.sh"
_DEPLOY_SCRIPT = _REPO_ROOT / "scripts/dalton/ops/prod/deploy_main.sh"


def _write_exec(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)
    return path


def _make_fake_iptables_tools(bin_dir: Path, state_file: Path, *, has_docker_user: bool = True) -> None:
    initial = {
        "chains": {
            "INPUT": ["-j ACCEPT"],
            **({"DOCKER-USER": ["-j RETURN"]} if has_docker_user else {}),
        },
        "restore_inputs": [],
    }
    state_file.write_text(json.dumps(initial), encoding="utf-8")

    # Canonicalize rules like real `iptables -S` (RELATED,ESTABLISHED; /32 on ctorigdst; --reject-with icmp-port-unreachable).
    canon_helper = """
import re
def canonicalize_rule(rule: str) -> str:
    r = rule.strip()
    r = r.replace("ESTABLISHED,RELATED", "RELATED,ESTABLISHED")
    r = re.sub(r"(--ctorigdst [0-9.]+)(?=[ ]|$)", r"\\1/32", r)
    if r.endswith("-j REJECT"):
        r = r + " --reject-with icmp-port-unreachable"
    return r
"""
    _write_exec(
        bin_dir / "iptables",
        f"""#!{sys.executable}
import json, os, sys
from pathlib import Path
{canon_helper}
sf = Path(os.environ["FAKE_IPT_STATE"])
data = json.loads(sf.read_text(encoding="utf-8"))
chains = data["chains"]

args = sys.argv[1:]
if args[:1] == ["-w"]:
    args = args[1:]

def fmt_rule(rule_args):
    out = []
    i = 0
    while i < len(rule_args):
        tok = rule_args[i]
        if tok == "--log-prefix" and i + 1 < len(rule_args):
            out.append("--log-prefix")
            out.append(f'"{{rule_args[i+1]}}"')
            i += 2
            continue
        out.append(tok)
        i += 1
    return canonicalize_rule(" ".join(out))

def save():
    sf.write_text(json.dumps(data), encoding="utf-8")

cmd = args[0] if args else ""
if cmd == "-n" and args[1:2] == ["-L"]:
    sys.exit(0 if args[2] in chains else 1)
if cmd == "-F":
    chain = args[1]
    if chain not in chains: sys.exit(1)
    chains[chain] = []; save(); sys.exit(0)
if cmd == "-X":
    chain = args[1]
    if chain not in chains: sys.exit(1)
    del chains[chain]; save(); sys.exit(0)
if cmd == "-I":
    chain = args[1]; pos = int(args[2]) - 1
    chains[chain].insert(pos, fmt_rule(args[3:])); save(); sys.exit(0)
if cmd == "-C":
    chain = args[1]; rule = fmt_rule(args[2:])
    sys.exit(0 if chain in chains and rule in chains[chain] else 1)
if cmd == "-D":
    chain = args[1]; rule = fmt_rule(args[2:])
    if chain not in chains or rule not in chains[chain]: sys.exit(1)
    chains[chain].remove(rule); save(); sys.exit(0)
if cmd == "-S":
    chain = args[1]
    if chain not in chains: sys.exit(1)
    print(f"-N {{chain}}")
    for r in chains[chain]:
        print(f"-A {{chain}} {{r}}")
    sys.exit(0)
if cmd == "-L":
    chain = args[1]
    if chain not in chains: sys.exit(1)
    print(f"Chain {{chain}} (2 references)")
    print("num   pkts bytes target     prot opt in     out     source               destination")
    for idx, r in enumerate(chains[chain], 1):
        print(f"{{idx:<5}} {{idx*10:<4}} {{idx*100:<5}} {{r}}")
    sys.exit(0)
sys.stderr.write(f"unsupported fake iptables args: {{args}}\\n")
sys.exit(2)
""",
    )

    _write_exec(
        bin_dir / "iptables-restore",
        f"""#!{sys.executable}
import json, os, sys
from pathlib import Path
{canon_helper}
args = sys.argv[1:]
if "-w" not in args or "--noflush" not in args:
    sys.stderr.write(f"expected -w --noflush, got {{args}}\\n")
    sys.exit(2)
sf = Path(os.environ["FAKE_IPT_STATE"])
data = json.loads(sf.read_text(encoding="utf-8"))
chains = data["chains"]
raw = sys.stdin.read()
data.setdefault("restore_inputs", []).append(raw)
for line in raw.splitlines():
    s = line.strip()
    if not s or s.startswith("#") or s in ("*filter", "COMMIT"):
        continue
    if s.startswith(":"):
        name = s[1:].split()[0]
        chains[name] = []
        continue
    if s.startswith("-A "):
        parts = s.split(None, 2)
        chains.setdefault(parts[1], []).append(canonicalize_rule(parts[2]))
sf.write_text(json.dumps(data), encoding="utf-8")
sys.exit(0)
""",
    )


def _make_fake_systemctl(bin_dir: Path, log_file: Path) -> None:
    _write_exec(
        bin_dir / "systemctl",
        f"""#!{sys.executable}
import json, os, sys
from pathlib import Path
with Path(os.environ["FAKE_SYSTEMCTL_LOG"]).open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(sys.argv[1:]) + "\\n")
sys.exit(0)
""",
    )


def _run_fw(
    bin_dir: Path,
    state_file: Path,
    unit_path: Path,
    systemctl_log: Path,
    args: list[str],
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(_FW_SCRIPT), *args],
        env={
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "FAKE_IPT_STATE": str(state_file),
            "FAKE_SYSTEMCTL_LOG": str(systemctl_log),
            "SYSTEMD_UNIT_PATH": str(unit_path),
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )


def test_standalone_script_has_no_product_names_or_dotenv_reads() -> None:
    text = _FW_SCRIPT.read_text(encoding="utf-8").lower()
    for forbidden in ("dalton", "everflow", "192.168.5.2", "8951", "8962", "colima"):
        assert forbidden not in text, f"unexpected '{forbidden}' in {_FW_SCRIPT}"
    code_lines = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    assert ".env" not in code_lines, f"unexpected '.env' read in {_FW_SCRIPT}"


def test_missing_docker_user_chain_exits_nonzero_with_reason(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    state = tmp_path / "ipt.json"
    _make_fake_iptables_tools(bin_dir, state, has_docker_user=False)
    res = _run_fw(bin_dir, state, tmp_path / "u.service", tmp_path / "sc.log", ["apply", "--iface", "docker0"])
    assert res.returncode != 0
    assert "DOCKER-USER" in res.stderr
    assert json.loads(state.read_text())["chains"] == {"INPUT": ["-j ACCEPT"]}


def test_apply_uses_iptables_restore_exact_format_idempotency_check_and_remove(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    state = tmp_path / "ipt.json"
    _make_fake_iptables_tools(bin_dir, state, has_docker_user=True)
    unit = tmp_path / "sandbox-firewall.service"
    unit.write_text("[Unit]\nDescription=test\n", encoding="utf-8")
    sys_log = tmp_path / "systemctl.log"

    common_args = ["--iface", "br-sandbox0", "--allow", "10.0.0.2:8000", "--allow", "10.0.0.2:9000"]

    r1 = _run_fw(bin_dir, state, unit, sys_log, ["apply", *common_args])
    assert r1.returncode == 0, r1.stdout + r1.stderr
    snap1 = json.loads(state.read_text())
    r2 = _run_fw(bin_dir, state, unit, sys_log, ["apply", *common_args])
    assert r2.returncode == 0, r2.stdout + r2.stderr
    snap2 = json.loads(state.read_text())
    assert snap2["chains"] == snap1["chains"]

    assert ":SANDBOX-EGRESS - [0:0]" in snap1["restore_inputs"][0]
    chains = snap2["chains"]
    assert chains["DOCKER-USER"][0] == "-i br-sandbox0 -j SANDBOX-EGRESS"
    assert chains["INPUT"][0] == "-i br-sandbox0 -j SANDBOX-EGRESS"
    assert chains["SANDBOX-EGRESS"] == [
        "-m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT",
        "-p tcp -m conntrack --ctorigdst 10.0.0.2/32 --ctorigdstport 8000 -j ACCEPT",
        "-p tcp -m conntrack --ctorigdst 10.0.0.2/32 --ctorigdstport 9000 -j ACCEPT",
        "-o br-sandbox0 -j RETURN",
        "-d 169.254.0.0/16 -j REJECT --reject-with icmp-port-unreachable",
        "-d 10.0.0.0/8 -j REJECT --reject-with icmp-port-unreachable",
        "-d 172.16.0.0/12 -j REJECT --reject-with icmp-port-unreachable",
        "-d 192.168.0.0/16 -j REJECT --reject-with icmp-port-unreachable",
        "-d 100.64.0.0/10 -j REJECT --reject-with icmp-port-unreachable",
        "-j RETURN",
    ]

    rc = _run_fw(bin_dir, state, unit, sys_log, ["check", *common_args])
    assert rc.returncode == 0, rc.stdout + rc.stderr
    assert "hit counters" in rc.stdout

    # Prepending a rule ahead of DOCKER-USER jump fails check
    bad = json.loads(state.read_text())
    bad["chains"]["DOCKER-USER"].insert(0, "-j ACCEPT")
    state.write_text(json.dumps(bad), encoding="utf-8")
    assert _run_fw(bin_dir, state, unit, sys_log, ["check", *common_args]).returncode != 0

    _make_fake_systemctl(bin_dir, sys_log)
    rr = _run_fw(bin_dir, state, unit, sys_log, ["remove", "--iface", "br-sandbox0"])
    assert rr.returncode == 0, rr.stdout + rr.stderr
    assert "SANDBOX-EGRESS" not in json.loads(state.read_text())["chains"]
    assert not unit.exists()
    sc_calls = [json.loads(line) for line in sys_log.read_text().splitlines() if line.strip()]
    assert ["disable", "sandbox-firewall.service"] in sc_calls
    assert ["daemon-reload"] in sc_calls


def test_observe_mode_uses_rate_limited_log_and_check_respects_mode(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    state = tmp_path / "ipt.json"
    _make_fake_iptables_tools(bin_dir, state, has_docker_user=True)
    unit = tmp_path / "sandbox-firewall.service"
    sys_log = tmp_path / "systemctl.log"

    r_obs = _run_fw(bin_dir, state, unit, sys_log, ["observe", "--iface", "docker0"])
    assert r_obs.returncode == 0, r_obs.stdout + r_obs.stderr
    rules = json.loads(state.read_text())["chains"]["SANDBOX-EGRESS"]
    assert not any("-j REJECT" in r for r in rules)
    assert len([r for r in rules if "-j LOG" in r]) == 5
    assert _run_fw(bin_dir, state, unit, sys_log, ["check", "--iface", "docker0"]).returncode != 0
    assert _run_fw(bin_dir, state, unit, sys_log, ["check", "--iface", "docker0", "--expect-mode", "observe"]).returncode == 0


def test_colima_wrapper_restarts_unit_on_apply_and_stops_on_remove(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    log_file = tmp_path / "colima_calls.jsonl"
    _write_exec(
        bin_dir / "colima",
        f"""#!{sys.executable}
import json, os, sys
from pathlib import Path
stdin_data = sys.stdin.read() if not sys.stdin.isatty() else ""
with Path(os.environ["FAKE_COLIMA_LOG"]).open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"argv": sys.argv[1:], "stdin": stdin_data}}) + "\\n")
sys.exit(0)
""",
    )
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "FAKE_COLIMA_LOG": str(log_file)}

    res = subprocess.run(["bash", str(_COLIMA_SCRIPT), "apply"], env=env, capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stdout + res.stderr
    calls = [json.loads(line) for line in log_file.read_text().splitlines() if line.strip()]
    assert len(calls) == 5
    unit_text = calls[1]["stdin"]
    assert "After=docker.service" in unit_text and "PartOf=docker.service" in unit_text
    assert "ExecStop=" not in unit_text
    for port in ("8000", "8951", "8962", "9000"):
        assert f"--allow 192.168.5.2:{port}" in unit_text
    assert calls[4]["argv"] == ["ssh", "--", "sudo", "systemctl", "restart", "sandbox-firewall.service"]

    log_file.write_text("", encoding="utf-8")
    r_rm = subprocess.run(["bash", str(_COLIMA_SCRIPT), "remove"], env=env, capture_output=True, text=True, check=False)
    assert r_rm.returncode == 0, r_rm.stdout + r_rm.stderr
    rm_calls = [json.loads(line) for line in log_file.read_text().splitlines() if line.strip()]
    assert rm_calls[0]["argv"] == ["ssh", "--", "sudo", "systemctl", "stop", "sandbox-firewall.service"]


def test_deploy_main_firewall_check_warns_without_failing(tmp_path: Path) -> None:
    res_missing = subprocess.run(
        ["bash", "-c", f'set -uo pipefail\nsource "{_DEPLOY_SCRIPT}"\n_check_post_deploy_sandbox_firewall\n'],
        env={**os.environ, "DALTON_DEPLOY_LIB_ONLY": "1", "DALTON_REPO_ROOT": str(tmp_path)},
        capture_output=True, text=True, check=False,
    )
    assert res_missing.returncode == 0 and "WARN:" in res_missing.stderr

    fw = tmp_path / "scripts/dalton/ops/prod/sandbox_firewall_colima.sh"
    _write_exec(fw, "#!/usr/bin/env bash\nexit 1\n")
    res_fail = subprocess.run(
        ["bash", "-c", f'set -uo pipefail\nsource "{_DEPLOY_SCRIPT}"\n_check_post_deploy_sandbox_firewall\n'],
        env={**os.environ, "DALTON_DEPLOY_LIB_ONLY": "1", "DALTON_REPO_ROOT": str(tmp_path)},
        capture_output=True, text=True, check=False,
    )
    assert res_fail.returncode == 0 and "WARN:" in res_fail.stderr
