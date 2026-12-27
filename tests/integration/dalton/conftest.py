"""Dalton integration test fixtures (applies Dalton Alembic migrations on top of upstream test DB)."""

from __future__ import annotations

import os

# Disable `.env` loading (both python-dotenv and src.dalton.config_env.load_shared_dotenv)
# before any application module is imported during pytest collection.
os.environ["PYTHON_DOTENV_DISABLED"] = "1"


import pytest
import pytest_asyncio

from tests.integration.dalton._db_guard import (
    ALL_DALTON_DSN_ENV_VARS as _DSN_ENV_VARS,
    extract_effective_test_db_name,
)
from tests.integration.dalton._isolated_migration_db import (
    disable_dotenv_loading_context,
)

_DALTON_TABLES = [
    "dalton_conversation_cards",
    "dalton_conversation_processed",
    "dalton_conversation_runs",
    "dalton_budget_reservations",
    "dalton_budget_task_caps",
    "dalton_budget_config",
    "dalton_llm_journal",
]


def _ensure_safe_test_db_name() -> str:
    """Abort the entire pytest session before any DB connection or SQL if no explicit
    test DB config (DSN or TEST_DB_HOST/TEST_DB_PORT/TEST_DB_NAME) is set or if any
    configured test DB's effective libpq ``dbname`` does not end with ``_test``."""
    db_name_env = (os.getenv("TEST_DB_NAME") or "").strip().lstrip("/")
    if db_name_env and not db_name_env.endswith("_test"):
        pytest.exit(
            f"Refusing to run Dalton integration session against non-test database TEST_DB_NAME={db_name_env!r} (must end with '_test')",
            returncode=2,
        )

    found_db_name: str | None = None
    for var in _DSN_ENV_VARS:
        dsn = (os.getenv(var) or "").strip()
        if dsn:
            try:
                db_name = extract_effective_test_db_name(dsn, source=var)
            except ValueError as exc:
                pytest.exit(str(exc), returncode=2)
            if found_db_name is None:
                found_db_name = db_name
    if found_db_name is not None:
        return found_db_name

    host = (os.getenv("TEST_DB_HOST") or "").strip()
    port = (os.getenv("TEST_DB_PORT") or "").strip()
    db_name = db_name_env
    missing = [
        k
        for k, v in (
            ("TEST_DB_HOST", host),
            ("TEST_DB_PORT", port),
            ("TEST_DB_NAME", db_name),
        )
        if not v
    ]
    if missing:
        pytest.exit(
            "Refusing to run Dalton integration session without explicit test DB configuration "
            f"(missing {', '.join(missing)}; or set one of {', '.join(_DSN_ENV_VARS)}). "
            "Falling back to localhost:5432 is disabled to protect local/production PostgreSQL.",
            returncode=2,
        )
    return db_name


def pytest_sessionstart(session: pytest.Session) -> None:
    """Verify `TEST_DB_NAME` ends with `_test` at session start before any fixture or connection."""
    _ensure_safe_test_db_name()


def pytest_collection_modifyitems(
    session: pytest.Session, config: pytest.Config, items: list[pytest.Item]
) -> None:
    """Verify `TEST_DB_NAME` ends with `_test` after collection before any fixture setup (`test_db_pool`)."""
    _ensure_safe_test_db_name()


@pytest.fixture(scope="session", autouse=True)
def disable_dotenv_loading():
    """Disable ``dotenv.load_dotenv`` for the whole Dalton integration session.

    Both ``migrations/env.py`` (invoked by ``test_db_pool``) and
    ``src/dalton/migrations/env.py`` (invoked by ``dalton_schema``) call
    ``dotenv.load_dotenv(...)`` against the repo ``.env``. Patching it at
    session start guarantees neither Alembic chain ever reads ``.env``.
    """
    with disable_dotenv_loading_context() as noop_load_dotenv:
        yield noop_load_dotenv


@pytest.fixture(autouse=True)
def _dalton_integration_guard_and_metrics_isolation(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Explicitly enable the advisory-lock HTTP guard and isolate public stdio metrics."""
    monkeypatch.setenv("DALTON_INTEGRATION_LOCK_HTTP_GUARD", "1")
    monkeypatch.setenv(
        "DALTON_PUBLIC_STDIO_METRICS_FILE",
        str(tmp_path / "public_stdio_metrics.json"),
    )


@pytest.fixture(scope="session", autouse=True)
def dalton_schema(disable_dotenv_loading, test_db_pool, test_db_uri: str):
    """Dalton tables are at head: ``test_db_pool`` upgrades the Dalton chain once per session."""
    _ensure_safe_test_db_name()
    extract_effective_test_db_name(test_db_uri, source="test_db_uri")
    yield


@pytest_asyncio.fixture(autouse=True)
async def cleanup_dalton_tables(dalton_schema, test_db_uri: str):
    """Truncate Dalton budget tables before and after each test, on a connection of its own."""
    import psycopg

    async def _truncate() -> None:
        async with await psycopg.AsyncConnection.connect(test_db_uri, autocommit=True) as conn:
            for table in _DALTON_TABLES:
                await conn.execute(f"TRUNCATE TABLE {table} CASCADE")

    await _truncate()
    yield
    await _truncate()
