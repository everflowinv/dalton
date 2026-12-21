"""Legacy widget replay matching helpers extracted from ``replay/legacy.py``."""

from __future__ import annotations

from typing import Any


def widget_payload_id(data: dict[str, Any]) -> str | None:
    payload = data.get("payload")
    if not isinstance(payload, dict):
        return None
    widget_id = payload.get("widget_id")
    return widget_id if isinstance(widget_id, str) and widget_id else None


def index_stored_widget_artifact(
    index: dict[tuple[Any, ...], int],
    stored_widgets: list[list[Any]],
    k: int,
    idx: int,
) -> None:
    stored_id = stored_widgets[k][0]
    if stored_id is not None and ("artifact", stored_id) not in index:
        index["artifact", stored_id] = idx


def build_widget_id_index(stored_widgets: list[list[Any]]) -> dict[str, int]:
    by_widget_id: dict[str, int] = {}
    for k, (artifact_id, data) in enumerate(stored_widgets):
        if artifact_id is None or not isinstance(data, dict):
            continue
        wid = widget_payload_id(data)
        if wid is not None and wid not in by_widget_id:
            by_widget_id[wid] = k
    return by_widget_id


def match_projected_widget(
    data: dict[str, Any],
    named: dict[Any, int],
    by_widget_id: dict[str, int],
) -> tuple[int | None, bool]:
    k = named.get(data.get("artifact_id"))
    if k is not None:
        return k, False
    wid = widget_payload_id(data)
    if wid is None:
        return None, False
    k = named.get(wid)
    if k is None:
        k = by_widget_id.get(wid)
    return k, k is not None


def merge_upgraded_widget_data(
    projected_data: dict[str, Any],
    stored_data: dict[str, Any],
    keep_projected_id: bool,
) -> dict[str, Any]:
    upgraded = dict(stored_data)
    projected_id = projected_data.get("artifact_id")
    if keep_projected_id and projected_id is not None:
        upgraded["artifact_id"] = projected_id
    return upgraded


def upgrade_widgets_with_legacy_ids(
    turn_items: list[dict[str, Any]],
    stored_widgets: list[list[Any]],
    projected: list[int],
) -> dict[int, int]:
    """Match projected widgets against stored payloads by call id or legacy ``payload.widget_id``."""
    named = {
        artifact_id: k
        for k, (artifact_id, _data) in enumerate(stored_widgets)
        if artifact_id is not None
    }
    by_widget_id = build_widget_id_index(stored_widgets)
    taken: dict[int, int] = {}
    keep_projected_id: set[int] = set()
    unnamed: list[int] = []
    for idx in projected:
        k, matched_by_widget_id = match_projected_widget(
            turn_items[idx]["data"], named, by_widget_id
        )
        if k is None:
            unnamed.append(idx)
        elif k not in taken:
            taken[k] = idx
            if matched_by_widget_id:
                keep_projected_id.add(k)
    for k, (artifact_id, _data) in enumerate(stored_widgets):
        if artifact_id is not None:
            continue
        after = max((idx for j, idx in taken.items() if j < k), default=-1)
        before = min((idx for j, idx in taken.items() if j > k), default=len(turn_items))
        idx = next((idx for idx in unnamed if after < idx < before), None)
        if idx is not None:
            unnamed.remove(idx)
            taken[k] = idx
    for k, idx in taken.items():
        turn_items[idx]["data"] = merge_upgraded_widget_data(
            turn_items[idx]["data"], stored_widgets[k][1], k in keep_projected_id
        )
    return taken
