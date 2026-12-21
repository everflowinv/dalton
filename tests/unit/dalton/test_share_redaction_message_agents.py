"""A share blanks Dalton's ``list_message_agents`` answer, as it does the
``la message agents`` run it stands in for: the list names other threads."""

from __future__ import annotations

from src.server.services.share_redaction import ShareRedaction


def _shown(events: list[dict]) -> list[dict]:
    redaction = ShareRedaction(events)
    shown = []
    for item in events:
        data = redaction.event(item["event"], item["data"])
        if data is not None:
            shown.append({"event": item["event"], "data": data})
    return shown


def test_list_message_agents_answer_and_args_are_blanked_on_a_share():
    listing = "@otto Otto: earnings desk\nnvda-earnings  NVDA earnings  (Chips)"
    shown = _shown(
        [
            {
                "event": "tool_calls",
                "data": {
                    "id": "msg-1",
                    "tool_calls": [
                        {
                            "name": "list_message_agents",
                            "args": {"workspace_id": "home", "limit": 5},
                            "id": "call_l",
                            "type": "tool_call",
                        }
                    ],
                },
            },
            {"event": "tool_call_result", "data": {"tool_call_id": "call_l", "content": listing}},
        ]
    )
    calls = [c for e in shown if e["event"] == "tool_calls" for c in e["data"]["tool_calls"]]
    assert [(c["name"], c["args"]) for c in calls] == [("list_message_agents", {})]
    answers = [e["data"]["content"] for e in shown if e["event"] == "tool_call_result"]
    assert answers == [""]
