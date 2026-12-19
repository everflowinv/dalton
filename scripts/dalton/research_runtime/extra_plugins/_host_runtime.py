"""Everflow host-side shared runtime entrypoint for ``dalton-research-host``.

Loaded automatically by ``discover_extra_shared_runtime_modules`` when this
directory is listed in ``DALTON_EXTRA_PLUGINS_DIR``.
"""

from host_connectors.shared_runtime import (
    EXTRA_HOST_ENV_KEYS,
    apply_host_env_overrides,
    register,
    resolve_default_data_root,
)

__all__ = [
    "EXTRA_HOST_ENV_KEYS",
    "apply_host_env_overrides",
    "register",
    "resolve_default_data_root",
]
