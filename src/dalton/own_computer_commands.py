"""The one confirmation a command on a user's own computer needs: before it formats or
partitions a disk, writes straight to a disk device, or deletes the whole system or a
whole home directory.

It reads the command's text, so it stops a mistake, not a command written to hide what it
does (a script file, a path built at runtime).
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from typing import Any

from langgraph.types import interrupt

from harness.agent.wire import USER_REPLIED, read_decision
from src.dalton.own_computers import is_own_computer_kind

_MAX_SHOWN = 600

#: What the card says, by the account's language.
COPY: dict[str, dict[str, str]] = {
    "zh-CN": {
        "disk": "格式化磁盘、修改分区或直接写入磁盘设备",
        "home": "删除整个系统或整个用户目录",
        "question": "这条命令会在你的电脑上{risk}，执行后无法撤销。是否执行？\n\n{command}",
        "confirm": "确认执行",
        "cancel": "不执行",
    },
    "en-US": {
        "disk": "format or repartition a disk, or write straight to a disk device",
        "home": "delete the whole system or a whole home folder",
        "question": "On your computer, this command will {risk}. This cannot be undone. Run it?\n\n{command}",
        "confirm": "Run it",
        "cancel": "Don't run",
    },
}

_UNASKABLE = (
    "ERROR: Not run. This command formats or repartitions a disk, writes straight to a disk "
    "device, or deletes the whole system or a whole home directory, and needs the user's "
    "confirmation, which cannot be asked for here. Report that it was not run, so the user "
    "can ask for it in a conversation."
)

#: The whole system, every home directory, or one of them; ``/*`` and ``/.`` count as all
#: of it. ``/mnt/c`` is the Windows disk as a Windows PC's Linux side sees it.
_WHOLE = re.compile(
    r"(?:/|(?:~|\$HOME|\$\{HOME\}|/root|/mnt/[a-z]|(?:/mnt/[a-z])?/(?:Users|home)(?:/[^/]+)?)/?)"
    r"(?:(?<=/)(?:\*|\.\*?))?"
)
_DEVICE = re.compile(r"/dev/(?:r?disk|sd|hd|vd|xvd|nvme|mmcblk|mapper/)[^\s]*")
_RECURSIVE = re.compile(r"-[a-zA-Z]*[rR][a-zA-Z]*|--recursive")

_WORD = r"(?:\\.|\"(?:\\.|[^\"\\])*\"|'[^']*'|[^\s;|&()<>`\"'\\])+"
_LEX = re.compile(rf"(?P<comment>(?<!\S)#[^\n]*)|(?P<write>(?<![-=])>+)|(?P<word>{_WORD})|(?P<end>[\n;|&()`])")
_QUOTED = re.compile(r"\"((?:\\.|[^\"\\\n])*)\"|'([^'\n]*)'")
_ITEM = r"(?:\"[^\"\n]*\"|'[^'\n]*')"
# The comma is required between items, so long wrapped strings cannot make this backtrack.
_LIST = re.compile(rf"[\[(](\s*{_ITEM}(?:\s*,\s*{_ITEM})*\s*,?\s*)[\])]")
_COMMENT_LINE = re.compile(r"^[ \t]*#[^\n]*", re.MULTILINE)

#: The options of each partition tool that only read.
_READS = {
    "fdisk": {"-l", "--list"},
    "gdisk": {"-l"},
    "sgdisk": {"-p", "--print"},
    "sfdisk": {"-l", "--list", "-d", "--dump"},
    "cfdisk": set(),
}

#: Words before the command itself, and the options and assignments that go with them.
_BEFORE = re.compile(
    r"-.*|[A-Za-z_]\w*=.*|/c|[{!]"
    r"|(?:.*/)?(?:sudo|env|exec|nohup|time|command|then|do|else|xargs|powershell|powershell\.exe|cmd\.exe)",
    re.IGNORECASE,
)

_HOME = r"(?:(?:pathlib\.)?Path\.home\(\)|(?:os\.path\.)?expanduser\(\s*[\"']~/?[\"']\s*\)|os\.environ\[\s*[\"']HOME[\"']\s*\]|os\.(?:getenv|environ\.get)\(\s*[\"']HOME[\"']\s*\))"
_PY_DELETE = re.compile(rf"rmtree\(\s*(?:[\"']([^\"'\n]*)[\"']|({_HOME}))\s*[,)]")
_PY_WRITE = re.compile(r"open\(\s*[\"']([^\"'\n]*)[\"']\s*,\s*(?:mode\s*=\s*)?[\"'][^\"'\n]*[wa+]")


def _plain(word: str) -> str:
    """A shell word without its quotes and escapes."""
    return re.sub(r"\\(.)|[\"']", r"\1", word)


def _commands(text: str) -> Iterator[list[str]]:
    """Each simple command in ``text`` as its words, a write's target as ``>target``."""
    words: list[str] = []
    writes = False
    for m in _LEX.finditer(text.replace("\\\n", " ")):
        if m["word"]:
            words.append((">" if writes else "") + _plain(m["word"]))
            writes = False
        elif m["write"]:
            writes = True
        elif m["end"]:
            yield words
            words, writes = [], False
    yield words


def _risk_of_words(words: list[str]) -> str | None:
    if any(w.startswith(">") and _DEVICE.fullmatch(w[1:]) for w in words):
        return "disk"
    words = [w for w in words if not w.startswith(">")]
    while words and _BEFORE.fullmatch(words[0]):
        words = words[1:]
    if not words:
        return None
    name, args = words[0].rsplit("/", 1)[-1].lower().removesuffix(".exe"), words[1:]
    low = [a.lower() for a in args if a.lower() != "quiet"]
    device = any(_DEVICE.fullmatch(a) for a in args)
    if name == "rm":
        whole = any(_WHOLE.fullmatch(a) for a in args)
        return "home" if whole and any(_RECURSIVE.fullmatch(a) for a in args) else None
    if name == "diskutil":
        verb = low[1] if low[:1] == ["apfs"] and len(low) > 1 else low[0] if low else ""
        changes = ("erase", "delete", "reformat", "partitiondisk", "zerodisk", "randomdisk", "secureerase")
        disk = verb.startswith(changes)
    elif name.startswith(("mkfs", "newfs_")) or name in ("mkswap", "blkdiscard", "shred", "tee"):
        disk = device
    elif name in _READS:
        options = {a for a in args if a.startswith("-")}
        disk = device and not (options and options <= _READS[name])
    elif name == "parted":
        disk = device and bool({"mklabel", "mktable", "mkpart", "rm", "resizepart"} & set(low))
    elif name == "wipefs":
        disk = device and bool({"-a", "--all", "-af"} & set(low))
    elif name == "dd":
        disk = any(a.startswith("of=") and _DEVICE.fullmatch(a[3:]) for a in args)
    elif name == "cp":
        disk = bool(args) and bool(_DEVICE.fullmatch(args[-1]))
    else:
        disk = name in ("format-volume", "clear-disk", "initialize-disk", "diskpart") or (
            name == "format.com" and bool(args)
        )
    return "disk" if disk else None


def risk_of(text: str) -> str | None:
    """What ``text``, a shell command or a program, would do that the user has to confirm:
    ``"disk"``, ``"home"`` or None."""
    text = _COMMENT_LINE.sub("", text)
    for path, home in _PY_DELETE.findall(text):
        if home or _WHOLE.fullmatch(path):
            return "home"
    if any(_DEVICE.fullmatch(path) for path in _PY_WRITE.findall(text)):
        return "disk"
    # A program passes a command as a string or a list, and a shell may pass one to another.
    inner = [
        re.sub(r"\\([\"\\])", r"\1", double) or single for double, single in _QUOTED.findall(text)
    ]
    lists = [[a or b for a, b in _QUOTED.findall(m)] for m in _LIST.findall(text)]
    for words in (*(w for part in (text, *inner) for w in _commands(part)), *lists):
        if risk := _risk_of_words(words):
            return risk
    return None


def may_ask(name: str, args: Mapping[str, Any]) -> bool:
    """Whether a tool call may stop for this confirmation."""
    text = args.get({"Bash": "command", "ExecuteCode": "code"}.get(name, ""))
    return isinstance(text, str) and risk_of(text) is not None


def _someone_answers(config: Mapping[str, Any]) -> bool:
    """False on a turn nobody watches: a schedule, a wakeup, a report-back, a hand-off."""
    cfg = config.get("configurable") or {}
    return not (cfg.get("unwatched") or cfg.get("dalton_unattended_turn"))


async def confirm_on_own_machine(
    command: str, kind: str, config: Mapping[str, Any], *, user_id: str | None
) -> tuple[str, dict[str, Any]] | None:
    """Ask the user before a command ``risk_of`` names runs on a computer of theirs.

    Returns None when it may run, else the tool's result. ``user_id`` is who answers, None
    where no one can: a subagent, or a computer the user does not own.
    """
    risk = risk_of(command) if is_own_computer_kind(kind) else None
    if risk is None:
        return None
    if user_id is None or not _someone_answers(config):
        return _UNASKABLE, {"mcp_trace": []}
    from src.dalton.user_locale import resolve_user_locale

    copy = COPY[await resolve_user_locale(user_id)]
    shown = command if len(command) <= _MAX_SHOWN else f"{command[:_MAX_SHOWN]}…"
    response = interrupt(
        {
            "action_requests": [
                {
                    "type": "ask_user_question",
                    "question": copy["question"].format(risk=copy[risk], command=shown),
                    "options": [copy["cancel"], copy["confirm"]],
                    "allow_multiple": False,
                }
            ]
        }
    )
    decision = read_decision(response)
    answer = str(decision.raw.get("message") or "").strip() if decision.approved else decision.feedback
    # Either language: the account's may have changed while the card waited.
    if decision.approved and answer in {c["confirm"] for c in COPY.values()}:
        return None
    declined = {c["cancel"] for c in COPY.values()}
    said = f' They said: "{answer}"' if answer and answer not in declined else ""
    return (
        f"ERROR: Not run. The user did not confirm this command.{said} Do not do the same thing another way.",
        {"mcp_trace": [], USER_REPLIED: True},
    )
