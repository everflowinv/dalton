"""Formatting a disk or deleting a whole home on a user's own machine waits for their answer."""

import time
from types import SimpleNamespace
from typing import Any, TypedDict
from unittest.mock import AsyncMock, create_autospec

import pytest
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command

from harness.agent.backends.sandbox import SandboxBackend
from harness.agent.claude_code.agent import waits_for_user
from harness.agent.tools.bash import create_execute_bash_tool
from harness.agent.tools.code_execution import create_execute_code_tool
from harness.agent.tools.command_handoff import HandOff
from src.dalton import user_locale
from src.dalton.own_computer_commands import risk_of
from tests.unit.harness.agent.job_fakes import outcome, tool_call

ERASE = "diskutil eraseDisk APFS Empty disk4"


@pytest.mark.parametrize(
    "command",
    [
        ERASE,
        'subprocess.run(["diskutil", "eraseDisk", "APFS"])',
        "diskutil apfs deleteContainer disk3",
        "sudo mkfs.ext4 /dev/sdb1",
        "dd if=a.iso of=/dev/rdisk4 bs=1m",
        "cat x > /dev/sda",
        "parted /dev/sda print mklabel gpt",
        "sudo sgdisk -d 1 /dev/sdb",
        r'bash -c "rm -rf \"$HOME\""',
        "cat a.iso | sudo tee /dev/sdb",
        'open("/dev/sdb", "wb").write(data)',
        "cp a.iso /dev/sdb",
        "powershell.exe Format-Volume -DriveLetter D",
        "rm -rf /",
        "sudo rm -rf ~",
        'cd /tmp && rm -r -f "$HOME"/',
        "rm -rf /Users/eve/*",
        "rm -rf ~/.",
        'rm -rf "/Users/Jane Doe"',
        'os.system("rm -rf /Users/eve")',
        "bash -c 'cd / && rm -rf ~'",
        'shutil.rmtree(os.environ["HOME"])',
        "rm -rf /mnt/c/Users/eve",
        'subprocess.run(["rm", "-rf", "/Users/eve"])',
        "shutil.rmtree(Path.home())",
        'shutil.rmtree("/Users/eve", ignore_errors=True)',
        'shutil.rmtree(os.path.expanduser("~"))',
    ],
)
def test_commands_that_ask(command: str) -> None:
    assert risk_of(command)


@pytest.mark.parametrize(
    "command",
    [
        "rm -rf ~/Desktop/old",
        'rm -rf "$HOME"/Downloads',
        "rm -rf /Users/eve/a b",
        "rm -rf ./build /tmp/x",
        "ls / ; rm -rf out",
        "cp -R ~ /Volumes/Backup",
        "mv ~/Desktop/* ~/Archive/",
        "diskutil list",
        "fdisk -l /dev/sda",
        "parted /dev/sda print",
        "dd if=/dev/zero of=/tmp/x bs=1m",
        "echo a > /dev/null",
        "grep mkfs notes.txt",
        "cp diskpart /tmp/diskpart",
        "cp /dev/disk/by-id/a /tmp/link",
        "rm -rf ./dist  # clean under ~ and /",
        'echo "root -> /dev/sda"',
        "sgdisk -p /dev/sda",
        '# shutil.rmtree(os.environ["HOME"])\nprint("ok")',
        'rm -rf "/Users/Jane Doe/Downloads/old"',
        r"rm -rf /Users/Jane\ Doe/Downloads",
        'shutil.rmtree("/Users/eve/tmp")',
    ],
)
def test_ordinary_commands_do_not_ask(command: str) -> None:
    assert risk_of(command) is None


def test_long_wrapped_strings_are_read_at_once() -> None:
    lines = "\n".join(['        "SELECT a, b "'] * 2000)
    started = time.process_time()
    assert risk_of(f'sql = (\n{lines}\n        f"WHERE id = {{uid}}"\n)') is None
    assert time.process_time() - started < 5


def _tool(name: str, provider: str, *, main: bool = True, attended: bool = True) -> tuple[Any, AsyncMock]:
    backend = create_autospec(SandboxBackend, instance=True, spec_set=False)
    backend.provider = backend.channel = provider
    backend.settled_livefs.return_value = None
    backend.config_folder.return_value = None
    backend.livefs = None
    backend.sandbox = SimpleNamespace(call_filer=None)
    start = backend.start_bash_job if name == "Bash" else backend.start_code_job
    start.side_effect = lambda *a, **k: outcome(output="ran")
    hand_off = (
        HandOff(thread_id="t", user_id="u", workspace_id="w", wakeups=False, background=attended)
        if main
        else None
    )
    if name == "Bash":
        return create_execute_bash_tool(backend, hand_off=hand_off), start
    return create_execute_code_tool(backend, None, hand_off=hand_off), start


_ARG = {"Bash": "command", "ExecuteCode": "code"}


class _State(TypedDict, total=False):
    content: str


def _graph(tool: Any, name: str, command: str) -> Any:
    async def run(state: _State, config: RunnableConfig) -> _State:
        message = await tool.ainvoke(tool_call(name, **{_ARG[name]: command}), config)
        return {"content": message.content}

    graph = StateGraph(_State)
    graph.add_node("run", run)
    graph.add_edge(START, "run")
    graph.add_edge("run", END)
    return graph.compile(checkpointer=InMemorySaver())


_CONFIG: Any = {"configurable": {"thread_id": "t"}}


@pytest.fixture(autouse=True)
def account_locale(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    locale = create_autospec(user_locale.resolve_user_locale, return_value="zh-CN")
    monkeypatch.setattr(user_locale, "resolve_user_locale", locale)
    return locale


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["Bash", "ExecuteCode"])
@pytest.mark.parametrize(
    ("decision", "runs"),
    [
        ({"type": "approve", "message": "确认执行"}, True),
        ({"type": "approve", "message": "不执行"}, False),
        ({"type": "approve", "message": "先等等"}, False),
        ({"type": "reject"}, False),
    ],
)
async def test_runs_only_once_the_user_confirms(name: str, decision: dict[str, str], runs: bool) -> None:
    tool, start = _tool(name, "ssh")
    graph = _graph(tool, name, ERASE)

    paused = await graph.ainvoke({}, _CONFIG)
    request = paused["__interrupt__"][0].value["action_requests"][0]
    assert request["type"] == "ask_user_question"
    assert request["options"] == ["不执行", "确认执行"]
    assert ERASE in request["question"]
    assert start.await_count == 0

    done = await graph.ainvoke(Command(resume={"decisions": [decision]}), _CONFIG)
    assert start.await_count == int(runs)
    assert ("ran" in done["content"]) is runs


@pytest.mark.asyncio
async def test_the_card_follows_the_account_language(account_locale: AsyncMock) -> None:
    account_locale.return_value = "en-US"
    tool, start = _tool("Bash", "ssh")
    graph = _graph(tool, "Bash", ERASE)
    paused = await graph.ainvoke({}, _CONFIG)
    request = paused["__interrupt__"][0].value["action_requests"][0]
    assert request["options"] == ["Don't run", "Run it"]
    decision = {"type": "approve", "message": "Run it"}
    await graph.ainvoke(Command(resume={"decisions": [decision]}), _CONFIG)
    assert start.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["Bash", "ExecuteCode"])
@pytest.mark.parametrize(
    ("main", "attended", "turn"),
    [
        (False, True, {}),
        (True, False, {}),
        # What request_prep stamps on a scheduled run, a wakeup, a report-back or a hand-off.
        (True, True, {"unwatched": True}),
        (True, True, {"dalton_unattended_turn": True}),
    ],
)
async def test_refused_where_no_one_can_answer(
    name: str, main: bool, attended: bool, turn: dict[str, bool]
) -> None:
    tool, start = _tool(name, "ssh", main=main, attended=attended)
    config: Any = {"configurable": {"thread_id": "t", **turn}}
    done = await _graph(tool, name, ERASE).ainvoke({}, config)
    assert "needs the user's confirmation" in done["content"]
    assert start.await_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["daytona", "local"])
async def test_a_provided_computer_does_not_ask(kind: str) -> None:
    tool, start = _tool("Bash", kind)
    done = await _graph(tool, "Bash", ERASE).ainvoke({}, _CONFIG)
    assert "ran" in done["content"]
    assert start.await_count == 1


def test_a_claude_code_turn_holds_the_call() -> None:
    waits = waits_for_user(frozenset())
    assert waits("Bash", {"command": ERASE})
    assert waits("ExecuteCode", {"code": "shutil.rmtree(Path.home())"})
    assert not waits("Bash", {"command": "ls"})
    assert not waits("Bash", {"wait_for": "bg-1"})
