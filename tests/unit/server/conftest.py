"""
Server-specific test fixtures.

Provides per-router test clients for isolated route testing.
"""

from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from tests.conftest import create_test_app
from tests.unit.dalton.own_computer_fixtures import workspaces_are_on_provided_computers  # noqa: F401  DALTON-HOOK(own-computers)


@pytest.fixture(autouse=True)
def _no_turn_waits_for_a_computer():
    """A send and a stop both read whether the thread's last turn waits for
    its computer, a row these pool-less tests cannot read. A test of a wait
    patches it inside this one."""
    with patch(
        "src.server.database.runs.restart_resume.waiting_run",
        AsyncMock(return_value=None),
    ) as waiting:
        yield waiting


@pytest_asyncio.fixture
async def workspaces_client():
    """Client with only the workspaces router."""
    from src.server.app.workspaces import router

    app = create_test_app(router)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client


@pytest_asyncio.fixture
async def threads_client():
    """Client with only the threads router."""
    from src.server.app.threads import router

    app = create_test_app(router)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client


@pytest_asyncio.fixture
async def public_client():
    """Client with only the public sharing router."""
    from src.server.app.public import router

    app = create_test_app(router)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client


@pytest_asyncio.fixture
async def users_client():
    """Client with only the users router."""
    from src.server.app.users import router

    app = create_test_app(router)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client


@pytest_asyncio.fixture
async def watchlist_client():
    """Client with only the watchlist router."""
    from src.server.app.watchlist import router

    app = create_test_app(router)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client


@pytest_asyncio.fixture
async def portfolio_client():
    """Client with only the portfolio router."""
    from src.server.app.portfolio import router

    app = create_test_app(router)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client


@pytest_asyncio.fixture
async def automations_client():
    """Client with only the automations router."""
    from src.server.app.automations import router

    app = create_test_app(router)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client


@pytest_asyncio.fixture
async def api_keys_client():
    """Client with only the api_keys router."""
    from src.server.app.api_keys import router

    app = create_test_app(router)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client


@pytest_asyncio.fixture
async def skills_client():
    """Client with only the skills router."""
    from src.server.app.skills import router
    from src.server.utils.api import get_optional_user_id

    app = create_test_app(router)
    # DALTON-HOOK(share-redaction): authenticate OptionalUserId on skills_client to match CurrentUserId pin
    app.dependency_overrides[get_optional_user_id] = lambda: "test-user-123"
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client


@pytest.fixture(autouse=True)
def _default_model_runs(monkeypatch):
    """``resolve_llm_config`` tests stand in a deployment default no key
    backs, for a server that runs its own default, so its refusal of one it
    cannot run (``require_runnable_default``) is left out of them. Tests of
    the refusal import the function itself, which this leaves alone."""
    monkeypatch.setattr(
        "src.server.services.llm.config.require_runnable_default", AsyncMock(return_value=None)
    )


# DALTON-HOOK(member-removal): stub dalton_member_removals active-phase lookup to None for pool-less server unit tests
def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "real_member_removal_ledger: keep the real dalton_member_removals DB query (no empty-ledger autouse stub)",
    )


@pytest.fixture(autouse=True)
def _empty_dalton_member_removal_ledger(request: pytest.FixtureRequest):
    # DALTON-HOOK(member-removal): stub empty removal ledger for unit tests
    from tests.unit.dalton.removal_ledger_test_helpers import empty_member_removal_ledger_scope

    with empty_member_removal_ledger_scope(request):
        yield


@pytest.fixture(autouse=True)
def _no_dalton_shared_documents(monkeypatch: pytest.MonkeyPatch):
    # DALTON-HOOK(monitors): pool-less server unit tests see no shared document or dashboard row
    from tests.unit.dalton.shared_document_test_helpers import stub_no_shared_documents

    stub_no_shared_documents(monkeypatch)
