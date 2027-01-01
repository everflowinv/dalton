"""A member's own computer keeps no server copy of its files unless they ask for one."""

from __future__ import annotations

from unittest.mock import create_autospec, patch

import pytest

from src.server.app import computers as computers_app
from src.server.services import computer_create, ssh_computers
from src.server.services.computer_manager import ComputerManager
from tests.unit.server.app.test_computers import (  # noqa: F401
    _SSH_CREATE,
    _found,
    capacity_lock,
    client,
    computer,
    entitled,
    names_free,
    prepares,
    sandbox_config,
    ssh_computers_held,
    stand_in_host,
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "kept"),
    [
        (_SSH_CREATE, False),
        ({**_SSH_CREATE, "files_backup": True}, True),
        ({"kind": "docker"}, True),
    ],
    ids=["own", "own_asked", "provided"],
)
async def test_the_create_route_keeps_a_copy_of_an_own_computer_only_when_asked(
    client, computer, entitled, prepares, sandbox_config, body, kept  # noqa: F811
):
    sandbox_config.offered_providers = ("ssh", "docker")
    manager = create_autospec(ComputerManager, instance=True)
    manager.create_computer_for_user.return_value = {
        **computer, "kind": body["kind"], "status": "stopped", "provider_ref": None,
    }
    answers = [
        (computers_app, "_computer_manager", manager),
        (computer_create, "enforce_computer_limit", None),
        (ssh_computers, "has_client_key", True),
        (ssh_computers, "client_key", "private key"),
        (ssh_computers, "probe", _found()),
        (ssh_computers, "get_computers_for_user", []),
    ]
    patches = [
        patch.object(owner, name, create_autospec(getattr(owner, name), return_value=answer))
        for owner, name, answer in answers
    ]
    for each in patches:
        each.start()
    try:
        response = await client.post("/api/v1/computers", json=body)
    finally:
        for each in patches:
            each.stop()

    assert response.status_code == 201, response.text
    assert manager.create_computer_for_user.await_args.kwargs["files_backup"] is kept
