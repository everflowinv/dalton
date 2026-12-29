"""A command a colleague's turn ran: its output hides that colleague's secrets too."""

from __future__ import annotations

from unittest.mock import create_autospec, patch

import pytest

from src.server.services.commands import output
from src.server.services.job_progress import registry
from tests.unit.server.app.test_command_output_route import THREAD_ID, _computer, _followed, _left, _registry

OWNER, SENDER = "u-owner", "u-sender"
SECRETS = {OWNER: {"OWN": "owner-secret-value"}, SENDER: {"MINE": "sender-secret-value"}}
TAILS = {"bg-1": "a owner-secret-value b sender-secret-value\n"}
HIDDEN = "a [REDACTED:OWN] b [REDACTED:MINE]\n"


def _job():
    job = _followed("bg-1")
    return job._replace(address=job.address.__class__(**{**vars(job.address), "user_id": SENDER}))


@pytest.mark.asyncio
async def test_a_running_call_hides_its_senders_secrets():
    jobs = create_autospec(registry.thread_jobs, return_value=[_job()])
    with patch.object(registry, "thread_jobs", new=jobs):
        async with _computer(TAILS, secrets=SECRETS):
            call = await output.call_output(THREAD_ID, "call_0", "main", owner_id=OWNER)
            command = await output.command_output(THREAD_ID, "bg-1", owner_id=OWNER)
    assert (call.output, command.output) == (HIDDEN, HIDDEN)


@pytest.mark.asyncio
async def test_a_stopped_command_hides_its_senders_secrets():
    with _registry(), _left(_job()):
        async with _computer(TAILS, secrets=SECRETS):
            call = await output.call_output(THREAD_ID, "call_0", "main", owner_id=OWNER, ended=True)
            command = await output.command_output(THREAD_ID, "bg-1", owner_id=OWNER)
    assert (call.output, command.output) == (HIDDEN, HIDDEN)


@pytest.mark.asyncio
async def test_a_background_command_hides_its_senders_secrets():
    row = {"job_ref": _job().address.job_ref, "computer_id": "c1", "user_id": SENDER}
    async with _computer(TAILS, secrets=SECRETS):
        with patch.object(output.cr_db, "get_thread_command", new=create_autospec(output.cr_db.get_thread_command, return_value=row)):
            read = await output.command_output(THREAD_ID, "bg-1", owner_id=OWNER)
    assert read.output == HIDDEN
