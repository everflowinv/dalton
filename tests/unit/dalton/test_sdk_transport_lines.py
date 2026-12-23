"""Each controlled transport is accepted by the SDK client it is built for.

An SDK that moves between ``httpx`` and ``httpx2`` refuses the other line's
transport when the client is built, which fails every turn on that provider.
"""

from __future__ import annotations

import importlib
from collections.abc import Callable
from typing import Any

import pytest

from src.dalton.services.team_model_catalog.transport import make_catalog_variant_transport_factory
from src.server.services.llm.egress import core_sdk_transport_factory, sdk_transport


def _catalog_factory() -> Callable[[str], Any]:
    return make_catalog_variant_transport_factory(
        provider_slug="acme",
        bound_base_url="https://models.example.com/v1",
        verify_db_binding=False,
    )


@pytest.mark.parametrize("family", ["openai", "anthropic"])
@pytest.mark.parametrize(
    "factory",
    [lambda: sdk_transport, core_sdk_transport_factory, _catalog_factory],
    ids=["platform", "core", "team-catalog"],
)
def test_sdk_clients_accept_the_transport_built_for_them(
    factory: Callable[[], Callable[[str], Any]], family: str
) -> None:
    sdk = importlib.import_module(family)
    transport = factory()(family)

    sdk_client = {"openai": "OpenAI", "anthropic": "Anthropic"}[family]
    getattr(sdk, sdk_client)(
        api_key="k", http_client=sdk.DefaultHttpxClient(transport=transport, follow_redirects=False)
    )
    getattr(sdk, f"Async{sdk_client}")(
        api_key="k", http_client=sdk.DefaultAsyncHttpxClient(transport=transport, follow_redirects=False)
    )
