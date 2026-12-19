"""Research-host connector entrypoint for ``dalton-bbg``."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from host_connectors.bbg import BbgConnector


def register(registry: Any, config: Any) -> None:
    registry.register_connector(BbgConnector(data_root=Path(config.data_root)))
