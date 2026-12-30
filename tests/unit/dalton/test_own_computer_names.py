"""A renamed product's name, not upstream's, is what a member sees while adding a computer."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from src.config.product import Product
from src.dalton import own_computer_names
from src.harness.core.sandbox.providers import ssh
from src.harness.core.sandbox.providers._ssh_shell import env_file
from tests.unit.server.services.test_ssh_pairing_windows import _script, release  # noqa: F401


def _named(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    monkeypatch.setattr(own_computer_names, "get_product", lambda: Product(name=name))


@pytest.mark.parametrize(("product", "folder"), [("LangAlpha", "langalpha"), ("Everflow", "dalton"), ("My Desk", "dalton")])
def test_folder_name(monkeypatch, product, folder):
    _named(monkeypatch, product)
    assert own_computer_names.own_computer_folder() == folder


@pytest.mark.asyncio
@pytest.mark.usefixtures("release")
@pytest.mark.parametrize(
    ("root", "opens"),
    [(None, "dalton"), ("/home/agent/langalpha", "langalpha"), ("/home/agent/a/b", "a\\b"), ("/home/me/x", "dalton")],
)
async def test_a_pc_that_reconnects_keeps_its_shortcut(monkeypatch, root, opens):
    """The command makes the Start menu's shortcut again, to the folder the computer already has."""
    from src.server.services.ssh_pairing import windows_helper

    _named(monkeypatch, "Everflow")
    windows_helper.get_computer.return_value = {"kind": "ssh", "provider_config": {}, "root_dir": root}
    script = await _script(monkeypatch, product="Everflow", computer_id="c")
    assert f"$workspaces = '{opens}'" in script
    assert r'\home\agent\$workspaces"' in script  # the shortcut's target


def test_npm_command_is_only_for_upstreams_product(monkeypatch):
    from src.server.services.ssh_pairing import linux_helper

    _named(monkeypatch, "Everflow")
    assert linux_helper.cli_command("code", "https://app.example.com") is None


def test_production_config_shows_only_its_own_name():
    """Runs in a process of its own, with production's config."""
    out = subprocess.run(
        [
            sys.executable, "-W", "ignore", "-c",
            "from src.harness.core.sandbox.providers import ssh\n"
            "print(ssh.default_root_dirs('/Users/me')[0], ssh._probe_script().startswith('root_name=dalton\\n'), ssh._node_problem(''))",
        ],
        env={"APP_ENV": "dalton", "PATH": "/usr/bin:/bin"}, capture_output=True, text=True, timeout=60, check=True,
    ).stdout
    assert "/Users/me/dalton True" in out
    assert "Everflow command line" in out
    assert "langalpha" not in out.lower()


def _machine_node(script: str, home) -> str:
    """The script as this machine runs it, with the places every login shares left out."""
    shared = "/usr/local/bin /opt/homebrew/bin"
    assert shared in script
    return subprocess.run(
        ["/bin/bash", "-c", script.replace(shared, "/none")],
        env={"HOME": str(home), "PATH": "/usr/bin:/bin"}, capture_output=True, text=True, timeout=30,
    ).stdout


@pytest.mark.skipif(any(Path(d, "node").exists() for d in ("/usr/bin", "/bin")), reason="Node is on the short PATH")
@pytest.mark.parametrize("place", [".nvm/versions/node/v22.1.0/bin", ".volta/bin", None])
def test_a_node_the_remote_login_leaves_out_is_found(tmp_path, place):
    """A login over SSH has a short PATH; both the check and every command look where its owner installs Node."""
    if place:
        node = tmp_path / place / "node"
        node.parent.mkdir(parents=True)
        node.write_text("#!/bin/sh\necho v22.1.0\n")
        node.chmod(0o755)
    found = "v22.1.0" if place else ""
    assert f"node={found}\n" in _machine_node(ssh._probe_script(), tmp_path)
    env = env_file({}, str(tmp_path), "/root", "c1") + 'echo "node=$(node -v 2>/dev/null)"'
    assert f"node={found}\n" in _machine_node(env, tmp_path)


@pytest.mark.parametrize(
    ("root", "own"), [("/home/workspace", False), ("/home/daytona", False), ("/Users/me/Everflow", True)]
)
def test_only_the_users_own_computer_is_told_to_copy_files_in(root, own):
    """The file tools stop at the workspaces. The main agent passes the deployment's root beside the live layout."""
    from src.harness.agent.prompts.formatter import workspace_path_vars
    from src.harness.agent.prompts.loader import get_loader
    from src.harness.core.paths import WorkspaceLayout

    values = workspace_path_vars(WorkspaceLayout(root, "ws"), root="/home/workspace")
    assert values["own_computer"] is own
    page = get_loader().env.get_template("components/workspace_paths.md.j2")
    told = page.render(**values, code_enabled=False, bash_enabled=True)
    assert told.count(f"`{root}/`") == (2 if own else 0)
