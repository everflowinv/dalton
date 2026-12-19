"""Research-host connector entrypoint for ``dalton-community``."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from host_connectors.community import CommunityConnector


def register(registry: Any, config: Any) -> None:
    cfg_env = getattr(config, "environ", None) or os.environ
    registry.register_connector(
        CommunityConnector(
            data_root=Path(config.data_root),
            code_root=getattr(config, "code_root", None),
            environ=cfg_env,
        )
    )
