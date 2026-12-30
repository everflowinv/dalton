"""Members' own computers: the switch that offers them and what they start with."""

from __future__ import annotations

import pytest

from harness.config.utils import create_sandbox_config
from src.dalton import content_assembly
from src.dalton.capabilities import CapabilityId

_DATA = {"sandbox": {"provider": "docker", "offered_providers": []}}


@pytest.mark.parametrize(
    ("switch", "offered"),
    [(None, ("docker",)), ("false", ("docker",)), ("true", ("docker", "ssh"))],
)
def test_the_switch_offers_own_computers(switch: str | None, offered: tuple[str, ...]) -> None:
    environ = {"APP_ENV": "dalton"}
    if switch is not None:
        environ["DALTON_CAP_OWN_COMPUTERS"] = switch
    config = create_sandbox_config(_DATA, autodetect=False, environ=environ)
    assert config.creatable_providers(environ=environ) == offered


@pytest.mark.parametrize("told", [False, True])
def test_the_agent_is_told_of_own_computers_only_while_they_are_open(told: bool) -> None:
    page = "- **The user's own machines**: a machine they bring.\n- **Other**: kept.\n"
    text = content_assembly.assemble_markdown_text(
        page,
        path="skills/langalpha-doc/SKILL.md",
        capabilities=frozenset({CapabilityId.OWN_COMPUTERS} if told else ()),
    )
    assert ("own machines" in text) is told
    assert "Other" in text
