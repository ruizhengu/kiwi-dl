"""`megapull update`, `megapull remove` and `megapull completion`: megapull managing itself.

megapull is installed as a tool by uv or pipx (see install.sh), or by Homebrew
from the ruizhengu/tap. Each leaves a marker in the tool's own environment -
`uv-receipt.toml`, `pipx_metadata.json`, or Homebrew's `INSTALL_RECEIPT.json`
at the keg root - and pip records where the package came from in
`direct_url.json`, so the same tool can update or remove it from the same
source. Anything else (a plain pip install, a source checkout) gets told what
to run instead of having its environment changed under it.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path

import click
from rich.text import Text

from .. import __url__
from ..config import config_dir, data_dir, log_dir
from ..ui import report
from ..ui.prompts import confirm, print_error, print_info, print_skip, print_success
from ..ui.theme import SYMBOL, make_console

DIST = "megapull"
REPO = __url__
DEFAULT_SOURCE = f"git+{REPO}@main"

_console = make_console()


@dataclass(frozen=True)
class Install:
    """How this copy of megapull was installed."""

    manager: str  # "uv" | "pipx" | "brew" | "editable" | "pip"
    source: str  # what to reinstall from: a git URL@ref or a local directory
    prefix: Path


def _direct_url() -> dict:
    try:
        text = metadata.distribution(DIST).read_text("direct_url.json")
    except metadata.PackageNotFoundError:
        return {}
    try:
        return json.loads(text) if text else {}
    except ValueError:
        return {}


def _source_from(direct: dict) -> str:
    """`git+URL@ref` for a git install, the directory for a local one."""
    url = str(direct.get("url", ""))
    vcs = direct.get("vcs_info") or {}
    if vcs.get("vcs") == "git" and url:
        ref = vcs.get("requested_revision") or "main"
        return f"git+{url}@{ref}"
    if url.startswith("file://"):
        return url[len("file://") :]
    return DEFAULT_SOURCE


def _brew_receipt_present(prefix: Path) -> bool:
    """Homebrew writes `INSTALL_RECEIPT.json` at the keg root. A Python
    formula's venv lives in `libexec` inside the keg, one level below it, so
    both spellings are checked."""
    return any((at / "INSTALL_RECEIPT.json").is_file() for at in (prefix, prefix.parent))


def detect_install(prefix: Path | None = None, direct: dict | None = None) -> Install:
    prefix = Path(sys.prefix) if prefix is None else prefix
    direct = _direct_url() if direct is None else direct
    source = _source_from(direct)
    if (prefix / "uv-receipt.toml").is_file():
        return Install("uv", source, prefix)
    if (prefix / "pipx_metadata.json").is_file():
        return Install("pipx", source, prefix)
    if _brew_receipt_present(prefix):
        return Install("brew", source, prefix)
    if (direct.get("dir_info") or {}).get("editable"):
        return Install("editable", source, prefix)
    return Install("pip", source, prefix)


def update_command(install: Install) -> list[str] | None:
    if install.manager == "uv":
        return ["uv", "tool", "install", "--force", "--reinstall", install.source]
    if install.manager == "pipx":
        return ["pipx", "install", "--force", install.source]
    return None


def remove_command(install: Install) -> list[str] | None:
    if install.manager == "uv":
        return ["uv", "tool", "uninstall", DIST]
    if install.manager == "pipx":
        return ["pipx", "uninstall", DIST]
    return None


def _manual_hint(install: Install, action: str) -> str:
    if install.manager == "editable":
        where = report.short_path(install.source)
        return f"This is a source checkout ({where}): {action} it with git, e.g. `git pull`."
    if install.manager == "brew":
        # Homebrew owns the keg, so megapull never touches its own install.
        if action == "update":
            return "Installed with Homebrew: run `brew upgrade megapull`."
        return "Installed with Homebrew: run `brew uninstall megapull`."
    if action == "update":
        return f"Installed with pip: run `python -m pip install --upgrade '{install.source}'`."
    return "Installed with pip: run `python -m pip uninstall megapull`."


def _run(command: list[str]) -> int:
    print_info(" ".join(command))
    try:
        return subprocess.call(command)
    except FileNotFoundError:
        print_error(f"`{command[0]}` is not on PATH; it is what installed megapull.")
        return 1


def _go_ahead(question: str, yes: bool) -> bool:
    """Ask, unless --yes; refuse rather than hang when nobody can answer."""
    if yes:
        return True
    if not sys.stdin.isatty():
        print_error("Nothing to confirm with (no terminal); pass --yes to go ahead.")
        click.get_current_context().exit(1)
    if confirm(question, default=False):
        return True
    print_skip("Cancelled; nothing was changed.")
    return False


# ---------------------------------------------------------------------------
# update
# ---------------------------------------------------------------------------


@click.command("update", short_help="Update megapull to the latest version.")
@click.option("--dry-run", is_flag=True, help="Show what would run, change nothing.")
def update_cmd(dry_run: bool) -> None:
    """Reinstall megapull from where it came from, with the tool that installed it."""
    install = detect_install()
    command = update_command(install)
    report.header(_console, "Update")
    if command is None:
        print_info(_manual_hint(install, "update"))
        return
    if dry_run:
        print_skip(f"Dry run; would run: {' '.join(command)}")
        return
    status = _run(command)
    if status:
        click.get_current_context().exit(status)
    print_success("megapull is up to date.")


# ---------------------------------------------------------------------------
# remove
# ---------------------------------------------------------------------------


def purge_targets() -> list[Path]:
    """The config, data and log directories this install uses, if they exist.

    Only directories that are megapull's own: a `megapull` platform directory,
    or the Config/Data/Logs folders inside a MEGAPULL_HOME. Never the home
    directory itself, never a parent of it, never `/` - whatever the
    environment says.
    """
    home = Path.home().resolve()
    found: list[Path] = []
    for path in (config_dir(), data_dir(), log_dir()):
        path = path.expanduser().resolve()
        if path in found or not path.is_dir():
            continue
        if path == home or path in home.parents or path == Path(path.anchor):
            continue
        if "megapull" not in path.parts and not os.environ.get("MEGAPULL_HOME"):
            continue
        found.append(path)
    return found


@click.command("remove", short_help="Uninstall megapull.")
@click.option("--purge", is_flag=True, help="Also delete settings, proxies and logs.")
@click.option("--dry-run", is_flag=True, help="Show what would be removed, change nothing.")
@click.option("-y", "--yes", is_flag=True, help="Do not ask for confirmation.")
def remove_cmd(purge: bool, dry_run: bool, yes: bool) -> None:
    """Uninstall megapull. Downloaded files are never touched."""
    install = detect_install()
    command = remove_command(install)
    targets = purge_targets() if purge else []
    report.header(_console, "Remove")
    _console.print(Text(f"{SYMBOL['group']} This will remove", style="megapull.title"))
    if command is not None:
        where = report.short_path(install.prefix)
        _console.print(Text(f"  megapull ({install.manager} tool at {where})"))
    for target in targets:
        _console.print(Text(f"  {report.short_path(target)}"))
    if not purge:
        _console.print(
            Text("  (settings and logs stay; add --purge to delete them)", "megapull.muted")
        )
    _console.print()
    if command is None and not targets:
        print_info(_manual_hint(install, "remove"))
        return
    if dry_run:
        print_skip("Dry run; nothing was removed.")
        return
    if not _go_ahead("Remove megapull?", yes):
        return
    if targets:
        # The process's own log handler holds the log file open; on Windows
        # that would keep the Logs folder undeletable, so the handlers are
        # closed before anything is removed. Nothing logs to a file again.
        logging.shutdown()
    # Data first: once the tool's environment is gone there is no code left
    # to delete it with.
    for target in targets:
        shutil.rmtree(target, ignore_errors=True)
        print_success(f"Deleted {report.short_path(target)}")
    if command is None:
        print_info(_manual_hint(install, "remove"))
        return
    status = _run(command)
    if status:
        if sys.platform == "win32":
            # Windows refuses to delete a running program's directory, so the
            # tool cannot remove its own uv/pipx environment from inside it.
            print_info(
                "Windows cannot delete the program while it runs: close this "
                f"terminal, then run `{' '.join(command)}` to finish."
            )
        click.get_current_context().exit(status)
    print_success("megapull is removed. Thanks for using it.")


# ---------------------------------------------------------------------------
# completion
# ---------------------------------------------------------------------------

_SETUP = {
    "zsh": 'eval "$(megapull completion zsh)"   # in ~/.zshrc',
    "bash": 'eval "$(megapull completion bash)"  # in ~/.bashrc',
    "fish": "megapull completion fish | source   # in ~/.config/fish/config.fish",
}


@click.command("completion", short_help="Print the shell completion script.")
@click.argument("shell", required=False, type=click.Choice(sorted(_SETUP)))
@click.pass_context
def completion_cmd(ctx: click.Context, shell: str | None) -> None:
    """Print the completion script for SHELL (default: your login shell)."""
    from click.shell_completion import get_completion_class

    # A login-shell default only makes sense where SHELL exists; a Windows
    # console has none, so there the user must pass a supported shell.
    default = "" if sys.platform == "win32" else "zsh"
    shell = shell or (os.environ.get("SHELL") and Path(os.environ["SHELL"]).name) or default
    if not shell:
        print_error(
            "Completions support zsh, bash and fish; pass one, e.g. `megapull completion zsh`."
        )
        ctx.exit(2)
    completion_class = get_completion_class(shell)
    if completion_class is None or shell not in _SETUP:
        print_error(f"No completion for {shell!r}; choose one of: {', '.join(sorted(_SETUP))}.")
        ctx.exit(2)
    root = ctx.find_root().command
    script = completion_class(root, {}, "megapull", "_MEGAPULL_COMPLETE").source()
    click.echo(script)
    if sys.stdout.isatty():
        click.echo(f"# To enable it: {_SETUP[shell]}", err=True)
