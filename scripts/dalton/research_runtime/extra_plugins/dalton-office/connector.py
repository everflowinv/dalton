"""Research-host connector entrypoint for ``dalton-office``."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from host_connectors.office import OfficeConnector


def register(registry: Any, config: Any) -> None:
    cfg_env = getattr(config, "environ", None) or os.environ
    office_conn = OfficeConnector(
        data_root=Path(config.data_root),
        environ=cfg_env,
    )
    registry.register_connector(office_conn)
