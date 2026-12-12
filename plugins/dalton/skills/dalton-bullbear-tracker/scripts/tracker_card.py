#!/usr/bin/env python3
"""Build one bull/bear tracker card file using the shared renderer in `dalton-conventions`."""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any


CARD_BODY_MAX_CHARS = 3000
SKILL_DIR = Path(__file__).resolve().parent.parent

_TABLE_LINE_RE = re.compile(r"^\s*\|.*\|.*\|\s*$")
_TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)+\|?\s*$")
_MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\(")
_HTML_MEDIA_RE = re.compile(r"<\s*(?:img|table)\b", re.IGNORECASE)
DEBATE_RE = re.compile(r"(?<![A-Za-z0-9])D(\d{1,2})(?![A-Za-z0-9])")


def _load_sibling(module_name: str, filename: str) -> Any:
    path = Path(__file__).resolve().parent / filename
    cached = sys.modules.get(module_name)
    if cached is not None and getattr(cached, "__file__", None) == str(path):
        return cached
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"找不到同级模块 {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


_SHARED = _load_sibling(
    "dalton_bullbear_md_to_report_cards", "md_to_report_cards.py"
).load_renderer_module()
RenderError = _SHARED.RenderError
IMG_LINE_RE = _SHARED.IMG_LINE_RE
card_markdown = _SHARED.card_markdown
dump_card = _SHARED.dump_card
markdown_to_card_chunks = _SHARED.markdown_to_card_chunks


def _load_tracker_config() -> Any:
    return _load_sibling("dalton_bullbear_tracker_config", "tracker_config.py")


def supported_tickers() -> tuple[str, ...]:
    return _load_tracker_config().supported_tickers(skill_dir=SKILL_DIR)


def gloss_debates(md: str, thesis: Path) -> tuple[str, list]:
    """卡片读者看不到 thesis：每条 Debate 第一次出现时要带括号说明。
    模型漏写时，用 thesis 里「### Dn 标题」补上（去掉标题自带的括号）。"""
    try:
        heads = dict(re.findall(r"^###\s*D(\d{1,2})\s+(.+?)\s*$", thesis.read_text(), re.M))
    except OSError:
        return md, []
    heads = {k: re.sub(r"[（(][^）)]*[）)]\s*$", "", v).strip() for k, v in heads.items()}
    urls = [u.span() for u in re.finditer(r"https?://[^\s)）>]+", md)]
    done, added, out, pos = set(), [], [], 0
    for m in DEBATE_RE.finditer(md):
        n = m.group(1)
        if n in done or n not in heads or any(a <= m.start() < b for a, b in urls):
            continue
        done.add(n)
        if re.match(r"\s*[（(]", md[m.end():]):
            continue
        out.append(md[pos:m.end()] + f"（{heads[n]}）")
        # 「D2 往……」补成「D2（……）往……」，去掉中文前多出来的空格
        pos = m.end() + 1 if re.match(r" [^\x00-\x7f]", md[m.end():m.end() + 2]) else m.end()
        added.append(f"D{n}")
    out.append(md[pos:])
    return "".join(out), added


def _inside(workspace: Path, target: Path) -> bool:
    try:
        target.resolve().relative_to(workspace.resolve())
    except (OSError, ValueError):
        return False
    return True


def open_workspace(raw: str) -> Path:
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = Path.cwd() / path
    resolved = path.resolve()
    if ".openclaw" in path.parts or ".openclaw" in resolved.parts:
        raise RenderError("openclaw_root", "拒绝读写旧目录")
    if not resolved.is_dir():
        raise RenderError("workspace_not_directory", "工作区不是目录")
    return resolved


def ensure_relative(workspace: Path, raw: str) -> Path:
    relative = Path(raw)
    if not raw or relative.is_absolute() or ".." in relative.parts:
        raise RenderError("path_escape", "路径必须留在工作区内")
    current = workspace
    for part in relative.parts:
        if part in ("", ".", ".."):
            raise RenderError("path_escape", "路径必须留在工作区内")
        current = current / part
        if current.is_symlink() and not _inside(workspace, current):
            raise RenderError("symlink_escape", "符号链接指向工作区外")
        if current.is_symlink():
            current = current.resolve()
            if not _inside(workspace, current):
                raise RenderError("symlink_escape", "符号链接指向工作区外")
    if not _inside(workspace, current):
        raise RenderError("path_escape", "路径必须留在工作区内")
    return current


def parse_run_stamp(run_id: str) -> datetime:
    if not isinstance(run_id, str) or re.fullmatch(r"\d{8}-\d{4}", run_id) is None:
        raise RenderError("bad_run_id", "run_id 需要 YYYYMMDD-HHMM")
    try:
        return datetime.strptime(run_id, "%Y%m%d-%H%M")
    except ValueError as exc:
        raise RenderError("bad_run_id", "run_id 不是有效时间") from exc


def _unsupported(markdown: str) -> bool:
    if _MD_IMAGE_RE.search(markdown) or _HTML_MEDIA_RE.search(markdown):
        return True
    for line in markdown.splitlines():
        stripped = line.strip()
        if IMG_LINE_RE.match(stripped) or _TABLE_LINE_RE.match(line) or _TABLE_SEP_RE.match(line):
            return True
    return False


def _forbidden_payload(obj: Any) -> bool:
    if isinstance(obj, dict):
        if obj.get("tag") == "__img__" or "path" in obj or "attachment" in obj:
            return True
        return any(_forbidden_payload(value) for value in obj.values())
    if isinstance(obj, list):
        return any(_forbidden_payload(value) for value in obj)
    return False


def load_card_style(ticker: str = "MSFT", workspace: Path | str | None = None) -> dict[str, str]:
    _ = workspace
    chosen = str(ticker or "").strip().upper()
    cfg_mod = _load_tracker_config()
    if chosen not in cfg_mod.supported_tickers(skill_dir=SKILL_DIR):
        raise RenderError("unsupported_ticker", f"不支持的 ticker：{chosen or '空'}")
    data = cfg_mod.load_validated_config(chosen, skill_dir=SKILL_DIR)
    if data is None:
        raise RenderError("unsupported_ticker", f"不支持的 ticker：{chosen or '空'}")
    return {key: str(data["card"][key]) for key in cfg_mod.CARD_STYLE_KEYS}


def prepare_body(markdown: str, thesis: Path) -> tuple[str, list[str]]:
    if _unsupported(markdown):
        raise RenderError("unsupported_content", "卡片不接受图片或表格")
    prepared, glossed = gloss_debates(card_markdown(markdown), thesis)
    if _unsupported(prepared):
        raise RenderError("unsupported_content", "卡片不接受图片或表格")
    if len(prepared) > CARD_BODY_MAX_CHARS:
        raise RenderError(
            "over_cap",
            f"正文 {len(prepared)} 字，超过 {CARD_BODY_MAX_CHARS} 字上限；压缩新信息和来源后重发",
            chars=len(prepared),
        )
    return prepared, [str(item) for item in glossed]


def render_card(
    workspace: Path | str,
    run_id: str,
    file_rel: str,
    output_rel: str,
    ticker: str = "MSFT",
) -> dict[str, Any]:
    root = open_workspace(str(workspace))
    style = load_card_style(ticker, workspace=root)
    stamp = parse_run_stamp(run_id)
    source = ensure_relative(root, file_rel)
    output = ensure_relative(root, output_rel)
    packet = ensure_relative(root, f"research/tracker/{run_id}/packet.json")
    if not packet.is_file() or packet.is_symlink():
        raise RenderError("packet_missing", "运行目录没有 packet.json")
    if source.is_symlink() or not source.is_file():
        raise RenderError("card_missing", "找不到卡片正文")
    prepared, glossed = prepare_body(source.read_text(encoding="utf-8"), root / "research" / "tracker" / "thesis.md")
    title = f"{style['title_prefix']}{stamp:%m-%d %H:%M} ET"
    cards = markdown_to_card_chunks(
        prepared,
        title=title,
        subtitle=style["subtitle"],
        header_template=style["header_template"],
        tag=style["tag"],
        tag_color=style["tag_color"],
    )
    for item in cards:
        if _forbidden_payload(item):
            raise RenderError("unsupported_content", "卡片不接受图片或表格")
    payload_obj: Any = cards[0] if len(cards) == 1 else cards
    text = dump_card(payload_obj)
    if output.is_symlink():
        raise RenderError("symlink_escape", "拒绝透过符号链接写入卡片")
    reused = False
    if output.exists():
        current = output.read_bytes()
        if current != text.encode("utf-8"):
            raise RenderError("card_conflict", "已有卡片与本次正文不同，保留原字节")
        reused = True
    else:
        _atomic_write(root, output, text)
    return {
        "ok": True,
        "reused": reused,
        "output": output_rel,
        "chars": len(prepared),
        "glossed": glossed,
    }


def _atomic_write(workspace: Path, path: Path, text: str) -> None:
    if not _inside(workspace, path.parent):
        raise RenderError("path_escape", "拒绝写入工作区外")
    if path.is_symlink():
        raise RenderError("symlink_escape", "拒绝透过符号链接写入卡片")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{os.getpid()}.tmp"
    with tmp.open("w", encoding="utf-8") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="构造一张多空日跟踪卡片")
    parser.add_argument("--ticker", required=True)
    parser.add_argument("--workspace-dir", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--file", required=True)
    parser.add_argument("--output", required=True)
    args = parser.parse_args(argv)
    try:
        result = render_card(args.workspace_dir, args.run_id, args.file, args.output, args.ticker)
    except RenderError as exc:
        payload: dict[str, Any] = {"ok": False, "status": exc.status, "error": exc.message}
        payload.update(exc.extra)
        json.dump(payload, sys.stdout, ensure_ascii=False)
        sys.stdout.write("\n")
        return 2
    json.dump(result, sys.stdout, ensure_ascii=False)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
