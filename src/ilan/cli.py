"""CLI entry-point.  Every command is a thin presentation layer over the
:class:`~ilan.client.Client` HTTP client that talks to the background server.
"""

from __future__ import annotations

import contextlib
import io
import os
import re
import select
import shlex
import shutil
import subprocess
import sys
import tempfile
import termios
import threading
import time
import tty
import webbrowser
from copy import copy
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import click
from click.shell_completion import get_completion_class
from rich.cells import cell_len
from rich.console import Console
from rich.live import Live
from rich.markdown import Markdown
from rich.panel import Panel
from rich.table import Table
from rich.text import Text
from rich.tree import Tree

from ilan import config as cfg
from ilan.backends import BACKENDS
from ilan.client import Client
from ilan.models import (
    BURNABLE_PREFIX,
    CANCEL_MESSAGE,
    DEFAULT_ENGINE,
    ENGINE_CLAUDE,
    ENGINE_CODEX,
    ENGINE_NAME_STYLE,
    ENGINE_GEMINI,
    VALID_ENGINES,
    MAX_BOOKMARKS,
    MAX_NOTES_LENGTH,
    MIN_BOOKMARK_PREFIX,
    REASONING_LEVELS,
    REPLY_EVERY_MIN_SECONDS,
    TaskStatus,
    backend_effort,
    display_status,
    format_cost_usd,
    is_burnable_name,
    max_model_for,
    parse_task_number,
    tag_for_max_model,
)
from ilan.server_state import read_server_info
from ilan.store import Store
from ilan.task_display import (
    MAX_TAG_STYLE,
    NAME_TO_STATUS,
    NOTES_STYLE,
    ONE_LINER_STYLE,
    PROSE_MAX_WIDTH,
    REPLY_EVERY_STYLE,
    REASONING_COLUMN_WIDTH,
    REASONING_STYLES,
    _alias_style,
    _build_concise_task_line,
    _build_name_cell,
    _build_name_label,
    _build_reasoning_cell,
    _build_status_cell,
    _format_alias,
    _name_style,
)
from ilan.time_format import (
    _format_compact_duration,
    _format_date_minute,
    _format_ts,
)

console = Console()

_SHELL_RC: dict[str, str] = {"bash": "~/.bashrc", "zsh": "~/.zshrc"}


# ── helpers ──────────────────────────────────────────────────────────

def _client() -> Client:
    """Return a Client connected to the server (auto-starting if needed)."""
    c = Client()
    try:
        c.ensure_server()
    except RuntimeError as exc:
        console.print(f"[red]{exc}[/red]")
        raise SystemExit(1)
    if c.version_mismatch:
        console.print(f"[yellow]Warning: ilan commit mismatch ({c.version_mismatch})[/yellow]")
    return c


def _check_error(resp: dict) -> bool:
    """Print error if present and return True, else False."""
    if "error" in resp:
        console.print(f"[yellow]{resp['error']}[/yellow]")
        return True
    return False


_DURATION_RE = re.compile(r"^(\d+)\s*([hd])$", re.IGNORECASE)

# Matches ``@<digits>`` references used to quote assistant lines in replies
# when line-number mode is on.  The negative lookbehind prevents chewing
# things like email addresses (``user@123.com``).
_AT_REF_RE = re.compile(r"(?<![A-Za-z0-9_])@(\d+)")


def _line_number_enabled() -> bool:
    return cfg.parse_bool(cfg.load().get("line-number", False))


# `-m/--md` forces the Markdown rendering of a tail on and `--no-md` forces it
# off, for that one view; left out, the ``markdown`` config key decides.
_TAIL_MARKDOWN_HELP = (
    "Render assistant messages as Markdown (-m/--md) or as plain text "
    "(--no-md) for this invocation, overriding the ``markdown`` config key."
)
_REPLY_MARKDOWN_HELP = (
    "When no message is given, show the tail with assistant messages rendered "
    "as Markdown (-m/--md) or as plain text (--no-md), overriding the "
    "``markdown`` config key for this invocation. Refused when a message is "
    "sent, since there is no tail then."
)


def _markdown_enabled() -> bool:
    return cfg.parse_bool(cfg.load().get("markdown", False))


def _one_liner_enabled() -> bool:
    return cfg.parse_bool(cfg.load().get("one-line-summary", True))


def _render_markdown_visual_lines(content: str, width: int | None = None) -> list[str]:
    """Render ``content`` as Markdown and return the rendered visual lines.

    Each line carries the ANSI escape codes Rich produced, so callers can
    feed the result through :meth:`rich.text.Text.from_ansi` to re-apply the
    styling on top of an extra prefix (e.g. a ``[N]`` line number).

    ``width`` overrides the rendering width — useful when the caller plans
    to embed the result inside a Rich Panel and needs the visual lines to
    fit within the panel's inner width.
    """
    buf = io.StringIO()
    target_width = width if width is not None else (console.width or 80)
    tmp = Console(
        file=buf,
        force_terminal=True,
        color_system="truecolor",
        width=target_width,
    )
    tmp.print(Markdown(content))
    lines = buf.getvalue().rstrip("\n").splitlines()
    # Rich adds vertical padding above/below block elements like tables, which
    # would inflate the [N] counter with invisible rows. Drop leading/trailing
    # whitespace-only lines while preserving any internal blank rows the user
    # actually wrote.
    def _is_blank(s: str) -> bool:
        return Text.from_ansi(s).plain.strip() == ""
    while lines and _is_blank(lines[0]):
        lines.pop(0)
    while lines and _is_blank(lines[-1]):
        lines.pop()
    return lines


def _join_blocks(before: str, after: str) -> str:
    """Glue two chunks of a reply together across a blank line.

    Only the whitespace at the seam is rewritten; each side keeps the layout
    it already had. An empty side means there is no seam, so the other side
    comes back on its own rather than with a stray blank line attached.
    """
    before, after = before.rstrip(), after.lstrip()
    if not before or not after:
        return before or after
    return f"{before}\n\n{after}"


def _blockquote(line: str) -> str:
    """Render one cached tail line as a Markdown blockquote."""
    return f"> {line}".rstrip()


def _expand_at_refs(message: str, lines: list[str]) -> str:
    """Replace ``@N`` tokens with the Nth cached assistant line, blockquoted.

    Each quoted line becomes a Markdown ``> `` blockquote on a line of its
    own, with a blank line between it and whatever surrounds it — the same
    shape the web composer's "ask about this" button produces. Quoting mid
    sentence therefore splits the sentence around the quote.

    Out-of-range references are left untouched so the user can spot a typo,
    and a message where nothing was substituted comes back byte for byte
    rather than reflowed.
    """
    if not lines:
        return message

    out, pos, expanded = "", 0, False
    for m in _AT_REF_RE.finditer(message):
        idx = int(m.group(1))
        if not 1 <= idx <= len(lines):
            continue
        expanded = True
        # Two joins, not one: the words before the reference are their own
        # block, so they must not be pasted onto the end of a blockquote line
        # that `out` already ends with.
        head = _join_blocks(out, message[pos:m.start()])
        out = _join_blocks(head, _blockquote(lines[idx - 1]))
        pos = m.end()

    if not expanded:
        return message
    return _join_blocks(out, message[pos:])


def _parse_duration(spec: str) -> timedelta:
    """Parse a human duration like ``5h`` or ``3d`` into a timedelta."""
    m = _DURATION_RE.match(spec.strip())
    if not m:
        raise click.BadParameter(
            f"Invalid duration {spec!r}. Use a number followed by 'h' (hours) or 'd' (days), e.g. 5h or 3d."
        )
    value, unit = int(m.group(1)), m.group(2).lower()
    if unit == "h":
        return timedelta(hours=value)
    return timedelta(days=value)


def _task_names(incomplete: str, *, active_only: bool = False) -> list[str]:
    """Task names starting with *incomplete*, for shell completion.

    When connected to a remote server (ILAN_SERVER_URL), queries the server API
    so that the client can discover task names that only exist on the remote host.
    Falls back to reading the local tasks.json when the server is unreachable.
    With *active_only*, DONE and DISCARDED tasks are left out.
    """
    try:
        c = Client()
        if c.is_remote:
            resp = c.list_tasks(show_all=True)
            names = [
                t["name"] for t in resp.get("tasks", [])
                if not (active_only and TaskStatus(t["status"]).is_terminal)
            ]
            return sorted(n for n in names if n.startswith(incomplete))
    except Exception:
        pass

    # Local fallback: read tasks.json directly (avoids starting a server just
    # for tab-completion).
    try:
        tasks = Store(cfg.get_workdir()).load_tasks()
        return sorted(
            n for n, t in tasks.items()
            if n.startswith(incomplete) and not (active_only and t.status.is_terminal)
        )
    except Exception:
        return []


def _complete_task_names(ctx: click.Context, param: click.Parameter, incomplete: str) -> list[str]:
    """Shell completion for any task name."""
    return _task_names(incomplete)


def _complete_active_task_names(ctx: click.Context, param: click.Parameter, incomplete: str) -> list[str]:
    """Shell completion for tasks that are not DONE or DISCARDED."""
    return _task_names(incomplete, active_only=True)


def _complete_config_keys(ctx: click.Context, param: click.Parameter, incomplete: str) -> list[str]:
    return sorted(k for k in cfg.VALID_KEYS if k.startswith(incomplete))


def _install_completion(ctx: click.Context, _param: click.Parameter, shell: str | None) -> None:
    """Eager callback: generate and install the Click tab-completion script."""
    if shell is None:
        return

    cls = get_completion_class(shell)
    if cls is None:
        console.print(f"[red]Unsupported shell: {shell}[/red]")
        ctx.exit(1)

    comp = cls(cli=main, ctx_args={}, prog_name="ilan", complete_var="_ILAN_COMPLETE")
    script = comp.source()

    if shell == "fish":
        script_path = Path("~/.config/fish/completions/ilan.fish").expanduser()
        script_path.parent.mkdir(parents=True, exist_ok=True)
        script_path.write_text(script)
        console.print(f"[green]Completion installed:[/green] {script_path}")
    else:
        script_path = Path(f"~/.ilan/completion.{shell}").expanduser()
        script_path.parent.mkdir(parents=True, exist_ok=True)
        script_path.write_text(script)

        rc_path = Path(_SHELL_RC[shell]).expanduser()
        source_line = f". {script_path}"

        if rc_path.exists() and str(script_path) in rc_path.read_text():
            console.print(f"[green]Completion already installed in {rc_path}[/green]")
            ctx.exit(0)

        with open(rc_path, "a") as f:
            f.write(f"\n{source_line}\n")
        console.print("[green]Completion installed. Restart your shell or run:[/green]")
        console.print(f"  {source_line}")

    ctx.exit(0)


# ── root group ───────────────────────────────────────────────────────

@click.group(add_help_option=False)
@click.help_option("-h", "--help")
@click.option(
    "--install-completion",
    type=click.Choice(["bash", "zsh", "fish"]),
    default=None,
    is_eager=True,
    expose_value=False,
    callback=_install_completion,
    help="Install shell tab-completion and exit.",
)
def main() -> None:
    """Ilan CLI — manage a swarm of Claude Code agents."""


# ── server ───────────────────────────────────────────────────────────

@main.group("server")
def server_group() -> None:
    """Manage the ilan background server."""


@server_group.command("stop")
def server_stop() -> None:
    """Stop the background server."""
    c = Client()
    if c.is_remote:
        try:
            c.stop_server()
            console.print(f"[green]Remote server stopped.[/green]  ({c._base_url})")
        except Exception:
            console.print(f"[yellow]Remote server did not respond.[/yellow]  ({c._base_url})")
        return
    info = read_server_info()
    if info is None:
        console.print("[dim]Server is not running.[/dim]")
        return
    try:
        Client(port=info["port"]).stop_server()
        console.print("[green]Server stopped.[/green]")
    except Exception:
        console.print("[yellow]Server did not respond. It may already be stopped.[/yellow]")


@server_group.command("restart")
def server_restart() -> None:
    """Restart the background server (picks up code changes)."""
    c = Client()
    if c.is_remote:
        console.print("[yellow]Cannot restart a remote server from this machine.[/yellow]")
        raise SystemExit(1)
    info = read_server_info()
    if info is not None:
        with contextlib.suppress(Exception):
            Client(port=info["port"]).stop_server()
        time.sleep(0.3)
    try:
        c.ensure_server()
        new_info = read_server_info()
        console.print(
            f"[green]Server restarted[/green]  "
            f"(pid={new_info['pid']}, port={new_info['port']})"
        )
    except RuntimeError as exc:
        console.print(f"[red]{exc}[/red]")
        raise SystemExit(1)


@server_group.command("status")
def server_status() -> None:
    """Show whether the background server is running."""
    c = Client()
    if c.is_remote:
        try:
            c.health()
            console.print(f"[green]Remote server is reachable[/green]  ({c._base_url})")
        except Exception:
            console.print(f"[yellow]Remote server is not reachable[/yellow]  ({c._base_url})")
        return
    info = read_server_info()
    if info is None:
        console.print("[dim]Server is not running.[/dim]")
        return
    try:
        Client(port=info["port"]).health()
        console.print(f"[green]Server is running[/green]  (pid={info['pid']}, port={info['port']})")
    except Exception:
        console.print("[yellow]PID file exists but server is not responding.[/yellow]")


# ── ping ─────────────────────────────────────────────────────────────


@main.command("ping")
@click.option(
    "-c",
    "--count",
    type=click.IntRange(min=1),
    default=3,
    show_default=True,
    help="Number of pings to send.",
)
def ping(count: int) -> None:
    """Measure round-trip time to the ilan server.

    For a remote server (``ILAN_SERVER_URL`` set), sends ``count`` health
    requests and prints the average round-trip time in milliseconds. For
    a local server, just notes that no network ping is needed.
    """
    c = Client()
    if not c.is_remote:
        console.print("[dim]Server is local — no network ping needed.[/dim]")
        return

    samples_ms: list[float] = []
    for _ in range(count):
        start = time.perf_counter()
        try:
            c.health()
        except Exception:
            continue
        samples_ms.append((time.perf_counter() - start) * 1000)

    if not samples_ms:
        console.print(f"[red]All {count} pings to {c._base_url} failed.[/red]")
        raise SystemExit(1)

    avg = round(sum(samples_ms) / len(samples_ms))
    console.print(f"Average of {len(samples_ms)} pings: [green]{avg} ms[/green]")


# ── config ───────────────────────────────────────────────────────────

@main.group("config", invoke_without_command=True)
@click.pass_context
def config_group(ctx: click.Context) -> None:
    """View or modify ilan configuration.

    With no subcommand, show the current configuration (same as config show).
    """
    if ctx.invoked_subcommand is None:
        ctx.invoke(config_show)


def _set_local_config(key: str, value: str) -> object:
    """Write a client-side config key to the local config file and return the coerced value."""
    conf = cfg.load()
    if key in cfg.INT_KEYS:
        conf[key] = int(value)
    elif key in cfg.BOOL_KEYS:
        conf[key] = cfg.parse_bool(value)
    elif key == "time-zone":
        conf[key] = cfg.resolve_time_zone(value)
    else:
        conf[key] = value
    cfg.save(conf)
    return conf[key]


@config_group.command("set")
@click.option(
    "-y",
    "--yes",
    "skip_confirmation",
    is_flag=True,
    help="Skip the configuration scope confirmation.",
)
@click.argument("key", shell_complete=_complete_config_keys)
@click.argument("value")
def config_set(key: str, value: str, skip_confirmation: bool) -> None:
    """Set a configuration value (e.g. ilan config set model-claude claude-sonnet-4-6).

    Time-zone accepts friendly aliases, e.g. ``ilan config set time-zone
    tokyo`` or ``ilan config set time-zone pacific`` (case-insensitive).
    """
    client_side = key in cfg.CLIENT_SIDE_KEYS
    scope = "client-side" if client_side else "server-side"
    target = "this client" if client_side else "the connected ilan server"
    if not skip_confirmation:
        click.confirm(
            f"'{key}' is a {scope} config and will be updated on {target}. Continue?",
            abort=True,
        )

    if client_side:
        coerced = _set_local_config(key, value)
        console.print(f"[green]Set[/green] {key} = {coerced} [dim](client-side)[/dim]")
        return
    resp = _client().set_config(key, value)
    if _check_error(resp):
        raise SystemExit(1)
    console.print(
        f"[green]Set[/green] {resp['key']} = {resp['value']} [dim](server-side)[/dim]"
    )


@config_group.command("show")
def config_show() -> None:
    """Show current configuration.

    Server-managed keys come from the server. Client-side keys come from
    the local config file and are shown in a separate table.

    Secret keys (``api-key-claude``, ``api-key-codex``, …) are masked: only
    the last five characters are shown, preceded by two asterisks.
    """
    resp = _client().get_config()
    if _check_error(resp):
        raise SystemExit(1)

    server_conf = {
        key: value
        for key, value in resp["config"].items()
        if key not in cfg.CLIENT_SIDE_KEYS
    }
    local = cfg.load()
    client_conf = {
        key: local.get(key, cfg.DEFAULTS[key])
        for key in cfg.CLIENT_SIDE_KEYS
    }
    console.print(_config_table("Server-side configuration", server_conf))
    console.print()
    console.print(_config_table("Client-side configuration", client_conf))
    console.print()
    console.print(
        "[dim]The message that ilan tap sends is not listed here. "
        "Edit it with [bold]ilan tap-message[/bold].[/dim]"
    )


def _config_key_engine(key: str) -> str | None:
    """Return the backend engine a config key belongs to, or ``None`` if general."""
    for engine in VALID_ENGINES:
        if key.endswith(f"-{engine}") or key.startswith(f"{engine}-"):
            return engine
    return None


def _config_sort_key(key: str) -> tuple[int, str]:
    """Sort general keys first, then group backend-specific keys by backend."""
    engine = _config_key_engine(key)
    if engine is None:
        return (0, key)
    return (VALID_ENGINES.index(engine) + 1, key)


def _config_table(title: str, conf: dict[str, object]) -> Table:
    """Build a configuration table with secrets masked and backends grouped/colored."""
    table = Table(title=title)
    table.add_column("Key", style="bold")
    table.add_column("Value")
    for k in sorted(conf, key=_config_sort_key):
        value = str(conf[k])
        if k in cfg.SECRET_KEYS:
            value = _mask_secret(value)
        engine = _config_key_engine(k)
        row_style = ENGINE_NAME_STYLE.get(engine) if engine else None
        table.add_row(k, value, style=row_style)
    return table


def _mask_secret(value: str) -> str:
    """Mask a secret value: empty → empty, otherwise ``**`` + last 5 chars."""
    if not value:
        return ""
    return f"**{value[-5:]}"


# ── task group ───────────────────────────────────────────────────────

@main.group("task")
def task_group() -> None:
    """Manage tasks."""


# ── task add ─────────────────────────────────────────────────────────

def _print_burnable_hint(task_name: str) -> None:
    """Warn that *task_name* is burnable, when its name says it is.

    Shared by ``add`` and ``branch``, both of which mint a name when none is
    given: a generated name is easy to skim past, and what it costs to miss —
    ``done`` deleting the task instead of closing it — cannot be undone.
    """
    if not is_burnable_name(task_name):
        return
    console.print(
        f"[dim]Burnable ({BURNABLE_PREFIX}…): [bold]ilan done[/bold] / "
        f"[bold]ilan discard[/bold] will delete it. "
        f"Rename it to keep it.[/dim]"
    )


def _do_add(
    name: str | None, file_path: str | None, description: str | None,
    agent: str | None, max_model: bool = False, level: str | None = None,
) -> None:
    if shutil.which("tmux") is None:
        console.print(
            "[red]tmux is required but not found on PATH.[/red]\n"
            "ilan uses tmux to isolate agent terminal sessions. "
            "Please install tmux and try again."
        )
        raise SystemExit(1)

    if (file_path is None) == (description is None):
        console.print("[red]Exactly one of --file / --description must be provided.[/red]")
        raise SystemExit(1)

    prompt = Path(file_path).read_text() if file_path else description
    if prompt is None:
        raise ValueError("either --file or --description must be provided")

    resp = _client().add_task(name, prompt, agent, max_model=max_model, level=level)
    if _check_error(resp):
        raise SystemExit(1)
    # Without ``-n`` the server mints the name, so report the one it chose.
    task_name = str(resp.get("name") or name or "")
    # Which max model --max landed on depends on the backend, which the server
    # picks when no --claude/--codex was given, so the model it reports back is
    # what names the tag. A server old enough not to report one leaves the
    # plain line, rather than a tag guessed from the wrong end.
    model = resp.get("model")
    if max_model and (tag := tag_for_max_model(model)):
        console.print(
            f"[green]Task [bold]{task_name}[/bold] added on "
            f"[{MAX_TAG_STYLE}]{tag}[/{MAX_TAG_STYLE}] ([cyan]{model}[/cyan]).[/green]"
        )
    else:
        console.print(f"[green]Task [bold]{task_name}[/bold] added.[/green]")
    if level is not None:
        _print_add_level(task_name, level, resp)
    _print_burnable_hint(task_name)


def _print_add_level(name: str, level: str, resp: dict) -> None:
    """Confirm the level ``add --level`` set, or warn that it was not set.

    A server that predates ``add --level`` ignores the field and starts the
    task at the default level; its response then carries no matching level.
    """
    if resp.get("reasoning") != level:
        console.print(
            "[yellow]The server did not set the reasoning level: it predates "
            "add --level. Restart it with ilan server restart, then use "
            f"ilan level {name} {level}.[/yellow]"
        )
        return
    style = REASONING_STYLES.get(level, "")
    console.print(f"[green]Reasoning level: [{style}]{level}[/{style}].[/green]")


def _add_usage_error(
    instruction: str | None, name: str | None, file_path: str | None,
    description: str | None, agent: str | None, max_model: bool,
    editor: bool = False, level: str | None = None,
) -> str | None:
    """Reject mixed instruction sources and flags next to a bare INSTRUCTION.

    ``ilan add "…"`` is the one-argument spelling of ``ilan add -d "…"``: a
    burnable task on the default backend and its default model, and nothing
    else. Rather than guess what a name, a backend or ``--max`` beside it
    should mean, the command refuses the mix and points at the ``-d`` form,
    where every flag combines. Caught here, not on the server: these are
    mistakes about the command line, not about the task.
    """
    if editor and (
        instruction is not None or description is not None or file_path is not None
    ):
        return "-e takes no instruction and cannot be combined with -d or -f."
    if instruction is None:
        return None
    if description is not None:
        return (
            "The instruction was given twice, once bare and once with -d. "
            "Pass it one way or the other."
        )
    if file_path is not None:
        return (
            "-f reads the instruction from FILE, so a bare instruction as "
            "well is one too many. Pass one or the other."
        )
    flags: list[str] = []
    if name is not None:
        flags.append(f"-n {name}")
    if agent is not None:
        flags.append(f"--{agent}")
    if max_model:
        flags.append("--max")
    if level is not None:
        flags.append(f"--level {level}")
    if flags:
        given = " ".join(flags)
        return (
            f'ilan add "…" takes no flags, but got {given}. A bare instruction '
            "always makes a burnable task on the default backend and model; "
            "to choose any of those, pass the instruction with -d instead: "
            f'ilan add -d "…" {given}'
        )
    return None


# `add` and `reply` are the commands with enough flags to need a map of how
# they combine, so each answers `-h` as well as the `--help` every command has.
_DASH_H_HELP_FLAGS = {"help_option_names": ["-h", "--help"]}

# Shared by `ilan task add` and `ilan add`. Click rewraps each paragraph to
# the terminal; the flags themselves are listed under Options.
_ADD_HELP = """\
Add a task and start its agent on it at once.

The prompt can come four ways. -d "…" gives it inline. -f FILE reads it
from a file. -e opens the configured editor with a task reminder; it takes
no argument and cannot combine with -d or -f. Empty or whitespace-only
editor content creates no task. A bare
INSTRUCTION with no flag at all is the quick form: it means -d "…" on the
defaults and takes nothing else, so a name, a backend, --max or --level
typed next to it is refused rather than guessed at. To combine any of those, write the
prompt after -d.

Naming: -n NAME is how every later command refers to the task (three or
more letters, digits, hyphens and underscores, not all digits). Every task
also gets a two-letter alias, shown beside its name in the listings, which
works in place of the name anywhere. Without -n the task gets a generated
burnable name such as xxx-cat-likes-fin: ilan done and ilan discard delete
a burnable task outright instead of parking it in the closed list. The
name is all that decides, so ilan rename turns a burnable task into a
keeper, or a keeper into a burnable one, at any time.

Backend and model: --claude, --codex or --gemini runs this task on that backend;
left out, the default-backend config key decides. --max starts the task on
its backend's max model, FABLE on Claude and ASTRA on Codex, for work worth
that model's price; ilan unmax NAME steps it back down later, and ilan max
NAME steps a plain task up.

Reasoning level: --level low, medium or max starts the task at that
reasoning level instead of the default (low); ilan level NAME LEVEL
changes it later.

Once added, the agent is already working: ilan ls shows the task and its
status, ilan tail NAME reads the agent's reply, ilan reply NAME "…" answers
it, and ilan done NAME closes it.
"""

_ADD_EPILOG = """\
\b
Examples:
  ilan add "Check whether the flaky test still flakes"  a quick burnable task
  ilan add -n fix-bug -d "Fix the crash in auth.py"     a task worth keeping
  ilan add -n refactor -f tasks/refactor.md             a prompt from a file
  ilan add -n fix-bug -e                               write in your editor
  ilan add -e                                         an edited burnable task
  ilan add -d "Port the parser to Rust" --codex         on the Codex backend
  ilan add -n hard-one -d "Prove the lemma" --max       on the max model
  ilan add -d "Try the OAuth2 flow" --max               burnable and maxed
  ilan add -n hard-one -d "Prove it" --level max        at max reasoning
"""


@task_group.command(
    "add", context_settings=_DASH_H_HELP_FLAGS, help=_ADD_HELP,
    epilog=_ADD_EPILOG,
    short_help="Add a new task.",
)
@click.argument("instruction", required=False, default=None)
@click.option("-n", "--name", default=None,
              help="Short name for the task. Omit it to get a generated "
                   f"burnable {BURNABLE_PREFIX}… name.")
@click.option("-f", "--file", "file_path", type=click.Path(exists=True), default=None,
              help="Path to a file containing the task prompt.")
@click.option("-d", "--description", default=None, help="Inline task prompt.")
@click.option("-e", "--editor", is_flag=True,
              help="Write the initial instruction in the configured editor.")
@click.option("--claude", "agent", flag_value="claude", default=None,
              help="Run this task on the Claude backend (the default).")
@click.option("--gemini", "agent", flag_value=ENGINE_GEMINI, help="Run on Antigravity.")
@click.option("--codex", "agent", flag_value="codex",
              help="Run this task on the Codex backend.")
@click.option("--max", "max_model", is_flag=True, default=False,
              help="Create the task on its backend's max model.")
@click.option("--level", "level", default=None,
              type=click.Choice(REASONING_LEVELS, case_sensitive=False),
              help="Start the task at this reasoning level instead of the default.")
def task_add(
    instruction: str | None, name: str | None, file_path: str | None,
    description: str | None, agent: str | None, max_model: bool, editor: bool,
    level: str | None,
) -> None:
    """Add a new task and start it; ``_ADD_HELP`` is the user-facing guide."""
    level = level.lower() if level else None
    if err := _add_usage_error(
        instruction, name, file_path, description, agent, max_model, editor, level,
    ):
        # Text, not markup: the echoed name is the user's own bytes.
        console.print(Text(err, style="red"))
        raise SystemExit(1)
    if editor:
        editor_argv = _resolve_editor()
        if editor_argv is None:
            raise SystemExit(1)
        written = _edit_text_in_editor(
            editor_argv, "new-task",
            _editor_reminder("creating task", {"name": name}) if name else
            _editor_reminder("creating a new burnable task"),
            kind="instruction",
            abandoned="no task was created.",
            compose=True,
        )
        if written is None:
            raise SystemExit(1)
        description = _strip_editor_comments(written)
        if not description:
            console.print("[yellow]Empty instruction; no task created.[/yellow]")
            return
    if instruction is not None:
        # Nothing else was given (the check above saw to it), so this is
        # `-d INSTRUCTION` on the defaults: no name, backend, or max model.
        _do_add(None, None, instruction, None, False)
        return
    _do_add(name, file_path, description, agent, max_model, level)


# ── task ls ──────────────────────────────────────────────────────────

_ONE_LINER_NO_API_KEY_WARNING = (
    "[yellow]Note: `one-line-summary` is on but the server has no `api-key-codex` "
    "set, so summaries fall back to the server's local `codex` CLI (`codex "
    "login` session). This needs `codex` installed and logged in on the "
    "server; otherwise no summaries are generated. Set an `api-key-codex` to use the "
    "OpenAI API instead, or run `ilan config set one-line-summary false` to "
    "hide this note.[/yellow]"
)


def _maybe_warn_one_liner_unconfigured(client: Client) -> None:
    """Print a one-time note if one-line-summary is on but server has no api-key-codex."""
    if not _one_liner_enabled():
        return
    try:
        server_cfg = client.get_config().get("config", {})
    except Exception:
        return
    if not str(server_cfg.get("api-key-codex", "")).strip():
        console.print(_ONE_LINER_NO_API_KEY_WARNING)


def _do_ls(show_all: bool, concise: bool = False) -> None:
    client = _client()
    if not show_all and not concise:
        _maybe_warn_one_liner_unconfigured(client)
    resp = client.list_tasks(show_all=show_all)
    rows = resp["tasks"]
    if not rows:
        if concise:
            return
        msg = "[dim]No tasks.[/dim]" if show_all else "[dim]No active tasks. Use -a to see all.[/dim]"
        console.print(msg)
        return

    if concise:
        for row in rows:
            console.print(_build_concise_task_line(row), soft_wrap=True)
        return

    # `-a` lists include DONE/DISCARDED tasks, so the table gets long; the
    # one-liner column would make it even noisier.
    show_one_liner = _one_liner_enabled() and not show_all
    table = Table(show_lines=True)
    table.add_column("(Alias) Name", style="bold", max_width=PROSE_MAX_WIDTH)
    table.add_column("Status", max_width=PROSE_MAX_WIDTH)
    table.add_column("Reasoning", width=REASONING_COLUMN_WIDTH)
    for row in rows:
        table.add_row(
            _build_name_cell(row),
            _build_status_cell(row, show_one_liner=show_one_liner),
            _build_reasoning_cell(row),
        )
    console.print(table)


@task_group.command("ls")
@click.argument("name", required=False, default=None, shell_complete=_complete_task_names)
@click.option("-a", "--all", "show_all", is_flag=True, help="Include DONE and DISCARDED tasks.")
@click.option("-c", "--concise", is_flag=True,
              help="Show pin, alias, task name, unread marker, and status.")
@click.option("-n", "--num", "num", type=int, default=None,
              help="With a task name, show the final N assistant messages.")
@click.option("--line-number/--no-line-number", "line_number", default=None,
              help="When a task name is given, override the ``line-number`` "
                   "config for this invocation.")
def task_ls(
    name: str | None, show_all: bool, concise: bool, num: int | None,
    line_number: bool | None,
) -> None:
    """List tasks, or tail a specific task."""
    if name is not None:
        _do_tail(name, n=num, line_number=line_number)
    else:
        if line_number is not None:
            console.print(
                "[red]--line-number/--no-line-number requires a task name.[/red]"
            )
            raise SystemExit(1)
        _do_ls(show_all, concise=concise)


# ── search ───────────────────────────────────────────────────────────

def _do_search(pattern: str) -> None:
    client = _client()
    rows = client.list_tasks(show_all=True)["tasks"]
    needle = pattern.lower()
    matches = [
        line
        for line in (_build_concise_task_line(row) for row in rows)
        if needle in line.plain.lower()
    ]
    if not matches:
        # Text (not markup) so a pattern containing square brackets is echoed
        # literally instead of being parsed as a Rich style tag.
        console.print(Text(f"No task matching '{pattern}'.", style="dim"))
        return
    for line in matches:
        console.print(line, soft_wrap=True)


@main.command("search")
@click.argument("pattern", shell_complete=_complete_task_names)
def search(pattern: str) -> None:
    """Print the 'ilan ls -a -c' lines that contain PATTERN.

    PATTERN is matched case-insensitively as a plain substring (not a regex)
    against the whole concise line, so it also matches on an alias or a status.
    DONE and DISCARDED tasks are always searched.
    """
    _do_search(pattern)


# ── latest ───────────────────────────────────────────────────────────

# How many closed tasks `ilan latest` shows when no `-n` is given. Ten is
# about as far back as "what did I just finish?" reaches: past that you are
# not remembering the work, you are looking it up, which is what `ilan ls -a`
# and `ilan search` are for.
LATEST_COUNT_DEFAULT = 10


def _latest_done_rows(rows: list[dict], num: int) -> list[dict]:
    """Return the *num* most recently closed DONE rows, newest first.

    ``status_changed_at`` is the stamp to sort on: for a DONE task it is the
    moment it was marked done, since nothing rewrites it while the task sits
    closed and the one thing that would — ``undone`` — takes the task out of
    this listing. The stamps are compared as strings, as the server's own
    listing order compares ``activated_at``: every one is written by
    ``Task.set_status`` as a UTC ISO timestamp, so lexical order is time
    order. A row carrying no stamp sorts last rather than being dropped.

    DISCARDED rows are left out. The two closed states are reached by
    different commands and mean different things — this view answers for
    ``done``, and a number read off it is one ``undone`` will accept.
    """
    done = [row for row in rows if TaskStatus(row["status"]) is TaskStatus.DONE]
    done.sort(key=lambda row: row.get("status_changed_at") or "", reverse=True)
    return done[:num]


# The note rides in a `[Notes: …]` bracket rather than after a bare separator:
# the label says what the text is on a line whose other two fields are a number
# and a name, and it holds where the colours are gone (`NO_COLOR`, a plain-text
# paste), which a colour alone would not. `Notes` is the word `ilan info`
# labels the same field with. Square brackets rather than round ones because a
# note is prose and prose contains round brackets of its own, which would have
# the reader matching the wrong pair.
LATEST_NOTES_OPEN = " [Notes: "
LATEST_NOTES_CLOSE = "]"
# Dim, like every other piece of chrome the listings print around a value.
LATEST_NOTES_LABEL_STYLE = "dim"


def _build_latest_line(row: dict, width: int | None = None) -> Text:
    """Build one `ilan latest` line: ``12 task-name [Notes: the note]``.

    The number and name come from the listings' own label builder, so a row
    here reads exactly as the same task does in `ilan ls -a -c`, minus two
    things it has nothing to say with: the status, which every row in this
    view shares, and the alias, which a closed task has already given up.

    The note follows inside the brackets, in the listings' note style. It is
    the one part of the line that can run long, so *width*, when given, is
    what it has to fit: this view is one line per task, and a note at the
    256-character limit would otherwise wrap into three. Whitespace inside
    the note is collapsed first, since a note may legitimately contain
    newlines and a line break would split the row just as surely.

    What is cut is the note rather than the line, with room kept for the
    label and the closing bracket, so a cut line still reads
    ``[Notes: the beginning…]`` rather than trailing off after a bracket
    nothing closes. A window with no room left for the note at all drops the
    brackets instead of printing an empty pair. The note is never the only
    copy — `ilan info NAME` prints it whole.
    """
    line = _build_name_label(row)
    if note := " ".join((row.get("notes") or "").split()):
        room = None if width is None else (
            width
            - line.cell_len
            - cell_len(LATEST_NOTES_OPEN)
            - cell_len(LATEST_NOTES_CLOSE)
        )
        if room is None or room > 0:
            text = Text(note, style=NOTES_STYLE)
            if room is not None:
                text.truncate(room, overflow="ellipsis")
            line.append(LATEST_NOTES_OPEN, style=LATEST_NOTES_LABEL_STYLE)
            line.append_text(text)
            line.append(LATEST_NOTES_CLOSE, style=LATEST_NOTES_LABEL_STYLE)
    if width is not None:
        # Backstop for a name that fills the window on its own, which no
        # amount of cutting the note can help with.
        line.truncate(width, overflow="ellipsis")
    return line


def _do_latest(num: int) -> None:
    client = _client()
    rows = client.list_tasks(show_all=True)["tasks"]
    latest_rows = _latest_done_rows(rows, num)
    if not latest_rows:
        console.print("[dim]No tasks marked done yet.[/dim]")
        return
    # Cut to the window only when there is a window: piped into `grep` or a
    # file there is no width to respect, and a note cut at someone else's
    # default would be cut out of the only copy the pipe ever sees.
    width = console.width if console.is_terminal else None
    for row in latest_rows:
        console.print(_build_latest_line(row, width), soft_wrap=True)


@main.command("latest")
@click.option(
    "-n",
    "--num",
    "num",
    type=click.IntRange(min=1),
    default=LATEST_COUNT_DEFAULT,
    show_default=True,
    help="How many tasks to show.",
)
def latest(num: int) -> None:
    """List the tasks most recently marked DONE, newest first.

    One line per task, in the shape 'ilan ls -c' prints: the task's number,
    its name, and then the note you wrote with 'ilan notes', as
    '284 some-task [Notes: …]'. The number is the handle 'ilan undone'
    takes, so a task you closed too early is reopened with 'ilan undone 12'.

    A note too long for the window is cut with an ellipsis so that a task is
    always one line; 'ilan info NAME' prints it in full.

    DISCARDED tasks are not listed, and a burnable 'xxx-' task never appears
    at all, since 'ilan done' deletes it instead of closing it.
    """
    _do_latest(num)


# ── branch tree ──────────────────────────────────────────────────────
#
# Built and drawn for the `Branch tree` section of `ilan info`. There is
# no command of its own: a tree read on its own always led to the same
# next question, which is what the rest of that view answers.

TOMBSTONE_STYLE = "dim strike"
FOCUS_STYLE = "bold cyan"


@dataclass
class _TreeNode:
    """A node of a branch tree: a live task, or a tombstone for a deleted one."""

    name: str
    row: dict | None
    children: list[_TreeNode] = field(default_factory=list)


def _build_branch_forest(rows: list[dict]) -> list[_TreeNode]:
    """Build the branch forest over *rows*, returning its roots.

    Every task deleted from the middle of a branch leaves its name behind in
    each surviving child's ``deleted_ancestors``, so it is re-inserted here as
    a tombstone node between the child and the grandparent it was re-parented
    onto.  Children that lost the *same* ancestors share one tombstone: a
    tombstone is keyed by the chain of names leading to it, so two siblings
    orphaned by one delete stay siblings under a single marker.

    *rows* must be in activation order — the order the server returns.
    Children are then appended in that same order, and a tombstone lands at
    the position of its earliest surviving descendant.
    """
    nodes: dict[object, _TreeNode] = {
        ("task", r["name"]): _TreeNode(name=r["name"], row=r) for r in rows
    }
    roots: list[_TreeNode] = []

    def children_of(key: object | None) -> list[_TreeNode]:
        return roots if key is None else nodes[key].children

    for r in rows:
        parent_key = ("task", r.get("parent_name"))
        attach: object | None = parent_key if parent_key in nodes else None
        # Walk the tombstone chain from the farthest ancestor inward so each
        # one can attach to the node above it.
        for ancestor in reversed(r.get("deleted_ancestors") or []):
            key = ("gone", attach, ancestor)
            if key not in nodes:
                nodes[key] = _TreeNode(name=ancestor, row=None)
                children_of(attach).append(nodes[key])
            attach = key
        children_of(attach).append(nodes[("task", r["name"])])

    return roots


def _subtree_has(node: _TreeNode, name: str) -> bool:
    """Whether *name* is a live task in *node*'s subtree."""
    if node.row is not None and node.name == name:
        return True
    return any(_subtree_has(child, name) for child in node.children)


def _build_tree_label(node: _TreeNode, focus_name: str) -> Text:
    """Build the one-line label for a branch-tree node."""
    if node.row is None:
        label = Text()
        label.append(node.name, style=TOMBSTONE_STYLE)
        label.append(" (deleted)", style="dim")
        return label

    row = node.row
    label = Text()
    if row.get("alias"):
        label.append(f"{_format_alias(row)} ", style=_alias_style(row))
    engine = row.get("engine") or DEFAULT_ENGINE
    name_style = ENGINE_NAME_STYLE.get(engine, "")
    label.append(row["name"], style=f"bold {name_style}".strip())
    status = TaskStatus(row["status"])
    label.append("  ")
    status_label, status_style = display_status(
        status, row.get("reply_every_seconds")
    )
    label.append(status_label, style=status_style)
    if row["name"] == focus_name:
        label.append("  ← this task", style=FOCUS_STYLE)
    return label


def _render_branch_tree(root: _TreeNode, focus_name: str) -> Tree:
    tree = Tree(_build_tree_label(root, focus_name), guide_style="dim")

    def attach(node: _TreeNode, branch: Tree) -> None:
        for child in node.children:
            attach(child, branch.add(_build_tree_label(child, focus_name)))

    attach(root, tree)
    return tree


def _resolve_row(rows: list[dict], name_or_alias: str) -> dict | None:
    """Find a row by task name, falling back to alias (as the server does).

    The alias match ignores case, as the server's does: the listings print
    a maxed task's alias as ``[GK]``, and what you copy from there must
    resolve too.
    """
    for row in rows:
        if row["name"] == name_or_alias:
            return row
    for row in rows:
        if row.get("alias") == name_or_alias.lower():
            return row
    return None


# ── task info ────────────────────────────────────────────────────────

# Separates the names in the rename chain, matching the arrow `ilan rename`
# prints when it confirms a rename, so the history reads as the sequence of
# those confirmations.
RENAME_ARROW = " → "
# A name the task no longer answers to. Dim rather than
# :data:`TOMBSTONE_STYLE`, which in the branch tree means *deleted*: a former
# name is superseded, and the task wearing it is very much alive.
FORMER_NAME_STYLE = "dim"
INFO_LABEL_STYLE = "dim"
# Printed for a field the task has nothing in, so "no note" is visibly an
# answer rather than a line that failed to render.
INFO_EMPTY = "—"
# Two spaces between the labels and their values: enough to read as a column
# without turning a handful of fields into a table with rules.
INFO_FIELD_PADDING = (0, 2)


def _info_value(text: str | None, style: str = "") -> Text:
    """A field value for the info grid, or a dim dash when there is none."""
    text = (text or "").strip()
    if not text:
        return Text(INFO_EMPTY, style="dim")
    return Text(text, style=style)


def _info_timestamp(iso: str | None) -> Text:
    """A field value holding a timestamp, in the configured time-zone.

    Seconds are kept, unlike in the listings: those drop them to buy column
    width, and a single task's detail view has none of that pressure.
    """
    return _info_value(_format_ts(iso) if iso else None)


def _build_name_history(row: dict) -> Text | None:
    """The rename chain, oldest name first and the current one last.

    ``None`` for a task that has never been renamed: with no history the row
    would only restate the heading above it, which is not the same thing as
    reporting that the task has no former names.
    """
    former = [name for name in (row.get("former_names") or []) if name]
    if not former:
        return None
    history = Text()
    for name in former:
        history.append(name, style=FORMER_NAME_STYLE)
        history.append(RENAME_ARROW, style="dim")
    history.append(row["name"], style=_name_style(row))
    return history


def _build_info_grid(row: dict) -> Table:
    """Build the labelled fields of ``ilan info``.

    A borderless grid rather than a table: this is one task's facts, so the
    rules and headers a listing needs to keep many rows apart would only be
    noise.
    """
    grid = Table.grid(padding=INFO_FIELD_PADDING)
    grid.add_column(style=INFO_LABEL_STYLE)
    grid.add_column(overflow="fold")
    if (history := _build_name_history(row)) is not None:
        grid.add_row("Name history", history)
    # The status carries its own "(for 00h12m34s)" hint, as in the listings;
    # the one-line summary that normally sits under it has a field below.
    grid.add_row("Status", _build_status_cell(row, show_one_liner=False))
    grid.add_row("Summary", _info_value(row.get("summary_one_liner"), "red italic" if row.get("todo") else ONE_LINER_STYLE))
    grid.add_row("Notes", _info_value(row.get("notes"), NOTES_STYLE))
    grid.add_row("Created", _info_timestamp(row.get("created_at")))
    grid.add_row("Last Changed", _info_timestamp(row.get("status_changed_at")))
    return grid


def _do_info(name: str) -> None:
    rows = _client().list_tasks(show_all=True).get("tasks", [])
    row = _resolve_row(rows, name)
    if row is None:
        console.print(f"[yellow]Task {name} not found[/yellow]")
        raise SystemExit(1)
    console.print(_build_name_label(row))
    console.print()
    console.print(_build_info_grid(row))
    console.print()
    console.print(Text("Branch tree", style=INFO_LABEL_STYLE))
    # ``row`` came out of ``rows``, so exactly one root holds it.
    roots = _build_branch_forest(rows)
    root = next(r for r in roots if _subtree_has(r, row["name"]))
    console.print(_render_branch_tree(root, row["name"]))


@task_group.command("info")
@click.argument("name", shell_complete=_complete_task_names)
def task_info(name: str) -> None:
    """Show everything known about a task on one screen."""
    _do_info(name)


# ── task show ────────────────────────────────────────────────────────

@task_group.command("show")
@click.argument("name", shell_complete=_complete_task_names)
def task_show(name: str) -> None:
    """Show the full prompt of a task."""
    resp = _client().get_task(name)
    if _check_error(resp):
        raise SystemExit(1)
    t = resp["task"]
    console.print(f"[bold]Task: {t['name']}[/bold]  (status: {t['status']})\n")
    console.print(t["prompt"])


# ── task path ────────────────────────────────────────────────────────

@task_group.command("path")
@click.argument("name", shell_complete=_complete_task_names)
def task_path(name: str) -> None:
    """Print the Claude Code session log path for a task."""
    resp = _client().get_path(name)
    if _check_error(resp):
        raise SystemExit(1)
    console.print(resp["path"])


# ── task check-model ─────────────────────────────────────────────────

def _do_check_model(name: str) -> None:
    resp = _client().get_last_model(name)
    if _check_error(resp):
        raise SystemExit(1)
    console.print(resp["model"])


@task_group.command("check-model")
@click.argument("name", shell_complete=_complete_task_names)
def task_check_model(name: str) -> None:
    """Print the model that generated the last assistant message for a task.

    Reads the task's Claude Code session log and reports the ``model``
    field from the last ``role: assistant`` entry.
    """
    _do_check_model(name)


# ── task tail ────────────────────────────────────────────────────────

def _print_reply_hint(alias: str | None, name: str) -> None:
    """Print the ``ilan re`` reminder shown at the end of tail output.

    Both handles reach the same task, so offer the short alias first and
    the full name second; an unaliased task only gets the name.
    """
    hint = (
        "[dim]To reply to the task, run [/dim]"
        f"[bright_red]ilan re {alias or name}[/bright_red]"
    )
    if alias:
        hint += f"[dim], or [/dim][bright_red]ilan re {name}[/bright_red]"
    # highlight=False so Rich's auto-highlighter leaves the digits in
    # date-prefixed task names alone.
    console.print(hint, highlight=False)


def _last_assistant_token_usage(
    entries: list[dict],
) -> tuple[int | None, int | None, int | None]:
    """Return the newest assistant entry's input/output/cache-read counts."""
    for entry in reversed(entries):
        if entry.get("role") == "assistant":
            return (
                entry.get("input_tokens"),
                entry.get("output_tokens"),
                entry.get("cache_read_input_tokens"),
            )
    return None, None, None


def _history_for_last_assistant_messages(
    entries: list[dict], count: int,
) -> list[dict]:
    """Return history containing the final *count* assistant messages.

    User messages do not consume the limit.  Start immediately after the
    assistant message before the selected range so every user message leading
    up to the first selected reply remains visible.
    """
    if count <= 0:
        return entries
    assistant_indexes = [
        index
        for index, entry in enumerate(entries)
        if entry.get("role") == "assistant"
    ]
    if len(assistant_indexes) <= count:
        return entries
    return entries[assistant_indexes[-count - 1] + 1:]


def _print_last_model_hint(
    client: Client,
    name: str,
    cached_model: str | None = None,
    cached_effort: str | None = None,
    cached_budget: str | None = None,
    cached_cost_usd: float | None = None,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
    cache_read_input_tokens: int | None = None,
) -> None:
    """Print the last assistant message's model and token usage.

    The model, its reasoning effort, the account that paid for it and what it
    cost are normally piggybacked on the tail response (*cached_model* /
    *cached_effort* / *cached_budget* / *cached_cost_usd*), so no extra request
    is needed. When the model is absent — e.g. the task was last reaped by an
    older server that didn't cache it — fall back to an explicit
    ``get_last_model`` lookup. If the model still can't be determined (no
    session log yet, no assistant message, server error or unreachable) print a
    warning explaining why, rather than the model line, so attribution is never
    silently dropped. The other three are best-effort: when unknown (older
    server, a task last reaped before they were recorded, or credentials that
    could not be read) the line simply omits them. The cost is shown only for
    an API-key spend — see :func:`format_cost_usd`.
    """
    model = cached_model
    effort = cached_effort
    budget = cached_budget
    cost = cached_cost_usd
    if not model:
        try:
            resp = client.get_last_model(name)
        except ConnectionError:
            console.print(
                "[yellow]Could not determine the last assistant model: "
                "cannot reach the ilan server.[/yellow]"
            )
            return
        model = resp.get("model")
        effort = resp.get("effort")
        budget = resp.get("budget")
        cost = resp.get("cost_usd")
        if resp.get("error") or not model:
            reason = resp.get("error") or "no model recorded in the session log"
            console.print(
                f"[yellow]Could not determine the last assistant model: {reason}[/yellow]"
            )
            return
    details = [
        f"[dim]{label}: [/dim][yellow]{value}[/yellow]"
        for label, value in (
            ("effort", effort), ("budget", budget),
            ("cost", format_cost_usd(cost, budget)),
        )
        if value
    ]
    detail_suffix = (
        f"[dim] ([/dim]{'[dim], [/dim]'.join(details)}[dim])[/dim]" if details else ""
    )
    # highlight=False so Rich's auto-highlighter doesn't recolor the digits in
    # model names like ``claude-opus-4-8``; the whole name should be one yellow span.
    console.print(
        f"[dim]The last assistant message is generated by [/dim][yellow]{model}[/yellow]"
        f"{detail_suffix}",
        highlight=False,
    )
    if all(
        value is not None
        for value in (input_tokens, output_tokens, cache_read_input_tokens)
    ):
        console.print(
            "[dim]Tokens: input [/dim]"
            f"[yellow]{input_tokens:,}[/yellow]"
            "[dim], output [/dim]"
            f"[yellow]{output_tokens:,}[/yellow]"
            "[dim], cached input [/dim]"
            f"[yellow]{cache_read_input_tokens:,}[/yellow]",
            highlight=False,
        )


def _do_tail(
    name: str,
    n: int | None = None,
    markdown: bool | None = None,
    line_number: bool | None = None,
) -> None:
    client = _client()
    if n is not None:
        # Fetch the full log buffer and slice locally. Trades bandwidth for
        # compatibility with servers that predate `?n=N` on /tail — worth it
        # because `ilan update` does not restart the long-running server.
        resp = client.get_logs(name)
        if _check_error(resp):
            raise SystemExit(1)
        reply_alias, reply_name = resp.get("alias"), resp.get("name") or name
        if resp.get("warning"):
            console.print(f"[yellow]{resp['warning']}[/yellow]")
        entries = resp.get("logs", [])
        if not entries:
            if not resp.get("warning"):
                console.print("[yellow]No logs yet.[/yellow]")
            _print_reply_hint(reply_alias, reply_name)
            return
        token_usage = _last_assistant_token_usage(entries)
        entries = _history_for_last_assistant_messages(entries, n)
    else:
        resp = client.get_tail(name)
        if _check_error(resp):
            raise SystemExit(1)
        reply_alias, reply_name = resp.get("alias"), resp.get("name") or name
        if resp.get("warning"):
            console.print(f"[yellow]{resp['warning']}[/yellow]")
            _print_reply_hint(reply_alias, reply_name)
            return
        entries = resp["entries"]
        token_usage = _last_assistant_token_usage(entries)

    line_number_on = _line_number_enabled() if line_number is None else line_number
    if markdown is None:
        markdown = _markdown_enabled()

    # Each entry is rendered inside a Rich Panel, so any pre-rendered
    # markdown visuals (line-number + markdown mode) must fit within the
    # panel's inner width. ``_PANEL_CHROME`` accounts for the two border
    # columns + the one column of left/right padding we pass below.
    _PANEL_CHROME = 4
    # Reserve some columns for the ``[N] `` line-number prefix so prefixed
    # visuals don't wrap inside the panel. 5 is enough for line counts up
    # to 99 (``[NN] ``); larger counts may wrap by a column or two.
    _PREFIX_BUDGET = 5
    panel_inner_width = max((console.width or 80) - _PANEL_CHROME, 20)
    md_render_width = max(panel_inner_width - _PREFIX_BUDGET, 20)

    # When both modes are on, the line-number scheme indexes the *visual*
    # rendered lines, not the raw source. We render once up-front so the
    # cache (used by ``@N`` reply expansion) stores exactly what the user
    # saw on screen, and re-use the same rendered lines when printing.
    md_visuals_by_entry: dict[int, list[str]] = {}
    numbered_lines: list[str] = []
    if line_number_on:
        for i, entry in enumerate(entries):
            if entry["role"] != "assistant":
                continue
            if markdown:
                visuals = _render_markdown_visual_lines(
                    entry["content"], width=md_render_width
                )
                md_visuals_by_entry[i] = visuals
                # Cache the ANSI-stripped, edge-trimmed text. Stripping the
                # whitespace Rich pads each visual row with keeps `@N` reply
                # expansion tidy: e.g. `@3` → `"pod-0  Pending"` instead of
                # `"  pod-0  Pending  "`.
                for vl in visuals:
                    numbered_lines.append(Text.from_ansi(vl).plain.strip())
            else:
                numbered_lines.extend(entry["content"].splitlines())
        cfg.save_last_tail(name, numbered_lines)
    width = max(len(str(len(numbered_lines))), 1)

    console.print()
    line_idx = 0
    for i, entry in enumerate(entries):
        is_assistant = entry["role"] == "assistant"
        label = "Assistant" if is_assistant else "User"
        border_style = "cyan" if is_assistant else "green"
        ts = _format_ts(entry["timestamp"]) if entry.get("timestamp") else ""
        title = Text()
        title.append(label, style=f"bold {border_style}")
        if ts:
            title.append(f"  ({ts})", style="dim")

        body: object
        if markdown and line_number_on and is_assistant:
            text = Text()
            for j, vl in enumerate(md_visuals_by_entry.get(i, [])):
                line_idx += 1
                if j > 0:
                    text.append("\n")
                text.append(f"[{line_idx:>{width}}]", style="yellow")
                text.append(" ")
                text.append(Text.from_ansi(vl))
            body = text
        elif markdown and is_assistant:
            body = Markdown(entry["content"])
        elif line_number_on and is_assistant:
            lines = entry["content"].splitlines()
            if not lines:
                body = Text(entry["content"])
            else:
                text = Text()
                for j, line in enumerate(lines):
                    line_idx += 1
                    if j > 0:
                        text.append("\n")
                    text.append(f"[{line_idx:>{width}}]", style="yellow")
                    text.append(" ")
                    text.append(line)
                body = text
        else:
            body = Text(entry["content"])

        if line_number_on:
            console.print(
                Panel(
                    body,
                    title=title,
                    title_align="left",
                    border_style=border_style,
                    padding=(0, 1),
                )
            )
        else:
            # Line numbers off → drop the Panel chrome too so the output is
            # easy to copy straight out of the terminal without picking up
            # box-drawing characters. Keep the role/timestamp as a plain
            # header line to preserve attribution when ``-n`` shows more
            # than one entry.
            console.print(title)
            console.print(body)
        console.print()

    _print_last_model_hint(
        client, name,
        resp.get("last_assistant_model"), resp.get("last_assistant_effort"),
        resp.get("last_assistant_budget"), resp.get("last_assistant_cost_usd"),
        *token_usage,
    )
    _print_reply_hint(reply_alias, reply_name)


@task_group.command("tail")
@click.argument("name", shell_complete=_complete_task_names)
@click.option("-n", "--num", "num", type=int, default=None,
              help="Show history for the final N assistant messages.")
@click.option("-m", "--md/--no-md", "markdown", default=None,
              help=_TAIL_MARKDOWN_HELP)
@click.option("--line-number/--no-line-number", "line_number", default=None,
              help="Override the ``line-number`` config for this invocation.")
def task_tail(
    name: str, num: int | None, markdown: bool | None, line_number: bool | None,
) -> None:
    """Show the last assistant message, the user prompt that elicited it,
    and any user messages after it.

    With -n N, show history containing the final N assistant messages.
    """
    _do_tail(name, n=num, markdown=markdown, line_number=line_number)


# ── editor ───────────────────────────────────────────────────────────

# Shared by `ilan notes -e`, which edits the note a task already carries,
# and `ilan reply -e`, which writes a message the task does not have yet.

_SET_EDITOR_HINT = "Set one with `ilan config set editor <name>`."


def _split_editor(editor: str) -> list[str]:
    """Split an ``editor`` setting into argv the way a shell would.

    ``emacs -nw`` becomes ``["emacs", "-nw"]``, and quotes keep a path with
    spaces in one piece. Raises ``ValueError`` on an unbalanced quote.
    """
    return shlex.split(editor)


def _resolve_editor() -> list[str] | None:
    """Return a runnable editor argv, or ``None`` after saying what is wrong.

    The setting may carry arguments (``emacs -nw``); only the first word has
    to be a program on PATH.

    Checked before anything else happens, so a user without a usable editor
    gets one clear message instead of a temp file and whatever their shell
    makes of an unknown command. ``editor`` always has a value because it is
    in the config DEFAULTS, so "not configured" means blank or not on PATH —
    the default of ``emacs`` is only a guess on a machine that may not have it.
    """
    editor = str(cfg.load().get("editor", "")).strip()
    try:
        argv = _split_editor(editor)
    except ValueError as exc:
        console.print(
            f"[red]Cannot parse the configured editor {editor!r}: {exc}. "
            f"{_SET_EDITOR_HINT}[/red]"
        )
        return None
    if not argv:
        console.print(f"[red]No editor configured. {_SET_EDITOR_HINT}[/red]")
        return None
    if shutil.which(argv[0]) is None:
        console.print(
            f"[red]The configured editor {argv[0]!r} is not installed, or not "
            f"on your PATH. {_SET_EDITOR_HINT}[/red]"
        )
        return None
    return argv


def _editor_reminder(action: str, task: dict | None = None) -> str:
    """Describe the task being composed before the editable message."""
    if task is not None:
        action += f" `{task['name']}`"
        if task.get("alias"):
            action += f" (alias `{task['alias']}`)"
    return (
        f"%% You are {action}. All lines starting with `%%` will be omitted "
        "in the message.\n\n"
    )


def _strip_editor_comments(text: str) -> str:
    """Remove comment lines before trimming the remaining message."""
    return "".join(
        line for line in text.splitlines(keepends=True) if not line.startswith("%%")
    ).strip()


def _editor_compose_args(editor: list[str], current: str) -> list[str]:
    """Position supported editors after a task reminder, ready for input."""
    program = os.path.basename(editor[0]).lower()
    if program in {"vi", "vim", "nvim", "gvim", "mvim"}:
        return ["+normal! G$", "+startinsert!"]
    line = current.count("\n") + 1
    if program in {"emacs", "emacsclient"}:
        return [f"+{line}:0"]
    if program in {"nano", "pico"}:
        return [f"+{line}"]
    return []


def _edit_text_in_editor(
    editor: list[str], task_name: str, current: str, *, kind: str,
    abandoned: str, compose: bool = False,
) -> str | None:
    """Open *current* in the *editor* argv and return what came back.

    *kind* names what is being written (``note``, ``reply``) and labels the
    temp file; *abandoned* says what became of it when the editor exits
    non-zero.

    Returns ``None`` when what came back must not be used: the editor could
    not be launched, or it exited non-zero. A non-zero exit is how an editor
    says the edit was abandoned (``:cq`` in vim), so it must not be read as
    "the user emptied the buffer" — that would clear a note, or send an empty
    reply, on a crash.

    The temp file holds exactly *current*. With *compose*, supported editors
    start at its end, ready for a message after the caller's reminder header.
    Callers handle comment stripping where applicable; notes stay verbatim.
    """
    with tempfile.NamedTemporaryFile(
        mode="w", suffix=f"-{task_name}-{kind}.txt", delete=False,
    ) as tmp:
        tmp.write(current)
        tmp_path = tmp.name
    try:
        try:
            completed = subprocess.run([
                *editor,
                *(_editor_compose_args(editor, current) if compose else []),
                tmp_path,
            ])
        except OSError as exc:
            # `shutil.which` said it was there, so this is a race or a
            # permission problem rather than a missing editor.
            console.print(
                f"[red]Cannot run the configured editor {editor[0]!r}: {exc}. "
                f"{_SET_EDITOR_HINT}[/red]"
            )
            return None
        if completed.returncode != 0:
            console.print(
                f"[yellow]{editor[0]} exited with {completed.returncode}; "
                f"{abandoned}[/yellow]"
            )
            return None
        return Path(tmp_path).read_text()
    finally:
        with contextlib.suppress(OSError):
            os.unlink(tmp_path)


# ── task reply ───────────────────────────────────────────────────────

def _model_switch_needed(
    name: str, max_: bool, *, task: dict | None = None,
) -> bool:
    """Return False when the task's model is already in the requested state.

    The server reports ``model`` as what the task's next spawn will run
    instead of the default (null when it runs the default), resolved on the
    spot, so ``--max`` is needed unless that is already its backend's max
    model. Comparing the id rather than trusting ``maxed`` keeps the check
    right against an older server that still stores a superseded or
    other-backend pin: ``--max`` moves such a task onto the current model.
    """
    if task is None:
        resp = _client().get_task(name)
        if _check_error(resp):
            raise SystemExit(1)
        task = resp.get("task", {})
    model = task.get("model")
    return model != max_model_for(task.get("engine")) if max_ else model is not None


def _print_reply_confirmation(message: str, task_name: str | None) -> None:
    """Print the server's reply confirmation, picking the task name out in bold.

    Servers predating the named confirmation return no ``name``, so their
    message stays plain green.
    """
    if not task_name or task_name not in message:
        console.print(f"[green]{message}[/green]")
        return
    head, _, tail = message.partition(task_name)
    console.print(
        f"[green]{head}[/green][bold cyan]{task_name}[/bold cyan][green]{tail}[/green]",
        highlight=False,
    )


def _confirm_reply_every_override(resp: dict) -> None:
    """Ask before a human reply stops an active ``reply -t`` cycle.

    ``resp`` is the server's ``confirm_reply_every`` challenge. Exits
    without sending if the user declines.
    """
    task_name = resp.get("name", "")
    duration = _format_compact_duration(resp.get("reply_every_seconds") or 0)
    if not click.confirm(
        f"Task {task_name!r} is re-sending a reply every {duration}. "
        "This will stop that cycle. Continue?",
        default=False,
    ):
        console.print("[yellow]Not sent.[/yellow]")
        raise SystemExit(1)


def _reject_looping_resend(task_name: str) -> None:
    """Refuse ``reply -r`` on a looping task and direct the user to ``-g``."""
    console.print(
        f"[red]Task {task_name} is looping. Use -g/--go to re-send its "
        f"looping message.[/red]"
    )
    raise SystemExit(1)


def _check_resend_task_state(task: dict) -> None:
    """Reject closed or looping tasks before fetching logs, switching models, or resending."""
    status = task.get("status")
    if status in {"DONE", "DISCARDED"}:
        console.print(f"[red]Task is {status}. Cannot reply.[/red]")
        raise SystemExit(1)
    if task.get("reply_every_seconds"):
        _reject_looping_resend(task["name"])


def _do_reply(
    name: str, message: str, max_: bool = False, unmax: bool = False,
    every_seconds: int | None = None, confirmation: str | None = None,
    level: str | None = None, expand_at_refs: bool = True,
    reject_looping: bool = False,
) -> None:
    if expand_at_refs and _line_number_enabled():
        message = _expand_at_refs(message, cfg.load_last_tail(name))
    if len(message.strip()) < 3:
        console.print(
            "[red]Reply must be at least 3 characters after trimming whitespace.[/red]"
        )
        raise SystemExit(1)
    # Switch the model first so this reply's own turn (and every one after
    # it) already runs on the new model. On a codex task the max endpoint
    # warns and leaves the model untouched; the reply is still posted. If
    # the model is already in the requested state the switch is silently
    # skipped.
    if max_ or unmax:
        switch_task: dict | None = None
        if reject_looping:
            fresh = _client().get_task(name)
            if _check_error(fresh):
                raise SystemExit(1)
            switch_task = fresh["task"]
            _check_resend_task_state(switch_task)
        if max_ and _model_switch_needed(name, max_=True, task=switch_task):
            _do_max(name)
        elif unmax and _model_switch_needed(name, max_=False, task=switch_task):
            _do_unmax(name)
    kwargs: dict = {}
    if every_seconds is not None:
        kwargs["every_seconds"] = every_seconds
    # Sent with the reply rather than as an `ilan level` call before it, so
    # the server sets it only once the reply is accepted — a declined reply -t
    # confirmation leaves the level as it was — and before the agent answers.
    if level is not None:
        kwargs["level"] = level
    client = _client()
    resp = client.reply(name, message, **kwargs)
    if resp.get("confirm_reply_every"):
        if reject_looping:
            _reject_looping_resend(resp.get("name") or name)
        _confirm_reply_every_override(resp)
        resp = client.reply(name, message, override_reply_every=True, **kwargs)
    if _check_error(resp):
        raise SystemExit(1)
    if resp.get("warning"):
        console.print(f"[yellow]{resp['warning']}[/yellow]")
    elif confirmation:
        # The server only knows a reply was delivered, so its wording cannot
        # say what a canned reply asked the agent to do.
        _print_reply_confirmation(confirmation, name)
    elif resp.get("message"):
        _print_reply_confirmation(resp["message"], resp.get("name"))
    if level is not None:
        _print_reply_level(name, level, resp)
    if every_seconds is not None:
        console.print(
            f"[{REPLY_EVERY_STYLE}]Will re-send this reply every "
            f"{_format_compact_duration(every_seconds)} until the next human "
            f"reply.[/{REPLY_EVERY_STYLE}]"
        )


def _print_reply_level(name: str, level: str, resp: dict) -> None:
    """Confirm the level a ``reply --level`` set, or warn that it was not set.

    A server older than the flag ignores the field it does not know and posts
    the reply at the task's old level; its response then carries no matching
    ``reasoning``, and saying so beats a silent no-op.
    """
    if resp.get("reasoning") != level:
        console.print(
            "[yellow]The server did not change the reasoning level: it predates "
            "reply --level. Restart it with ilan server restart, then use "
            f"ilan level {name} {level}.[/yellow]"
        )
        return
    style = REASONING_STYLES.get(level, "")
    console.print(
        f"[green]Reasoning level set to [{style}]{level}[/{style}] "
        f"(effort: [cyan]{resp.get('effort', '')}[/cyan]), starting with the "
        "answer to this reply.[/green]"
    )


def _check_reply_model_flags(
    message: str | None, max_: bool, unmax: bool, editor: bool = False,
    level: str | None = None, resend: bool = False,
) -> None:
    """Validate the ``--max``/``--unmax``/``--level`` reply flags, exiting on misuse.

    ``-e`` and ``-r`` count as a message: the text is resolved after this runs,
    but the command is still a reply rather than the bare tail these flags reject.
    """
    if max_ and unmax:
        console.print("[red]--max and --unmax cannot be used together.[/red]")
        raise SystemExit(1)
    if (max_ or unmax) and message is None and not editor and not resend:
        console.print(
            "[red]--max/--unmax require a response message (to only switch "
            "the model, use ilan max / ilan unmax).[/red]"
        )
        raise SystemExit(1)
    if level is not None and message is None and not editor and not resend:
        console.print(
            "[red]--level requires a response message: it sets the level the "
            "agent answers it at (to only change the level, use ilan level).[/red]"
        )
        raise SystemExit(1)


def _parse_reply_every(every: str | None) -> int | None:
    """Turn the ``-t/--every`` value into seconds, exiting on bad input."""
    if every is None:
        return None
    try:
        every_seconds = _parse_sleep_duration(every)
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        raise SystemExit(1)
    if every_seconds < REPLY_EVERY_MIN_SECONDS:
        console.print(
            f"[red]-t/--every must be at least "
            f"{_format_compact_duration(REPLY_EVERY_MIN_SECONDS)} "
            f"(got {every!r}).[/red]"
        )
        raise SystemExit(1)
    return every_seconds


def _collect_editor_reply(name: str) -> str:
    """Write a reply in the configured editor and return it.

    The buffer starts with a task reminder. Everything that can be rejected
    is rejected before the editor opens — a usable editor, a real task, a parsable
    ``-t`` — so a typed reply is never thrown away by a mistake that was
    knowable beforehand.

    Exits rather than returning on an abandoned edit, so
    ``ilan re t -e && …`` cannot run on as though a reply had been sent.
    """
    editor = _resolve_editor()
    if editor is None:
        raise SystemExit(1)  # _resolve_editor said what was wrong
    resp = _client().get_task(name)
    if _check_error(resp):
        raise SystemExit(1)
    written = _edit_text_in_editor(
        editor, resp["task"]["name"], _editor_reminder("replying to", resp["task"]),
        kind="reply", abandoned="nothing was sent.",
        compose=True,
    )
    if written is None:
        raise SystemExit(1)  # _edit_text_in_editor has already said which it was
    written = _strip_editor_comments(written)
    if not written:
        # Leaving the buffer empty is how you back out once the editor is
        # already open, so it is not an error worth a red line — but nothing
        # was sent, so it must not exit 0 either.
        console.print("[yellow]Empty reply; nothing sent.[/yellow]")
        raise SystemExit(1)
    return written


def _seconds_until(iso: str | None) -> int | None:
    """Seconds from now until the ISO timestamp *iso*; ``None`` if unreadable."""
    if not iso:
        return None
    try:
        due = datetime.fromisoformat(iso)
        return int((due - datetime.now(timezone.utc)).total_seconds())
    except (TypeError, ValueError):
        return None


def _do_update_loop_prompt(name: str) -> None:
    """Edit the message a looping task re-sends, in the configured editor.

    The buffer is prefilled with the current message, because this is an
    edit of something the task already carries — the one way it differs from
    ``reply -e``, whose buffer starts with a task reminder. What is saved replaces the
    message from the next re-send on. The cadence and the time of the next
    re-send are untouched, and nothing is sent now.

    As on the other editor paths, everything knowable beforehand is checked
    first — a usable editor, a real task, and that the task is looping at
    all — so a mistake never costs an edit that has already been typed. The
    server checks the last of those again when the edit lands, since the
    cycle may have ended while the editor was open.
    """
    editor = _resolve_editor()
    if editor is None:
        raise SystemExit(1)  # _resolve_editor said what was wrong
    resp = _client().get_task(name)
    if _check_error(resp):
        raise SystemExit(1)
    task = resp["task"]
    if not task.get("reply_every_seconds"):
        console.print(
            f"[red]Task {task['name']} is not looping: -u edits the message a "
            "reply -t cycle re-sends, and this task has no cycle.[/red]"
        )
        raise SystemExit(1)
    current = (task.get("reply_every_message") or "").strip()
    edited = _edit_text_in_editor(
        editor, task["name"], current,
        kind="loop-prompt", abandoned="the looping prompt is unchanged.",
    )
    if edited is None:
        raise SystemExit(1)  # _edit_text_in_editor has already said which it was
    edited = edited.strip()
    if edited == current:
        console.print(f"[dim]Looping prompt for {task['name']} unchanged.[/dim]")
        return
    if not edited:
        # A cycle with nothing to send is not a cycle, and ending one is what
        # a human reply does. Nothing was written, so exit 1 like the other
        # abandoned edits.
        console.print("[yellow]Empty looping prompt; the current one is kept.[/yellow]")
        raise SystemExit(1)
    resp = _client().set_reply_every_message(name, edited)
    if _check_error(resp):
        raise SystemExit(1)

    cadence_seconds = resp.get("reply_every_seconds") or task.get("reply_every_seconds")
    cadence = _format_compact_duration(cadence_seconds)
    remaining = _seconds_until(resp.get("reply_every_next_at"))
    if remaining is None:
        when = f"It goes out with the next re-send, every {cadence} as before."
    elif remaining <= 30:
        when = f"The next re-send is due now, then every {cadence} as before."
    else:
        # Rounded to the minute: a timer read a moment after it was set
        # should say 12m, not 11.9m.
        in_ = _format_compact_duration(max(60, 60 * round(remaining / 60)))
        when = f"Next re-send in {in_}, then every {cadence} as before."
    line = Text()
    line.append("Looping prompt for ", style="green")
    line.append(resp.get("name") or task["name"], style="bold green")
    line.append(f" updated. {when}", style="green")
    console.print(line)


def _do_retime_loop(name: str, every: str) -> None:
    """Change how often a looping task is prompted, and prompt it now.

    ``reply -t DURATION`` with no message: the cycle's own message is what
    gets sent, so nothing has to be retyped to change how often an agent
    hears it. The message goes out at once, as if the timer had just fired,
    and the next re-send is DURATION later. Only a looping task qualifies —
    with no cycle there is no message to re-send, and starting a cycle
    needs one — so the task is checked before anything is sent, and the
    server checks again when the request lands.
    """
    every_seconds = _parse_reply_every(every)
    assert every_seconds is not None
    resp = _client().get_task(name)
    if _check_error(resp):
        raise SystemExit(1)
    task = resp["task"]
    if not task.get("reply_every_seconds"):
        console.print(
            f"[red]Task {task['name']} is not looping: -t on its own re-times a "
            "reply -t cycle, and this task has no cycle. Give a message to start "
            "one.[/red]"
        )
        raise SystemExit(1)
    resp = _client().retime_reply_every(name, every_seconds)
    if _check_error(resp):
        raise SystemExit(1)
    if resp.get("message"):
        _print_reply_confirmation(resp["message"], resp.get("name"))
    previous = resp.get("previous_every_seconds") or task.get("reply_every_seconds")
    was = (
        f" (was {_format_compact_duration(previous)})"
        if previous and previous != every_seconds else ""
    )
    console.print(
        f"[{REPLY_EVERY_STYLE}]Will re-send it every "
        f"{_format_compact_duration(every_seconds)}{was} until the next human "
        f"reply.[/{REPLY_EVERY_STYLE}]"
    )


def _do_go_loop(name: str) -> None:
    """Send the saved looping message now and restart its current timer."""
    resp = _client().go_reply_every(name)
    if _check_error(resp):
        raise SystemExit(1)
    if resp.get("message"):
        _print_reply_confirmation(resp["message"], resp.get("name"))
    console.print(
        f"[{REPLY_EVERY_STYLE}]Will re-send it every "
        f"{_format_compact_duration(resp['reply_every_seconds'])} "
        f"until the next human reply.[/{REPLY_EVERY_STYLE}]"
    )


def _collect_resend_reply(name: str) -> tuple[str, str] | None:
    """Fetch a task's last-sent human message and ask the user to confirm resending it.

    Refuses closed tasks, looping tasks (pointing the user to ``-g``), tasks
    with no previous user message, and messages shorter than the minimum reply
    length. Fetches logs with ``mark_read=False`` so previewing or aborting
    does not clear an unread task's ``needs_review`` state. Returns
    ``(canonical_task_name, last_message)``, or ``None`` if the user declines.
    """
    client = _client()
    resp = client.get_task(name)
    if _check_error(resp):
        raise SystemExit(1)
    task = resp["task"]
    task_name = task["name"]
    _check_resend_task_state(task)
    logs_resp = client.get_logs(task_name, mark_read=False)
    if _check_error(logs_resp):
        raise SystemExit(1)
    entries = logs_resp.get("logs", [])
    last_user = next(
        (
            e for e in reversed(entries)
            if e.get("role") == "user"
            and isinstance(e.get("content"), str)
            and e["content"].strip()
        ),
        None,
    )
    if last_user is None:
        console.print(
            f"[red]Task {task_name} has no previous user message to re-send.[/red]"
        )
        raise SystemExit(1)
    last_message = last_user["content"]
    if len(last_message.strip()) < 3:
        console.print(
            "[red]Cannot re-send: the previous message must be at least 3 "
            "characters after trimming whitespace.[/red]"
        )
        raise SystemExit(1)
    console.print("Your previous message to the agent is:\n")
    console.print(Text(last_message, style="italic bright_blue"))
    console.print()
    if not click.confirm("Do you wish to send it again?", default=True):
        console.print("[dim]Aborted.[/dim]")
        return None
    return task_name, last_message


def _do_reply_command(
    name: str, message: str | None, num: int | None, markdown: bool | None,
    line_number: bool | None, max_: bool, unmax: bool,
    every: str | None = None, editor: bool = False, update: bool = False,
    level: str | None = None, go: bool = False, resend: bool = False,
) -> None:
    """Shared body of ``ilan task reply``, ``ilan reply`` and ``ilan re``."""
    number = parse_task_number(name)
    if number is not None:
        resp = _client().list_tasks(show_all=True)
        if _check_error(resp):
            raise SystemExit(1)
        task = next((t for t in resp["tasks"] if t.get("number") == number), None)
        if task is None:
            console.print(f"[red]Task {name} not found[/red]")
            raise SystemExit(1)
        if task["status"] in {"DONE", "DISCARDED"}:
            console.print(f"[red]Task is {task['status']}. Cannot reply.[/red]")
            raise SystemExit(1)
        name = task["name"]
    if go:
        if message is not None:
            console.print("[red]-g/--go takes no message or argument.[/red]")
            raise SystemExit(1)
        if (
            num is not None or markdown is not None or line_number is not None
            or max_ or unmax or every is not None or editor or update
            or level is not None or resend
        ):
            console.print("[red]-g/--go cannot be combined with other reply flags.[/red]")
            raise SystemExit(1)
        _do_go_loop(name)
        return
    if update:
        # `-u` is not a reply: nothing is sent, so the flags that shape a
        # reply or the tail have nothing to act on and are refused rather
        # than ignored.
        if message is not None:
            console.print(
                "[red]-u takes no message: it opens your editor on the "
                "task's looping prompt.[/red]"
            )
            raise SystemExit(1)
        if (
            editor or every is not None or max_ or unmax or level is not None
            or markdown is not None or line_number is not None or resend
        ):
            console.print(
                "[red]-u only edits the looping prompt; it cannot be combined "
                "with -e, -r, -t, --max, --unmax, --level, --md/--no-md or "
                "--line-number.[/red]"
            )
            raise SystemExit(1)
        _do_update_loop_prompt(name)
        return
    if resend and message is not None:
        console.print("[red]-r/--resend takes no message.[/red]")
        raise SystemExit(1)
    if resend and editor:
        console.print("[red]-r/--resend cannot be combined with -e/--editor.[/red]")
        raise SystemExit(1)
    if resend and num is not None:
        console.print("[red]-r/--resend cannot be combined with -n/--num.[/red]")
        raise SystemExit(1)
    if editor and message is not None:
        console.print(
            "[red]-e takes no message: it opens your editor to write one.[/red]"
        )
        raise SystemExit(1)
    _check_reply_model_flags(message, max_, unmax, editor, level, resend)
    if message is None and not editor and not resend:
        if every is None:
            _do_tail(name, n=num, markdown=markdown, line_number=line_number)
            return
        # `-t` on its own re-times the task's cycle and re-sends its message
        # now. There is no tail to show, so the tail's flags are refused.
        if markdown is not None or line_number is not None:
            console.print(
                "[red]--md/--no-md and --line-number/--no-line-number apply to "
                "the tail, which -t without a message does not show.[/red]"
            )
            raise SystemExit(1)
        _do_retime_loop(name, every)
    else:
        if markdown is not None or line_number is not None:
            console.print(
                "[red]--md/--no-md and --line-number/--no-line-number cannot be "
                "used when a response message is provided.[/red]"
            )
            raise SystemExit(1)
        # Parsed before the editor/prompt opens so a bad duration costs nothing
        # more than a re-run.
        every_seconds = _parse_reply_every(every)
        if editor:
            message = _collect_editor_reply(name)
        elif resend:
            resolved = _collect_resend_reply(name)
            if resolved is None:
                return
            name, message = resolved
        assert message is not None
        _do_reply(
            name, message, max_=max_, unmax=unmax, every_seconds=every_seconds,
            level=level, expand_at_refs=not resend, reject_looping=resend,
        )


_REPLY_EVERY_HELP = (
    "Re-send MESSAGE every DURATION (min 20m; e.g. 30m, 1.5h; same format as "
    "ilan sleep) until the next human reply. Without a message, on a looping "
    "task: switch it to every DURATION and re-send its looping prompt now."
)

_REPLY_EDITOR_HELP = (
    "Write the response in the `editor` from your config instead of typing it "
    "on the command line. Takes no message of its own; leaving the buffer "
    "empty sends nothing."
)

_REPLY_UPDATE_HELP = (
    "Edit the message a looping task (one on a reply -t cycle) re-sends, in "
    "the `editor` from your config, prefilled with the current one. Takes no "
    "message of its own and leaves the cadence alone; the new text goes out "
    "from the next re-send on."
)

_REPLY_GO_HELP = (
    "Re-send a looping task's saved message now. The next send is one current "
    "interval from now. Takes no argument or message and cannot be combined "
    "with other reply flags. Refused on tasks that are not looping."
)

_REPLY_RESEND_HELP = (
    "Show your last-sent message to the task and ask for confirmation before "
    "sending it again. Takes no message of its own; refused on looping tasks "
    "(use -g instead)."
)

# Shared by `ilan task reply`, `ilan reply` and `ilan re`. Click rewraps each
# paragraph to the terminal; the flags themselves are listed under Options.
_REPLY_HELP = """\
Send a message to a task's agent, or read its latest reply.

With MESSAGE, the agent receives it at once: an idle task is restarted with
it, and a WORKING one is interrupted and resumed with it. Without MESSAGE,
nothing is sent and the task's tail is shown instead. NAME may be a task's
alias or number. Replies to DONE or DISCARDED tasks are refused.

Reading the tail: -n picks how many replies to show. -m (or --md) renders
the agent's messages as Markdown and --no-md prints them as plain text, each
for this one view only; left out, the markdown config key decides. The same
goes for line numbers with --line-number and --no-line-number. These flags
only mean something when no message is given: with a message, or with -e, -t
or -u, there is no tail, so the two pairs are refused.

Looping: -t DURATION together with MESSAGE sends it now and again every
DURATION (at least 20m; 30m, 1.5h, or plain seconds as in ilan sleep) until
your next reply to the task, which asks [y/n] before ending the cycle. On a
task that is already looping, -t DURATION on its own switches it to that
cadence and re-sends its looping message right away, and -u opens that
message in your editor so you can change it, leaving the cadence alone.
Use -g/--go alone to re-send the saved looping message immediately without
specifying an interval; the next send is one current interval from now.
It requires a looping task and cannot be combined with a message or other flags.

-e writes MESSAGE in the editor from your config instead of on the command
line. --max and --unmax switch the task's model before the message is
posted. --level sets the task's reasoning level (low, medium or max) from
this reply on: the agent answers MESSAGE at that level, and keeps it for
every turn after. When line-number mode is on, @N in a message quotes line N of the
last tail as a Markdown blockquote on a line of its own.
"""

_REPLY_EPILOG = """\
\b
Examples:
  ilan re fix-bug                        show the latest reply
  ilan re fix-bug -n 3 -m                the last three, as Markdown
  ilan re fix-bug --no-md                the latest reply as plain text
  ilan re fix-bug "Use the OAuth2 flow"  send a message
  ilan re fix-bug -e                     write the message in your editor
  ilan re fix-bug "Status?" -t 1h        send now, then every hour
  ilan re fix-bug -t 30m                 looping task: now, then every 30m
  ilan re fix-bug -u                     looping task: edit its message
  ilan re fix-bug -g                     looping task: send now, keep interval
  ilan re fix-bug -r                     confirm and re-send your last message
  ilan re fix-bug "Try again" --max      switch to the max model, then send
  ilan re fix-bug "Dig in" --level max   answer this, and what follows, at max
"""


@task_group.command(
    "reply", context_settings=_DASH_H_HELP_FLAGS, help=_REPLY_HELP,
    epilog=_REPLY_EPILOG,
    short_help="Send a response to a task.",
)
@click.argument("name", shell_complete=_complete_active_task_names)
@click.argument("message", required=False, default=None)
@click.option("-n", "--num", "num", type=int, default=None,
              help="With no message, show the final N assistant messages.")
@click.option("-m", "--md/--no-md", "markdown", default=None,
              help=_REPLY_MARKDOWN_HELP)
@click.option("--line-number/--no-line-number", "line_number", default=None,
              help="When no message is given, override the ``line-number`` "
                   "config for this invocation.")
@click.option("--max", "max_", is_flag=True, default=False,
              help="Switch the task to its backend's max model before posting "
                   "the reply; the model persists for all subsequent "
                   "messages.")
@click.option("--unmax", "unmax", is_flag=True, default=False,
              help="Reset the task's model to the config default before "
                   "posting the reply.")
@click.option("--level", "level", default=None,
              type=click.Choice(REASONING_LEVELS, case_sensitive=False),
              help="Set the task's reasoning level from this reply on: the "
                   "agent answers MESSAGE at LEVEL, and keeps it for every "
                   "turn after.")
@click.option("-t", "--every", "every", default=None, help=_REPLY_EVERY_HELP)
@click.option("-e", "--editor", "editor", is_flag=True,
              help=_REPLY_EDITOR_HELP)
@click.option("-u", "--update", "update", is_flag=True,
              help=_REPLY_UPDATE_HELP)
@click.option("-g", "--go", "go", is_flag=True, help=_REPLY_GO_HELP)
@click.option("-r", "--resend", "resend", is_flag=True, help=_REPLY_RESEND_HELP)
def task_reply(
    name: str, message: str | None, num: int | None, markdown: bool | None,
    line_number: bool | None, max_: bool, unmax: bool, every: str | None,
    editor: bool, update: bool, level: str | None, go: bool, resend: bool,
) -> None:
    """Send a response to a task. If no message is given, show the tail instead."""
    _do_reply_command(
        name, message, num, markdown, line_number, max_, unmax, every, editor,
        update, level.lower() if level else None, go, resend,
    )


# ── canned replies ───────────────────────────────────────────────────

# DONE / DISCARDED tasks are closed, so a canned reply would never reach an
# agent; every other status either has a live agent or can be re-prompted.
CANNED_REPLY_STATUSES = (
    TaskStatus.WORKING,
    TaskStatus.SLEEPING,
    TaskStatus.AGENT_FINISHED,
    TaskStatus.NEEDS_ATTENTION,
    TaskStatus.ERROR,
)


def _do_canned_reply(
    name: str, message: str, label: str, confirmation: str | None = None
) -> None:
    """Send a fixed MESSAGE to a task, if its status allows a reply at all.

    ``confirmation`` is a ``{name}`` format string; when given it replaces
    the server's confirmation line.
    """
    client = _client()
    resp = client.get_task(name)
    if _check_error(resp):
        raise SystemExit(1)
    t = resp["task"]
    task_name = t["name"]
    status = TaskStatus(t["status"])
    if status not in CANNED_REPLY_STATUSES:
        allowed = ", ".join(s.value for s in CANNED_REPLY_STATUSES)
        console.print(
            f"[yellow]Task [bold]{task_name}[/bold] is {status.value}. "
            f"{label} only works on tasks whose status is one of: {allowed}.[/yellow]"
        )
        return
    _do_reply(
        task_name,
        message,
        confirmation=confirmation.format(name=task_name) if confirmation else None,
        # Not typed against this task's last tail, so an ``@3`` is literal.
        expand_at_refs=False,
    )


# ── task tap ─────────────────────────────────────────────────────────


def _fetch_tap_message(client: Client) -> str:
    """Return the tap message in effect on the connected server."""
    resp = client.get_canned_messages()
    if _check_error(resp):
        raise SystemExit(1)
    return resp["tap"]


def _do_tap(name: str) -> None:
    _do_canned_reply(name, _fetch_tap_message(_client()), "Tap")


@task_group.command("tap")
@click.argument("name", shell_complete=_complete_task_names)
def task_tap(name: str) -> None:
    """Ask any live task's agent for a status update."""
    _do_tap(name)


# ── task cancel ──────────────────────────────────────────────────────

CANCEL_CONFIRMATION = (
    "Retracted the user's last message to {name} and told the agent to stop "
    "that work."
)


def _do_cancel(name: str) -> None:
    _do_canned_reply(name, CANCEL_MESSAGE, "Cancel", CANCEL_CONFIRMATION)


@task_group.command("cancel")
@click.argument("name", shell_complete=_complete_task_names)
def task_cancel(name: str) -> None:
    """Retract the message you last sent to a task and tell the agent to stop acting on it."""
    _do_cancel(name)


# ── task sleep ───────────────────────────────────────────────────────

_SLEEP_SECOND_UNITS = frozenset({"s", "sec", "second", "seconds"})
_SLEEP_MINUTE_UNITS = frozenset({"m", "min", "mins", "minute", "minutes"})
_SLEEP_HOUR_UNITS = frozenset({"h", "hr", "hrs", "hour", "hours"})
_SLEEP_DURATION_RE = re.compile(r"^(\d+\.?\d*|\.\d+)([A-Za-z]*)$")


def _parse_sleep_duration(value: str) -> int:
    """Parse a sleep duration like ``300s``, ``5m``, ``2h``, or ``1.5h``.

    The number may be an integer or a decimal (e.g. ``1.5h`` → 5400s). No
    whitespace is allowed between the number and the unit. A bare number
    is interpreted as seconds. Returns the duration in whole seconds
    (rounded to the nearest second).
    """
    match = _SLEEP_DURATION_RE.match(value)
    if not match:
        raise ValueError(
            f"invalid duration {value!r}: expected e.g. '300', '300s', '5m', '1.5h'"
        )
    number = float(match.group(1))
    unit = match.group(2).lower()
    if unit == "" or unit in _SLEEP_SECOND_UNITS:
        multiplier = 1
    elif unit in _SLEEP_MINUTE_UNITS:
        multiplier = 60
    elif unit in _SLEEP_HOUR_UNITS:
        multiplier = 3600
    else:
        raise ValueError(
            f"invalid duration unit {match.group(2)!r} in {value!r}: "
            "use s/sec/second(s), m/min(s)/minute(s), or h/hr(s)/hour(s)"
        )
    return int(round(number * multiplier))


def _do_sleep(name: str, duration: str, description: str | None = None) -> None:
    try:
        seconds = _parse_sleep_duration(duration)
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        raise SystemExit(1)
    if seconds <= 0:
        console.print("[red]duration must be positive[/red]")
        raise SystemExit(1)
    client = _client()
    options = {"description": description} if description is not None else {}
    resp = client.sleep_task(name, seconds, **options)
    if resp.get("confirm_reply_every"):
        _confirm_reply_every_override(resp)
        resp = client.sleep_task(name, seconds, override_reply_every=True, **options)
    if _check_error(resp):
        raise SystemExit(1)
    task_name = resp.get("name", name)
    console.print(
        f"[green]Told [bold]{task_name}[/bold] to sleep {seconds}s and report back.[/green]"
    )


@task_group.command("sleep")
@click.argument("name", shell_complete=_complete_task_names)
@click.argument("duration")
@click.option("-d", "--description", default=None,
              help="Instructions to follow after waking up, before reporting back.")
def task_sleep(name: str, duration: str, description: str | None) -> None:
    """Tell a NEEDS_ATTENTION / AGENT_FINISHED task to sleep for DURATION and report back.

    DURATION accepts an integer or decimal with an optional unit suffix
    (no whitespace): e.g. ``300``, ``300s``, ``5m``, ``2h``, ``1.5h``.
    Bare numbers are seconds. Unit aliases: seconds = s/sec/second/seconds,
    minutes = m/min/mins/minute/minutes, hours = h/hr/hrs/hour/hours.
    """
    _do_sleep(name, duration, description)


# ── task kill ────────────────────────────────────────────────────────

@task_group.command("kill")
@click.argument("name", shell_complete=_complete_task_names)
def task_kill(name: str) -> None:
    """Kill a WORKING or SLEEPING agent and move its task to ERROR."""
    resp = _client().kill_task(name)
    if _check_error(resp):
        raise SystemExit(1)
    task_name = resp.get("name", name)
    console.print(f"[green]Agent for [bold]{task_name}[/bold] killed. Task set to ERROR.[/green]")


# ── task rename ─────────────────────────────────────────────────────

def _do_rename(old_name: str, new_name: str, description: str | None = None) -> None:
    resp = _client().rename_task(old_name, new_name)
    if _check_error(resp):
        raise SystemExit(1)
    console.print(
        f"[green]Renamed [bold]{resp['old_name']}[/bold] → [bold]{resp['new_name']}[/bold][/green]"
    )
    if description is not None:
        _do_reply(resp["new_name"], description)


@task_group.command("rename")
@click.argument("old_name", shell_complete=_complete_task_names)
@click.argument("new_name")
@click.option("-d", "--description", default=None,
              help="Reply to send to the task right after renaming.")
def task_rename(old_name: str, new_name: str, description: str | None) -> None:
    """Rename a task."""
    _do_rename(old_name, new_name, description)


# ── task alias ──────────────────────────────────────────────────────

def _do_set_alias(name: str, new_alias: str) -> None:
    resp = _client().set_alias(name, new_alias)
    if _check_error(resp):
        raise SystemExit(1)
    console.print(
        f"[green]Alias for [bold]{resp['name']}[/bold] set to "
        f"[bold]{resp['alias']}[/bold].[/green]"
    )


@task_group.command("alias")
@click.argument("name", shell_complete=_complete_task_names)
@click.argument("new_alias")
def task_alias(name: str, new_alias: str) -> None:
    """Set the two-letter alias of an active task."""
    _do_set_alias(name, new_alias)


# ── task notes ──────────────────────────────────────────────────────

def _notes_usage_error(
    note: str | None, append: str | None, clear: bool, editor: bool,
) -> str | None:
    """Reject note/-a/-c/-e combinations that name two different intentions.

    Each of the four says what the note should become, so any pair of them is
    a contradiction rather than a refinement. Caught here instead of on the
    server: these are mistakes about the command line, not about the data.

    Giving *none* of them is not a mistake: with nothing to set, add or
    clear, editing the note the task already has is the only thing left for
    the command to mean, so a bare ``ilan notes NAME`` opens the editor.
    """
    if editor and clear:
        return "-e opens the note for editing and -c clears it; use one or the other."
    if editor and append is not None:
        return "-e opens the note for editing and -a adds to it; use one or the other."
    if editor and note is not None:
        return "-e takes no note: it opens the current one in your editor."
    if clear and append is not None:
        return "-c clears the note and -a adds to it; use one or the other."
    if clear and note is not None:
        return "-c takes no note: it clears the task's note. Drop the text to clear."
    if append is not None and note is not None:
        return "Pass the text to append to -a, not as a second argument as well."
    return None


def _do_edit_notes(name: str) -> None:
    """Edit a task's note in the configured editor, prefilled with it."""
    editor = _resolve_editor()
    if editor is None:
        raise SystemExit(1)  # _resolve_editor said what was wrong
    resp = _client().get_task(name)
    if _check_error(resp):
        raise SystemExit(1)
    current = (resp["task"].get("notes") or "").strip()

    edited = _edit_text_in_editor(
        editor, resp["task"]["name"], current,
        kind="note", abandoned="the note is unchanged.",
    )
    if edited is None:
        # The editor could not run or reported an abandoned edit. Nothing was
        # saved, so exiting 0 here would let `ilan notes t -e && …` claim the
        # note was written. _edit_text_in_editor has already said which it was.
        raise SystemExit(1)
    edited = edited.strip()
    if edited == current:
        console.print(f"[dim]Note for {resp['task']['name']} unchanged.[/dim]")
        return
    _apply_notes(name, edited)


def _apply_notes(name: str, text: str, *, appending: bool = False) -> None:
    """Send the note to the server and report what the task now carries."""
    resp = _client().set_notes(name, text, append=appending)
    if _check_error(resp):
        raise SystemExit(1)
    if resp.get("truncated"):
        # Trimmed, not swallowed: the note was saved, so this is a note about
        # what is missing rather than an error, and it comes first so it is
        # not lost under the text that did fit.
        console.print(
            f"[yellow]Note was longer than {MAX_NOTES_LENGTH} characters; kept "
            "the front and dropped the rest.[/yellow]"
        )
    if not resp.get("notes"):
        console.print(f"[green]Note for [bold]{resp['name']}[/bold] cleared.[/green]")
        return
    line = Text()
    line.append("Note for ", style="green")
    line.append(resp["name"], style="bold green")
    # On an append the whole note is what matters, not the fragment just added,
    # so both paths print the note as it now stands.
    line.append(" now reads " if appending else " set to ", style="green")
    line.append(resp["notes"], style=NOTES_STYLE)
    console.print(line)


def _do_set_notes(
    name: str,
    note: str | None,
    append: str | None = None,
    clear: bool = False,
    editor: bool = False,
) -> None:
    if err := _notes_usage_error(note, append, clear, editor):
        console.print(f"[red]{err}[/red]")
        raise SystemExit(1)
    # Widened only after the checks above, which are phrased around the flag
    # the user actually typed: `-c` alone must still read as "-c takes no
    # note", not as a clash with an editor they never asked for.
    if editor or (note is None and append is None and not clear):
        _do_edit_notes(name)
        return
    appending = append is not None
    # Clearing is an empty note: the server already reads that as "remove it",
    # so -c needs no separate route.
    text = "" if clear else (append if appending else note)
    assert text is not None
    _apply_notes(name, text.strip(), appending=appending)


# Built as an f-string rather than written as a docstring so the limit quoted
# in `--help` can only ever be the limit the server enforces.
_NOTES_HELP = (
    "Write the note shown beside a task in ilan ls / ilan dashboard. "
    "With no note and no flag, the task's current note opens in your editor, "
    "the same as -e. Give a note to replace what the task carried before, so "
    'correcting one is just writing it again; an empty note ("") or -c clears '
    "it, and -a TEXT adds to the note already there. Leading and trailing "
    "whitespace is always stripped, and a note longer than "
    f"{MAX_NOTES_LENGTH} characters is cut down to its first "
    f"{MAX_NOTES_LENGTH}."
)
_APPEND_HELP = (
    "Add TEXT to the end of the task's current note, separated by a single "
    "space, instead of replacing it."
)
_CLEAR_HELP = "Clear the task's note. Takes no text of its own."
_EDITOR_HELP = (
    "Edit the task's note in the `editor` from your config, prefilled with "
    "the note it already has. Takes no text of its own, and is what a bare "
    "`ilan notes NAME` already does."
)


@task_group.command("notes", help=_NOTES_HELP)
@click.argument("name", shell_complete=_complete_task_names)
@click.argument("note", required=False, default=None)
@click.option("-a", "--append", "append", default=None, metavar="TEXT",
              help=_APPEND_HELP)
@click.option("-c", "--clear", "clear", is_flag=True, help=_CLEAR_HELP)
@click.option("-e", "--editor", "editor", is_flag=True, help=_EDITOR_HELP)
def task_notes(
    name: str, note: str | None, append: str | None, clear: bool, editor: bool,
) -> None:
    """Write the note shown beside a task in ilan ls / ilan dashboard."""
    _do_set_notes(name, note, append=append, clear=clear, editor=editor)


# Singular and plural are the same command. Which one comes to mind depends on
# whether you are writing one note or thinking of the task's notes, and
# guessing wrong should not cost the user a round trip.
task_group.add_command(task_notes, "note")


# ── task branch ─────────────────────────────────────────────────────

_BTW_SUFFIX = (
    "\n\n---\n"
    "This is a quick side question in a separate branch. Focus only on the "
    "user's instruction above; use the inherited conversation as background. "
    "Earlier requests and ongoing jobs remain the parent task's responsibility. "
    "Do not resume that work or continue monitoring, managing, or waiting for "
    "those jobs unless the instruction above explicitly asks you to. "
    "Answer the current request directly, then stop."
)


def _do_branch(
    old_name: str,
    new_name: str | None,
    file_path: str | None,
    description: str | None,
    instruction: str | None = None,
    *,
    side_question: bool = False,
    level: str | None = None,
    engine: str | None = None,
) -> None:
    if instruction is not None:
        if any(value is not None for value in (new_name, file_path, description)):
            console.print(
                '[red]A bare instruction takes no flags. Use '
                '-d "…" to combine options, or -f FILE '
                'to read the assignment from a file.[/red]'
            )
            raise SystemExit(1)
        description = instruction
    if (file_path is None) == (description is None):
        console.print(
            "[red]Exactly one of --file / --description (or a bare INSTRUCTION) "
            "must be provided.[/red]"
        )
        raise SystemExit(1)
    message = Path(file_path).read_text() if file_path is not None else description
    assert message is not None
    if not message.strip():
        console.print("[red]The child's first assignment must not be empty.[/red]")
        raise SystemExit(1)

    if _line_number_enabled():
        message = _expand_at_refs(message, cfg.load_last_tail(old_name))

    # Validate and expand only the user's assignment; the suffix must never
    # turn a missing assignment into a branch or become part of an @N quote.
    client = _client()
    if side_question:
        message += _BTW_SUFFIX
        resp = client.btw_task(old_name, message)
    else:
        if level is None and engine is None:
            resp = client.branch_task(old_name, new_name, message)
        else:
            options = {}
            if level is not None:
                options["level"] = level
            if engine is not None:
                options["engine"] = engine
            resp = client.branch_task(old_name, new_name, message, **options)
    if _check_error(resp):
        raise SystemExit(1)
    # Report the returned name; ordinary unnamed branches are named by the server.
    child = str(resp.get("name") or new_name or "")
    parent = resp.get("parent_name", old_name)
    # The level is named because it is not always the parent's: a side
    # question starts at low whatever the parent runs at.
    level = resp.get("reasoning")
    style = REASONING_STYLES.get(level or "", "")
    suffix = f" Reasoning level: [{style}]{level}[/{style}]." if style else ""
    console.print(
        f"[green]Branched [bold]{child}[/bold] from [bold]{parent}[/bold].{suffix}[/green]"
    )
    _print_burnable_hint(child)


@task_group.command("branch")
@click.argument("old_name", shell_complete=_complete_task_names)
@click.argument("instruction", required=False, default=None)
@click.option("-n", "--name", "new_name", default=None,
              help="Short name for the branched (new) task. Omit it to get a "
                   f"generated burnable {BURNABLE_PREFIX}… name.")
@click.option("-f", "--file", "file_path", type=click.Path(exists=True), default=None,
              help="Path to a file containing the child task's first assignment.")
@click.option("-d", "--description", default=None,
              help="Inline first assignment for the child task.")
@click.option("-e", "--editor", is_flag=True,
              help="Write the child's first assignment in the configured editor.")
@click.option("--level", default=None,
              type=click.Choice(REASONING_LEVELS, case_sensitive=False),
              help="Set the child's reasoning level from its first answer on.")
@click.option("--gemini", is_flag=True, help="Run the child on Antigravity.")
@click.option("--codex", is_flag=True, help="Run the child on Codex.")
@click.option("--claude", is_flag=True, help="Run the child on Claude Code.")
def task_branch(
    old_name: str, instruction: str | None, new_name: str | None,
    file_path: str | None, description: str | None, editor: bool, level: str | None,
    codex: bool, claude: bool, gemini: bool,
) -> None:
    """Branch a new task from OLD_NAME (or an alias), inheriting its full context.

    A bare INSTRUCTION is the quick form: a burnable child with no flags.
    Use -d "…", -f FILE or -e to combine the assignment with -n or --level.
    --level overrides the inherited reasoning level (low, medium or max).
    --codex, --gemini or --claude selects the child's backend; otherwise it is inherited.
    These backend flags are mutually exclusive and combine with -e and --level.

    Without ``-n`` the child is given a random burnable name (e.g.
    ``xxx-cat-likes-fin``): ``ilan done`` / ``ilan discard`` delete such a task
    instead of closing it. Rename it to keep it.
    """
    if gemini and (codex or claude):
        raise click.UsageError("--gemini, --codex and --claude are mutually exclusive.")
    if codex and claude:
        raise click.UsageError("--codex and --claude are mutually exclusive.")
    engine = next((name for name, enabled in (
        (ENGINE_GEMINI, gemini), (ENGINE_CODEX, codex), (ENGINE_CLAUDE, claude),
    ) if enabled), None)
    if instruction is not None and (level is not None or engine is not None):
        raise click.UsageError('Use -d "…", -f FILE or -e with backend or level flags.')
    if editor:
        if any(value is not None for value in (instruction, file_path, description)):
            raise click.UsageError("-e cannot be combined with INSTRUCTION, -d or -f.")
        editor_argv = _resolve_editor()
        if editor_argv is None:
            raise SystemExit(1)
        resp = _client().get_task(old_name)
        if _check_error(resp):
            raise SystemExit(1)
        written = _edit_text_in_editor(
            editor_argv, resp["task"]["name"],
            _editor_reminder("branching from", resp["task"]), kind="instruction",
            abandoned="no branch was created.",
            compose=True,
        )
        if written is None:
            raise SystemExit(1)
        description = _strip_editor_comments(written)
        if not description:
            console.print("[yellow]Empty instruction; no task created.[/yellow]")
            return
    _do_branch(
        old_name, new_name, file_path, description, instruction,
        level=level.lower() if level else None,
        engine=engine,
    )


@task_group.command("btw", add_help_option=False, options_metavar="")
@click.argument("old_name", shell_complete=_complete_task_names)
@click.argument("instruction", required=False, default=None)
@click.option("-e", "--editor", is_flag=True,
              help="Write the side question in the configured editor.")
def task_btw(old_name: str, instruction: str | None, editor: bool) -> None:
    """Ask a quick side question using OLD_NAME's context (or an alias).

    Works like branch, with an added instruction to focus on this request,
    leave earlier work and ongoing jobs to the parent, and stop after answering.

    Pass INSTRUCTION inline, or use -e to write it in the configured editor.
    Empty editor content creates no task. The child is named
    xxx-<parent-name>-btw using the parent's full name, even when OLD_NAME
    is an alias. If taken, the name gets -2, -3, and so on until available.
    Done and discard delete the child; rename it to keep it.
    """
    if editor and instruction is not None:
        console.print("[red]-e takes no message: it opens your editor to write one.[/red]")
        raise SystemExit(1)
    if not editor and instruction is None:
        raise click.UsageError("Provide INSTRUCTION or use -e to write it in your editor.")
    if editor:
        editor_argv = _resolve_editor()
        if editor_argv is None:
            raise SystemExit(1)
        resp = _client().get_task(old_name)
        if _check_error(resp):
            raise SystemExit(1)
        written = _edit_text_in_editor(
            editor_argv, resp["task"]["name"], "", kind="instruction",
            abandoned="no side question was created.",
        )
        if written is None:
            raise SystemExit(1)
        instruction = written.strip()
        if not instruction:
            console.print("[yellow]Empty instruction; no task created.[/yellow]")
            return
    _do_branch(
        old_name, None, None, None, instruction,
        side_question=True,
    )


# ── task attach ─────────────────────────────────────────────────────

def _do_attach(name: str) -> None:
    client = _client()

    if client.is_remote:
        console.print(
            "[red]ilan attach can only be run from the host machine "
            "where the ilan server is running.[/red]"
        )
        raise SystemExit(1)

    resp = client.get_task(name)
    if _check_error(resp):
        raise SystemExit(1)

    t = resp["task"]
    if not (session_id := t.get("session_id")):
        console.print(f"[yellow]Task [bold]{t['name']}[/bold] has no session yet.[/yellow]")
        raise SystemExit(1)

    status = TaskStatus(t["status"])
    if status.is_running:
        console.print(
            f"[yellow]Task [bold]{t['name']}[/bold] is {status.value}. "
            f"Kill the agent first with [bold]ilan task kill {t['name']}[/bold].[/yellow]"
        )
        raise SystemExit(1)

    engine = t.get("engine") or DEFAULT_ENGINE
    backend = BACKENDS[engine]()

    if not backend.find_session_log(session_id):
        console.print(
            f"[yellow]Session [bold]{session_id}[/bold] for task [bold]{t['name']}[/bold] "
            f"not found on disk. The session may have been lost when the agent was killed.[/yellow]"
        )
        raise SystemExit(1)

    workdir = cfg.get_workdir()
    console.print(f"Attaching to session [bold]{session_id}[/bold] for task [bold]{t['name']}[/bold]…")
    os.chdir(workdir)
    # Only a maxed task overrides the default, and ``max_tag`` is the server's
    # own verdict on that. Gating on it also keeps a server still running older
    # code (between ``ilan update`` and a restart) from handing this backend's
    # CLI the other backend's stale max pin.
    model = t.get("model") if t.get("max_tag") else None
    try:
        argv = backend.build_attach_command(
            session_id, model,
            effort=backend_effort(engine, t.get("reasoning"), maxed=bool(model)),
        )
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    os.execvp(argv[0], argv)


@task_group.command("attach")
@click.argument("name", shell_complete=_complete_task_names)
def task_attach(name: str) -> None:
    """Attach to a task's agent session (Claude Code, Codex or Gemini) interactively."""
    _do_attach(name)


# ── task log / logs ──────────────────────────────────────────────────

def _print_log_path(name: str) -> None:
    resp = _client().get_log_path(name)
    if _check_error(resp):
        raise SystemExit(1)
    click.echo(resp["path"])


def _open_log(name: str, *, path: bool = False) -> None:
    if path:
        _print_log_path(name)
        return

    client = _client()
    task_resp = client.get_task(name)
    if _check_error(task_resp):
        raise SystemExit(1)
    task_name = task_resp["task"]["name"]

    resp = client.get_logs(name)
    if _check_error(resp):
        raise SystemExit(1)

    logs = resp["logs"]
    if not logs:
        console.print("[yellow]No logs yet for this task.[/yellow]")
        return

    lines: list[str] = [f"# Task: {task_name}", ""]
    for i, entry in enumerate(logs):
        label = "User" if entry["role"] == "user" else "Assistant"
        ts = _format_ts(entry["timestamp"]) if entry.get("timestamp") else ""
        if i > 0:
            lines.append("---")
            lines.append("")
        lines.append(f"## {label} — {ts}")
        lines.append("")
        lines.append(entry["content"])
        lines.append("")

    editor = _resolve_editor()
    if editor is None:
        raise SystemExit(1)  # _resolve_editor said what was wrong
    readonly_flags: dict[str, list[str]] = {
        "vim": ["-R"], "vi": ["-R"], "nvim": ["-R"],
        "nano": ["-v"],
    }

    with tempfile.NamedTemporaryFile(mode="w", suffix=f"-{task_name}.md", delete=False) as tmp:
        tmp.write("\n".join(lines))
        tmp_path = tmp.name

    program = os.path.basename(editor[0])
    cmd = [*editor, *readonly_flags.get(program, []), tmp_path]
    subprocess.run(cmd)


@task_group.command("log")
@click.argument("name", shell_complete=_complete_task_names)
@click.option("-p", "--path", is_flag=True, help="Print the log file path instead of opening it.")
def task_log(name: str, path: bool) -> None:
    """Open task logs in the configured editor."""
    _open_log(name, path=path)


@task_group.command("logs")
@click.argument("name", shell_complete=_complete_task_names)
@click.option("-p", "--path", is_flag=True, help="Print the log file path instead of opening it.")
def task_logs(name: str, path: bool) -> None:
    """Alias for 'ilan task log'."""
    _open_log(name, path=path)


# ── task open ────────────────────────────────────────────────────────

def _do_open(name: str) -> None:
    resp = _client().get_history_url(name)
    if _check_error(resp):
        raise SystemExit(1)
    if not (url := resp.get("url")):
        console.print(
            f"[yellow]Task '{name}' has no history page yet.[/yellow]"
        )
        return
    console.print(f"Opening {url}")
    webbrowser.open(url)


@task_group.command("open")
@click.argument("name", shell_complete=_complete_task_names)
def task_open(name: str) -> None:
    """Open the task's Gist history page in the default browser."""
    _do_open(name)


# ── task copy ────────────────────────────────────────────────────────

# Clipboard writers to try in order, each reading the text on stdin. They
# run on the machine where `ilan` was typed, so a client copies to its own
# clipboard, never the server's.
_CLIPBOARD_COMMANDS: tuple[tuple[str, ...], ...] = (
    ("pbcopy",),
    ("wl-copy",),
    ("xclip", "-selection", "clipboard"),
    ("xsel", "--clipboard", "--input"),
    ("clip.exe",),
)


def _copy_to_clipboard(text: str) -> bool:
    """Put *text* on the local clipboard; ``False`` if no writer worked."""
    for command in _CLIPBOARD_COMMANDS:
        if shutil.which(command[0]) is None:
            continue
        try:
            subprocess.run(command, input=text, text=True, check=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            continue
        return True
    return False


def _do_copy(name: str) -> None:
    resp = _client().get_task(name)
    if _check_error(resp):
        raise SystemExit(1)
    url = (resp["task"].get("gist_url") or "").strip()
    if not url:
        console.print(f"[red]Task {resp['task']['name']} has no GitHub Gist yet.[/red]")
        raise SystemExit(1)
    if not _copy_to_clipboard(url):
        console.print(
            "[red]Could not reach a clipboard: install pbcopy, wl-copy, "
            "xclip, or xsel.[/red]"
        )
        raise SystemExit(1)
    console.print(f"[green]Copied {url}[/green]")


@task_group.command("copy")
@click.argument("name", shell_complete=_complete_task_names)
def task_copy(name: str) -> None:
    """Copy the task's GitHub Gist link to the local clipboard."""
    _do_copy(name)


# ── task bookmark / bookmarks ────────────────────────────────────────

# How many bookmarks `ilan bookmarks` lists across all tasks when no `-n` is
# given: the reach of `ilan latest`, for the same reason.
BOOKMARKS_COUNT_DEFAULT = 10
# A bookmark has three parts, each in its own hue: the time in green, like
# the dashboard's clock; the link in the bright blue Rich draws Markdown
# links in, underlined as links are; and the summary in the style the
# listings give the same one-line summary (`ONE_LINER_STYLE`).
BOOKMARK_TIME_STYLE = "green"
BOOKMARK_LINK_STYLE = "underline bright_blue"
# What a bookmark's link shows in place of its URL, as `[Link](url)` does.
BOOKMARK_LINK_TEXT = "Link"
# Between the parts of a bookmark's first line, as between `ilan info`'s fields.
BOOKMARK_SEPARATOR = "  "
# The bookmark's hash follows its link. Its unique prefix, the part you type
# to name the bookmark, is underlined and magenta, a hue nothing else on the
# line uses; the rest of the hash is grey, there only to make it whole.
BOOKMARK_HASH_PREFIX_STYLE = "underline magenta"
BOOKMARK_HASH_REST_STYLE = "grey50"
# What a BOOKMARK_HASH argument may be made of, once lowercased.
_BOOKMARK_HASH_RE = re.compile(r"^[0-9a-f]+$")


def _bookmark_link(url: str, *, terminal: bool) -> Text:
    """A bookmark's link, shown the way Markdown renders ``[Link](url)``.

    In a terminal that is the word ``Link`` carrying the URL as a hyperlink,
    so the long Gist URL sits inside it instead of sprawling across the line.
    Piped or redirected there is nothing to click, so the Markdown itself is
    printed, URL included.
    """
    text = Text()
    if terminal:
        # A span rather than the base style, so the hyperlink and underline
        # stop at the word instead of running on through the cell's padding.
        # The URL goes last: Rich reads the word after `link` as the URL.
        text.append(BOOKMARK_LINK_TEXT, style=f"{BOOKMARK_LINK_STYLE} link {url}")
    else:
        text.append(f"[{BOOKMARK_LINK_TEXT}]({url})", style=BOOKMARK_LINK_STYLE)
    return text


def _bookmark_hash_text(bookmark: dict) -> Text:
    """A bookmark's hash, its unique prefix set apart from the rest."""
    full = bookmark.get("hash") or ""
    prefix = bookmark.get("prefix") or full[:MIN_BOOKMARK_PREFIX]
    text = Text()
    text.append(prefix, style=BOOKMARK_HASH_PREFIX_STYLE)
    text.append(full[len(prefix):], style=BOOKMARK_HASH_REST_STYLE)
    return text


def _bookmark_lines(bookmark: dict, *, terminal: bool, with_task: bool) -> list[Text]:
    """The lines one bookmark prints as.

    The first holds its time, then its task's name when asked for, then its
    link and its hash. The summary follows on a line of its own: it can run
    long, and there it has the whole width to wrap in. A bookmark without a
    summary is its first line alone.
    """
    head = [
        Text(
            _format_date_minute(bookmark.get("created_at") or ""),
            style=BOOKMARK_TIME_STYLE,
        ),
    ]
    if with_task:
        engine = bookmark.get("engine") or DEFAULT_ENGINE
        name_style = f"bold {ENGINE_NAME_STYLE.get(engine, '')}".strip()
        head.append(Text(bookmark["task"], style=name_style))
    head.append(_bookmark_link(bookmark["url"], terminal=terminal))
    head.append(_bookmark_hash_text(bookmark))
    lines = [Text(BOOKMARK_SEPARATOR).join(head)]
    if summary := (bookmark.get("summary") or "").strip():
        lines.append(Text(summary, style=ONE_LINER_STYLE))
    return lines


def _print_bookmarks(bookmarks: list[dict], *, with_task: bool) -> None:
    """Print bookmarks in the order given, which the server makes newest first.

    A blank line separates each bookmark from the next. In a terminal a long
    summary wraps at the window's edge; piped or redirected nothing wraps, so
    every line stays whole for `grep` and each link's Markdown stays intact.
    """
    terminal = console.is_terminal
    for position, bookmark in enumerate(bookmarks):
        if position:
            console.print()
        for line in _bookmark_lines(bookmark, terminal=terminal, with_task=with_task):
            console.print(line, soft_wrap=not terminal)


def _check_bookmark_error(resp: dict) -> bool:
    """``_check_error``, plus an explanation for a server without bookmarks.

    ``ilan update`` installs the new CLI without restarting the server, and
    a server that predates bookmarks answers their routes with its bare
    route-miss error. A missing task reads ``Task NAME not found`` instead,
    so the two cannot be confused.
    """
    if resp.get("error") == "Not found":
        console.print(
            "[yellow]The server predates bookmarks. Restart it with "
            "ilan server restart, then try again.[/yellow]"
        )
        return True
    return _check_error(resp)


def _do_bookmark(name: str) -> None:
    resp = _client().add_bookmark(name)
    if _check_bookmark_error(resp):
        raise SystemExit(1)
    line = Text()
    if resp.get("replaced"):
        line.append("Updated the bookmark of the latest reply of ", style="green")
    else:
        line.append("Bookmarked the latest reply of ", style="green")
    line.append(resp["name"], style="bold green")
    line.append(f" ({resp['count']} of {resp['limit']}).", style="green")
    console.print(line)
    for old in resp.get("evicted") or []:
        console.print(Text(
            f"Removed the oldest bookmark, {old.get('hash', '')} from "
            f"{_format_date_minute(old.get('created_at') or '')}, "
            f"to keep {resp['limit']}.",
            style="yellow",
        ))
    _print_bookmarks([resp["bookmark"]], with_task=False)


def _do_bookmarks(name: str | None, num: int | None) -> None:
    client = _client()
    if name is not None:
        resp = client.get_bookmarks(name)
        if _check_bookmark_error(resp):
            raise SystemExit(1)
        if not (bookmarks := resp.get("bookmarks") or []):
            console.print(Text(f"Task {resp['name']} has no bookmarks yet.", style="dim"))
            return
        _print_bookmarks(bookmarks, with_task=False)
        return
    resp = client.list_bookmarks(num or BOOKMARKS_COUNT_DEFAULT)
    if _check_bookmark_error(resp):
        raise SystemExit(1)
    if not (bookmarks := resp.get("bookmarks") or []):
        console.print(Text("No bookmarks yet.", style="dim"))
        return
    _print_bookmarks(bookmarks, with_task=True)


_BOOKMARK_SUMMARY = "Bookmark a task's latest reply."
_BOOKMARK_DETAILS = (
    "Saves the link to that reply's comment on the task's GitHub Gist, "
    "together with the task's current one-line summary (left empty if there "
    "is none yet). Needs Gist mirroring: without a github-token the bookmark "
    "is refused. A branched task is refused too until it has replied since "
    f"it was branched. A task keeps its {MAX_BOOKMARKS} newest bookmarks, so "
    "a new one past that removes the oldest, and bookmarking the same reply "
    "again updates its bookmark, hash and all, instead of adding another. "
    "'ilan bookmarks NAME' lists them."
)
_BOOKMARKS_SUMMARY = "List the bookmarks of a task or of all tasks."
_BOOKMARKS_DETAILS = (
    "Newest first, two lines each: the time it was saved, its link and its "
    "hash, then its one-line summary, with a blank line between bookmarks. "
    "The underlined start of a hash is the shortest part of it that no other "
    "bookmark shares, and names the bookmark for 'ilan bookmark-open' and "
    "'ilan bookmark-rm'. With NAME, every bookmark of that task, closed tasks "
    "included. Without it, the most recent bookmarks across all tasks, each "
    "with its task's name after the time; -n says how many."
)


@task_group.command("bookmark", help=f"{_BOOKMARK_SUMMARY} {_BOOKMARK_DETAILS}")
@click.argument("name", shell_complete=_complete_task_names)
def task_bookmark(name: str) -> None:
    _do_bookmark(name)


@task_group.command("bookmarks", help=f"{_BOOKMARKS_SUMMARY} {_BOOKMARKS_DETAILS}")
@click.argument("name", required=False, default=None, shell_complete=_complete_task_names)
@click.option(
    "-n",
    "--num",
    "num",
    type=click.IntRange(min=1),
    default=None,
    help=(
        "How many bookmarks to show across all tasks "
        f"(default {BOOKMARKS_COUNT_DEFAULT}). Not with NAME."
    ),
)
def task_bookmarks(name: str | None, num: int | None) -> None:
    if name is not None and num is not None:
        raise click.UsageError(
            "-n counts bookmarks across all tasks; it cannot be used with a task name."
        )
    _do_bookmarks(name, num)


# ── bookmark-open / bookmark-rm ──────────────────────────────────────
#
# Top-level only: a bookmark is named by its hash, whichever task holds it,
# so these two take no task and have no `ilan task …` form.

def _bookmark_hash_param(ctx: click.Context, param: click.Parameter, value: str) -> str:
    """Check a BOOKMARK_HASH before any server is asked about it."""
    ref = value.strip().lower()
    if len(ref) < MIN_BOOKMARK_PREFIX or not _BOOKMARK_HASH_RE.match(ref):
        raise click.BadParameter(
            f"give at least {MIN_BOOKMARK_PREFIX} characters of a bookmark's "
            "hash (0-9, a-f), as 'ilan bookmarks' prints it."
        )
    return ref


def _do_bookmark_open(ref: str) -> None:
    resp = _client().get_bookmark(ref)
    if _check_bookmark_error(resp):
        raise SystemExit(1)
    bookmark = resp["bookmark"]
    line = Text("Opening bookmark ")
    line.append_text(_bookmark_hash_text(bookmark))
    line.append(f" of {bookmark['task']}.")
    console.print(line)
    if not webbrowser.open(bookmark["url"]):
        console.print(Text(f"Could not open a browser. The link is {bookmark['url']}", style="yellow"))
        raise SystemExit(1)


def _do_bookmark_rm(ref: str, yes: bool) -> None:
    client = _client()
    resp = client.get_bookmark(ref)
    if _check_bookmark_error(resp):
        raise SystemExit(1)
    bookmark = resp["bookmark"]
    _print_bookmarks([bookmark], with_task=True)
    if not yes and not click.confirm("Remove this bookmark permanently?", default=False):
        return
    # By the whole hash: a prefix that named one bookmark a moment ago could
    # name two by now.
    resp = client.remove_bookmark(bookmark["hash"])
    if _check_bookmark_error(resp):
        raise SystemExit(1)
    line = Text("Removed bookmark ", style="green")
    line.append_text(_bookmark_hash_text(bookmark))
    line.append(" of ", style="green")
    line.append(bookmark["task"], style="bold green")
    line.append(".", style="green")
    console.print(line)


_BOOKMARK_HASH_HELP = (
    "BOOKMARK_HASH is the hash 'ilan bookmarks' prints after a bookmark's "
    "link, or its underlined start: any first "
    f"{MIN_BOOKMARK_PREFIX} or more characters that no other bookmark's hash "
    "starts with."
)


@main.command("bookmark-open", help=f"Open a bookmark in your browser. {_BOOKMARK_HASH_HELP}")
@click.argument("bookmark_hash", metavar="BOOKMARK_HASH", callback=_bookmark_hash_param)
def bookmark_open(bookmark_hash: str) -> None:
    _do_bookmark_open(bookmark_hash)


@main.command(
    "bookmark-rm",
    help=(
        "Remove a bookmark permanently. It is shown first and you are asked "
        f"to confirm; -y skips the question. {_BOOKMARK_HASH_HELP}"
    ),
)
@click.argument("bookmark_hash", metavar="BOOKMARK_HASH", callback=_bookmark_hash_param)
@click.option("-y", "--yes", is_flag=True, help="Remove without asking.")
def bookmark_rm(bookmark_hash: str, yes: bool) -> None:
    _do_bookmark_rm(bookmark_hash, yes)


# ── task rm ──────────────────────────────────────────────────────────

@task_group.command("rm")
@click.argument("names", nargs=-1, required=True, shell_complete=_complete_task_names)
@click.option("-y", "--yes", is_flag=True, help="Skip confirmation.")
def task_rm(names: tuple[str, ...], yes: bool) -> None:
    """Remove one or more tasks and all their data."""
    client = _client()

    found: list[str] = []
    missing: list[str] = []
    for n in names:
        resp = client.get_task(n)
        if "task" in resp:
            found.append(resp["task"]["name"])
        else:
            missing.append(n)

    if missing:
        console.print(f"[yellow]Not found: {', '.join(missing)}[/yellow]")
    if not found:
        return

    if not yes and not click.confirm(
        f"Remove {len(found)} task(s): {', '.join(found)}?"
    ):
        return

    removed: list[str] = []
    failed: list[str] = []
    for n in found:
        resp = client.delete_task(n)
        if "error" in resp:
            console.print(f"[yellow]{resp['error']}[/yellow]")
            failed.append(n)
        else:
            removed.append(n)
    if removed:
        console.print(f"[green]Removed: {', '.join(removed)}[/green]")
    if failed:
        raise SystemExit(1)


main.add_command(task_rm, "remove")


# ── task done / discard ──────────────────────────────────────────────


def _burn_notice(task_name: str) -> str:
    """Message for a task the server deleted instead of closing."""
    return (
        f"Burnable task [bold]{task_name}[/bold] removed "
        f"(name starts with {BURNABLE_PREFIX})."
    )


def _do_done(names: tuple[str, ...]) -> None:
    client = _client()
    failed = False
    for name in names:
        resp = client.mark_done(name)
        if _check_error(resp):
            failed = True
            continue
        task_name = resp.get("name", name)
        if resp.get("removed"):
            console.print(f"[green]{_burn_notice(task_name)}[/green]")
        else:
            console.print(f"[green]Task [bold]{task_name}[/bold] marked DONE.[/green]")
    if failed:
        raise SystemExit(1)


def _do_discard(names: tuple[str, ...]) -> None:
    client = _client()
    failed = False
    for name in names:
        resp = client.mark_discard(name)
        if _check_error(resp):
            failed = True
            continue
        task_name = resp.get("name", name)
        if resp.get("removed"):
            console.print(f"[dim]{_burn_notice(task_name)}[/dim]")
        else:
            console.print(f"[dim]Task [bold]{task_name}[/bold] discarded.[/dim]")
    if failed:
        raise SystemExit(1)


@task_group.command("done")
@click.argument("names", nargs=-1, required=True, shell_complete=_complete_task_names)
def task_done(names: tuple[str, ...]) -> None:
    """Unpin and mark one or more tasks as DONE.

    A burnable task (one whose name starts with ``xxx-``) is deleted outright
    instead, exactly as ``ilan task rm`` would.
    """
    _do_done(names)


@task_group.command("discard")
@click.argument("names", nargs=-1, required=True, shell_complete=_complete_task_names)
def task_discard(names: tuple[str, ...]) -> None:
    """Mark one or more tasks as DISCARDED.

    A burnable task (one whose name starts with ``xxx-``) is deleted outright
    instead, exactly as ``ilan task rm`` would.
    """
    _do_discard(names)


# ── task undone / undiscard ──────────────────────────────────────────

def _do_undone(name: str) -> None:
    resp = _client().undone(name)
    if _check_error(resp):
        raise SystemExit(1)
    task_name = resp.get("name", name)
    console.print(f"[green]Task [bold]{task_name}[/bold] moved to NEEDS_ATTENTION.[/green]")


def _do_undiscard(name: str) -> None:
    resp = _client().undiscard(name)
    if _check_error(resp):
        raise SystemExit(1)
    task_name = resp.get("name", name)
    console.print(f"[green]Task [bold]{task_name}[/bold] moved to NEEDS_ATTENTION.[/green]")


@task_group.command("undone")
@click.argument("name", shell_complete=_complete_task_names)
def task_undone(name: str) -> None:
    """Move a DONE task back to NEEDS_ATTENTION.

    NAME is a task name or the number that ``ilan ls -a`` shows next to a
    closed task.
    """
    _do_undone(name)


@task_group.command("undiscard")
@click.argument("name", shell_complete=_complete_task_names)
def task_undiscard(name: str) -> None:
    """Move a DISCARDED task back to NEEDS_ATTENTION.

    NAME is a task name, an alias, or the number that ``ilan ls -a`` shows
    next to a closed task.
    """
    _do_undiscard(name)


# ── task unread ──────────────────────────────────────────────────────

def _do_unread(names: tuple[str, ...]) -> None:
    client = _client()
    failed = False
    for name in names:
        resp = client.mark_unread(name)
        if _check_error(resp):
            failed = True
        else:
            task_name = resp.get("name", name)
            console.print(f"[yellow]Task [bold]{task_name}[/bold] marked unread.[/yellow]")
    if failed:
        raise SystemExit(1)


@task_group.command("unread")
@click.argument("names", nargs=-1, required=True, shell_complete=_complete_task_names)
def task_unread(names: tuple[str, ...]) -> None:
    """Restore the unread marker on one or more tasks."""
    _do_unread(names)


# ── task pin / unpin ─────────────────────────────────────────────────

def _do_pin(name: str) -> None:
    resp = _client().pin_task(name)
    if _check_error(resp):
        raise SystemExit(1)
    task_name = resp.get("name", name)
    console.print(
        f"[green]Task [bold]{task_name}[/bold] pinned to the top of "
        f"[bold]ilan ls[/bold] / [bold]ilan dashboard[/bold].[/green]"
    )


def _do_unpin(name: str) -> None:
    resp = _client().unpin_task(name)
    if _check_error(resp):
        raise SystemExit(1)
    task_name = resp.get("name", name)
    console.print(f"[green]Task [bold]{task_name}[/bold] unpinned.[/green]")


@task_group.command("todo")
@click.argument("name", shell_complete=_complete_task_names)
def task_todo(name: str) -> None:
    """Toggle a task's one-line summary between red and yellow."""
    resp = _client().todo_task(name)
    if _check_error(resp):
        raise SystemExit(1)
    color = "red" if resp["todo"] else "yellow"
    console.print(Text(f"Task {resp.get('name', name)} summary is now {color}.", style="green"))


@task_group.command("pin")
@click.argument("name", shell_complete=_complete_task_names)
def task_pin(name: str) -> None:
    """Pin a task to the top of ilan ls / ilan dashboard."""
    _do_pin(name)


@task_group.command("unpin")
@click.argument("name", shell_complete=_complete_task_names)
def task_unpin(name: str) -> None:
    """Unpin a task."""
    _do_unpin(name)


# ── task max / unmax ─────────────────────────────────────────────────

def _do_max(name: str) -> None:
    resp = _client().max_task(name)
    if _check_error(resp):
        raise SystemExit(1)
    task_name = resp.get("name", name)
    model = resp.get("model", "")
    # A remote server can be newer than this CLI and resolve to a max model it
    # has never heard of; report the switch rather than mislabelling the model.
    tag = tag_for_max_model(model) or "MAX"
    console.print(
        f"[green]Task [bold]{task_name}[/bold] set to [{MAX_TAG_STYLE}]{tag}[/{MAX_TAG_STYLE}] "
        f"([cyan]{model}[/cyan]).[/green]"
    )


def _do_unmax(name: str) -> None:
    resp = _client().unmax_task(name)
    if _check_error(resp):
        raise SystemExit(1)
    task_name = resp.get("name", name)
    console.print(
        f"[green]Task [bold]{task_name}[/bold] reset to the default model.[/green]"
    )


@task_group.command("max")
@click.argument("name", shell_complete=_complete_task_names)
def task_max(name: str) -> None:
    """Run a task on its backend's max model.

    Fable on Claude, Astra on Codex, Carbon on Gemini: always the newest release,
    looked up at every spawn, so a maxed task follows each upgrade.
    """
    _do_max(name)


@task_group.command("unmax")
@click.argument("name", shell_complete=_complete_task_names)
def task_unmax(name: str) -> None:
    """Reset a task's model back to the config default."""
    _do_unmax(name)


# ── task level ───────────────────────────────────────────────────────

def _do_level(name: str, level: str) -> None:
    resp = _client().set_level(name, level)
    if _check_error(resp):
        raise SystemExit(1)
    task_name = resp.get("name", name)
    reasoning = resp.get("reasoning", level)
    style = REASONING_STYLES.get(reasoning, "")
    console.print(
        f"[green]Task [bold]{task_name}[/bold] set to reasoning level "
        f"[{style}]{reasoning}[/{style}] (effort: [cyan]{resp.get('effort', '')}[/cyan]).[/green]"
    )


@task_group.command("level")
@click.argument("name", shell_complete=_complete_task_names)
@click.argument("level", type=click.Choice(REASONING_LEVELS, case_sensitive=False))
def task_level(name: str, level: str) -> None:
    """Set a task's reasoning level: low, medium or max.

    Max selects max on Claude, xhigh on Codex and Neon, and high on Carbon. Takes effect from the task's next spawn.
    """
    _do_level(name, level.lower())


# ── task switch-backend ──────────────────────────────────────────────

def _choose_backend(current: str) -> str | None:
    index = VALID_ENGINES.index(current)
    with Live(console=console, transient=True, auto_refresh=False) as menu:
        while True:
            rows = ["Select backend (↑/↓, Enter, Esc)"]
            for i, engine in enumerate(VALID_ENGINES):
                marker = "❯" if i == index else " "
                suffix = " (current)" if engine == current else ""
                rows.append(f"{marker} [bold {ENGINE_NAME_STYLE[engine]}]{engine}[/]{suffix}")
            menu.update("\n".join(rows), refresh=True)
            key = click.getchar()
            if key in ("\x1b", "q"):
                return None
            if key in ("\r", "\n"):
                return VALID_ENGINES[index]
            if key in ("\x1b[A", "\x1bOA", "k"):
                index = (index - 1) % len(VALID_ENGINES)
            elif key in ("\x1b[B", "\x1bOB", "j"):
                index = (index + 1) % len(VALID_ENGINES)


def _do_switch_backend(name: str, target: str | None) -> None:
    client = _client()
    if target is None:
        if not sys.stdin.isatty():
            raise click.UsageError("Specify a backend when running non-interactively.")
        info = client.get_task(name)
        if _check_error(info):
            raise SystemExit(1)
        current = info["task"].get("engine") or DEFAULT_ENGINE
        target = _choose_backend(current)
        if target is None or target == current:
            return
    resp = client.switch_backend(name, target)
    if _check_error(resp):
        raise SystemExit(1)
    task_name = resp.get("name", name)
    from_engine = resp.get("from_engine", "")
    if from_engine == resp.get("engine"):
        return
    engine = resp.get("engine", "")
    from_style = ENGINE_NAME_STYLE.get(from_engine, "")
    to_style = ENGINE_NAME_STYLE.get(engine, "")
    console.print(
        f"[green]Task [bold]{task_name}[/bold] switched backend "
        f"[bold {from_style}]{from_engine}[/bold {from_style}] "
        f"-> [bold {to_style}]{engine}[/bold {to_style}].[/green]"
    )


@task_group.command("switch-backend")
@click.argument("name", shell_complete=_complete_task_names)
@click.argument("target", required=False, type=click.Choice(VALID_ENGINES))
def task_switch_backend(name: str, target: str | None) -> None:
    """Choose a backend interactively or specify TARGET.

    The switch is lazy: it only rewires which backend the task uses on its
    next spawn, and the task catches up on its next turn. A running task
    (WORKING or SLEEPING) cannot be switched — wait for the agent to finish
    (or kill it) first.
    Maxed tasks stay maxed and reasoning levels are preserved.
    """
    _do_switch_backend(name, target)


# ── top-level shorthands ─────────────────────────────────────────────

def _register_task_shortcut(
    name: str, *, summary: str | None = None, help: str | None = None,
) -> None:
    """Reuse a task command's callback and options with top-level help text."""
    command = copy(task_group.commands[name])
    summary = summary or command.get_short_help_str(limit=200)
    command.short_help = f"{summary} Shorthand for 'ilan task {name}'."
    command.help = help if help is not None else command.short_help
    main.add_command(command, name)


for _shortcut_name, _shortcut_summary in {
    "info": "Show task details.",
    "tail": "Show the latest task exchange.",
    "done": "Mark tasks as done.",
    "discard": "Discard tasks.",
    "undone": "Reopen a done task.",
    "undiscard": "Restore a discarded task.",
    "unread": "Mark tasks as unread.",
    "pin": "Pin a task to the top of listings.",
    "unpin": "Unpin a task.",
    "todo": "Toggle a task summary between red and yellow.",
    "max": "Use a task's max model.",
    "unmax": "Use a task's default model.",
    "level": "Set a task's reasoning level.",
    "switch-backend": "Switch a task's agent backend.",
    "rename": "Rename a task.",
    "alias": "Set a task's alias.",
    "tap": "Prompt a task to report back.",
    "cancel": "Retract a task's last instruction.",
    "sleep": "Ask a task to sleep and report back.",
    "attach": "Attach to a task's agent session.",
    "log": "Open task logs in your editor.",
    "logs": "Open task logs in your editor.",
    "open": "Open a task's history in your browser.",
    "copy": "Copy a task's Gist link to the clipboard.",
    "check-model": "Show reply model.",
}.items():
    _register_task_shortcut(_shortcut_name, summary=_shortcut_summary)

_register_task_shortcut(
    "ls",
    help="List tasks, or tail a specific task. Shorthand for 'ilan task ls'.",
)
_register_task_shortcut("add", help=_ADD_HELP)
_register_task_shortcut(
    "branch", summary="Branch a task with its existing context.", help=task_branch.help,
)
_register_task_shortcut(
    "btw", summary="Ask a side question using a task's context.", help=task_btw.help,
)
_register_task_shortcut("reply", help=_REPLY_HELP)
_register_task_shortcut(
    "notes",
    summary="Edit a task's note.",
    help=(
        "Edit a task's note. Shorthand for 'ilan task notes'. "
        "With no note and no flag it opens "
        "the current note in your editor. Pass -a TEXT to add to it instead, "
        "or -c to clear it. A note longer than "
        f"{MAX_NOTES_LENGTH} characters is cut down to its first "
        f"{MAX_NOTES_LENGTH}."
    ),
)
_register_task_shortcut(
    "bookmark",
    summary=_BOOKMARK_SUMMARY,
    help=f"{_BOOKMARK_SUMMARY} Shorthand for 'ilan task bookmark'. {_BOOKMARK_DETAILS}",
)
_register_task_shortcut(
    "bookmarks",
    summary=_BOOKMARKS_SUMMARY,
    help=f"{_BOOKMARKS_SUMMARY} Shorthand for 'ilan task bookmarks'. {_BOOKMARKS_DETAILS}",
)
main.add_command(main.commands["reply"], "re")
main.add_command(main.commands["notes"], "note")
main.add_command(main.commands["switch-backend"], "backend")


# ── dashboard ────────────────────────────────────────────────────────

def _build_dashboard_table(
    rows: list[dict], tz: ZoneInfo, show_one_liner: bool = True,
) -> Table:
    """Build a Rich Table from task rows, reusing the _do_ls format.

    A task's note rides inside the ``Name`` cell, so it is never dropped and
    never needs a column of its own.
    """
    now = datetime.now(tz)
    header = Text()
    header.append("ilan dashboard", style="bold")
    header.append("  —  refreshed at ", style="dim")
    header.append(now.strftime("%H:%M:%S %Z"), style="bold green")
    header.append("  —  ", style="dim")
    header.append("q", style="bold")
    header.append(" quit  ", style="dim")
    header.append("r", style="bold")
    header.append(" refresh", style="dim")

    # ``Reasoning`` is pinned; Name and Status split what is left equally
    # (``NAME_TO_STATUS``). Both hold prose — the note under the name, the
    # summary under the status label — so neither is favoured, and overlong
    # cells fold within their column instead of pushing it wider.
    name_share, status_share = NAME_TO_STATUS
    table = Table(title=header, expand=True, show_lines=True)
    table.add_column("(Alias) Name", style="bold", ratio=name_share)
    table.add_column("Status", ratio=status_share)
    table.add_column("Reasoning", width=REASONING_COLUMN_WIDTH)

    if not rows:
        table.add_row(*(Text("No active tasks.", style="dim"),
                        *[""] * (len(table.columns) - 1)))
        return table

    for row in rows:
        table.add_row(
            _build_name_cell(row),
            _build_status_cell(row, show_one_liner=show_one_liner),
            _build_reasoning_cell(row),
        )
    return table


def _do_dashboard() -> None:
    """Full-screen real-time task dashboard (like htop)."""
    client = _client()
    _maybe_warn_one_liner_unconfigured(client)
    interval = max(1, int(cfg.load().get("dashboard-interval", 1)))

    def fetch_and_render() -> Table:
        # Re-read the time-zone (and one-line-summary) on each render so the
        # dashboard stays in sync with `_format_ts` and the cell builders.
        # Otherwise editing `time-zone` or `one-line-summary` while the
        # dashboard is running leaves it stuck on the values loaded at startup.
        tz = ZoneInfo(str(cfg.load().get("time-zone", "US/Pacific")))
        show_one_liner = _one_liner_enabled()
        try:
            resp = client.list_tasks(show_all=False)
            rows = resp["tasks"]
        except Exception:
            rows = []
        return _build_dashboard_table(rows, tz, show_one_liner=show_one_liner)

    def _refresh(live: Live) -> None:
        live.update(fetch_and_render())

    # Put terminal in raw mode to capture single keypresses.
    fd = sys.stdin.fileno()
    old_settings = termios.tcgetattr(fd)
    try:
        tty.setcbreak(fd)
        with Live(fetch_and_render(), console=console, screen=True, refresh_per_second=1) as live:
            last_poll = time.monotonic()
            while True:
                # Check for keypress (non-blocking).
                rlist, _, _ = select.select([sys.stdin], [], [], 0.1)
                if rlist:
                    ch = sys.stdin.read(1)
                    if ch in ("q", "Q", "\x03"):  # q or Ctrl-C
                        break
                    if ch in ("r", "R"):
                        _refresh(live)
                        last_poll = time.monotonic()
                        continue

                # Auto-refresh at the configured interval.
                if time.monotonic() - last_poll >= interval:
                    _refresh(live)
                    last_poll = time.monotonic()
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)


@main.command("dashboard")
def dashboard() -> None:
    """Full-screen, real-time task dashboard (like htop)."""
    _do_dashboard()


# ── agent ────────────────────────────────────────────────────────────

# How often the open file is checked for a save while the editor runs.
_AGENT_SYNC_INTERVAL = 0.5


class _AgentFileSync:
    """Push each save of a local copy of the server's agent file back to it.

    Runs beside the editor, so it never prints: the editor owns the terminal.
    What happened is kept in ``saves`` and ``error`` for after the editor
    exits. After a failed write it stops, so a conflict is reported once
    instead of being retried on every later save.
    """

    def __init__(self, client: Client, engine: str, path: Path, base: dict) -> None:
        self._client = client
        self._engine = engine
        self._path = path
        self._sha256 = base["sha256"]
        self._content = base["content"]
        self._lock = threading.Lock()
        self.saves = 0
        self.error: str | None = None

    def sync(self) -> None:
        """Upload the local copy if it differs from what the server holds."""
        with self._lock:
            if self.error is not None:
                return
            # newline="" keeps CRLF as written, matching the server's bytes.
            with open(self._path, newline="") as f:
                content = f.read()
            if content == self._content:
                return
            try:
                resp = self._client.set_agent_file(self._engine, content, self._sha256)
            except ConnectionError as exc:
                resp = {"error": str(exc)}
            if "error" in resp:
                self.error = resp["error"]
                return
            self._sha256, self._content = resp["sha256"], content
            self.saves += 1

    def watch(self, stop: threading.Event) -> None:
        while not stop.wait(_AGENT_SYNC_INTERVAL):
            self.sync()


def _server_location(client: Client) -> str:
    """Say which machine a server-side edit applies to."""
    return (f"on the server at {client.base_url}" if client.is_remote
            else "on this machine")


def _agent_file_location(client: Client, resp: dict) -> str:
    """Name the server file about to be edited, and where it lives."""
    where = _server_location(client)
    location = resp["file"]
    if resp["symlink"]:
        location += f" (a link to {resp['path']})"
    return f"{location} {where}"


def _agent_confirm_lines(about: str, width: int) -> tuple[str | None, str]:
    """Split the confirmation into a line printed first and the question.

    The whole prompt goes on one line when it fits *width* (``[y/N]: `` and
    the answer included); otherwise *about* gets its own line above a bare
    ``Continue?``, so a long path is never broken across lines.
    """
    question = f"{about} Continue?"
    if len(question) + len(" [y/N]: y") <= width:
        return None, question
    return about, "Continue?"


def _do_agent(engine: str, yes: bool) -> None:
    editor = _resolve_editor()
    if editor is None:
        raise SystemExit(1)
    client = _client()
    resp = client.get_agent_file(engine)
    if "error" in resp:
        console.print(Text(resp["error"], style="red"))
        raise SystemExit(1)
    lead, question = _agent_confirm_lines(
        f"About to edit {_agent_file_location(client, resp)}.", console.width,
    )
    if yes or lead is not None:
        # Unwrapped, so a long path stays whole and can be copied.
        console.print(Text(lead or question.removesuffix(" Continue?")), soft_wrap=True)
    if not yes and not click.confirm(question, default=False):
        console.print("[dim]Nothing opened.[/dim]")
        return

    # The copy keeps the file's own name, so the editor picks its Markdown
    # mode and its title bar says which file is open.
    tmp_dir = Path(tempfile.mkdtemp(prefix="ilan-agent-"))
    local = tmp_dir / resp["name"]
    with open(local, "w", newline="") as f:
        f.write(resp["content"])
    syncer = _AgentFileSync(client, engine, local, resp)
    stop = threading.Event()
    watcher = threading.Thread(target=syncer.watch, args=(stop,), daemon=True)
    watcher.start()
    try:
        completed = subprocess.run([*editor, str(local)])
    except OSError as exc:
        console.print(
            f"[red]Cannot run the configured editor {editor[0]!r}: {exc}. "
            f"{_SET_EDITOR_HINT}[/red]"
        )
        completed = None
    finally:
        stop.set()
        watcher.join()
    # A save just before quitting may have landed between two checks.
    syncer.sync()

    if completed is not None and completed.returncode != 0:
        console.print(
            f"[yellow]{editor[0]} exited with {completed.returncode}.[/yellow]"
        )
    if syncer.error is not None:
        console.print(Text(syncer.error, style="red"))
        console.print(Text(f"Your edit is kept at {local}.", style="yellow"))
        raise SystemExit(1)
    shutil.rmtree(tmp_dir, ignore_errors=True)
    if syncer.saves:
        console.print(Text(f"Saved {resp['path']} on the server.", style="green"))
    else:
        console.print(f"[dim]No changes to {resp['name']}.[/dim]")


_AGENT_HELP = """\
Edit the agent instruction file in the server's ilan workdir.

--claude opens CLAUDE.md and --codex opens AGENTS.md and --gemini opens GEMINI.md; with no flag, the
server's default-backend decides. ilan first names the file and whether it
is on this machine or on a remote server, and asks before opening it
(-y skips the question). The file is always the server's, even
when the CLI talks to a remote server: ilan fetches it, opens a copy in your
configured editor, and writes every save back to the server. When the file
is a symlink, the file it points to is updated and the link is kept.

A file missing on the server is an error and nothing is created. A save is
refused if the file changed on the server since it was opened, and your
copy is kept so nothing is lost.
"""


@main.command("agent", help=_AGENT_HELP, short_help="Edit the backend instruction file on the server.")
@click.option("--claude", "engine", flag_value=ENGINE_CLAUDE, default=None,
              help="Open CLAUDE.md.")
@click.option("--gemini", "engine", flag_value=ENGINE_GEMINI, help="Open GEMINI.md.")
@click.option("--codex", "engine", flag_value=ENGINE_CODEX, help="Open AGENTS.md.")
@click.option("-y", "--yes", is_flag=True, help="Skip the confirmation.")
def agent(engine: str | None, yes: bool) -> None:
    """Edit the server's CLAUDE.md / AGENTS.md; ``_AGENT_HELP`` is the guide."""
    _do_agent(engine or "default", yes)


# ── tap-message ──────────────────────────────────────────────────────

def _save_tap_message(client: Client, message: str) -> str:
    """Store *message* on the connected server; return the one now in effect."""
    resp = client.set_tap_message(message)
    if _check_error(resp):
        raise SystemExit(1)
    return resp["tap"]


def _do_edit_tap_message() -> None:
    """Edit the connected server's tap message in the configured editor."""
    editor = _resolve_editor()
    if editor is None:
        raise SystemExit(1)  # _resolve_editor said what was wrong
    client = _client()
    current = _fetch_tap_message(client)
    edited = _edit_text_in_editor(
        editor, "ilan", current,
        kind="tap-message", abandoned="the tap message is unchanged.",
    )
    if edited is None:
        raise SystemExit(1)  # _edit_text_in_editor has already said which it was
    edited = edited.strip()
    if edited == current:
        console.print("[dim]Tap message unchanged.[/dim]")
        return
    saved = _save_tap_message(client, edited)
    where = _server_location(client)
    if len(edited) >= cfg.MIN_TAP_MESSAGE_LENGTH:
        console.print(Text(f"Tap message updated {where}.", style="green"))
        return
    reason = (f"shorter than {cfg.MIN_TAP_MESSAGE_LENGTH} characters" if edited
              else "empty")
    console.print(Text(
        f"Warning: the message was {reason}, so the default tap message was restored {where}:",
        style="yellow",
    ))
    console.print(Text(saved))


@main.group("tap-message", invoke_without_command=True,
            short_help="Edit the message that ilan tap sends.")
@click.pass_context
def tap_message_group(ctx: click.Context) -> None:
    """Edit the message that ilan tap sends, in your configured editor.

    The message belongs to the connected server, so it applies to every
    client of that server and to the web app's Tap button. Saving a message
    that is empty, only whitespace, or shorter than 3 characters restores the
    default.
    """
    if ctx.invoked_subcommand is None:
        _do_edit_tap_message()


@tap_message_group.command("restore")
def tap_message_restore() -> None:
    """Restore the default tap message on the connected server."""
    client = _client()
    restored = _save_tap_message(client, "")
    console.print(Text(
        f"Default tap message restored {_server_location(client)}:", style="green",
    ))
    console.print(Text(restored))


# ── clean ────────────────────────────────────────────────────────────

@main.command("clean")
@click.argument("duration")
@click.option("-y", "--yes", is_flag=True, help="Skip confirmation.")
def clean(duration: str, yes: bool) -> None:
    """Delete tasks whose last change is older than DURATION (e.g. 5h, 3d)."""
    delta = _parse_duration(duration)
    cutoff = datetime.now(timezone.utc) - delta

    client = _client()
    resp = client.list_tasks(show_all=True)
    rows = resp["tasks"]

    parent_names = {r["parent_name"] for r in rows if r.get("parent_name")}

    stale: list[dict] = []
    skipped_with_children: list[str] = []
    for r in rows:
        changed = r.get("status_changed_at") or r.get("created_at", "")
        if not changed:
            continue
        ts = datetime.fromisoformat(changed)
        if ts >= cutoff:
            continue
        if r["name"] in parent_names:
            skipped_with_children.append(r["name"])
            continue
        stale.append(r)

    if skipped_with_children:
        console.print(
            "[dim]Skipped (has children — remove explicitly with "
            "[bold]ilan task rm[/bold]):"
            f" {', '.join(skipped_with_children)}[/dim]"
        )

    if not stale:
        console.print(f"[dim]No tasks older than {duration}.[/dim]")
        return

    table = Table(title=f"Tasks older than {duration}")
    table.add_column("Name", style="bold")
    table.add_column("Status")
    table.add_column("Last Changed")
    for r in stale:
        label, style = display_status(
            TaskStatus(r["status"]), r.get("reply_every_seconds")
        )
        changed = _format_ts(r["status_changed_at"]) if r.get("status_changed_at") else ""
        table.add_row(r["name"], Text(label, style=style), changed)
    console.print(table)

    if not yes and not click.confirm(f"Delete {len(stale)} task(s)?"):
        console.print("[dim]Aborted.[/dim]")
        return

    for r in stale:
        client.delete_task(r["name"])
    console.print(f"[green]Deleted {len(stale)} task(s).[/green]")


# ── clear-everything ─────────────────────────────────────────────────

@main.command("clear-everything")
def clear_everything() -> None:
    """Remove ALL tasks, logs, and data. Cannot be bypassed with -y."""
    if not click.confirm(
        "This will permanently delete ALL ilan data. Are you sure?", default=False
    ):
        console.print("[dim]Aborted.[/dim]")
        return

    resp = _client().clear_everything()
    if _check_error(resp):
        raise SystemExit(1)
    console.print("[green]All data cleared.[/green]")


# ── update ──────────────────────────────────────────────────────────

def _find_repo_root() -> Path:
    """Return the git repo root for the ilan-tools source tree."""
    src_dir = Path(__file__).resolve().parent
    try:
        root = subprocess.check_output(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=src_dir,
            stderr=subprocess.DEVNULL,
        ).decode().strip()
        return Path(root)
    except Exception:
        return src_dir.parent.parent  # fallback: src/ilan -> src -> repo root


def _branch_in_other_worktree(repo: Path, branch: str) -> Path | None:
    """Return the path of another worktree where ``branch`` is checked out.

    Returns ``None`` if ``branch`` is not checked out anywhere, or if it is
    only checked out in ``repo`` itself. ``git checkout`` (with or without
    ``-B``) refuses to act on a branch that is checked out in another
    worktree, so we detect that case to fall back to a detached checkout.
    """
    result = subprocess.run(
        ["git", "worktree", "list", "--porcelain"],
        cwd=repo, capture_output=True, text=True,
    )
    if result.returncode != 0:
        return None
    target_ref = f"refs/heads/{branch}"
    try:
        repo_resolved = repo.resolve()
    except OSError:
        repo_resolved = repo
    current_worktree: str | None = None
    for line in result.stdout.splitlines():
        if line.startswith("worktree "):
            current_worktree = line[len("worktree "):].strip()
        elif line.startswith("branch "):
            ref = line[len("branch "):].strip()
            if ref == target_ref and current_worktree is not None:
                wt_path = Path(current_worktree)
                try:
                    wt_resolved = wt_path.resolve()
                except OSError:
                    wt_resolved = wt_path
                if wt_resolved != repo_resolved:
                    return wt_path
    return None


@main.command("update")
@click.argument("branch", required=False, default=None)
def update(branch: str | None) -> None:
    """Pull the latest ilan-tools from remote and reinstall.

    Optionally pass a BRANCH name to fetch and checkout that branch
    instead of pulling the current one (defaults to main).
    """
    repo = _find_repo_root()
    console.print(f"[bold]Updating ilan-tools[/bold]  ({repo})")

    # Check for uncommitted changes that would block git pull.
    result = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=repo, capture_output=True, text=True,
    )
    if result.returncode != 0:
        console.print(f"[red]git status failed:[/red] {result.stderr.strip()}")
        raise SystemExit(1)
    if dirty := [
        ln for ln in result.stdout.splitlines() if ln and not ln.startswith("??")
    ]:
        console.print("[red]Uncommitted changes in ilan-tools — commit or stash them first.[/red]")
        for ln in dirty:
            console.print(f"  {ln}")
        raise SystemExit(1)

    if branch is not None:
        # Fetch the specific branch and check it out.
        console.print(f"[dim]Fetching branch [bold]{branch}[/bold]…[/dim]")
        fetch = subprocess.run(
            ["git", "fetch", "origin", branch],
            cwd=repo, capture_output=True, text=True,
        )
        if fetch.returncode != 0:
            console.print(f"[red]git fetch failed:[/red]\n{fetch.stderr.strip()}")
            raise SystemExit(1)

        other_wt = _branch_in_other_worktree(repo, branch)
        if other_wt is not None:
            # Branch is checked out in another worktree — `git checkout` (even
            # with -B) would refuse, and we don't want to disturb that
            # worktree's HEAD anyway. Detach onto origin/<branch> so the
            # working directory matches the latest fetched code.
            console.print(
                f"[yellow]Branch [bold]{branch}[/bold] is checked out at "
                f"{other_wt}; using detached HEAD at "
                f"[bold]origin/{branch}[/bold].[/yellow]"
            )
            checkout = subprocess.run(
                ["git", "checkout", "--detach", f"origin/{branch}"],
                cwd=repo, capture_output=True, text=True,
            )
            if checkout.returncode != 0:
                console.print(f"[red]git checkout failed:[/red]\n{checkout.stderr.strip()}")
                raise SystemExit(1)
        else:
            console.print(f"[dim]Checking out [bold]{branch}[/bold]…[/dim]")
            checkout = subprocess.run(
                ["git", "checkout", branch],
                cwd=repo, capture_output=True, text=True,
            )
            if checkout.returncode != 0:
                # Branch may only exist on remote, or may exist locally but be
                # stale.  Use -B so the command works whether or not a local
                # branch with this name already exists.
                checkout = subprocess.run(
                    ["git", "checkout", "-B", branch, f"origin/{branch}"],
                    cwd=repo, capture_output=True, text=True,
                )
                if checkout.returncode != 0:
                    console.print(f"[red]git checkout failed:[/red]\n{checkout.stderr.strip()}")
                    raise SystemExit(1)
            # Pull latest for the checked-out branch. (Skipped in the
            # detached-HEAD path above because `checkout --detach
            # origin/<branch>` already lands us at the freshly-fetched tip.)
            pull = subprocess.run(
                ["git", "pull", "origin", branch],
                cwd=repo, capture_output=True, text=True,
            )
            if pull.returncode != 0:
                console.print(f"[red]git pull failed:[/red]\n{pull.stderr.strip()}")
                raise SystemExit(1)
    else:
        # Default: pull current branch (main).
        console.print("[dim]Pulling latest changes…[/dim]")
        pull = subprocess.run(
            ["git", "pull"],
            cwd=repo, capture_output=True, text=True,
        )
        if pull.returncode != 0:
            console.print(f"[red]git pull failed:[/red]\n{pull.stderr.strip()}")
            raise SystemExit(1)

    # reinstall
    console.print("[dim]Reinstalling…[/dim]")
    install = subprocess.run(
        ["uv", "pip", "install", "-e", "."],
        cwd=repo, capture_output=True, text=True,
    )
    if install.returncode != 0:
        console.print(f"[red]uv pip install failed:[/red]\n{install.stderr.strip()}")
        raise SystemExit(1)
    console.print("[green]ilan-tools updated successfully.[/green]")
