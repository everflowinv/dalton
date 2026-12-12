#!/usr/bin/env bash
# End-to-end verification of the host-side Dalton research-host (:8951) connectors
# and host-task-daemon (:8952). Never echoes tokens.
set -euo pipefail

while [[ $# -gt 0 ]]; do
    case "$1" in
        -h|--help)
            echo "Usage: check_bridge.sh"
            exit 0
            ;;
        *)
            echo "ERROR: unknown argument: $1" >&2
            exit 2
            ;;
    esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"

HOST_ENV_FILE="${DALTON_RESEARCH_HOST_ENV_FILE:-${HOME}/.config/dalton/research-host.env}"

PYTHON_BIN="${DALTON_OCW_PYTHON:-/opt/homebrew/bin/python3}"
if [[ ! -x "${PYTHON_BIN}" ]]; then
    PYTHON_BIN="$(command -v python3)"
fi

"${PYTHON_BIN}" - "${HOST_ENV_FILE}" "${REPO_ROOT}" <<'PY'
import json
import os
import secrets
import subprocess
import sys
import urllib.request
from pathlib import Path

host_env_file = Path(sys.argv[1])
repo_root = Path(sys.argv[2]) if len(sys.argv) > 2 and sys.argv[2] else Path.cwd()

if str(repo_root) not in sys.path:
    sys.path.insert(0, str(repo_root))

from scripts.dalton.research_runtime.legacy_shared import (  # noqa: E402
    normalize_research_host_url as _normalize_research_host_url,
)
from src.dalton.capabilities import (  # noqa: E402
    is_research_source_enabled,
    load_deployment_capability_env,
)

# Reuse the runtime shared dotenv parser & canonical control-key precedence:
# process env > shared repo .env > private service env file (which NEVER overrides control keys).
repo_env_path = repo_root / ".env"
merged_env = load_deployment_capability_env(
    repo_env_file=repo_env_path,
    service_env_file=host_env_file if host_env_file.is_file() else None,
    environ=dict(os.environ),
)
merged_env.setdefault("APP_ENV", "dalton")


def _launchd_loaded(label: str) -> bool:
    try:
        return (
            subprocess.run(
                ["launchctl", "print", f"gui/{os.getuid()}/{label}"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=5,
            ).returncode
            == 0
        )
    except (FileNotFoundError, OSError, subprocess.SubprocessError):
        return False


research_host_url = (
    _normalize_research_host_url(merged_env.get("DALTON_RESEARCH_HOST_URL") or "")
    or "http://127.0.0.1:8951"
).rstrip("/")
research_host_token = (merged_env.get("DALTON_RESEARCH_HOST_TOKEN") or "").strip()
if not research_host_token:
    raise SystemExit("ERROR: DALTON_RESEARCH_HOST_TOKEN missing in env")
research_admin_token = (merged_env.get("DALTON_RESEARCH_ADMIN_TOKEN") or "").strip()

# 0a-host. research-host (:8951) /healthz check
with urllib.request.urlopen(f"{research_host_url}/healthz", timeout=10) as rh_resp:
    rh_health = json.loads(rh_resp.read().decode("utf-8"))
assert rh_health.get("ok") is True, f"research-host healthz failed: {rh_health}"
assert rh_health.get("draining") is not True, f"research-host is draining: {rh_health}"
print(f"[0a-host] GET {research_host_url}/healthz OK: draining={rh_health.get('draining')}")

# 0a-daemon. Optional host-task-daemon (:8952) /healthz check when loaded in launchd
_htd_loaded = _launchd_loaded("com.dalton.host-task-daemon")

if _htd_loaded:
    _daemon_port = int(merged_env.get("DALTON_HOST_TASK_DAEMON_PORT") or "8952")
    _daemon_url = f"http://127.0.0.1:{_daemon_port}"
    with urllib.request.urlopen(f"{_daemon_url}/healthz", timeout=10) as htd_resp:
        htd_health = json.loads(htd_resp.read().decode("utf-8"))
    assert isinstance(htd_health, dict), f"host-task-daemon healthz invalid: {htd_health}"
    assert htd_health.get("ok") is True, f"host-task-daemon healthz ok!=true: {htd_health}"
    assert htd_health.get("owner_lock_held") is True, (
        f"host-task-daemon healthz owner_lock_held!=true: {htd_health}"
    )
    assert htd_health.get("draining") is False, (
        f"host-task-daemon healthz draining!=false: {htd_health}"
    )
    assert htd_health.get("fence_lost") is False, (
        f"host-task-daemon healthz fence_lost!=false: {htd_health}"
    )
    print(
        f"[0a-daemon] GET {_daemon_url}/healthz OK: "
        f"owner_lock_held={htd_health.get('owner_lock_held')} "
        f"draining={htd_health.get('draining')} "
        f"fence_lost={htd_health.get('fence_lost')} "
        f"active_runs={htd_health.get('active_runs')}"
    )
else:
    print(
        "[0a-daemon] com.dalton.host-task-daemon is not loaded in launchd; "
        "skipping host-task-daemon /healthz check"
    )


def _build_ingest_preview_payload(kind: str) -> bytes:
    nonce = secrets.token_hex(8)
    if kind == "wiki":
        payload = {
            "target_type": "company",
            "target": "ops-probe",
            "content_type": "note",
            "date": "2026-01-01",
            "content": f"Dalton check_bridge wiki preview probe (dry_run only, nonce={nonce}).",
            "dry_run": True,
        }
    else:
        payload = {
            "institution": "DaltonOpsProbe",
            "title": "Controlled Ops Preview Probe",
            "date": "2026-01-01",
            "content": f"Dalton check_bridge sales-note preview probe (dry_run only, nonce={nonce}).",
            "dry_run": True,
        }
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def _attach_ops_caller_headers(hdrs: dict, admin_token: str) -> None:
    if not admin_token:
        return
    try:
        from src.dalton.sandbox_caller_identity import sign_caller_token

        caller_tok = sign_caller_token(
            {"user": "ops:check-bridge", "tier": "admin"},
            admin_token=admin_token,
        )
        if caller_tok:
            hdrs["X-Dalton-Caller-Scope"] = "per-request"
            hdrs["X-Dalton-Caller-Token"] = caller_tok
    except Exception:
        pass


def host_rpc(endpoint_path: str, method: str, params: dict, req_id: int = 1) -> dict:
    body = json.dumps({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}).encode("utf-8")
    hdrs = {
        "Authorization": f"Bearer {research_host_token}",
        "Content-Type": "application/json",
        "X-Dalton-Ops-Controlled-Probe": "1",
    }
    _attach_ops_caller_headers(hdrs, research_admin_token)
    req = urllib.request.Request(
        f"{research_host_url}{endpoint_path}",
        data=body,
        headers=hdrs,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=180) as r:
        return json.loads(r.read().decode("utf-8"))


# 1. dalton_company_wiki search (via dalton-research-host)
r1 = host_rpc(
    "/mcp/company-wiki",
    "tools/call",
    {
        "name": "search",
        "arguments": {
            "query": "Meta CAPEX",
            "params": {"company": "META"},
            "limit": 2,
        },
    },
    1,
)
assert "error" not in r1 and r1.get("result", {}).get("isError") is not True, f"company-wiki MCP error: {r1}"
p1 = json.loads(r1["result"]["content"][0]["text"])
s1 = p1.get("_sources") or []
assert p1.get("ok") is True and len(s1) > 0, f"dalton_company_wiki search failed: {p1.get('error')}"
print(f"[1/7] dalton_company_wiki.search OK: status={p1.get('status')} sources={len(s1)} first={s1[0]['document_id']} ({s1[0]['identity']})")

# 2. AlphaEngine search_library (via dalton-research-host)
r2 = host_rpc(
    "/mcp/alphaengine",
    "tools/call",
    {
        "name": "search_library",
        "arguments": {
            "query": "Meta AI",
            "params": {"companies": ["META"]},
        },
    },
    2,
)
assert "error" not in r2 and r2.get("result", {}).get("isError") is not True, f"alphaengine host MCP error: {r2}"
p2 = json.loads(r2["result"]["content"][0]["text"])
s2 = p2.get("_declared_sources") or p2.get("_sources") or []
assert p2.get("ok") is True and len(s2) > 0, f"dalton_alphaengine.search_library failed: {p2.get('error')}"
print(f"[2/7] dalton_alphaengine.search_library OK: status={p2.get('status')} sources={len(s2)}")

# 3. dalton_guidepoint search_library (via dalton-research-host)
r3 = host_rpc(
    "/mcp/guidepoint",
    "tools/call",
    {
        "name": "search_library",
        "arguments": {
            "query": "Meta",
        },
    },
    3,
)
assert "error" not in r3 and r3.get("result", {}).get("isError") is not True, f"guidepoint MCP error: {r3}"
p3 = json.loads(r3["result"]["content"][0]["text"])
s3 = p3.get("_sources") or []
assert p3.get("ok") is True and len(s3) > 0, f"dalton_guidepoint search_library failed: {p3.get('error')}"
assert s3[0]["identity"] == "expert"
print(f"[3/7] dalton_guidepoint.search_library OK: status={p3.get('status')} sources={len(s3)} first={s3[0]['document_id']} ({s3[0]['publisher']})")

# 4. dalton_market_regime snapshot (via dalton-research-host)
r4 = host_rpc(
    "/mcp/market-regime",
    "tools/call",
    {"name": "snapshot", "arguments": {}},
    4,
)
assert "error" not in r4 and r4.get("result", {}).get("isError") is not True, f"market-regime MCP error: {r4}"
p4 = json.loads(r4["result"]["content"][0]["text"])
assert p4.get("ok") is True, f"dalton_market_regime.snapshot failed: {p4.get('error')}"
print(f"[4/7] dalton_market_regime.snapshot OK: status={p4.get('status')}")

# 5. dalton_estimates consensus (via dalton-research-host)
r5 = host_rpc(
    "/mcp/estimates",
    "tools/call",
    {
        "name": "consensus",
        "arguments": {"ticker": "META"},
    },
    5,
)
assert "error" not in r5 and r5.get("result", {}).get("isError") is not True, f"estimates host MCP error: {r5}"
p5 = json.loads(r5["result"]["content"][0]["text"])
s5 = p5.get("_declared_sources") or p5.get("_sources") or []
assert p5.get("ok") is True and len(s5) > 0, f"dalton_estimates.consensus failed: {p5.get('error')}"
print(f"[5/7] dalton_estimates.consensus OK: status={p5.get('status')} sources={len(s5)}")

# 6-7. Direct research-host (:8951) ingest dry-run probes (/ingest/wiki & /ingest/sales-notes)
assert research_admin_token, (
    "DALTON_RESEARCH_ADMIN_TOKEN is required to verify direct :8951 /ingest/wiki and /ingest/sales-notes dry-run probes"
)
for idx, (ing_kind, rh_ing) in enumerate(
    (("wiki", "/ingest/wiki"), ("sales-notes", "/ingest/sales-notes")),
    start=6,
):
    if ing_kind == "sales-notes" and not is_research_source_enabled(ing_kind, environ=merged_env):
        print(f"[{idx}/7] POST {rh_ing} (dry_run) skipped (sales-notes off)")
        continue
    req_ing = urllib.request.Request(
        f"{research_host_url}{rh_ing}",
        data=_build_ingest_preview_payload(ing_kind),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {research_admin_token}",
            "X-Dalton-Ops-Controlled-Probe": "1",
        },
        method="POST",
    )
    with urllib.request.urlopen(req_ing, timeout=15) as ing_r:
        assert ing_r.status == 200, f"Expected 200 from {rh_ing}, got {ing_r.status}"
        ing_body = json.loads(ing_r.read().decode("utf-8"))
        assert isinstance(ing_body, dict) and ing_body.get("ok") is True and (
            ing_body.get("status") == "preview" or ing_body.get("dry_run") is True
        ), f"Expected ok=true preview response from {rh_ing}, got {ing_body}"
    print(f"[{idx}/7] POST {rh_ing} (dry_run) OK: status={ing_body.get('status')}")

print("ALL RESEARCH-HOST CHECKS PASSED.")
PY
