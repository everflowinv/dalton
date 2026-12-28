"""What each Claude sign-in model sends, held as it was when upstream still shipped them (#1167).

Upstream's request lock covers its own catalog, so these four keep their pins
here. For an intended, reviewed change, copy the new client, metadata and
request from ``capture`` into ``claude_oauth_request_lock.json``.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.llms.llm import LLM, ModelConfig
from tests.unit.llms.test_request_lock import capture

PINS = json.loads(Path(__file__).with_name("claude_oauth_request_lock.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("model_name", sorted(PINS))
def test_a_claude_sign_in_model_sends_what_it_did(monkeypatch, model_name):
    monkeypatch.setenv("DALTON_CAPABILITY_NATIVE_OAUTH_SYNC", "true")
    monkeypatch.setattr(LLM, "_model_config", ModelConfig())
    assert capture(model_name, graph_build=False) == PINS[model_name]
