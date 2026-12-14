"""Yahoo Finance data source backed by the yfinance library (free, no API key)."""

# DALTON-HOOK(yfinance-cache): one sqlite cache folder per worker process, so
# concurrent workers never contend for yfinance's shared cache databases.
# Sandboxes mirror data_client without src.dalton; skip host cache setup there.
try:
    from src.dalton.yfinance_cache import configure_process_cache as _configure_cache
    from src.dalton.yfinance_crumb import (
        install as _install_crumb_reset,  # DALTON-HOOK(market-data-fallback)
    )
except ModuleNotFoundError:
    _configure_cache = None
    _install_crumb_reset = None  # DALTON-HOOK(market-data-fallback)

if _configure_cache is not None:
    _configure_cache()
    _install_crumb_reset()  # DALTON-HOOK(market-data-fallback)
