"""Admin-managed parameter override service for manifest-declared data-task assets.

Core code stays task- and asset-agnostic: each data task declares its ``overridable_assets``
(``asset_key`` + ``validator``) in ``manifest.yaml``, and deployment plugins provide the
handler table in ``plugins/dalton_data/data_jobs/override_validators.py``. All file reads,
atomic writes, and unlinks go through ``safe_fs`` with ``O_NOFOLLOW`` directory verification.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from types import ModuleType
from typing import Any

from src.dalton.data_jobs.container_runner import build_path_map
from src.dalton.data_jobs.manifest import OverrideAssetDecl, find_manifest_entry
from src.dalton.data_jobs.safe_fs import (
    SafeFsError,
    normalize_strict_relative_parts,
    safe_atomic_write_bytes,
    safe_read_contained_regular_bytes,
    safe_unlink_contained_regular_file,
)
from src.dalton.data_jobs.task_config import (
    DEPLOYMENT_DATA_JOBS_DIR,
    load_deployment_data_jobs_module,
)

DEPLOYMENT_OVERRIDE_VALIDATORS_PATH = DEPLOYMENT_DATA_JOBS_DIR / "override_validators.py"

OVERRIDE_HANDLER_REGISTRY: dict[str, Any] = {}


class OverrideError(ValueError):
    """Structured error raised by data-task parameter override operations."""

    def __init__(self, message: str, *, code: str = "override_error") -> None:
        super().__init__(message)
        self.code = code


def load_deployment_override_validators(
    path: Path = DEPLOYMENT_OVERRIDE_VALIDATORS_PATH,
) -> ModuleType | None:
    """Merge deployment ``OVERRIDE_HANDLERS`` from ``path`` into ``OVERRIDE_HANDLER_REGISTRY``."""
    module = load_deployment_data_jobs_module(path, "dalton_deployment_data_job_override_validators")
    if module is None:
        return None
    handlers = getattr(module, "OVERRIDE_HANDLERS", None)
    if isinstance(handlers, Mapping):
        OVERRIDE_HANDLER_REGISTRY.update(handlers)
    return module


DEPLOYMENT_OVERRIDE_VALIDATORS = load_deployment_override_validators()


def _resolve_data_root(data_root: Path | None) -> Path:
    if data_root is not None:
        return Path(data_root)
    return build_path_map().backend_data_root


def _resolve_declared_asset(
    job_key: str,
    asset_key: str | None = None,
) -> tuple[str, OverrideAssetDecl, Any, str]:
    """Resolve ``(canonical_job_key, decl, handler, override_rel_path)`` or raise ``OverrideError``."""
    entry = find_manifest_entry(job_key)
    if entry is None:
        raise OverrideError(f"未找到数据任务：{job_key}", code="unknown_data_task")
    decls = list(entry.overridable_assets or [])
    if not decls:
        raise OverrideError(
            f"数据任务 {entry.job_key} 未声明可覆盖的参数资产。",
            code="override_not_declared",
        )

    cleaned_key = str(asset_key or "").strip() or None
    if cleaned_key is None:
        if len(decls) > 1:
            keys = ", ".join(d.asset_key for d in decls)
            raise OverrideError(
                f"数据任务 {entry.job_key} 声明了多个可覆盖资产，请指定 asset_key（可选：{keys}）。",
                code="asset_key_required",
            )
        selected = decls[0]
    else:
        matched = [d for d in decls if d.asset_key == cleaned_key]
        if not matched:
            keys = ", ".join(d.asset_key for d in decls)
            raise OverrideError(
                f"资产键 {cleaned_key!r} 未在任务 {entry.job_key} 的 overridable_assets 中声明（可选：{keys}）。",
                code="undeclared_asset",
            )
        selected = matched[0]

    handler = OVERRIDE_HANDLER_REGISTRY.get(selected.validator)
    if handler is None:
        raise OverrideError(
            f"未找到参数覆盖校验器：{selected.validator}",
            code="validator_unavailable",
        )

    try:
        override_rel_path = "/".join(normalize_strict_relative_parts(str(handler.override_rel_path)))
    except SafeFsError as exc:
        raise OverrideError(str(exc), code=exc.code) from exc
    return entry.job_key, selected, handler, override_rel_path


def _read_existing_override_bytes(
    base_dir: Path,
    override_rel_path: str,
    *,
    max_bytes: int,
    override_location: str,
    for_mutation: bool,
) -> tuple[bytes | None, str | None]:
    """Read current override bytes via ``safe_fs``; return ``(bytes_or_none, corrupt_reason)``."""
    try:
        raw = safe_read_contained_regular_bytes(
            base_dir,
            override_rel_path,
            max_bytes=max_bytes,
            allow_missing=True,
            too_large_code="override_too_large",
            empty_code="override_empty",
            nonregular_code="non_regular_file",
        )
        return raw, None
    except SafeFsError as exc:
        if exc.code in ("override_empty", "override_too_large"):
            if for_mutation:
                raise OverrideError(
                    f"覆盖文件已损坏或超出限制（{exc}），为避免丢失其他条目已中止修改；"
                    f"请手工修复或删除文件后重试：{override_location}",
                    code="override_file_corrupt",
                ) from exc
            return None, str(exc)
        raise OverrideError(str(exc), code=exc.code) from exc


def read_task_override(
    job_key: str,
    *,
    asset_key: str | None = None,
    data_root: Path | None = None,
) -> dict[str, Any]:
    """Return a summary of a declared data-task parameter override (never raw file text)."""
    canonical_key, decl, handler, override_rel_path = _resolve_declared_asset(job_key, asset_key)
    base_dir = _resolve_data_root(data_root)
    override_location = str(base_dir / override_rel_path)

    raw_bytes, corrupt_reason = _read_existing_override_bytes(
        base_dir,
        override_rel_path,
        max_bytes=int(handler.max_bytes),
        override_location=override_location,
        for_mutation=False,
    )
    if corrupt_reason is not None:
        return {
            "ok": True,
            "job_key": canonical_key,
            "asset_key": decl.asset_key,
            "override_rel_path": override_rel_path,
            "override_location": override_location,
            "override_exists": True,
            "valid": False,
            "entry_count": 0,
            "entries_summary": [],
            "validation_error": corrupt_reason,
            "manual_recovery_hint": f"请手工修复或删除覆盖文件：{override_location}",
        }

    summary = dict(handler.summarize(raw_bytes))
    result: dict[str, Any] = {
        "ok": True,
        "job_key": canonical_key,
        "asset_key": decl.asset_key,
        "override_rel_path": override_rel_path,
        "override_location": override_location,
        **summary,
    }
    if result.get("valid") is False:
        result["manual_recovery_hint"] = f"请手工修复或删除覆盖文件：{override_location}"
    return result


def upsert_task_override_entry(
    job_key: str,
    entry: Mapping[str, Any],
    *,
    asset_key: str | None = None,
    data_root: Path | None = None,
) -> dict[str, Any]:
    """Read current override file, apply a single-entry upsert, validate whole table, and write atomically."""
    canonical_key, decl, handler, override_rel_path = _resolve_declared_asset(job_key, asset_key)
    base_dir = _resolve_data_root(data_root)
    override_location = str(base_dir / override_rel_path)

    existing_bytes, _ = _read_existing_override_bytes(
        base_dir,
        override_rel_path,
        max_bytes=int(handler.max_bytes),
        override_location=override_location,
        for_mutation=True,
    )
    try:
        new_bytes, summary = handler.upsert_entry(
            existing_bytes,
            entry,
            file_location=override_location,
        )
    except ValueError as exc:
        code = str(getattr(exc, "code", "") or "").strip() or "invalid_override_entry"
        raise OverrideError(str(exc), code=code) from exc

    try:
        safe_atomic_write_bytes(base_dir, override_rel_path, new_bytes, mode=0o644)
    except SafeFsError as exc:
        raise OverrideError(str(exc), code=exc.code) from exc

    return {
        "ok": True,
        "job_key": canonical_key,
        "asset_key": decl.asset_key,
        "override_rel_path": override_rel_path,
        "override_location": override_location,
        **summary,
    }


def delete_task_override_entry(
    job_key: str,
    selector: Mapping[str, Any],
    *,
    asset_key: str | None = None,
    data_root: Path | None = None,
) -> dict[str, Any]:
    """Read current override file, delete one entry, validate remaining table, and write or unlink."""
    canonical_key, decl, handler, override_rel_path = _resolve_declared_asset(job_key, asset_key)
    base_dir = _resolve_data_root(data_root)
    override_location = str(base_dir / override_rel_path)

    existing_bytes, _ = _read_existing_override_bytes(
        base_dir,
        override_rel_path,
        max_bytes=int(handler.max_bytes),
        override_location=override_location,
        for_mutation=True,
    )
    try:
        new_bytes, summary = handler.delete_entry(
            existing_bytes,
            selector,
            file_location=override_location,
        )
    except ValueError as exc:
        code = str(getattr(exc, "code", "") or "").strip() or "invalid_override_entry"
        raise OverrideError(str(exc), code=code) from exc

    if summary.get("changed"):
        try:
            if new_bytes is None:
                safe_unlink_contained_regular_file(base_dir, override_rel_path)
            else:
                safe_atomic_write_bytes(base_dir, override_rel_path, new_bytes, mode=0o644)
        except SafeFsError as exc:
            raise OverrideError(str(exc), code=exc.code) from exc

    return {
        "ok": True,
        "job_key": canonical_key,
        "asset_key": decl.asset_key,
        "override_rel_path": override_rel_path,
        "override_location": override_location,
        **summary,
    }
