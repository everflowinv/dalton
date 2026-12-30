"""What a member's own computer calls this deployment: the folder workspaces go in, and messages.

Kept free of other ``src.dalton`` imports so ``harness`` modules can read it while they load.
"""

from __future__ import annotations

from src.config.product import NAME, get_product


def is_renamed_product() -> bool:
    return get_product().name != NAME


def own_computer_folder() -> str:
    """The folder new computers keep their workspaces in; upstream's own product keeps ``langalpha``."""
    return "dalton" if is_renamed_product() else "langalpha"


def windows_workspaces_folder(root_dir: str | None) -> str:
    """Where the Start menu's shortcut opens, below the environment's home: a
    computer that reconnects keeps the folder it was added with."""
    home = "/home/agent/"
    if root_dir and root_dir.startswith(home):
        return root_dir.removeprefix(home).replace("/", "\\")
    return own_computer_folder()


def command_line_name() -> str:
    """What messages call the agent's command line; upstream's own product names its command."""
    return get_product().name if is_renamed_product() else "langalpha"


#: Puts a Node the owner installed on PATH where a remote login's PATH leaves it out, as on a Mac
#: with Homebrew or nvm. The last place that has one wins; shell builtins only, since it runs
#: before every command.
FIND_NODE_SH = (
    "command -v node >/dev/null 2>&1 || {\n"
    "  __la_d=; for __la_n in \"$HOME\"/.nvm/versions/node/*/bin \"$HOME/.volta/bin\" "
    "/usr/local/bin /opt/homebrew/bin; do\n"
    "    [ ! -x \"$__la_n/node\" ] || __la_d=$__la_n\n"
    "  done\n"
    "  [ -z \"$__la_d\" ] || export PATH=\"$PATH:$__la_d\"\n"
    "  unset __la_d __la_n\n"
    "}\n"
)
