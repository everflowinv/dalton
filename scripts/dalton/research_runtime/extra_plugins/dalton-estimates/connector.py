"""Research-host connector entrypoint for ``dalton-estimates``."""

from __future__ import annotations

from typing import Any

from host_connectors.estimates import EstimatesConnector


def register(registry: Any, config: Any) -> None:
    registry.register_connector(EstimatesConnector(code_root=getattr(config, "code_root", None)))
