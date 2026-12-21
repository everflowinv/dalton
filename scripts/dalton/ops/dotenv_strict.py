"""Strict `.env` parser shared by Everflow production backups and core-install CI log scans.

Errors carry line numbers and validated key names only, never values.
"""

from __future__ import annotations

import io
from pathlib import Path
import re
from typing import Any, Iterable


class DotenvParseError(ValueError):
    """Raised when a `.env` file cannot be parsed cleanly (never embeds values)."""

    def __init__(
        self,
        line_number: int,
        reason: str,
        *,
        key: str | None = None,
    ) -> None:
        self.line_number = int(line_number)
        self.reason = str(reason)
        self.key = key if (key and _DOTENV_KEY_RE.fullmatch(key)) else None
        super().__init__(f"line {self.line_number}: {self.reason}")


_DOTENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_DOTENV_SAFE_KEY_PREFIX_RE = re.compile(
    r"^[ \t]*(?:export[ \t]+)?([A-Za-z_][A-Za-z0-9_]*)[ \t]*[=:]"
)
_DOTENV_NEWLINE_RE = re.compile(r"\r\n|\n|\r")


def _binding_error_line(binding: Any) -> int:
    """Compute the exact 1-based line number of the first non-whitespace token in a binding."""
    orig = getattr(binding, "original", None)
    base_line = int(getattr(orig, "line", 1) or 1)
    orig_str = str(getattr(orig, "string", "") or "")
    stripped_lead = orig_str.lstrip(" \t\r\n")
    leading_ws = orig_str[: len(orig_str) - len(stripped_lead)]
    return base_line + len(_DOTENV_NEWLINE_RE.findall(leading_ws))


def _extract_safe_key_name(raw_fragment: str) -> str | None:
    """Extract a validated variable name from a malformed dotenv line (never returns values)."""
    first_non_empty = ""
    for line in (raw_fragment or "").splitlines():
        if line.strip():
            first_non_empty = line
            break
    if not first_non_empty:
        return None
    m = _DOTENV_SAFE_KEY_PREFIX_RE.match(first_non_empty)
    return m.group(1) if m else None


def parse_dotenv_text(
    text: str,
    *,
    allow_keys: Iterable[str] | None = None,
) -> dict[str, str]:
    """Parse `.env` text using ``python-dotenv`` (``dotenv_values(..., interpolate=True)``).

    Validates every binding via ``dotenv.parser.parse_stream`` so malformed syntax fails
    loudly with the offending line number (never including raw values). When ``allow_keys``
    is provided, returns only keys present in ``allow_keys`` (while still parsing earlier
    keys for ``${VAR}`` interpolation and syntax validation).
    """
    if "\x00" in text:
        nul_line = text.count("\n", 0, text.index("\x00")) + 1
        raise DotenvParseError(nul_line, "unexpected NUL byte in dotenv file")

    clean_text = text.lstrip("\ufeff") if text.startswith("\ufeff") else text

    try:
        from dotenv import dotenv_values
        from dotenv.parser import parse_stream
    except ImportError as exc:
        raise DotenvParseError(1, "python-dotenv package is required to parse .env") from exc

    for binding in parse_stream(io.StringIO(clean_text)):
        if binding.error:
            err_line = _binding_error_line(binding)
            safe_key = _extract_safe_key_name(str(binding.original.string or ""))
            raise DotenvParseError(err_line, "invalid dotenv syntax", key=safe_key)
        if binding.key is None:
            continue
        if binding.value is None:
            err_line = _binding_error_line(binding)
            raise DotenvParseError(err_line, "invalid assignment syntax (missing '=')")
        if not _DOTENV_KEY_RE.fullmatch(binding.key):
            err_line = _binding_error_line(binding)
            raise DotenvParseError(err_line, "invalid variable name")

    raw_values = dotenv_values(stream=io.StringIO(clean_text), interpolate=True)
    parsed = {
        str(k): str(v)
        for k, v in raw_values.items()
        if k is not None and v is not None
    }

    if allow_keys is None:
        return parsed
    allowed = {str(k).strip() for k in allow_keys if str(k).strip()}
    return {k: v for k, v in parsed.items() if k in allowed}


def parse_dotenv_file(
    env_path: Path,
    *,
    allow_keys: Iterable[str] | None = None,
) -> dict[str, str]:
    """Read and parse a `.env` file strictly via ``python-dotenv`` (``interpolate=True``)."""
    try:
        raw_bytes = env_path.read_bytes()
    except OSError as exc:
        raise DotenvParseError(1, f"failed to read dotenv file: {type(exc).__name__}") from exc
    if b"\x00" in raw_bytes:
        nul_line = raw_bytes.count(b"\n", 0, raw_bytes.index(b"\x00")) + 1
        raise DotenvParseError(nul_line, "unexpected NUL byte in dotenv file")
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        bad_line = raw_bytes.count(b"\n", 0, exc.start) + 1
        raise DotenvParseError(bad_line, "invalid UTF-8 encoding in dotenv file") from exc
    return parse_dotenv_text(text, allow_keys=allow_keys)
