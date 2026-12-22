"""A report is asked about, and no model is called before the final answer."""

import pytest

from src.server.contracts.turn_kinds import RUN_ORIGIN_META, UNWATCHED_RUN_META
from tests.unit.server.database.test_hook_jobs_suggestion import _owed
from tests.unit.server.handlers.test_prompt_suggestion import _run, world  # noqa: F401


def test_a_report_is_asked_about_though_nobody_watched_it():
    assert len(_owed(**{RUN_ORIGIN_META: "report", UNWATCHED_RUN_META: True})) == 1


@pytest.mark.asyncio
async def test_no_model_is_asked_before_the_final_answer(world):  # noqa: F811
    world.not_final.return_value = "more_to_come"
    await _run("digest")
    world.digest.assert_not_awaited()
    world.events.assert_not_awaited()
