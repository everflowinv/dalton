"""A scratch database for the tests that move a schema up and down, which the
suite's shared one cannot survive, and the statements they run on it."""

from __future__ import annotations

import asyncio
import tempfile
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlparse, urlunparse

import psycopg
import pytest
import pytest_asyncio

from src.packs.migrate import BASE_CHAIN


def build_db_uri() -> str:
    """Build PostgreSQL connection string from env vars (CI-compatible defaults).

    Uses TEST_DB_* env vars so the app's .env (which sets DB_HOST to
    host.docker.internal for Docker networking) does not bleed into tests
    that run on the host machine.
    """
    # DALTON-HOOK(budget): require explicit test DB DSN or TEST_DB_HOST/PORT/NAME; refuse localhost:5432 fallback.
    from tests.integration.dalton._db_guard import build_guarded_test_db_uri

    return build_guarded_test_db_uri()


def database_uri(dbname: str) -> str:
    parts = urlparse(build_db_uri())
    return urlunparse(parts._replace(path=f"/{dbname}"))


async def alembic_run(uri: str, action: str, revision: str) -> None:
    """Threaded, as the suite's upgrade helper is: a migration calls
    ``asyncio.run`` internally."""
    from alembic import command

    cfg = BASE_CHAIN.config(uri.replace("postgresql://", "postgresql+psycopg://", 1))
    run = {
        "upgrade": command.upgrade,
        "downgrade": command.downgrade,
        "stamp": command.stamp,
    }[action]
    await asyncio.to_thread(run, cfg, revision)


async def execute(uri: str, statements: list[tuple[str, tuple]]) -> None:
    async with await psycopg.AsyncConnection.connect(uri, autocommit=True) as conn:
        for sql, params in statements:
            await conn.execute(sql, params)


async def fetch(uri: str, sql: str, params: tuple = ()) -> list[tuple]:
    async with await psycopg.AsyncConnection.connect(uri, autocommit=True) as conn:
        cur = await conn.execute(sql, params)
        return await cur.fetchall()


@asynccontextmanager
async def scratch_database():
    """A database of this run's own, dropped at the end; yields its URI. Two
    runs on one server never share a name, and nothing drops a database it
    did not create."""
    name = f"langalpha_scratch_{uuid.uuid4().hex}"
    await execute(database_uri("postgres"), [(f'CREATE DATABASE "{name}"', ())])
    try:
        with pytest.MonkeyPatch.context() as mp, tempfile.TemporaryDirectory() as tmp:
            # Earlier migrations read the bundled servers; keep them as shipped.
            config = Path(tmp) / "agent_config.yaml"
            config.write_text("{}\n")
            mp.setenv("LANGALPHA_CONFIG_FILE", str(config))
            yield database_uri(name)
    finally:
        await execute(database_uri("postgres"), [(f'DROP DATABASE "{name}" WITH (FORCE)', ())])


@pytest_asyncio.fixture
async def scratch():
    async with scratch_database() as uri:
        yield uri
