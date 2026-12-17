#!/usr/bin/env python3
"""Shared Card Schema 2.0 markdown renderer. Stdlib only. No network and no credentials."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import copy
import hashlib
import html
import json
import re
from typing import Any


CARD_MARKDOWN_MAX_CHARS = 2000
# Keep synchronized with FEISHU_CARD_MAX_BYTES / FEISHU_CARD_MAX_ELEMENTS /
# FEISHU_CARD_TABLE_LIMIT in integrations/dalton-channel-gateway/src/channels/feishu/format.ts
FEISHU_CARD_MAX_BYTES = 30_720
FEISHU_CARD_MAX_ELEMENTS = 200
FEISHU_CARD_TABLE_LIMIT = 5
_GATEWAY_IMG_KEY_PROBE = "img_v3_" + ("x" * 57)
_TABLE_DELIM_CELL_RE = re.compile(r":?-{1,}:?")
_FENCE_OPEN_RE = re.compile(r"^\s*(`{3,}|~{3,})")
_BLOCKQUOTE_STEP_RE = re.compile(r"^\s{0,3}> ?")
_LIST_MARKER_PREFIX_RE = re.compile(r"^(\s{0,3}(?:[-*+]|\d{1,9}[.)])\s+)")
_ATX_HEADING_PREFIX_RE = re.compile(r"^#{1,6}(?:\s|$)")
_SECTION_CONT_SUFFIX_RE = re.compile(r"（续）$")
_LIMIT_ERROR_STATUSES = frozenset({"card_limit_exceeded", "table_unfit"})


class FeishuCardError(ValueError):
    """Raised when a Feishu card cannot be rendered or split within gateway limits."""

    def __init__(self, message: str, *, code: str = "card_limit_exceeded") -> None:
        super().__init__(message)
        self.code = code


class RenderError(FeishuCardError):
    """Shared card rendering error carrying a machine-readable status and gateway error code."""

    def __init__(self, status: str, message: str, **extra: Any) -> None:
        code = (
            "card_limit_exceeded"
            if status in _LIMIT_ERROR_STATUSES
            else (status or "card_limit_exceeded")
        )
        super().__init__(message, code=code)
        self.status = status
        self.message = message
        self.extra = extra


def _upgrade_card_envelope_if_needed(raw_card: Mapping[str, Any]) -> dict[str, Any]:
    card = copy.deepcopy(dict(raw_card))
    if card.get("schema") != "2.0" and "elements" in card and "body" not in card:
        return {
            "schema": "2.0",
            "config": {"wide_screen_mode": True, "update_multi": True},
            "header": card.get("header", {}),
            "body": {
                "direction": "vertical",
                "vertical_spacing": "8px",
                "elements": card.get("elements", []),
            },
        }
    return card


def extract_markdown_h1_title(markdown: str, default_title: str) -> str:
    """Extract the first top-level ``# ...`` heading from ``markdown`` or return ``default_title``."""
    for raw_line in markdown.splitlines():
        stripped = raw_line.strip()
        if stripped.startswith("# ") and not stripped.startswith("## "):
            extracted = stripped[2:].strip()
            if extracted:
                return extracted
    return default_title


def _strip_blockquote_prefix(line: str) -> tuple[int, str]:
    rem = line
    depth = 0
    while True:
        m = _BLOCKQUOTE_STEP_RE.match(rem)
        if not m:
            break
        depth += 1
        rem = rem[m.end() :]
    return depth, rem


def _split_table_row_cells(line: str) -> list[str]:
    stripped = line.strip()
    if "|" not in stripped:
        return []
    parts = re.split(r"(?<!\\)\|", stripped)
    if stripped.startswith("|") and parts:
        parts = parts[1:]
    if stripped.endswith("|") and not stripped.endswith("\\|") and parts:
        parts = parts[:-1]
    return [cell.strip() for cell in parts]


def _is_table_delimiter_row(line: str, expected_cols: int) -> bool:
    if expected_cols <= 0:
        return False
    stripped = line.strip()
    if "|" not in stripped:
        return (
            expected_cols == 1
            and ":" in stripped
            and bool(_TABLE_DELIM_CELL_RE.fullmatch(stripped))
        )
    cells = _split_table_row_cells(stripped)
    return len(cells) == expected_cols and all(
        bool(_TABLE_DELIM_CELL_RE.fullmatch(cell)) for cell in cells
    )


def _is_table_body_row_inner(inner_line: str) -> bool:
    stripped = inner_line.strip()
    if not stripped or "|" not in stripped:
        return False
    if re.match(r"^(?:```|~~~|#{1,6}(?:\s|$))", stripped):
        return False
    return True


def _extract_markdown_segments(text: str) -> list[tuple[Any, ...]]:
    lines = text.splitlines()
    segments: list[tuple[Any, ...]] = []
    text_buf: list[str] = []
    fence_char = ""
    fence_len = 0

    def flush_text() -> None:
        if not text_buf:
            return
        joined = "\n".join(text_buf).strip()
        text_buf.clear()
        if joined:
            segments.append(("text", joined))

    i = 0
    while i < len(lines):
        line = lines[i]
        if fence_char:
            text_buf.append(line)
            close_m = re.match(rf"^\s*{re.escape(fence_char)}{{{fence_len},}}\s*$", line)
            if close_m:
                fence_char = ""
                fence_len = 0
            i += 1
            continue

        open_m = _FENCE_OPEN_RE.match(line)
        if open_m:
            marker = open_m.group(1)
            fence_char = marker[0]
            fence_len = len(marker)
            text_buf.append(line)
            i += 1
            continue

        hdr_depth, hdr_inner = _strip_blockquote_prefix(line)
        list_m = _LIST_MARKER_PREFIX_RE.match(hdr_inner)
        list_indent = len(list_m.group(1)) if list_m else 0
        hdr_content = hdr_inner[list_indent:] if list_m else hdr_inner
        hdr_leading_spaces = len(hdr_content) - len(hdr_content.lstrip(" "))
        if (
            i + 1 < len(lines)
            and "|" in hdr_content
            and hdr_leading_spaces < 4
            and not hdr_content.startswith("\t")
            and not _ATX_HEADING_PREFIX_RE.match(hdr_content.lstrip())
            and not _FENCE_OPEN_RE.match(hdr_content)
        ):
            sep_depth, sep_inner = _strip_blockquote_prefix(lines[i + 1])
            sep_ok = sep_depth == hdr_depth
            if sep_ok and list_indent > 0:
                sep_leading_spaces = len(sep_inner) - len(sep_inner.lstrip(" "))
                sep_ok = sep_leading_spaces >= list_indent
                sep_inner = sep_inner[list_indent:]
            hdr_cells = _split_table_row_cells(hdr_content) if sep_ok else []
            if hdr_cells and _is_table_delimiter_row(sep_inner, len(hdr_cells)):
                flush_text()
                j = i + 2
                while j < len(lines) and not _FENCE_OPEN_RE.match(lines[j]):
                    row_depth, row_inner = _strip_blockquote_prefix(lines[j])
                    if row_depth != hdr_depth:
                        break
                    if list_indent > 0:
                        row_leading_spaces = len(row_inner) - len(row_inner.lstrip(" "))
                        if row_leading_spaces < list_indent:
                            break
                        row_inner = row_inner[list_indent:]
                    if not _is_table_body_row_inner(row_inner):
                        break
                    j += 1
                segments.append(("table", line, lines[i + 1], lines[i + 2 : j]))
                i = j
                continue

        text_buf.append(line)
        i += 1

    flush_text()
    return segments


def count_markdown_tables(text: str) -> int:
    if "|" not in text:
        return 0
    return sum(1 for seg in _extract_markdown_segments(text) if seg[0] == "table")


def _count_card_tables(node: Any) -> int:
    if isinstance(node, Mapping):
        total = 0
        content = node.get("content")
        if isinstance(content, str):
            total += count_markdown_tables(content)
        for key, val in node.items():
            if key != "content" and isinstance(val, (Mapping, list)):
                total += _count_card_tables(val)
        return total
    if isinstance(node, list):
        return sum(_count_card_tables(item) for item in node)
    return 0


def feishu_card_within_table_limit(
    card: Mapping[str, Any],
    *,
    max_tables: int = FEISHU_CARD_TABLE_LIMIT,
) -> bool:
    """Return True when ``card`` contains at most ``max_tables`` Markdown tables."""
    return _count_card_tables(card) <= max(1, int(max_tables))


def _split_plain_text_blocks(text: str, max_chars: int) -> list[str]:
    remaining = text.strip()
    blocks: list[str] = []

    while remaining:
        if len(remaining) <= max_chars:
            blocks.append(remaining)
            break

        split_at = remaining.rfind("\n\n", 0, max_chars + 1)
        if split_at < max_chars // 2:
            split_at = remaining.rfind("\n", 0, max_chars + 1)
        if split_at < max_chars // 2:
            split_at = max_chars

        block = remaining[:split_at].rstrip()
        if block:
            blocks.append(block)
        remaining = remaining[split_at:].lstrip("\n")

    return blocks


def _split_table_rows_with_header(
    header_line: str,
    sep_line: str,
    rows: list[str],
    *,
    fits_text: Callable[[str], bool],
) -> list[str]:
    prefix = f"{header_line}\n{sep_line}"
    if not rows:
        return [prefix]
    chunks: list[str] = []
    buf: list[str] = []
    for row in rows:
        candidate = prefix + "\n" + "\n".join([*buf, row])
        if buf and not fits_text(candidate):
            chunks.append(prefix + "\n" + "\n".join(buf))
            buf = [row]
        else:
            buf.append(row)
    if buf:
        chunks.append(prefix + "\n" + "\n".join(buf))
    return chunks


def _format_table_row(
    cells: list[str],
    *,
    row_prefix: str = "",
    leading_pipe: bool = True,
    trailing_pipe: bool = True,
) -> str:
    inner = " | ".join(cells)
    if leading_pipe and trailing_pipe:
        return f"{row_prefix}| {inner} |"
    if leading_pipe:
        return f"{row_prefix}| {inner}"
    if trailing_pipe:
        return f"{row_prefix}{inner} |"
    return f"{row_prefix}{inner}"


def _split_oversized_table_row_to_fit(
    header_line: str,
    sep_line: str,
    row_line: str,
    *,
    fits_text: Callable[[str], bool],
) -> list[str]:
    prefix = f"{header_line}\n{sep_line}\n"
    if fits_text(prefix + row_line):
        return [prefix + row_line]

    row_depth, row_inner = _strip_blockquote_prefix(row_line)
    leading_indent = row_inner[: len(row_inner) - len(row_inner.lstrip(" \t"))]
    row_prefix = ("> " * row_depth) + leading_indent
    stripped = row_inner.strip()
    leading_pipe = stripped.startswith("|")
    trailing_pipe = stripped.endswith("|") and not stripped.endswith("\\|")
    cells = _split_table_row_cells(stripped)
    if not cells:
        raise RenderError("table_unfit", "当前卡片上限无法容纳表头与一行表格数据")

    remaining = list(cells)
    chunks: list[str] = []
    while any(remaining):
        row_cells = [""] * len(remaining)
        progressed = False
        for col_idx, rem_cell in enumerate(remaining):
            if not rem_cell:
                continue
            row_cells[col_idx] = rem_cell
            cand_row = _format_table_row(
                row_cells,
                row_prefix=row_prefix,
                leading_pipe=leading_pipe,
                trailing_pipe=trailing_pipe,
            )
            if fits_text(prefix + cand_row):
                remaining[col_idx] = ""
                progressed = True
                continue

            lo, hi = 1, len(rem_cell)
            best = 0
            while lo <= hi:
                mid = (lo + hi) // 2
                row_cells[col_idx] = rem_cell[:mid]
                cand_part = _format_table_row(
                    row_cells,
                    row_prefix=row_prefix,
                    leading_pipe=leading_pipe,
                    trailing_pipe=trailing_pipe,
                )
                if fits_text(prefix + cand_part):
                    best = mid
                    lo = mid + 1
                else:
                    hi = mid - 1
            if best > 1 and rem_cell[best - 1] == "\\":
                best -= 1
            if best > 0:
                row_cells[col_idx] = rem_cell[:best]
                remaining[col_idx] = rem_cell[best:]
                progressed = True
            else:
                row_cells[col_idx] = ""
            break

        if not progressed:
            raise RenderError("table_unfit", "当前卡片上限无法容纳表头与一行表格数据")

        chunks.append(
            prefix
            + _format_table_row(
                row_cells,
                row_prefix=row_prefix,
                leading_pipe=leading_pipe,
                trailing_pipe=trailing_pipe,
            )
        )
    return chunks


def _split_table_to_fitting_chunks(
    header_line: str,
    sep_line: str,
    rows: list[str],
    *,
    fits_text: Callable[[str], bool],
) -> list[str]:
    out: list[str] = []
    for sub_tbl in _split_table_rows_with_header(
        header_line,
        sep_line,
        rows,
        fits_text=fits_text,
    ):
        if fits_text(sub_tbl):
            out.append(sub_tbl)
            continue
        sub_lines = sub_tbl.splitlines()
        sub_rows = sub_lines[2:] if len(sub_lines) > 2 else []
        if not sub_rows:
            raise RenderError("table_unfit", "当前卡片上限无法容纳表头与一行表格数据")
        for single_row in sub_rows:
            out.extend(
                _split_oversized_table_row_to_fit(
                    header_line,
                    sep_line,
                    single_row,
                    fits_text=fits_text,
                )
            )
    return out


def split_markdown_blocks(text: str, max_chars: int = CARD_MARKDOWN_MAX_CHARS) -> list[str]:
    """Split markdown without dropping content, repeating headers when tables split."""
    cleaned = text.strip()
    if not cleaned:
        return []
    if len(cleaned) <= max_chars:
        return [cleaned]

    units: list[str] = []
    for seg in _extract_markdown_segments(cleaned):
        if seg[0] == "table":
            _, hdr, sep, rows = seg
            full_table = hdr + "\n" + sep + ("\n" + "\n".join(rows) if rows else "")
            if len(full_table) <= max_chars:
                units.append(full_table)
            else:
                units.extend(
                    _split_table_rows_with_header(
                        hdr,
                        sep,
                        rows,
                        fits_text=lambda cand: len(cand) <= max_chars,
                    )
                )
        else:
            units.extend(_split_plain_text_blocks(seg[1], max_chars))

    blocks: list[str] = []
    current = ""
    for unit in units:
        if not current:
            current = unit
        elif len(current) + 2 + len(unit) <= max_chars:
            current = f"{current}\n\n{unit}"
        else:
            blocks.append(current)
            current = unit
    if current:
        blocks.append(current)
    return blocks


IMG_LINE_RE = re.compile(r"^IMG:(\S+)\s*$")


def content_to_elements(text: str) -> list[dict[str, Any]]:
    """文本转卡片元素; 行首 `IMG:/abs/path.png` 转为图片占位元素."""
    elements: list[dict[str, Any]] = []
    buf: list[str] = []

    def flush_text() -> None:
        chunk = "\n".join(buf).strip()
        buf.clear()
        if chunk:
            for block in split_markdown_blocks(chunk):
                elements.append({"tag": "markdown", "content": block})

    for line in text.split("\n"):
        m = IMG_LINE_RE.match(line.strip())
        if m:
            flush_text()
            elements.append({"tag": "__img__", "path": m.group(1)})
        else:
            buf.append(line)
    flush_text()
    return elements


NOTATION_SECTION_RE = re.compile(
    r"^(?:📝\s*)?(?:来源|信源|数据源|口径说明|口径限制|信源与数据口径|说明|备注|免责声明)$"
)
COLLAPSIBLE_SUFFIX_RE = re.compile(
    r"[\(（](?:折叠|点击展开)[\)）]$"
)


def auto_infer_tag(title: str) -> tuple[str, str] | None:
    """根据标题自动推断卡片顶部的业务标签与颜色."""
    t = title.lower()
    if "晨报" in title:
        return ("市场晨报", "blue")
    if "晚报" in title:
        return ("市场晚报", "purple")
    if "etf" in t:
        return ("ETF Tracking", "indigo")
    if "token" in t or "用量" in title:
        return ("用量与成本", "blue")
    if "ai" in t and ("投资" in title or "信号" in title or "日报" in title):
        return ("AI 投研", "purple")
    if "周报" in title or "weekly" in t or "tracker" in t:
        return ("周度 Tracking", "indigo")
    if "日报" in title or "daily" in t:
        return ("每日追踪", "blue")
    if "风险" in title or "risk" in t or "预警" in title or "alert" in t:
        return ("风险信号", "orange")
    if "监控" in title or "monitor" in t:
        return ("实时监控", "wathet")
    if "扫描" in title or "scan" in t:
        return ("趋势扫描", "turquoise")
    if "总结" in title or "summary" in t:
        return ("每日总结", "blue")
    return None


_HTML_IMG_TAG_RE = re.compile(r"""<img\b(?:[^>"']|"[^"]*"|'[^']*')*>""", re.IGNORECASE)
_HTML_ALT_ATTR_RE = re.compile(
    r"""(?<![A-Za-z0-9_-])alt\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+))""",
    re.IGNORECASE,
)


def _consume_balanced_md_parens(text: str, open_paren_idx: int) -> int | None:
    """Return index right after matching ``)`` for a markdown ``(dest [title])`` or ``None``."""
    n = len(text)
    i = open_paren_idx + 1
    while i < n and text[i] in " \t\r\n":
        i += 1
    if i >= n:
        return None
    if text[i] == "<":
        i += 1
        while i < n and text[i] not in ">\n":
            if text[i] == "\\" and i + 1 < n:
                i += 2
                continue
            i += 1
        if i >= n or text[i] != ">":
            return None
        i += 1
        while i < n and text[i] != ")":
            if text[i] == "\\" and i + 1 < n:
                i += 2
                continue
            if text[i] in ('"', "'"):
                q = text[i]
                i += 1
                while i < n and text[i] != q:
                    if text[i] == "\\" and i + 1 < n:
                        i += 2
                        continue
                    i += 1
                if i < n:
                    i += 1
                continue
            i += 1
        return i + 1 if i < n and text[i] == ")" else None
    depth = 0
    in_title = False
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            if depth == 0:
                return i + 1
            depth -= 1
        elif ch in " \t\r\n" and depth == 0:
            in_title = True
        elif ch in ('"', "'") and depth == 0 and in_title:
            q = ch
            i += 1
            while i < n and text[i] != q:
                if text[i] == "\\" and i + 1 < n:
                    i += 2
                    continue
                i += 1
        i += 1
    return None


def _replace_markdown_images_in_segment(segment: str) -> str:
    """Replace inline markdown and HTML images outside inline code spans with the 64B probe."""
    out: list[str] = []
    n = len(segment)
    i = 0

    def _replace_html_imgs(chunk: str) -> str:
        if "<img" not in chunk.lower():
            return chunk

        def _sub_tag(m: re.Match[str]) -> str:
            alt_m = _HTML_ALT_ATTR_RE.search(m.group(0))
            raw_alt = (
                (alt_m.group(1) or alt_m.group(2) or alt_m.group(3) or "")
                if alt_m
                else ""
            )
            alt_clean = html.unescape(raw_alt).replace("]", "")
            return f"![{alt_clean}]({_GATEWAY_IMG_KEY_PROBE})"

        return _HTML_IMG_TAG_RE.sub(_sub_tag, chunk)

    prose_start = 0

    def _flush(until: int) -> None:
        if until > prose_start:
            out.append(_replace_html_imgs(segment[prose_start:until]))

    while i < n:
        ch = segment[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "`":
            tick_start = i
            while i < n and segment[i] == "`":
                i += 1
            tick_len = i - tick_start
            j = i
            found = -1
            while j < n:
                if segment[j] == "`":
                    close_start = j
                    while j < n and segment[j] == "`":
                        j += 1
                    if j - close_start == tick_len:
                        found = j
                        break
                else:
                    j += 1
            if found != -1:
                _flush(tick_start)
                out.append(segment[tick_start:found])
                i = found
                prose_start = i
                continue
            continue
        if ch == "!" and i + 1 < n and segment[i + 1] == "[":
            alt_start = i + 2
            j = alt_start
            bracket_depth = 1
            while j < n and bracket_depth > 0:
                if segment[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if segment[j] == "[":
                    bracket_depth += 1
                elif segment[j] == "]":
                    bracket_depth -= 1
                j += 1
            if bracket_depth == 0:
                alt_text = segment[alt_start : j - 1]
                if j < n and segment[j] == "(":
                    end_idx = _consume_balanced_md_parens(segment, j)
                    if end_idx is not None:
                        _flush(i)
                        out.append(f"![{alt_text}]({_GATEWAY_IMG_KEY_PROBE})")
                        i = end_idx
                        prose_start = i
                        continue
        i += 1
    _flush(n)
    return "".join(out)


def _replace_markdown_images_for_size(markdown: str) -> str:
    """Replace inline markdown/HTML image destinations with the 64-byte ``_GATEWAY_IMG_KEY_PROBE``."""
    if not markdown or ("![" not in markdown and "<img" not in markdown.lower()):
        return markdown

    out_lines: list[str] = []
    in_fence_char: str | None = None
    in_fence_len = 0
    for line in markdown.splitlines(keepends=True):
        m = _FENCE_OPEN_RE.match(line)
        if m:
            marker = m.group(1)
            ch = marker[0]
            if in_fence_char is None:
                in_fence_char = ch
                in_fence_len = len(marker)
                out_lines.append(line)
                continue
            if ch == in_fence_char and len(marker) >= in_fence_len and not line[m.end() :].strip():
                in_fence_char = None
                in_fence_len = 0
                out_lines.append(line)
                continue
        if in_fence_char is not None:
            out_lines.append(line)
            continue
        out_lines.append(_replace_markdown_images_in_segment(line))
    return "".join(out_lines)


def _replace_card_img_placeholders_for_size(node: Any) -> Any:
    if isinstance(node, list):
        return [_replace_card_img_placeholders_for_size(item) for item in node]
    if isinstance(node, Mapping):
        if node.get("tag") == "__img__":
            raw_alt = node.get("alt")
            if isinstance(raw_alt, Mapping):
                alt_obj: dict[str, Any] = copy.deepcopy(dict(raw_alt))
            else:
                alt_obj = {
                    "tag": "plain_text",
                    "content": raw_alt if isinstance(raw_alt, str) else "",
                }
            return {
                "tag": "img",
                "img_key": _GATEWAY_IMG_KEY_PROBE,
                "alt": alt_obj,
                "mode": "fit_horizontal",
                "preview": True,
            }
        is_markdown = node.get("tag") == "markdown"
        return {
            key: (
                _replace_markdown_images_for_size(val)
                if is_markdown and key == "content" and isinstance(val, str)
                else _replace_card_img_placeholders_for_size(val)
            )
            for key, val in node.items()
        }
    return node


def feishu_card_serialized_utf8_bytes(card: Mapping[str, Any]) -> int:
    return len(json.dumps(card, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def feishu_card_gateway_utf8_bytes(card: Mapping[str, Any]) -> int:
    return feishu_card_serialized_utf8_bytes(_replace_card_img_placeholders_for_size(card))


def fit_feishu_card_to_gateway_budget(
    card: Mapping[str, Any],
    *,
    max_bytes: int | None = None,
) -> dict[str, Any]:
    """Trim trailing markdown lines in a single Feishu card so it fits the 64B probe budget."""
    budget = FEISHU_CARD_MAX_BYTES if max_bytes is None else int(max_bytes)
    candidate = copy.deepcopy(dict(card))
    if feishu_card_gateway_utf8_bytes(candidate) <= budget:
        return candidate

    body = candidate.get("body")
    elements = body.get("elements") if isinstance(body, dict) else None
    if not isinstance(elements, list):
        return candidate

    for idx in range(len(elements) - 1, -1, -1):
        if feishu_card_gateway_utf8_bytes(candidate) <= budget:
            break
        el = elements[idx]
        if not isinstance(el, dict) or el.get("tag") != "markdown":
            continue
        content = el.get("content")
        if not isinstance(content, str) or not content:
            continue
        lines = content.splitlines()
        while lines and feishu_card_gateway_utf8_bytes(candidate) > budget:
            lines.pop()
            el["content"] = ("\n".join(lines).rstrip() + "\n…").strip() if lines else ""
        if not el["content"]:
            elements.pop(idx)
            if (
                idx > 0
                and idx - 1 < len(elements)
                and isinstance(elements[idx - 1], dict)
                and elements[idx - 1].get("tag") == "hr"
            ):
                elements.pop(idx - 1)
    return candidate


def is_feishu_card_within_envelope(
    card: Mapping[str, Any],
    *,
    max_bytes: int = FEISHU_CARD_MAX_BYTES,
    max_elements: int = FEISHU_CARD_MAX_ELEMENTS,
    max_tables: int = FEISHU_CARD_TABLE_LIMIT,
) -> bool:
    if feishu_card_gateway_utf8_bytes(card) > max_bytes:
        return False
    body = card.get("body")
    elements = body.get("elements") if isinstance(body, Mapping) else card.get("elements")
    if isinstance(elements, list):
        total_elements = len(elements)
        for element in elements:
            if (
                isinstance(element, Mapping)
                and element.get("tag") == "action"
                and isinstance(element.get("actions"), list)
            ):
                total_elements += len(element["actions"])
        if total_elements > max_elements:
            return False
    return feishu_card_within_table_limit(card, max_tables=max_tables)


def _parse_markdown_sections_and_subtitle(
    markdown: str,
    title: str,
    subtitle: str = "",
) -> tuple[list[dict[str, Any]], str]:
    sections: list[dict[str, Any]] = []
    current_section: dict[str, Any] = {"title": "", "content": []}

    def flush_current_section() -> None:
        nonlocal current_section
        content = current_section["content"]
        while content and not content[0].strip():
            content.pop(0)
        while content and not content[-1].strip():
            content.pop()
        section_title = str(current_section["title"] or "").strip()
        is_duplicate_card_title = bool(
            section_title and not content and title.strip().startswith(section_title)
        )
        if content or (section_title and not is_duplicate_card_title):
            sections.append(current_section)
        current_section = {"title": "", "content": []}

    lines = markdown.strip().split("\n")
    i = 0
    extracted_subtitle = ""

    while i < len(lines):
        line = lines[i]
        if line.startswith("# ") and not line.startswith("## "):
            if not subtitle and i + 1 < len(lines) and lines[i + 1].startswith("> "):
                extracted_subtitle = lines[i + 1][2:].strip()
                i += 2
                continue
            i += 1
            continue

        heading = re.match(r"^#{2,4}\s+(.+?)\s*$", line)
        if heading:
            flush_current_section()
            current_section = {"title": heading.group(1), "content": []}
            i += 1
            continue

        current_section["content"].append(line)
        i += 1

    flush_current_section()
    return sections, subtitle or extracted_subtitle


def _build_feishu_card_header(
    title: str,
    subtitle: str = "",
    header_template: str = "indigo",
    tag: str = "",
    tag_color: str = "",
) -> dict[str, Any]:
    header: dict[str, Any] = {
        "title": {"tag": "plain_text", "content": title},
        "template": header_template or "indigo",
    }
    if subtitle:
        header["subtitle"] = {"tag": "plain_text", "content": subtitle}
    if tag:
        header["text_tag_list"] = [
            {
                "tag": "text_tag",
                "text": {"tag": "plain_text", "content": tag},
                "color": tag_color or "blue",
            }
        ]
    else:
        inferred = auto_infer_tag(title)
        if inferred:
            header["text_tag_list"] = [
                {
                    "tag": "text_tag",
                    "text": {"tag": "plain_text", "content": inferred[0]},
                    "color": tag_color or inferred[1],
                }
            ]
    return header


def _sections_to_card_elements(
    sections: list[dict[str, Any]],
    *,
    raw_markdown: str = "",
) -> list[dict[str, Any]]:
    elements: list[dict[str, Any]] = []
    titled_sections = [s for s in sections if s["title"]]

    if not titled_sections:
        fallback_text = (
            raw_markdown.strip()
            if raw_markdown.strip()
            else "\n".join(
                "\n".join(s.get("content") or []).strip() for s in sections
            ).strip()
        )
        elements.extend(content_to_elements(fallback_text))
        return elements

    for section in sections:
        sec_title = section["title"].strip()
        section_text = "\n".join(section["content"]).strip()
        if not sec_title:
            if not section_text:
                continue
            elements.extend(content_to_elements(section_text))
            elements.append({"tag": "hr"})
            continue

        if NOTATION_SECTION_RE.match(_SECTION_CONT_SUFFIX_RE.sub("", sec_title).strip()):
            if elements and elements[-1].get("tag") != "hr":
                elements.append({"tag": "hr"})
            notation_lines = [
                f"<font color='grey'>{ln}</font>" if ln.strip() else ""
                for ln in f"**{sec_title}**\n{section_text}".splitlines()
            ]
            elements.append(
                {
                    "tag": "markdown",
                    "text_size": "notation",
                    "content": "\n".join(notation_lines),
                }
            )
            continue

        is_collapsible = bool(COLLAPSIBLE_SUFFIX_RE.search(sec_title)) or sec_title.startswith(
            ("例行披露", "长尾")
        )
        if is_collapsible:
            if elements and elements[-1].get("tag") != "hr":
                elements.append({"tag": "hr"})
            clean_title = COLLAPSIBLE_SUFFIX_RE.sub("", sec_title).strip()
            inner_elements = content_to_elements(section_text)
            elements.append(
                {
                    "tag": "collapsible_panel",
                    "expanded": False,
                    "header": {
                        "title": {"tag": "markdown", "content": f"**{clean_title}**"},
                        "vertical_align": "center",
                        "padding": "4px 8px 4px 8px",
                        "icon": {
                            "tag": "standard_icon",
                            "token": "down-small-ccm_outlined",
                            "size": "12px 12px",
                        },
                        "icon_position": "right",
                        "icon_expanded_angle": -180,
                    },
                    "border": {"color": "grey", "corner_radius": "6px"},
                    "vertical_spacing": "6px",
                    "padding": "8px 8px 8px 8px",
                    "elements": inner_elements,
                }
            )
            continue

        section_content = f"**{sec_title}**\n\n{section_text}"
        elements.extend(content_to_elements(section_content))
        elements.append({"tag": "hr"})

    while elements and elements[-1].get("tag") == "hr":
        elements.pop()
    return elements


def _build_feishu_card(
    header: dict[str, Any],
    elements: list[dict[str, Any]],
) -> dict[str, Any]:
    return {
        "schema": "2.0",
        "config": {"wide_screen_mode": True, "update_multi": True},
        "header": header,
        "body": {
            "direction": "vertical",
            "vertical_spacing": "8px",
            "elements": elements,
        },
    }


def _split_oversized_section(
    sec_title: str,
    section_text: str,
    *,
    fits_fn: Callable[[list[dict[str, Any]]], bool],
) -> list[dict[str, Any]]:
    segments = _extract_markdown_segments(section_text.strip())
    if not segments:
        return [{"title": sec_title, "content": []}]

    def make_sec(part_index: int, lines: list[str]) -> dict[str, Any]:
        if not sec_title or part_index == 0:
            eff_title = sec_title
        else:
            # Keep a trailing "（折叠）" marker last so continuation parts stay collapsed.
            m = COLLAPSIBLE_SUFFIX_RE.search(sec_title)
            eff_title = (
                f"{sec_title[: m.start()].rstrip()}（续）{m.group(0)}" if m else f"{sec_title}（续）"
            )
        return {"title": eff_title, "content": lines}

    def fits_single(part_index: int, text: str) -> bool:
        sec = make_sec(part_index, text.splitlines() if text else [])
        return fits_fn([sec])

    def split_plain_unit(unit_text: str) -> list[str]:
        parts = [p for p in re.split(r"\n{2,}", unit_text.strip()) if p.strip()]
        if len(parts) <= 1:
            parts = [ln for ln in unit_text.splitlines() if ln]
        out: list[str] = []
        for unit in parts:
            if fits_single(0, unit) and fits_single(1, unit):
                out.append(unit)
                continue
            lines = unit.splitlines() if "\n" in unit else [unit]
            for ln in lines:
                if fits_single(0, ln) and fits_single(1, ln):
                    out.append(ln)
                    continue
                rem = ln
                while rem:
                    lo, hi = 1, len(rem)
                    best = 1
                    while lo <= hi:
                        mid = (lo + hi) // 2
                        cand = rem[:mid]
                        if fits_single(0, cand) and fits_single(1, cand):
                            best = mid
                            lo = mid + 1
                        else:
                            hi = mid - 1
                    out.append(rem[:best])
                    rem = rem[best:]
        return out

    normalized_units: list[str] = []
    for seg in segments:
        if seg[0] == "table":
            _, hdr, sep, rows = seg
            full_table = hdr + "\n" + sep + ("\n" + "\n".join(rows) if rows else "")
            if fits_single(0, full_table) and fits_single(1, full_table):
                normalized_units.append(full_table)
            else:
                normalized_units.extend(
                    _split_table_to_fitting_chunks(
                        hdr,
                        sep,
                        rows,
                        fits_text=lambda cand: fits_single(0, cand) and fits_single(1, cand),
                    )
                )
        else:
            normalized_units.extend(split_plain_unit(seg[1]))

    out_sections: list[dict[str, Any]] = []
    buf: list[str] = []
    sep = "\n\n"
    for unit in normalized_units:
        candidate_text = sep.join([*buf, unit]) if buf else unit
        if buf and not fits_single(len(out_sections), candidate_text):
            out_sections.append(make_sec(len(out_sections), sep.join(buf).splitlines()))
            buf = [unit]
        else:
            buf.append(unit)
    if buf:
        out_sections.append(make_sec(len(out_sections), sep.join(buf).splitlines()))
    return out_sections


def markdown_to_card_elements(
    markdown: str,
    title: str,
    subtitle: str = "",
    header_template: str = "indigo",
    tag: str = "",
    tag_color: str = "",
) -> dict[str, Any]:
    """将 markdown 内容转成飞书 Card Schema 2.0 卡片 JSON."""
    sections, effective_subtitle = _parse_markdown_sections_and_subtitle(
        markdown, title, subtitle
    )
    header = _build_feishu_card_header(
        title=title,
        subtitle=effective_subtitle,
        header_template=header_template,
        tag=tag,
        tag_color=tag_color,
    )
    elements = _sections_to_card_elements(sections, raw_markdown=markdown)
    return _build_feishu_card(header, elements)


def markdown_to_card_chunks(
    markdown: str,
    title: str,
    subtitle: str = "",
    header_template: str = "indigo",
    tag: str = "",
    tag_color: str = "",
    *,
    max_bytes: int = FEISHU_CARD_MAX_BYTES,
    max_elements: int = FEISHU_CARD_MAX_ELEMENTS,
    max_tables: int = FEISHU_CARD_TABLE_LIMIT,
) -> list[dict[str, Any]]:
    """Render Markdown into one or more Feishu Schema 2.0 cards within gateway limits."""
    sections, effective_subtitle = _parse_markdown_sections_and_subtitle(
        markdown, title, subtitle
    )
    single_header = _build_feishu_card_header(
        title=title,
        subtitle=effective_subtitle,
        header_template=header_template,
        tag=tag,
        tag_color=tag_color,
    )
    single_elements = _sections_to_card_elements(sections, raw_markdown=markdown)
    single_card = _build_feishu_card(single_header, single_elements)
    if is_feishu_card_within_envelope(
        single_card,
        max_bytes=max_bytes,
        max_elements=max_elements,
        max_tables=max_tables,
    ):
        return [single_card]

    probe_header = _build_feishu_card_header(
        title=f"{title}（999/999）",
        subtitle=effective_subtitle,
        header_template=header_template,
        tag=tag,
        tag_color=tag_color,
    )

    def _bucket_fits(bucket_sections: list[dict[str, Any]], *, fallback_md: str = "") -> bool:
        elems = _sections_to_card_elements(bucket_sections, raw_markdown=fallback_md)
        probe_card = _build_feishu_card(probe_header, elems)
        return is_feishu_card_within_envelope(
            probe_card,
            max_bytes=max_bytes,
            max_elements=max_elements,
            max_tables=max_tables,
        )

    titled_sections = [s for s in sections if s["title"]]
    active_sections = [
        s
        for s in sections
        if str(s.get("title") or "").strip() or "\n".join(s.get("content") or []).strip()
    ]
    atomic_sections: list[dict[str, Any]] = []
    if not titled_sections:
        for sub in _split_oversized_section(
            "",
            markdown.strip(),
            fits_fn=lambda cand: _bucket_fits(
                cand,
                fallback_md="\n".join(cand[0].get("content") or []),
            ),
        ):
            atomic_sections.append(sub)
    else:
        for sec in active_sections:
            if _bucket_fits([sec]):
                atomic_sections.append(sec)
            else:
                sec_title = str(sec["title"]).strip()
                sec_text = "\n".join(sec.get("content") or []).strip()
                atomic_sections.extend(
                    _split_oversized_section(
                        sec_title,
                        sec_text,
                        fits_fn=lambda cand: _bucket_fits(cand),
                    )
                )

    buckets: list[list[dict[str, Any]]] = []
    if not titled_sections:
        for sec in atomic_sections:
            buckets.append([sec])
    else:
        current_bucket: list[dict[str, Any]] = []
        for sec in atomic_sections:
            candidate = [*current_bucket, sec]
            if current_bucket and not _bucket_fits(candidate):
                buckets.append(current_bucket)
                current_bucket = [sec]
            else:
                current_bucket = candidate
        if current_bucket:
            buckets.append(current_bucket)

    total = len(buckets)
    cards: list[dict[str, Any]] = []
    for idx, bucket in enumerate(buckets, start=1):
        chunk_title = f"{title}（{idx}/{total}）" if total > 1 else title
        header = _build_feishu_card_header(
            title=chunk_title,
            subtitle=effective_subtitle,
            header_template=header_template,
            tag=tag,
            tag_color=tag_color,
        )
        if not titled_sections:
            elems = _sections_to_card_elements(
                [],
                raw_markdown="\n".join(bucket[0].get("content") or []),
            )
        else:
            elems = _sections_to_card_elements(bucket)
        cards.append(_build_feishu_card(header, elems))
    for idx, chunk_card in enumerate(cards, start=1):
        if not is_feishu_card_within_envelope(
            chunk_card,
            max_bytes=max_bytes,
            max_elements=max_elements,
            max_tables=max_tables,
        ):
            raise RenderError(
                "card_limit_exceeded",
                f"Feishu card chunk {idx}/{len(cards)} cannot be split within gateway envelope "
                f"({feishu_card_gateway_utf8_bytes(chunk_card)} bytes, max {max_bytes})",
            )
    return cards


def split_feishu_card_to_chunks(
    card: Mapping[str, Any],
    *,
    max_bytes: int = FEISHU_CARD_MAX_BYTES,
    max_elements: int = FEISHU_CARD_MAX_ELEMENTS,
    max_tables: int = FEISHU_CARD_TABLE_LIMIT,
) -> list[dict[str, Any]]:
    """Split a pre-built Schema 2.0 (or 1.0) card into gateway-compliant chunks."""
    normalized = _upgrade_card_envelope_if_needed(card)
    if is_feishu_card_within_envelope(
        normalized,
        max_bytes=max_bytes,
        max_elements=max_elements,
        max_tables=max_tables,
    ):
        return [normalized]

    header_base = copy.deepcopy(dict(normalized.get("header") or {}))
    config_base = copy.deepcopy(
        dict(normalized.get("config") or {"wide_screen_mode": True, "update_multi": True})
    )
    body_raw = normalized.get("body") if isinstance(normalized.get("body"), Mapping) else {}
    body_meta = {
        k: copy.deepcopy(v)
        for k, v in body_raw.items()
        if k != "elements"
    }
    raw_elements = list(body_raw.get("elements") or [])

    def _numbered_header(title_suffix: str) -> dict[str, Any]:
        hdr = copy.deepcopy(header_base)
        title_obj = hdr.get("title")
        if isinstance(title_obj, dict) and isinstance(title_obj.get("content"), str):
            title_obj["content"] = f"{title_obj['content']}{title_suffix}"
        elif title_suffix:
            hdr["title"] = {"tag": "plain_text", "content": title_suffix.strip("（）")}
        return hdr

    probe_header = _numbered_header("（999/999）")

    def _make_card(hdr: dict[str, Any], elems: list[dict[str, Any]]) -> dict[str, Any]:
        cleaned = list(elems)
        while cleaned and isinstance(cleaned[0], Mapping) and cleaned[0].get("tag") == "hr":
            cleaned.pop(0)
        while cleaned and isinstance(cleaned[-1], Mapping) and cleaned[-1].get("tag") == "hr":
            cleaned.pop()
        if not cleaned:
            cleaned = list(elems)
        return {
            "schema": "2.0",
            "config": copy.deepcopy(config_base),
            "header": hdr,
            "body": {**copy.deepcopy(body_meta), "elements": cleaned},
        }

    def _elems_fit(elems: list[dict[str, Any]]) -> bool:
        return is_feishu_card_within_envelope(
            _make_card(probe_header, elems),
            max_bytes=max_bytes,
            max_elements=max_elements,
            max_tables=max_tables,
        )

    def _split_markdown_element(
        el: dict[str, Any],
        *,
        fits_fn: Callable[[list[dict[str, Any]]], bool] | None = None,
    ) -> list[dict[str, Any]]:
        fit_check = fits_fn or _elems_fit
        content = str(el.get("content") or "")
        template = {k: v for k, v in el.items() if k != "content"}
        if fit_check([{**template, "content": content}]):
            return [el]

        segments = _extract_markdown_segments(content)
        units: list[str] = []
        for seg in segments:
            if seg[0] == "table":
                _, hdr, sep, rows = seg
                full_tbl = hdr + "\n" + sep + ("\n" + "\n".join(rows) if rows else "")
                if fit_check([{**template, "content": full_tbl}]):
                    units.append(full_tbl)
                else:
                    units.extend(
                        _split_table_to_fitting_chunks(
                            hdr,
                            sep,
                            rows,
                            fits_text=lambda cand: fit_check([{**template, "content": cand}]),
                        )
                    )
            else:
                para_parts = [p for p in re.split(r"\n{2,}", seg[1].strip()) if p.strip()]
                for part in para_parts or [seg[1]]:
                    if fit_check([{**template, "content": part}]):
                        units.append(part)
                    else:
                        for ln in part.splitlines() or [part]:
                            if fit_check([{**template, "content": ln}]):
                                units.append(ln)
                            else:
                                rem = ln
                                while rem:
                                    lo, hi = 1, len(rem)
                                    best = 1
                                    while lo <= hi:
                                        mid = (lo + hi) // 2
                                        if fit_check([{**template, "content": rem[:mid]}]):
                                            best = mid
                                            lo = mid + 1
                                        else:
                                            hi = mid - 1
                                    units.append(rem[:best])
                                    rem = rem[best:]

        out: list[dict[str, Any]] = []
        buf: list[str] = []
        for u in units:
            cand = "\n\n".join([*buf, u]) if buf else u
            if buf and not fit_check([{**template, "content": cand}]):
                out.append({**copy.deepcopy(template), "content": "\n\n".join(buf)})
                buf = [u]
            else:
                buf.append(u)
        if buf:
            out.append({**copy.deepcopy(template), "content": "\n\n".join(buf)})
        return out

    atomic_elements: list[dict[str, Any]] = []
    for el in raw_elements:
        if not isinstance(el, dict):
            continue
        if _elems_fit([el]):
            atomic_elements.append(el)
            continue
        if el.get("tag") == "markdown" and isinstance(el.get("content"), str):
            atomic_elements.extend(_split_markdown_element(el))
            continue
        if el.get("tag") == "collapsible_panel" and isinstance(el.get("elements"), list):
            def _panel_with(items: list[dict[str, Any]], idx: int, panel_el: dict[str, Any] = el) -> dict[str, Any]:
                panel_copy = copy.deepcopy(panel_el)
                panel_copy["elements"] = items
                if idx > 0:
                    p_title = ((panel_copy.get("header") or {}).get("title") or {})
                    if isinstance(p_title, dict) and isinstance(p_title.get("content"), str):
                        p_title["content"] = f"{p_title['content']}（续）"
                return panel_copy

            def _panel_elems_fit(items: list[dict[str, Any]]) -> bool:
                return _elems_fit([_panel_with(items, 0)]) and _elems_fit([_panel_with(items, 1)])

            inner_atomic: list[dict[str, Any]] = []
            for inner_el in el["elements"]:
                if isinstance(inner_el, dict) and inner_el.get("tag") == "markdown" and isinstance(inner_el.get("content"), str):
                    inner_atomic.extend(_split_markdown_element(inner_el, fits_fn=_panel_elems_fit))
                elif isinstance(inner_el, dict):
                    inner_atomic.append(inner_el)
            panel_buf: list[dict[str, Any]] = []
            panel_idx = 0

            for item in inner_atomic:
                cand_panel = _panel_with([*panel_buf, item], panel_idx)
                if panel_buf and not _elems_fit([cand_panel]):
                    atomic_elements.append(_panel_with(panel_buf, panel_idx))
                    panel_idx += 1
                    panel_buf = [item]
                else:
                    panel_buf.append(item)
            if panel_buf:
                atomic_elements.append(_panel_with(panel_buf, panel_idx))
            continue
        atomic_elements.append(el)

    buckets: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    for el in atomic_elements:
        if el.get("tag") == "hr" and not current:
            continue
        cand = [*current, el]
        if current and not _elems_fit(cand):
            buckets.append(current)
            current = [] if el.get("tag") == "hr" else [el]
        else:
            current = cand
    if current:
        buckets.append(current)

    total = len(buckets)
    result_cards = [
        _make_card(_numbered_header(f"（{idx}/{total}）" if total > 1 else ""), bucket)
        for idx, bucket in enumerate(buckets, start=1)
    ]
    for idx, chunk_card in enumerate(result_cards, start=1):
        if not is_feishu_card_within_envelope(
            chunk_card,
            max_bytes=max_bytes,
            max_elements=max_elements,
            max_tables=max_tables,
        ):
            raise RenderError(
                "card_limit_exceeded",
                f"Feishu card chunk {idx}/{len(result_cards)} cannot be split within gateway envelope "
                f"({feishu_card_gateway_utf8_bytes(chunk_card)} bytes, max {max_bytes})",
            )
    return result_cards


_CARD_TITLE_SPLIT_SUFFIX_RE = re.compile(r"（\d+/\d+）$")
_PANEL_CONT_SUFFIX_RE = re.compile(r"（续）(\*\*)?$")
_BOLD_HEADING_LINE_RE = re.compile(r"^\*\*(.+?)\*\*\s*$")
_FONT_TAG_RE = re.compile(r"</?font\b[^>]*>", re.IGNORECASE)


def extract_feishu_cards_body_fingerprint(cards: Sequence[Mapping[str, Any]]) -> str:
    """Return a canonical SHA-256 fingerprint of the logical body across cards.

    Ignores split numbering (``（i/N）``), section/panel continuation markers
    (``（续）``), boundary ``hr`` dividers, markdown element chunk boundaries,
    and repeated GFM table headers introduced when a single oversized card is
    split into multiple compliant cards.
    """
    tokens: list[str] = []
    last_table_hdr: tuple[str, str] | None = None
    last_panel_title: str | None = None
    last_section_title: str | None = None
    at_section_boundary = True
    prev_was_notation = False

    def _emit_text_token(norm_text: str) -> None:
        if not norm_text:
            return
        if tokens and tokens[-1].startswith("txt:"):
            tokens[-1] = f"{tokens[-1]} {norm_text}"
        else:
            tokens.append(f"txt:{norm_text}")

    def _strip_section_continuation_heading(
        raw_text: str,
        *,
        allow_section_title_update: bool,
    ) -> str:
        nonlocal last_section_title
        lines = raw_text.splitlines()
        if not lines:
            return raw_text
        unwrapped_first = _FONT_TAG_RE.sub("", lines[0]).strip()
        m = _BOLD_HEADING_LINE_RE.match(unwrapped_first)
        if not m:
            return raw_text
        heading = m.group(1).strip()
        if _SECTION_CONT_SUFFIX_RE.search(heading):
            base = _SECTION_CONT_SUFFIX_RE.sub("", heading).strip()
            if base and base == last_section_title:
                rest = "\n".join(lines[1:]).lstrip("\n")
                return rest
        if allow_section_title_update and heading:
            last_section_title = _SECTION_CONT_SUFFIX_RE.sub("", heading).strip()
        return raw_text

    def _emit_markdown(text: str, *, is_section_start: bool) -> bool:
        nonlocal last_table_hdr
        first_text_seg = is_section_start
        emitted_any = False
        for seg in _extract_markdown_segments(text):
            if seg[0] == "table":
                first_text_seg = False
                _, hdr, sep, rows = seg
                hdr_norm = (re.sub(r"\s+", " ", hdr).strip(), re.sub(r"\s+", " ", sep).strip())
                if hdr_norm != last_table_hdr:
                    tokens.append(f"tbl:{hdr_norm[0]}|{hdr_norm[1]}")
                    last_table_hdr = hdr_norm
                    emitted_any = True
                for row in rows:
                    row_norm = re.sub(r"\s+", " ", row).strip()
                    if row_norm:
                        tokens.append(f"row:{row_norm}")
                        emitted_any = True
            else:
                cleaned_seg = _strip_section_continuation_heading(
                    seg[1],
                    allow_section_title_update=first_text_seg,
                )
                first_text_seg = False
                norm = re.sub(r"\s+", " ", cleaned_seg).strip()
                if not norm:
                    continue
                last_table_hdr = None
                _emit_text_token(norm)
                emitted_any = True
        return emitted_any

    def _walk_elements(elements: Sequence[Any]) -> None:
        nonlocal last_panel_title, last_table_hdr, at_section_boundary, prev_was_notation
        for el in elements:
            if not isinstance(el, Mapping):
                continue
            tag = el.get("tag")
            if tag == "hr":
                at_section_boundary = True
                prev_was_notation = False
                continue
            if tag == "markdown" and isinstance(el.get("content"), str):
                is_notation = el.get("text_size") == "notation"
                boundary = at_section_boundary or (prev_was_notation and not is_notation)
                emitted = _emit_markdown(el["content"], is_section_start=boundary)
                if emitted or el["content"].strip():
                    at_section_boundary = is_notation and not prev_was_notation
                    prev_was_notation = is_notation
            elif tag == "__img__":
                last_table_hdr = None
                at_section_boundary = False
                prev_was_notation = False
                tokens.append(f"img:{str(el.get('path') or '').strip()}")
            elif tag == "img":
                last_table_hdr = None
                at_section_boundary = False
                prev_was_notation = False
                tokens.append(f"img_key:{str(el.get('img_key') or '').strip()}")
            elif tag == "collapsible_panel":
                p_header = el.get("header") if isinstance(el.get("header"), Mapping) else {}
                p_title_obj = p_header.get("title") if isinstance(p_header.get("title"), Mapping) else {}
                p_title = str(p_title_obj.get("content") or "").strip()
                if p_title:
                    p_title = _PANEL_CONT_SUFFIX_RE.sub(lambda m: m.group(1) or "", p_title).strip()
                    if p_title != last_panel_title:
                        tokens.append(f"panel:{re.sub(r'\s+', ' ', p_title)}")
                        last_panel_title = p_title
                inner = el.get("elements")
                if isinstance(inner, list):
                    _walk_elements(inner)
                at_section_boundary = True
                prev_was_notation = False
            else:
                text_val = el.get("content")
                if isinstance(text_val, str) and text_val.strip():
                    last_table_hdr = None
                    at_section_boundary = False
                    prev_was_notation = False
                    tokens.append(f"{tag}:{re.sub(r'\s+', ' ', text_val).strip()}")

    first_title: str | None = None
    first_subtitle: str | None = None
    for card in cards:
        if not isinstance(card, Mapping):
            continue
        at_section_boundary = True
        prev_was_notation = False
        hdr = card.get("header") if isinstance(card.get("header"), Mapping) else {}
        t_obj = hdr.get("title") if isinstance(hdr.get("title"), Mapping) else {}
        t_str = _CARD_TITLE_SPLIT_SUFFIX_RE.sub("", str(t_obj.get("content") or "").strip()).strip()
        if first_title is None and t_str:
            first_title = t_str
            tokens.append(f"title:{t_str}")
        sub_obj = hdr.get("subtitle") if isinstance(hdr.get("subtitle"), Mapping) else {}
        sub_str = str(sub_obj.get("content") or "").strip()
        if first_subtitle is None and sub_str:
            first_subtitle = sub_str
            tokens.append(f"subtitle:{sub_str}")
        body = card.get("body") if isinstance(card.get("body"), Mapping) else {}
        elements = body.get("elements") if isinstance(body.get("elements"), list) else card.get("elements")
        if isinstance(elements, list):
            _walk_elements(elements)

    encoded = "\n".join(tokens).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def card_markdown(md: str) -> str:
    """飞书卡片 markdown 的坑：Discord 的 <url> 写法不认、数字区间里的 ~ 可能被吃掉。"""
    md = re.sub(r"<(https?://[^>\s]+)>", r"\1", md)
    md = re.sub(r"(\d)\s*~\s*(\d)", r"\1至\2", md)
    return md.strip()


def dump_card(card: Any) -> str:
    return json.dumps(card, ensure_ascii=False, indent=2) + "\n"


__all__ = [
    "CARD_MARKDOWN_MAX_CHARS",
    "COLLAPSIBLE_SUFFIX_RE",
    "FEISHU_CARD_MAX_BYTES",
    "FEISHU_CARD_MAX_ELEMENTS",
    "FEISHU_CARD_TABLE_LIMIT",
    "IMG_LINE_RE",
    "NOTATION_SECTION_RE",
    "FeishuCardError",
    "RenderError",
    "_GATEWAY_IMG_KEY_PROBE",
    "_upgrade_card_envelope_if_needed",
    "auto_infer_tag",
    "card_markdown",
    "content_to_elements",
    "count_markdown_tables",
    "dump_card",
    "extract_feishu_cards_body_fingerprint",
    "extract_markdown_h1_title",
    "feishu_card_gateway_utf8_bytes",
    "feishu_card_serialized_utf8_bytes",
    "feishu_card_within_table_limit",
    "fit_feishu_card_to_gateway_budget",
    "is_feishu_card_within_envelope",
    "markdown_to_card_chunks",
    "markdown_to_card_elements",
    "split_feishu_card_to_chunks",
    "split_markdown_blocks",
]
