"""Unit tests for ``src.dalton.timeparse.parse_iso_utc``."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest

from src.dalton.timeparse import ensure_utc, parse_iso_utc


def test_parse_iso_utc_aware_datetime_converts_to_utc() -> None:
    tz_plus8 = timezone(timedelta(hours=8))
    dt = datetime(2026, 12, 15, 20, 30, 45, tzinfo=tz_plus8)
    result = parse_iso_utc(dt)
    assert result == datetime(2026, 12, 15, 12, 30, 45, tzinfo=timezone.utc)
    assert result is not None
    assert result.tzinfo == timezone.utc


def test_parse_iso_utc_naive_datetime_assumes_utc() -> None:
    dt = datetime(2026, 12, 15, 12, 30, 45)
    result = parse_iso_utc(dt)
    assert result == datetime(2026, 12, 15, 12, 30, 45, tzinfo=timezone.utc)
    assert result is not None
    assert result.tzinfo == timezone.utc


def test_parse_iso_utc_z_suffix_and_whitespace() -> None:
    result = parse_iso_utc("  2026-12-15T10:20:30.123456Z \n")
    assert result == datetime(2026, 12, 15, 10, 20, 30, 123456, tzinfo=timezone.utc)
    assert result is not None
    assert result.tzinfo == timezone.utc


def test_parse_iso_utc_offset_string_converts_to_utc() -> None:
    result = parse_iso_utc("2026-12-15T05:00:00-05:00")
    assert result == datetime(2026, 12, 15, 10, 0, 0, tzinfo=timezone.utc)
    assert result is not None
    assert result.tzinfo == timezone.utc


def test_parse_iso_utc_naive_string_assumes_utc() -> None:
    result = parse_iso_utc("2026-12-15T10:20:30")
    assert result == datetime(2026, 12, 15, 10, 20, 30, tzinfo=timezone.utc)
    assert result is not None
    assert result.tzinfo == timezone.utc


def test_parse_iso_utc_date_only_string_assumes_utc_midnight() -> None:
    result = parse_iso_utc("2026-12-15")
    assert result == datetime(2026, 12, 15, 0, 0, 0, tzinfo=timezone.utc)
    assert result is not None
    assert result.tzinfo == timezone.utc


@pytest.mark.parametrize("raw", ["", "   ", "\t\n"])
def test_parse_iso_utc_empty_strings_return_none(raw: str) -> None:
    assert parse_iso_utc(raw) is None


@pytest.mark.parametrize("raw", ["not-a-date", "2026-13-45T00:00:00Z", "Z", "2026/12/15"])
def test_parse_iso_utc_invalid_strings_return_none(raw: str) -> None:
    assert parse_iso_utc(raw) is None


@pytest.mark.parametrize(
    "raw",
    [None, 1734258000, 1734258000.5, True, date(2026, 12, 15), {"ts": "2026-12-15"}, []],
)
def test_parse_iso_utc_non_strings_return_none(raw: object) -> None:
    assert parse_iso_utc(raw) is None


def test_ensure_utc_normalizes_aware_naive_and_none() -> None:
    tz_plus8 = timezone(timedelta(hours=8))
    aware = datetime(2026, 12, 15, 20, 30, 45, tzinfo=tz_plus8)
    assert ensure_utc(aware) == datetime(2026, 12, 15, 12, 30, 45, tzinfo=timezone.utc)
    assert ensure_utc(aware).tzinfo == timezone.utc

    naive = datetime(2026, 12, 15, 12, 30, 45)
    assert ensure_utc(naive) == datetime(2026, 12, 15, 12, 30, 45, tzinfo=timezone.utc)
    assert ensure_utc(naive).tzinfo == timezone.utc

    assert ensure_utc(None) is None
