"""Per-task core success/failure evaluators and registry for OC-1 data tasks (§3.4.3).

A manifest task names its evaluator with ``evaluator:``; tasks without one succeed on exit code 0.
A deployment adds its own evaluators in ``evaluators.py`` beside its task manifest
(``plugins/dalton_data/data_jobs/``, an ``EVALUATORS`` name-to-function table), loaded
by file path at import when the file exists.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
import json
from pathlib import Path
from types import ModuleType
from typing import Any, Literal

from src.dalton.data_jobs.manifest import find_manifest_entry
from src.dalton.data_jobs.runner_wrapper import (
    DEFAULT_WORKSPACE_DIR,
    EXIT_CODE_NO_OUTPUT_TIMEOUT,
    EXIT_CODE_TOTAL_TIMEOUT,
    extract_last_json_object,
)
from src.dalton.data_jobs.task_config import DEPLOYMENT_DATA_JOBS_DIR, load_deployment_data_jobs_module

TerminalRunStatus = Literal["succeeded", "failed", "timed_out"]
TimeoutKind = Literal["total", "no_output"]


def previous_weekday(ref_date: date) -> date:
    """Return the most recent weekday (Monday–Friday) strictly before ``ref_date`` (§3.4.3)."""
    cursor = ref_date - timedelta(days=1)
    while cursor.weekday() >= 5:
        cursor -= timedelta(days=1)
    return cursor


@dataclass
class TaskEvaluationContext:
    """Inputs supplied to a per-task core evaluator (§3.4.1, §3.4.3)."""

    job_key: str
    exit_code: int | None
    oom_killed: bool = False
    timed_out: bool = False
    timeout_kind: TimeoutKind | None = None
    stdout: str = ""
    data_root: Path = field(default_factory=lambda: Path("/app/var/dalton/openclaw-data"))
    started_at: datetime | None = None
    reference_date: date | None = None


@dataclass
class TaskEvaluationResult:
    """Outcome produced by a per-task core evaluator (§3.4.1, §3.4.3)."""

    ok: bool
    status: TerminalRunStatus
    failure_reason: str | None = None
    warnings: list[str] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)
    failure_code: str | None = None


EvaluatorFn = Callable[[TaskEvaluationContext], TaskEvaluationResult]

# Keyed by evaluator name; a manifest task picks one with ``evaluator:``.
EVALUATOR_REGISTRY: dict[str, EvaluatorFn] = {}


def _manifest_evaluator_name(job_key_or_code: str) -> str | None:
    entry = find_manifest_entry(job_key_or_code)
    return entry.evaluator if entry is not None else None


def get_evaluator(job_key_or_code: str) -> EvaluatorFn | None:
    """Look up the evaluator the manifest names for ``job_key`` (or task code)."""
    name = _manifest_evaluator_name(job_key_or_code)
    return EVALUATOR_REGISTRY.get(name) if name else None


def extract_all_json_objects(text: str) -> list[dict[str, Any]]:
    """Extract all top-level JSON dictionary objects from ``text`` in appearance order."""
    if not text:
        return []
    decoder = json.JSONDecoder()
    found: list[dict[str, Any]] = []
    idx = 0
    length = len(text)
    while idx < length:
        brace_pos = text.find("{", idx)
        if brace_pos == -1:
            break
        try:
            obj, end_pos = decoder.raw_decode(text, brace_pos)
        except json.JSONDecodeError:
            idx = brace_pos + 1
            continue
        if isinstance(obj, dict):
            found.append(obj)
        idx = max(brace_pos + 1, end_pos)
    return found


def resolve_data_root_path(raw_path: str | Path, data_root: Path) -> Path:
    """Map a container workspace path (``DEFAULT_WORKSPACE_DIR`` prefix) into ``data_root``."""
    raw_str = str(raw_path).strip()
    ws_prefix = DEFAULT_WORKSPACE_DIR.rstrip("/") + "/"
    if raw_str.startswith(ws_prefix):
        rel = raw_str[len(ws_prefix) :]
        return data_root / rel
    candidate = Path(raw_str)
    if not candidate.is_absolute():
        return data_root / candidate
    if candidate.exists():
        return candidate
    return candidate


def _extract_source_lag_metadata(last_obj: Mapping[str, Any]) -> dict[str, Any]:
    """Extract structured ``source_lag_only`` metadata from a failing monitor script's JSON summary."""
    sources = last_obj.get("sources")
    overall = last_obj.get("overall")
    if not isinstance(sources, Mapping) or not isinstance(overall, Mapping):
        return {}
    stale_keys = overall.get("stale_sources")
    if not isinstance(stale_keys, list) or not stale_keys:
        return {}
    stale_entries = [sources.get(k) for k in stale_keys]
    if not all(isinstance(ent, Mapping) and ent.get("source_lag_only") is True for ent in stale_entries):
        return {"source_lag_only": False}
    meta: dict[str, Any] = {"source_lag_only": True}
    for ent in stale_entries:
        if isinstance(ent, Mapping):
            td = str(ent.get("target_trade_date") or "").strip()
            if len(td) == 10:
                meta["source_lag_target_trade_date"] = td
                break
    raw_panels = last_obj.get("panels")
    if isinstance(raw_panels, Mapping):
        failed_panels = sorted(
            str(slug).strip()
            for slug, pinfo in raw_panels.items()
            if isinstance(pinfo, Mapping) and pinfo.get("ok") is False and str(slug).strip()
        )
        if failed_panels:
            meta["source_lag_panels"] = failed_panels
    return meta


def evaluate_task_run(ctx: TaskEvaluationContext) -> TaskEvaluationResult:
    """Run pre-checks (`timed_out`, wrapper exit codes 124/125, `oom_killed`, `exit_code == 0`) and dispatch."""
    if ctx.timed_out or ctx.exit_code in (EXIT_CODE_TOTAL_TIMEOUT, EXIT_CODE_NO_OUTPUT_TIMEOUT):
        kind: TimeoutKind = ctx.timeout_kind or (
            "no_output" if ctx.exit_code == EXIT_CODE_NO_OUTPUT_TIMEOUT else "total"
        )
        reason = "no_output_timed_out" if kind == "no_output" else "total_timed_out"
        return TaskEvaluationResult(
            ok=False,
            status="timed_out",
            failure_reason=reason,
            failure_code=reason,
            details={"timeout_kind": kind},
        )
    if ctx.oom_killed:
        return TaskEvaluationResult(
            ok=False,
            status="failed",
            failure_reason="oom_killed",
            failure_code="oom_killed",
        )
    if ctx.exit_code != 0:
        last_obj = extract_last_json_object(ctx.stdout)
        if isinstance(last_obj, dict):
            raw_index_dates = last_obj.get("index_dates")
            clean_index_dates = (
                {
                    str(k): str(v).strip()
                    for k, v in raw_index_dates.items()
                    if v is not None and str(v).strip()
                }
                if isinstance(raw_index_dates, dict)
                else {}
            )
            source_lag_meta = _extract_source_lag_metadata(last_obj)
            failure_summary = last_obj.get("failure_summary")
            if isinstance(failure_summary, str) and failure_summary.strip():
                details_map: dict[str, Any] = {
                    "failure_summary": failure_summary.strip(),
                    **source_lag_meta,
                }
                if clean_index_dates:
                    details_map["index_dates"] = clean_index_dates
                return TaskEvaluationResult(
                    ok=False,
                    status="failed",
                    failure_reason=failure_summary.strip(),
                    failure_code=f"exit_code_{ctx.exit_code}",
                    details=details_map,
                )
            err_reason = (
                last_obj.get("stale_reason")
                or last_obj.get("reason")
                or last_obj.get("error")
            )
            dates_suffix = ""
            if clean_index_dates:
                parts = [f"{k}={v}" for k, v in clean_index_dates.items()]
                dates_suffix = f" | 数据日期: {', '.join(parts)}"
            if isinstance(err_reason, str) and err_reason.strip():
                err_str = err_reason.strip()
                details_map = {"raw_error": err_str, **source_lag_meta}
                if clean_index_dates:
                    details_map["index_dates"] = clean_index_dates
                return TaskEvaluationResult(
                    ok=False,
                    status="failed",
                    failure_reason=f"{err_str}{dates_suffix}",
                    failure_code=None,
                    details=details_map,
                )
            if dates_suffix:
                return TaskEvaluationResult(
                    ok=False,
                    status="failed",
                    failure_reason=f"exit_code_{ctx.exit_code}{dates_suffix}",
                    failure_code=f"exit_code_{ctx.exit_code}",
                    details={"index_dates": clean_index_dates, **source_lag_meta},
                )
        entry = find_manifest_entry(ctx.job_key)
        for marker in entry.exit_failure_markers if entry is not None else ():
            if marker in (ctx.stdout or ""):
                return TaskEvaluationResult(
                    ok=False,
                    status="failed",
                    failure_reason=marker,
                    failure_code=marker,
                )
        return TaskEvaluationResult(
            ok=False,
            status="failed",
            failure_reason=f"exit_code_{ctx.exit_code}",
            failure_code=f"exit_code_{ctx.exit_code}",
        )

    name = _manifest_evaluator_name(ctx.job_key)
    if not name:
        return TaskEvaluationResult(ok=True, status="succeeded")
    evaluator = EVALUATOR_REGISTRY.get(name)
    if evaluator is None:
        # e.g. the deployment's evaluators.py failed to load: never pass a run its check did not see.
        reason = f"evaluator_unavailable:{name}"
        return TaskEvaluationResult(ok=False, status="failed", failure_reason=reason, failure_code=reason)
    return evaluator(ctx)


DEPLOYMENT_EVALUATORS_PATH = DEPLOYMENT_DATA_JOBS_DIR / "evaluators.py"


def load_deployment_evaluators(path: Path = DEPLOYMENT_EVALUATORS_PATH) -> ModuleType | None:
    """Merge a deployment's ``EVALUATORS`` from ``path`` into ``EVALUATOR_REGISTRY``."""
    module = load_deployment_data_jobs_module(path, "dalton_deployment_data_job_evaluators")
    if module is None:
        return None
    EVALUATOR_REGISTRY.update(getattr(module, "EVALUATORS", {}))
    return module


DEPLOYMENT_EVALUATORS = load_deployment_evaluators()
