"""Research-host connector entrypoint for ``dalton-cnhk``."""

from __future__ import annotations

from typing import Any

from host_connectors.cnhk import CnHkConnector


def register(registry: Any, config: Any) -> None:
    registry.register_connector(CnHkConnector(code_root=getattr(config, "code_root", None)))
