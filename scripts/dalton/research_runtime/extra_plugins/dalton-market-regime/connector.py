"""Research-host connector entrypoint for ``dalton-market-regime``."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from host_connectors.market_regime import MarketRegimeConnector


def register(registry: Any, config: Any) -> None:
    cfg_env = getattr(config, "environ", None) or os.environ
    registry.register_connector(
        MarketRegimeConnector(data_root=Path(config.data_root), environ=cfg_env)
    )
