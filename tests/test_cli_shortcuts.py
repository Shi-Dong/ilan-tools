"""Tests for CLI shortcut changes: ``ilan ls <name>`` → tail, and
``ilan undone`` / ``ilan undiscard`` top-level shorthands.
"""

from __future__ import annotations

import re
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner
from rich.color import Color, ColorType
from rich.console import Console
from rich.style import Style

import ilan.cli as cli_mod
from ilan.cli import (
    _TreeNode,
    _build_tree_label,
    _resolve_row,
    main,
)
from ilan.models import ENGINE_CLAUDE, ENGINE_CODEX, ENGINE_NAME_STYLE
from ilan.task_display import (
    ALIAS_MAXED_STYLE,
    ALIAS_STYLE,
    MAX_TAG_STYLE,
    NUMBER_STYLE,
    PIN_MARKER,
    PROSE_MAX_WIDTH,
    REASONING_COLUMN_WIDTH,
    _alias_style,
    _build_concise_task_line,
    _build_name_cell,
    _format_alias,
    _is_maxed,
)


# SGR color/attribute codes, plus the OSC 8 hyperlink sequences Rich emits
# around a linked task name (``ESC ] 8 ; <params> ; <url> ESC \``).
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m|\x1b\]8;[^\x1b]*\x1b\\")


def _strip_ansi(s: str) -> str:
    """Remove ANSI escape sequences so substring asserts survive Rich styling.

    The reply hint splits its prose and the ``ilan re <handle>`` command into
    two differently-styled spans; the resulting reset codes break a literal
    contiguous substring match against the rendered output.
    """
    return _ANSI_RE.sub("", s)


def _unwrap(s: str) -> str:
    """Collapse whitespace so asserts survive Rich wrapping the line.

    Rich breaks output at the console width (80 columns when not a tty), which
    can land mid-sentence in the longer hint lines.
    """
    return " ".join(s.split())


@pytest.fixture()
def runner() -> CliRunner:
    return CliRunner()


def _make_client(**overrides) -> MagicMock:
    """Build a mock Client with sensible defaults."""
    client = MagicMock()
    client.ensure_server.return_value = {}
    client.version_mismatch = None
    client.is_remote = False
    client.get_last_model.return_value = {"model": "claude-opus-4-8"}
    for k, v in overrides.items():
        setattr(client, k, v)
    return client


# ── ilan ls (no args) still lists tasks ─────────────────────────────


class TestLsNoArgs:
    def test_ls_shows_table(self, runner: CliRunner, tmp_config) -> None:
        client = _make_client()
        client.list_tasks.return_value = {
            "tasks": [
                {
                    "name": "my-task",
                    "alias": "aa",
                    "status": "WORKING",
                    "cost_usd": 1.23,
                    "created_at": "2026-04-13T00:00:00+00:00",
                    "status_changed_at": "2026-04-13T01:00:00+00:00",
                    "needs_review": False,
                },
            ],
        }
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["ls"])
        assert result.exit_code == 0
        assert "my-task" in result.output
        client.list_tasks.assert_called_once_with(show_all=False)

    def test_ls_keeps_sleep_duration_beside_the_name(
        self, runner: CliRunner, tmp_config, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(cli_mod, "console", Console(width=200))
        client = _make_client()
        client.list_tasks.return_value = {
            "tasks": [
                {
                    "name": "my-task",
                    "alias": "aa",
                    "status": "SLEEPING",
                    "created_at": "2026-04-13T00:00:00+00:00",
                    "status_changed_at": "2026-04-13T01:00:00+00:00",
                    "needs_review": False,
                    "sleep_seconds": 300,
                },
            ],
        }
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["ls"])
        assert result.exit_code == 0
        assert "sleeping for 5m" in result.output

    def test_ls_is_flat_and_creation_ordered(
        self, runner: CliRunner, tmp_config, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A branched child sorts by its own creation time, not under its parent."""
        import ilan.cli as cli_mod
        from rich.console import Console

        monkeypatch.setattr(cli_mod, "console", Console(width=200, force_terminal=True))
        client = _make_client()
        client.list_tasks.return_value = {
            "tasks": [
                {
                    "name": "root-task", "alias": None, "status": "WORKING",
                    "created_at": "2026-04-13T00:00:00+00:00",
                    "status_changed_at": "2026-04-13T00:00:00+00:00",
                    "needs_review": False, "parent_name": None,
                },
                {
                    "name": "other-task", "alias": None, "status": "WORKING",
                    "created_at": "2026-04-13T01:00:00+00:00",
                    "status_changed_at": "2026-04-13T01:00:00+00:00",
                    "needs_review": False, "parent_name": None,
                },
                {
                    "name": "child-task", "alias": None, "status": "WORKING",
                    "created_at": "2026-04-13T02:00:00+00:00",
                    "status_changed_at": "2026-04-13T02:00:00+00:00",
                    "needs_review": False, "parent_name": "root-task",
                },
            ],
        }
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["ls"])
        assert result.exit_code == 0
        out = _strip_ansi(result.output)
        assert out.index("root-task") < out.index("other-task") < out.index("child-task")
        # The child starts at the same column as the roots (no tree indent).
        # Rich's own table borders use the same box-drawing glyphs a tree
        # prefix would, so compare offsets rather than grepping for glyphs.
        offsets = {
            name: next(line.index(name) for line in out.splitlines() if name in line)
            for name in ("root-task", "other-task", "child-task")
        }
        assert len(set(offsets.values())) == 1

    def test_ls_never_shows_cost_column(
        self, runner: CliRunner, tmp_config, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Neither Cost nor Created is a column, however wide the window."""
        import ilan.cli as cli_mod
        from rich.console import Console

        monkeypatch.setattr(cli_mod, "console", Console(width=140, force_terminal=True))
        client = _make_client()
        client.list_tasks.return_value = {
            "tasks": [
                {
                    "name": "wide-task",
                    "alias": None,
                    "status": "WORKING",
                    "created_at": "2026-04-13T00:00:00+00:00",
                    "status_changed_at": "2026-04-13T01:00:00+00:00",
                    "needs_review": False,
                },
            ],
        }
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["ls"])
        assert result.exit_code == 0
        out = _strip_ansi(result.output)
        assert "Cost" not in out
        assert "Created" not in out

    def test_ls_on_a_small_window_keeps_the_rest(
        self, runner: CliRunner, tmp_config, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A 70-column window still shows the name, status and stamp."""
        import ilan.cli as cli_mod
        from rich.console import Console

        monkeypatch.setattr(cli_mod, "console", Console(width=70, force_terminal=True))
        client = _make_client()
        client.list_tasks.return_value = {
            "tasks": [
                {
                    "name": "narrow-task",
                    "alias": None,
                    "status": "WORKING",
                    "created_at": "2026-04-13T00:00:00+00:00",
                    "status_changed_at": "2026-04-13T01:00:00+00:00",
                    "needs_review": False,
                },
            ],
        }
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["ls"])
        assert result.exit_code == 0
        out = _strip_ansi(result.output)
        assert "narrow-task" in out
        assert "Reasoning" in out
        assert "Cost" not in out
        assert "Created" not in out

    @pytest.mark.parametrize("width", [119, 140, 200])
    def test_ls_prose_columns_hold_the_dropped_created_width(
        self, runner: CliRunner, tmp_config, monkeypatch: pytest.MonkeyPatch,
        width: int,
    ) -> None:
        """`ls` sizes to content, so the cap is what carries the hand-over.

        Given prose that wants more room than either column can have, the
        table must reach either the cap (which now includes half the dropped
        column each) or the right edge of the window, whichever comes first.
        Anything less leaves the room `Created` gave up blank beside it.
        """
        import ilan.cli as cli_mod
        from rich.console import Console

        monkeypatch.setattr(cli_mod, "console", Console(width=width, force_terminal=True))
        client = _make_client()
        client.list_tasks.return_value = {
            "tasks": [
                {
                    "name": "a-task-whose-name-runs-a-very-long-way-past-any-cap-"
                            "this-column-could-plausibly-be-given",
                    "alias": None,
                    "status": "WORKING",
                    "created_at": "2026-04-13T00:00:00+00:00",
                    "status_changed_at": "2026-04-13T01:00:00+00:00",
                    "needs_review": False,
                    "summary_one_liner": (
                        "A summary long enough that the Status column also "
                        "wants more room than the cap allows it, and then "
                        "quite a lot more on top of that"
                    ),
                },
            ],
        }
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["ls"])
        assert result.exit_code == 0
        rule = next(
            l for l in _strip_ansi(result.output).splitlines() if l.startswith("┏")
        )
        widths = [len(seg) - 2 for seg in rule.strip("┏┓").split("┳")]
        name_width, status_width, changed_width = widths
        assert changed_width == REASONING_COLUMN_WIDTH
        # Three columns of Rich chrome, then a closing rule.
        chrome = 3 * 3 + 1
        assert len(rule) == min(
            width, 2 * PROSE_MAX_WIDTH + REASONING_COLUMN_WIDTH + chrome,
        )
        # Rich hands an odd remainder to one of them; that is the only
        # difference an equal share can leave.
        assert abs(name_width - status_width) <= 1

    def test_task_ls_shows_table(self, runner: CliRunner, tmp_config) -> None:
        client = _make_client()
        client.list_tasks.return_value = {"tasks": []}
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["task", "ls"])
        assert result.exit_code == 0
        client.list_tasks.assert_called_once_with(show_all=False)

    def test_ls_all_flag(self, runner: CliRunner, tmp_config) -> None:
        client = _make_client()
        client.list_tasks.return_value = {"tasks": []}
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["ls", "-a"])
        assert result.exit_code == 0
        client.list_tasks.assert_called_once_with(show_all=True)

    def test_task_ls_all_flag(self, runner: CliRunner, tmp_config) -> None:
        client = _make_client()
        client.list_tasks.return_value = {"tasks": []}
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["task", "ls", "-a"])
        assert result.exit_code == 0
        client.list_tasks.assert_called_once_with(show_all=True)

    def test_ls_concise_shows_pin_alias_name_unread_marker_and_status(
        self, runner: CliRunner, tmp_config, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import ilan.cli as cli_mod
        from rich.console import Console

        monkeypatch.setattr(
            cli_mod, "console", Console(width=10, force_terminal=True)
        )
        client = _make_client()
        client.get_config.return_value = {"config": {}}
        client.list_tasks.return_value = {
            "tasks": [
                {
                    "name": "a-very-long-task-name",
                    "alias": "as",
                    "status": "AGENT_FINISHED",
                    "engine": ENGINE_CLAUDE,
                    "pinned": True,
                    "needs_review": True,
                    "maxed": True,
                    "model": "claude-fable-5-2",
                    "max_tag": "FABLE",
                    "created_at": "2026-04-13T00:00:00+00:00",
                    "status_changed_at": "2026-04-13T01:00:00+00:00",
                    "gist_url": "https://example.com/history",
                    "summary_one_liner": "Extra summary text",
                },
            ],
        }
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["ls", "-c"])
        assert result.exit_code == 0
        # The row is maxed (Fable on claude), so its alias is bracketed capitals.
        assert _strip_ansi(result.output) == (
            "→ [AS] a-very-long-task-name !! AGENT_FINISHED\n"
        )
        client.list_tasks.assert_called_once_with(show_all=False)
        client.get_config.assert_not_called()

    def test_ls_all_concise_includes_terminal_tasks(
        self, runner: CliRunner, tmp_config, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import ilan.cli as cli_mod
        from rich.console import Console

        monkeypatch.setattr(
            cli_mod, "console", Console(width=200, force_terminal=True)
        )
        client = _make_client()
        client.list_tasks.return_value = {
            "tasks": [
                {
                    "name": "done-task",
                    "alias": None,
                    "status": "DONE",
                    "engine": ENGINE_CLAUDE,
                },
                {
                    "name": "discarded-task",
                    "alias": "dd",
                    "status": "DISCARDED",
                    "engine": ENGINE_CODEX,
                },
            ],
        }
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["ls", "-a", "-c"])
        assert result.exit_code == 0
        assert _strip_ansi(result.output) == (
            "done-task DONE\n"
            "(dd) discarded-task DISCARDED\n"
        )
        client.list_tasks.assert_called_once_with(show_all=True)

    def test_task_ls_concise_empty_is_silent(
        self, runner: CliRunner, tmp_config,
    ) -> None:
        client = _make_client()
        client.list_tasks.return_value = {"tasks": []}
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["task", "ls", "--concise"])
        assert result.exit_code == 0
        assert result.output == ""
        client.list_tasks.assert_called_once_with(show_all=False)

    def test_concise_line_preserves_all_marker_and_label_styles(self) -> None:
        line = _build_concise_task_line(
            {
                "name": "styled-task",
                "alias": "as",
                "status": "AGENT_FINISHED",
                "engine": ENGINE_CLAUDE,
                "pinned": True,
                "needs_review": True,
            }
        )
        assert line.plain == "→ (as) styled-task !! AGENT_FINISHED"
        assert [
            (line.plain[span.start:span.end], span.style)
            for span in line.spans
        ] == [
            ("→ ", "bold yellow"),
            ("(as) ", "bold pink1"),
            ("styled-task", "bold orange1"),
            (" !!", "bold yellow"),
            ("AGENT_FINISHED", "green"),
        ]

    def test_concise_line_links_the_name_to_its_gist(self) -> None:
        """The concise view links the name too, same as the full table.

        ``ilan ls -c`` and ``ilan search`` share this builder, so a mirrored
        task is one click from its conversation in either.
        """
        url = "https://gist.github.com/u/abc123"
        line = _build_concise_task_line(
            {
                "name": "styled-task",
                "alias": None,
                "status": "WORKING",
                "engine": ENGINE_CLAUDE,
                "gist_url": url,
            }
        )
        name_span = next(
            span for span in line.spans
            if line.plain[span.start:span.end] == "styled-task"
        )
        assert f"link {url}" in str(name_span.style)
        assert "underline" in str(name_span.style)

    def test_concise_line_name_is_unlinked_without_a_gist(self) -> None:
        line = _build_concise_task_line(
            {
                "name": "styled-task",
                "alias": None,
                "status": "WORKING",
                "engine": ENGINE_CLAUDE,
            }
        )
        name_span = next(
            span for span in line.spans
            if line.plain[span.start:span.end] == "styled-task"
        )
        assert name_span.style == "bold orange1"

    @staticmethod
    def _one_liner_row() -> dict:
        return {
            "name": "summary-task",
            "alias": None,
            "status": "WORKING",
            "created_at": "2026-04-13T00:00:00+00:00",
            "status_changed_at": "2026-04-13T01:00:00+00:00",
            "needs_review": False,
            "summary_one_liner": "Refactoring the frobnicator",
        }

    def test_ls_shows_one_liner(
        self, runner: CliRunner, tmp_config, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import ilan.cli as cli_mod
        from rich.console import Console

        monkeypatch.setattr(cli_mod, "console", Console(width=200, force_terminal=True))
        client = _make_client()
        client.list_tasks.return_value = {"tasks": [self._one_liner_row()]}
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["ls"])
        assert result.exit_code == 0
        assert "Refactoring the frobnicator" in _strip_ansi(result.output)

    def test_ls_all_hides_one_liner(
        self, runner: CliRunner, tmp_config, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """``ilan ls -a`` never shows the one-line summary."""
        import ilan.cli as cli_mod
        from rich.console import Console

        monkeypatch.setattr(cli_mod, "console", Console(width=200, force_terminal=True))
        client = _make_client()
        client.list_tasks.return_value = {"tasks": [self._one_liner_row()]}
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["ls", "-a"])
        assert result.exit_code == 0
        out = _strip_ansi(result.output)
        assert "summary-task" in out
        assert "Refactoring the frobnicator" not in out


# ── ilan ls <name> delegates to tail ────────────────────────────────


class TestLsWithName:
    def test_ls_name_calls_tail(self, runner: CliRunner, tmp_config) -> None:
        """``ilan ls my-task`` should show tail output, not the task table."""
        client = _make_client()
        client.get_tail.return_value = {
            "entries": [
                {
                    "role": "assistant",
                    "content": "Hello from tail",
                    "timestamp": "2026-04-13T01:00:00+00:00",
                },
            ],
        }
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["ls", "my-task"])
        assert result.exit_code == 0
        assert "Hello from tail" in result.output
        client.get_tail.assert_called_once_with("my-task")
        client.list_tasks.assert_not_called()

    def test_task_ls_name_calls_tail(self, runner: CliRunner, tmp_config) -> None:
        """``ilan task ls my-task`` should also delegate to tail."""
        client = _make_client()
        client.get_tail.return_value = {
            "entries": [
                {
                    "role": "assistant",
                    "content": "Tail via task subcommand",
                    "timestamp": "2026-04-13T01:00:00+00:00",
                },
            ],
        }
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["task", "ls", "my-task"])
        assert result.exit_code == 0
        assert "Tail via task subcommand" in result.output
        client.get_tail.assert_called_once_with("my-task")

    def test_ls_name_error_forwarded(self, runner: CliRunner, tmp_config) -> None:
        """If the task doesn't exist, the error from get_tail is shown."""
        client = _make_client()
        client.get_tail.return_value = {"error": "Task 'no-such' not found"}
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["ls", "no-such"])
        assert result.exit_code != 0
        assert "not found" in result.output.lower()

    def test_ls_name_with_alias(self, runner: CliRunner, tmp_config) -> None:
        """Aliases (short names) should also work with ``ilan ls``."""
        client = _make_client()
        client.get_tail.return_value = {
            "entries": [
                {
                    "role": "assistant",
                    "content": "Alias tail",
                    "timestamp": "2026-04-13T01:00:00+00:00",
                },
            ],
        }
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["ls", "aa"])
        assert result.exit_code == 0
        assert "Alias tail" in result.output
        client.get_tail.assert_called_once_with("aa")


# ── reply hint at end of tail ───────────────────────────────────────


class TestTailReplyHint:
    """``ilan tail`` ends with a reminder line pointing at ``ilan re <alias>``."""

    def test_tail_prints_reply_hint_with_alias(self, runner: CliRunner, tmp_config) -> None:
        """When the server returns an alias, the hint offers alias and name."""
        client = _make_client()
        client.get_tail.return_value = {
            "name": "my-task",
            "alias": "aa",
            "entries": [
                {
                    "role": "assistant",
                    "content": "Hello",
                    "timestamp": "2026-04-13T01:00:00+00:00",
                },
            ],
        }
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["tail", "my-task"])
        assert result.exit_code == 0
        assert (
            "To reply to the task, run ilan re aa, or ilan re my-task"
            in _strip_ansi(result.output)
        )

    def test_tail_hint_falls_back_to_name_without_alias(
        self, runner: CliRunner, tmp_config
    ) -> None:
        """If the task has no alias, only the task name is offered."""
        client = _make_client()
        client.get_tail.return_value = {
            "name": "my-task",
            "alias": None,
            "entries": [
                {
                    "role": "assistant",
                    "content": "Hi",
                    "timestamp": "2026-04-13T01:00:00+00:00",
                },
            ],
        }
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["tail", "my-task"])
        assert result.exit_code == 0
        out = _strip_ansi(result.output)
        assert "To reply to the task, run ilan re my-task" in out
        assert ", or ilan re" not in out

    def test_tail_hint_falls_back_to_input_for_old_server(
        self, runner: CliRunner, tmp_config
    ) -> None:
        """Old servers omit ``alias``/``name``; fall back to the user-supplied arg."""
        client = _make_client()
        client.get_tail.return_value = {
            "entries": [
                {
                    "role": "assistant",
                    "content": "Hi",
                    "timestamp": "2026-04-13T01:00:00+00:00",
                },
            ],
        }
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["tail", "my-task"])
        assert result.exit_code == 0
        out = _strip_ansi(result.output)
        assert "To reply to the task, run ilan re my-task" in out
        assert ", or ilan re" not in out

    def test_tail_n_prints_reply_hint(self, runner: CliRunner, tmp_config) -> None:
        """The hint also appears when ``-n`` routes through ``/logs``."""
        client = _make_client()
        client.get_logs.return_value = {
            "name": "my-task",
            "alias": "aa",
            "logs": [
                {
                    "role": "assistant",
                    "content": "Hi",
                    "timestamp": "2026-04-13T01:00:00+00:00",
                },
            ],
        }
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["tail", "my-task", "-n", "1"])
        assert result.exit_code == 0
        assert (
            "To reply to the task, run ilan re aa, or ilan re my-task"
            in _strip_ansi(result.output)
        )

    def test_tail_hint_shown_when_no_logs_yet(self, runner: CliRunner, tmp_config) -> None:
        """Even when the server warns there are no logs, show the hint."""
        client = _make_client()
        client.get_tail.return_value = {
            "name": "my-task",
            "alias": "aa",
            "entries": [],
            "warning": "No logs yet.",
        }
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["tail", "my-task"])
        assert result.exit_code == 0
        assert (
            "To reply to the task, run ilan re aa, or ilan re my-task"
            in _strip_ansi(result.output)
        )

    def test_tail_hint_command_uses_distinct_color(self) -> None:
        """Each whole ``ilan re <handle>`` command is styled apart from the prose.

        The prose stays dim (SGR 2); both commands — the command word
        included, not just the handle — drop dim and switch to bright red
        (SGR 91) so they pop against the gray prose. We render
        through a real Rich console with forced truecolor so the styling
        actually emits (CliRunner's captured output runs Rich in a degraded
        color mode that drops standalone foreground colors).
        """
        import io

        from rich.console import Console

        from ilan import cli as cli_mod

        buf = io.StringIO()
        forced = Console(
            file=buf,
            force_terminal=True,
            color_system="truecolor",
            no_color=False,
            width=120,
        )
        with patch.object(cli_mod, "console", forced):
            cli_mod._print_reply_hint("aa", "my-task")
        out = buf.getvalue()
        # Rich emits one SGR per span. The prose spans are plain dim
        # (``\x1b[2m``); each command span is bright red (``\x1b[91m``).
        assert "\x1b[2mTo reply to the task, run " in out
        assert "\x1b[91milan re aa" in out
        assert "\x1b[2m, or " in out
        assert "\x1b[91milan re my-task" in out


# ── last-model line above the reply hint ────────────────────────────


class TestTailLastModelHint:
    """``ilan tail`` shows the model of the last assistant message just above
    the reply hint."""

    def _assistant_tail(self) -> dict:
        return {
            "name": "my-task",
            "alias": "aa",
            "entries": [
                {
                    "role": "assistant",
                    "content": "Hello",
                    "timestamp": "2026-04-13T01:00:00+00:00",
                },
            ],
        }

    def test_model_line_printed_above_reply_hint(
        self, runner: CliRunner, tmp_config
    ) -> None:
        client = _make_client()
        client.get_tail.return_value = self._assistant_tail()
        client.get_last_model.return_value = {
            "name": "my-task",
            "model": "claude-opus-4-8",
        }
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["tail", "my-task"])
        assert result.exit_code == 0
        out = _strip_ansi(result.output)
        assert "The last assistant message is generated by claude-opus-4-8" in out
        # Ordering: model line sits directly above the reply hint.
        assert out.index("generated by claude-opus-4-8") < out.index(
            "To reply to the task"
        )
        client.get_last_model.assert_called_once_with("my-task")

    def test_warns_on_server_error(self, runner: CliRunner, tmp_config) -> None:
        client = _make_client()
        client.get_tail.return_value = self._assistant_tail()
        client.get_last_model.return_value = {"error": "No session log path"}
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["tail", "my-task"])
        assert result.exit_code == 0
        out = _strip_ansi(result.output)
        assert "The last assistant message is generated by" not in out
        assert (
            "Could not determine the last assistant model: No session log path" in out
        )
        assert "To reply to the task, run ilan re aa" in out

    def test_warns_when_server_unreachable(
        self, runner: CliRunner, tmp_config
    ) -> None:
        client = _make_client()
        client.get_tail.return_value = self._assistant_tail()
        client.get_last_model.side_effect = ConnectionError("boom")
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["tail", "my-task"])
        assert result.exit_code == 0
        out = _strip_ansi(result.output)
        assert "The last assistant message is generated by" not in out
        assert (
            "Could not determine the last assistant model: cannot reach the ilan server"
            in out
        )
        assert "To reply to the task, run ilan re aa" in out

    def test_model_name_uses_yellow(self) -> None:
        """The model name renders in yellow (SGR 33); the prose stays dim."""
        import io

        from rich.console import Console

        from ilan import cli as cli_mod

        client = _make_client()
        client.get_last_model.return_value = {"model": "claude-opus-4-8"}
        buf = io.StringIO()
        forced = Console(
            file=buf,
            force_terminal=True,
            color_system="truecolor",
            no_color=False,
            width=120,
        )
        with patch.object(cli_mod, "console", forced):
            cli_mod._print_last_model_hint(client, "my-task")
        out = buf.getvalue()
        assert "\x1b[2mThe last assistant message is generated by " in out
        assert "\x1b[33mclaude-opus-4-8" in out

    def test_uses_piggybacked_model_without_extra_request(
        self, runner: CliRunner, tmp_config
    ) -> None:
        """When the tail response carries ``last_assistant_model``, the model
        line is printed from it directly — no second ``get_last_model`` call."""
        client = _make_client()
        tail = self._assistant_tail()
        tail["last_assistant_model"] = "claude-haiku-4-5"
        client.get_tail.return_value = tail
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["tail", "my-task"])
        assert result.exit_code == 0
        out = _strip_ansi(result.output)
        assert "The last assistant message is generated by claude-haiku-4-5" in out
        client.get_last_model.assert_not_called()

    def test_token_usage_printed_below_model_line(
        self, runner: CliRunner, tmp_config
    ) -> None:
        client = _make_client()
        tail = self._assistant_tail()
        tail["last_assistant_model"] = "claude-opus-5"
        tail["entries"][0].update({
            "input_tokens": 12_345,
            "output_tokens": 678,
            "cache_read_input_tokens": 90_000,
        })
        client.get_tail.return_value = tail
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["tail", "my-task"])
        assert result.exit_code == 0
        out = _unwrap(_strip_ansi(result.output))
        model_line = "The last assistant message is generated by claude-opus-5"
        token_line = "Tokens: input 12,345, output 678, cached input 90,000"
        assert model_line in out
        assert token_line in out
        assert out.index(model_line) < out.index(token_line) < out.index(
            "To reply to the task"
        )

    def test_unknown_token_usage_omits_line(
        self, runner: CliRunner, tmp_config
    ) -> None:
        client = _make_client()
        tail = self._assistant_tail()
        tail["last_assistant_model"] = "claude-opus-5"
        client.get_tail.return_value = tail
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["tail", "my-task"])
        assert result.exit_code == 0
        assert "Tokens:" not in _strip_ansi(result.output)

    def test_falls_back_to_request_when_not_piggybacked(
        self, runner: CliRunner, tmp_config
    ) -> None:
        """An older server that omits ``last_assistant_model`` still works via
        the explicit ``get_last_model`` fallback."""
        client = _make_client()
        tail = self._assistant_tail()  # no last_assistant_model key
        client.get_tail.return_value = tail
        client.get_last_model.return_value = {"model": "claude-opus-4-8"}
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["tail", "my-task"])
        assert result.exit_code == 0
        out = _strip_ansi(result.output)
        assert "The last assistant message is generated by claude-opus-4-8" in out
        client.get_last_model.assert_called_once_with("my-task")

    def test_piggybacked_effort_renders_suffix(
        self, runner: CliRunner, tmp_config
    ) -> None:
        """A piggybacked ``last_assistant_effort`` renders an ``(effort: …)``
        suffix after the model name."""
        client = _make_client()
        tail = self._assistant_tail()
        tail["last_assistant_model"] = "claude-haiku-4-5"
        tail["last_assistant_effort"] = "xhigh"
        client.get_tail.return_value = tail
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["tail", "my-task"])
        assert result.exit_code == 0
        out = _strip_ansi(result.output)
        assert (
            "The last assistant message is generated by claude-haiku-4-5"
            " (effort: xhigh)" in out
        )
        client.get_last_model.assert_not_called()

    def test_missing_effort_omits_suffix(
        self, runner: CliRunner, tmp_config
    ) -> None:
        """Without an effort (older server / pre-upgrade task) the model line
        is unchanged — no empty ``(effort: )`` stub."""
        client = _make_client()
        tail = self._assistant_tail()
        tail["last_assistant_model"] = "claude-haiku-4-5"
        client.get_tail.return_value = tail
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["tail", "my-task"])
        assert result.exit_code == 0
        out = _strip_ansi(result.output)
        assert "The last assistant message is generated by claude-haiku-4-5" in out
        assert "(effort:" not in out

    def test_fallback_effort_from_last_model_response(
        self, runner: CliRunner, tmp_config
    ) -> None:
        """The ``get_last_model`` fallback also carries the effort."""
        client = _make_client()
        client.get_tail.return_value = self._assistant_tail()  # no piggyback
        client.get_last_model.return_value = {
            "model": "claude-opus-4-8",
            "effort": "medium",
        }
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["tail", "my-task"])
        assert result.exit_code == 0
        out = _strip_ansi(result.output)
        assert (
            "The last assistant message is generated by claude-opus-4-8"
            " (effort: medium)" in out
        )
        client.get_last_model.assert_called_once_with("my-task")

    def test_piggybacked_budget_renders_after_effort(
        self, runner: CliRunner, tmp_config
    ) -> None:
        """Effort and budget share one parenthetical, in that order."""
        client = _make_client()
        tail = self._assistant_tail()
        tail["last_assistant_model"] = "claude-opus-5"
        tail["last_assistant_effort"] = "xhigh"
        tail["last_assistant_budget"] = "Team"
        client.get_tail.return_value = tail
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["tail", "my-task"])
        assert result.exit_code == 0
        out = _unwrap(_strip_ansi(result.output))
        assert (
            "The last assistant message is generated by claude-opus-5"
            " (effort: xhigh, budget: Team)" in out
        )
        client.get_last_model.assert_not_called()

    def test_budget_without_effort_renders_alone(
        self, runner: CliRunner, tmp_config
    ) -> None:
        """A budget with no effort still gets a well-formed parenthetical."""
        client = _make_client()
        tail = self._assistant_tail()
        tail["last_assistant_model"] = "gpt-5.6-sol"
        tail["last_assistant_budget"] = "API"
        client.get_tail.return_value = tail
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["tail", "my-task"])
        assert result.exit_code == 0
        out = _strip_ansi(result.output)
        assert (
            "The last assistant message is generated by gpt-5.6-sol"
            " (budget: API)" in out
        )

    def test_missing_budget_omits_it(self, runner: CliRunner, tmp_config) -> None:
        """An unresolvable budget leaves the line as it was before."""
        client = _make_client()
        tail = self._assistant_tail()
        tail["last_assistant_model"] = "claude-haiku-4-5"
        tail["last_assistant_effort"] = "high"
        client.get_tail.return_value = tail
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["tail", "my-task"])
        assert result.exit_code == 0
        out = _strip_ansi(result.output)
        assert (
            "The last assistant message is generated by claude-haiku-4-5"
            " (effort: high)" in out
        )
        assert "budget" not in out

    def test_fallback_budget_from_last_model_response(
        self, runner: CliRunner, tmp_config
    ) -> None:
        """The ``get_last_model`` fallback also carries the budget."""
        client = _make_client()
        client.get_tail.return_value = self._assistant_tail()  # no piggyback
        client.get_last_model.return_value = {
            "model": "claude-opus-4-8",
            "effort": "medium",
            "budget": "Max",
        }
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["tail", "my-task"])
        assert result.exit_code == 0
        out = _unwrap(_strip_ansi(result.output))
        assert (
            "The last assistant message is generated by claude-opus-4-8"
            " (effort: medium, budget: Max)" in out
        )

    def test_piggybacked_cost_renders_after_budget(
        self, runner: CliRunner, tmp_config
    ) -> None:
        """Cost joins the same parenthetical, last and rounded to cents."""
        client = _make_client()
        tail = self._assistant_tail()
        tail["last_assistant_model"] = "claude-opus-5"
        tail["last_assistant_effort"] = "xhigh"
        tail["last_assistant_budget"] = "API"
        tail["last_assistant_cost_usd"] = 1.2345
        client.get_tail.return_value = tail
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["tail", "my-task"])
        assert result.exit_code == 0
        out = _unwrap(_strip_ansi(result.output))
        assert (
            "The last assistant message is generated by claude-opus-5"
            " (effort: xhigh, budget: API, cost: $1.23)" in out
        )
        client.get_last_model.assert_not_called()

    def test_cost_without_effort_renders_after_budget(
        self, runner: CliRunner, tmp_config
    ) -> None:
        client = _make_client()
        tail = self._assistant_tail()
        tail["last_assistant_model"] = "claude-opus-5"
        tail["last_assistant_budget"] = "API"
        tail["last_assistant_cost_usd"] = 0.5
        client.get_tail.return_value = tail
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["tail", "my-task"])
        assert result.exit_code == 0
        out = _unwrap(_strip_ansi(result.output))
        assert (
            "The last assistant message is generated by claude-opus-5"
            " (budget: API, cost: $0.50)" in out
        )

    def test_subscription_cost_is_withheld(
        self, runner: CliRunner, tmp_config
    ) -> None:
        """A plan's price is notional, so the tail line never shows it."""
        client = _make_client()
        tail = self._assistant_tail()
        tail["last_assistant_model"] = "claude-opus-5"
        tail["last_assistant_effort"] = "xhigh"
        tail["last_assistant_budget"] = "Team"
        tail["last_assistant_cost_usd"] = 1.2345
        client.get_tail.return_value = tail
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["tail", "my-task"])
        assert result.exit_code == 0
        out = _unwrap(_strip_ansi(result.output))
        assert (
            "The last assistant message is generated by claude-opus-5"
            " (effort: xhigh, budget: Team)" in out
        )
        assert "cost" not in out

    def test_zero_cost_omits_it(self, runner: CliRunner, tmp_config) -> None:
        """Codex reports no cost, which must not render as a bogus $0.00."""
        client = _make_client()
        tail = self._assistant_tail()
        tail["last_assistant_model"] = "gpt-5.6-sol"
        tail["last_assistant_budget"] = "API"
        tail["last_assistant_cost_usd"] = 0.0
        client.get_tail.return_value = tail
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["tail", "my-task"])
        assert result.exit_code == 0
        out = _unwrap(_strip_ansi(result.output))
        assert (
            "The last assistant message is generated by gpt-5.6-sol"
            " (budget: API)" in out
        )
        assert "cost" not in out

    def test_fallback_cost_from_last_model_response(
        self, runner: CliRunner, tmp_config
    ) -> None:
        """The ``get_last_model`` fallback also carries the cost."""
        client = _make_client()
        client.get_tail.return_value = self._assistant_tail()  # no piggyback
        client.get_last_model.return_value = {
            "model": "claude-opus-4-8",
            "effort": "medium",
            "budget": "API",
            "cost_usd": 2.0,
        }
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["tail", "my-task"])
        assert result.exit_code == 0
        out = _unwrap(_strip_ansi(result.output))
        assert (
            "The last assistant message is generated by claude-opus-4-8"
            " (effort: medium, budget: API, cost: $2.00)" in out
        )


# ── -n flag on tail / ls / re ───────────────────────────────────────


class TestTailNFlag:
    """`-n N` uses /logs + client-side slicing so it works against old servers."""

    @staticmethod
    def _logs_response() -> dict:
        return {
            "logs": [
                {"role": "user", "content": "u0", "timestamp": "2026-04-13T00:00:00+00:00"},
                {"role": "assistant", "content": "a0", "timestamp": "2026-04-13T00:00:01+00:00"},
                {"role": "user", "content": "u1", "timestamp": "2026-04-13T00:00:02+00:00"},
                {"role": "assistant", "content": "a1", "timestamp": "2026-04-13T00:00:03+00:00"},
                {"role": "user", "content": "u2", "timestamp": "2026-04-13T00:00:04+00:00"},
                {"role": "assistant", "content": "a2", "timestamp": "2026-04-13T00:00:05+00:00"},
            ],
        }

    def test_ilan_tail_n_counts_assistant_messages(
        self, runner: CliRunner, tmp_config
    ) -> None:
        client = _make_client()
        client.get_logs.return_value = self._logs_response()
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["tail", "my-task", "-n", "2"])
        assert result.exit_code == 0
        client.get_logs.assert_called_once_with("my-task")
        client.get_tail.assert_not_called()
        assert "u1" in result.output
        assert "a1" in result.output
        assert "u2" in result.output
        assert "a2" in result.output
        assert "u0" not in result.output
        assert "a0" not in result.output

    def test_task_tail_n_uses_logs(self, runner: CliRunner, tmp_config) -> None:
        client = _make_client()
        client.get_logs.return_value = self._logs_response()
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["task", "tail", "my-task", "-n", "1"])
        assert result.exit_code == 0
        client.get_logs.assert_called_once_with("my-task")
        assert "u2" in result.output
        assert "a2" in result.output
        assert "a1" not in result.output

    def test_tail_n_includes_user_message_after_latest_assistant(
        self, runner: CliRunner, tmp_config
    ) -> None:
        client = _make_client()
        client.get_logs.return_value = {
            "last_assistant_model": "gpt-5.6-sol",
            "logs": [
                {
                    "role": "assistant",
                    "content": "answer",
                    "timestamp": "2026-04-13T00:00:00+00:00",
                    "input_tokens": 2_480,
                    "output_tokens": 6,
                    "cache_read_input_tokens": 9_984,
                },
                {
                    "role": "user",
                    "content": "follow-up",
                    "timestamp": "2026-04-13T00:01:00+00:00",
                },
            ],
        }
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["tail", "my-task", "-n", "1"])
        assert result.exit_code == 0
        out = _unwrap(_strip_ansi(result.output))
        assert "answer" in out
        assert "follow-up" in out
        assert "Tokens: input 2,480, output 6, cached input 9,984" in out

    def test_ls_name_n_uses_logs(self, runner: CliRunner, tmp_config) -> None:
        client = _make_client()
        client.get_logs.return_value = self._logs_response()
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["ls", "my-task", "-n", "3"])
        assert result.exit_code == 0
        client.get_logs.assert_called_once_with("my-task")
        client.list_tasks.assert_not_called()
        client.get_tail.assert_not_called()

    def test_task_ls_name_n_uses_logs(self, runner: CliRunner, tmp_config) -> None:
        client = _make_client()
        client.get_logs.return_value = self._logs_response()
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["task", "ls", "my-task", "-n", "2"])
        assert result.exit_code == 0
        client.get_logs.assert_called_once_with("my-task")

    def test_re_no_message_n_uses_logs(self, runner: CliRunner, tmp_config) -> None:
        client = _make_client()
        client.get_logs.return_value = self._logs_response()
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["re", "my-task", "-n", "4"])
        assert result.exit_code == 0
        client.get_logs.assert_called_once_with("my-task")
        client.reply.assert_not_called()
        client.get_tail.assert_not_called()

    def test_reply_no_message_n_uses_logs(self, runner: CliRunner, tmp_config) -> None:
        client = _make_client()
        client.get_logs.return_value = self._logs_response()
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["reply", "my-task", "-n", "2"])
        assert result.exit_code == 0
        client.get_logs.assert_called_once_with("my-task")

    def test_task_reply_no_message_n_uses_logs(self, runner: CliRunner, tmp_config) -> None:
        client = _make_client()
        client.get_logs.return_value = self._logs_response()
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["task", "reply", "my-task", "-n", "2"])
        assert result.exit_code == 0
        client.get_logs.assert_called_once_with("my-task")

    def test_re_with_message_ignores_n(self, runner: CliRunner, tmp_config) -> None:
        """When a message is given, -n is irrelevant and reply is called."""
        client = _make_client()
        client.reply.return_value = {"message": "replied"}
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["re", "my-task", "hello"])
        assert result.exit_code == 0
        client.reply.assert_called_once_with("my-task", "hello")
        client.get_logs.assert_not_called()
        client.get_tail.assert_not_called()

    def test_tail_n_larger_than_logs(self, runner: CliRunner, tmp_config) -> None:
        """If N exceeds the assistant-message count, return everything."""
        client = _make_client()
        client.get_logs.return_value = self._logs_response()
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["tail", "my-task", "-n", "100"])
        assert result.exit_code == 0
        for content in ("u0", "a0", "u1", "a1", "u2", "a2"):
            assert content in result.output

    def test_tail_n_empty_logs(self, runner: CliRunner, tmp_config) -> None:
        client = _make_client()
        client.get_logs.return_value = {"logs": []}
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["tail", "my-task", "-n", "5"])
        assert result.exit_code == 0
        assert "No logs yet." in result.output

    def test_tail_n_propagates_warning(self, runner: CliRunner, tmp_config) -> None:
        """A warning on /logs should surface to `-n` users too."""
        client = _make_client()
        client.get_logs.return_value = {
            "logs": [
                {"role": "assistant", "content": "kept", "timestamp": "2026-04-13T00:00:00+00:00"},
            ],
            "warning": "Log was compacted.",
        }
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["tail", "my-task", "-n", "1"])
        assert result.exit_code == 0
        assert "Log was compacted." in result.output
        assert "kept" in result.output

    def test_tail_n_error_forwarded(self, runner: CliRunner, tmp_config) -> None:
        client = _make_client()
        client.get_logs.return_value = {"error": "Task 'no-such' not found"}
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["tail", "no-such", "-n", "3"])
        assert result.exit_code != 0
        assert "not found" in result.output.lower()

    def test_tail_n_invalid_int(self, runner: CliRunner, tmp_config) -> None:
        client = _make_client()
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["tail", "my-task", "-n", "abc"])
        assert result.exit_code != 0
        client.get_logs.assert_not_called()
        client.get_tail.assert_not_called()


# ── ilan undone ─────────────────────────────────────────────────────


class TestUndoneShorthand:
    def test_undone_success(self, runner: CliRunner, tmp_config) -> None:
        client = _make_client()
        client.undone.return_value = {"name": "my-task"}
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["undone", "my-task"])
        assert result.exit_code == 0
        assert "NEEDS_ATTENTION" in result.output
        client.undone.assert_called_once_with("my-task")

    def test_task_undone_success(self, runner: CliRunner, tmp_config) -> None:
        client = _make_client()
        client.undone.return_value = {"name": "my-task"}
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["task", "undone", "my-task"])
        assert result.exit_code == 0
        assert "NEEDS_ATTENTION" in result.output

    def test_undone_error(self, runner: CliRunner, tmp_config) -> None:
        client = _make_client()
        client.undone.return_value = {"error": "Task 'bad' is not DONE"}
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["undone", "bad"])
        assert result.exit_code != 0
        assert "not DONE" in result.output

    def test_undone_no_args_shows_usage(self, runner: CliRunner, tmp_config) -> None:
        result = runner.invoke(main, ["undone"])
        assert result.exit_code != 0


# ── ilan undiscard ──────────────────────────────────────────────────


class TestUndiscardShorthand:
    def test_undiscard_success(self, runner: CliRunner, tmp_config) -> None:
        client = _make_client()
        client.undiscard.return_value = {"name": "my-task"}
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["undiscard", "my-task"])
        assert result.exit_code == 0
        assert "NEEDS_ATTENTION" in result.output
        client.undiscard.assert_called_once_with("my-task")

    def test_task_undiscard_success(self, runner: CliRunner, tmp_config) -> None:
        client = _make_client()
        client.undiscard.return_value = {"name": "my-task"}
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["task", "undiscard", "my-task"])
        assert result.exit_code == 0
        assert "NEEDS_ATTENTION" in result.output

    def test_undiscard_error(self, runner: CliRunner, tmp_config) -> None:
        client = _make_client()
        client.undiscard.return_value = {"error": "Task 'bad' is not DISCARDED"}
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["undiscard", "bad"])
        assert result.exit_code != 0
        assert "not DISCARDED" in result.output

    def test_undiscard_no_args_shows_usage(self, runner: CliRunner, tmp_config) -> None:
        result = runner.invoke(main, ["undiscard"])
        assert result.exit_code != 0


# ── ilan unread ─────────────────────────────────────────────────────


class TestUnreadShorthand:
    def test_unread_success(self, runner: CliRunner, tmp_config) -> None:
        client = _make_client()
        client.mark_unread.return_value = {"name": "my-task"}
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["unread", "my-task"])
        assert result.exit_code == 0
        assert "unread" in result.output
        client.mark_unread.assert_called_once_with("my-task")

    def test_task_unread_success(self, runner: CliRunner, tmp_config) -> None:
        client = _make_client()
        client.mark_unread.return_value = {"name": "my-task"}
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["task", "unread", "my-task"])
        assert result.exit_code == 0
        assert "unread" in result.output

    def test_unread_multiple(self, runner: CliRunner, tmp_config) -> None:
        client = _make_client()
        client.mark_unread.side_effect = [{"name": "a"}, {"name": "b"}]
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["unread", "a", "b"])
        assert result.exit_code == 0
        assert client.mark_unread.call_count == 2

    def test_unread_error(self, runner: CliRunner, tmp_config) -> None:
        client = _make_client()
        client.mark_unread.return_value = {"error": "Task 'bad' not found"}
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["unread", "bad"])
        assert result.exit_code != 0
        assert "not found" in result.output

    def test_unread_no_args_shows_usage(self, runner: CliRunner, tmp_config) -> None:
        result = runner.invoke(main, ["unread"])
        assert result.exit_code != 0


# ── ilan max / unmax (Fable model) ──────────────────────────────────


class TestMaxShorthand:
    def test_max_success(self, runner: CliRunner, tmp_config) -> None:
        client = _make_client()
        client.max_task.return_value = {"name": "my-task", "model": "claude-fable-5-2"}
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["max", "my-task"])
        assert result.exit_code == 0
        assert "FABLE" in result.output
        client.max_task.assert_called_once_with("my-task")

    def test_task_max_success(self, runner: CliRunner, tmp_config) -> None:
        client = _make_client()
        client.max_task.return_value = {"name": "my-task", "model": "claude-fable-5-2"}
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["task", "max", "my-task"])
        assert result.exit_code == 0
        assert "FABLE" in result.output
        client.max_task.assert_called_once_with("my-task")

    def test_max_error(self, runner: CliRunner, tmp_config) -> None:
        client = _make_client()
        client.max_task.return_value = {"error": "Task 'bad' not found"}
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["max", "bad"])
        assert result.exit_code != 0
        assert "not found" in result.output

    def test_max_no_args_shows_usage(self, runner: CliRunner, tmp_config) -> None:
        result = runner.invoke(main, ["max"])
        assert result.exit_code != 0


class TestLevelShorthand:
    @pytest.mark.parametrize("argv", [["level"], ["task", "level"]])
    def test_level_success(self, runner: CliRunner, tmp_config, argv: list[str]) -> None:
        client = _make_client()
        client.set_level.return_value = {
            "ok": True, "name": "my-task", "reasoning": "max", "effort": "xhigh",
        }
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, [*argv, "my-task", "MAX"])
        assert result.exit_code == 0, result.output
        assert "max" in result.output and "xhigh" in result.output
        client.set_level.assert_called_once_with("my-task", "max")

    @pytest.mark.parametrize("bad", ["high", "xhigh", "minimal"])
    def test_level_rejects_other_values(self, runner: CliRunner, tmp_config, bad: str) -> None:
        client = _make_client()
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["level", "my-task", bad])
        assert result.exit_code != 0
        client.set_level.assert_not_called()

    def test_level_error(self, runner: CliRunner, tmp_config) -> None:
        client = _make_client()
        client.set_level.return_value = {"error": "Task 'bad' not found"}
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["level", "bad", "low"])
        assert result.exit_code != 0
        assert "not found" in result.output


class TestUnmaxShorthand:
    def test_unmax_success(self, runner: CliRunner, tmp_config) -> None:
        client = _make_client()
        client.unmax_task.return_value = {"name": "my-task", "model": None}
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["unmax", "my-task"])
        assert result.exit_code == 0
        assert "default model" in result.output
        client.unmax_task.assert_called_once_with("my-task")

    def test_task_unmax_success(self, runner: CliRunner, tmp_config) -> None:
        client = _make_client()
        client.unmax_task.return_value = {"name": "my-task", "model": None}
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["task", "unmax", "my-task"])
        assert result.exit_code == 0
        assert "default model" in result.output
        client.unmax_task.assert_called_once_with("my-task")

    def test_unmax_error(self, runner: CliRunner, tmp_config) -> None:
        client = _make_client()
        client.unmax_task.return_value = {"error": "Task 'bad' not found"}
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["unmax", "bad"])
        assert result.exit_code != 0
        assert "not found" in result.output

    def test_unmax_no_args_shows_usage(self, runner: CliRunner, tmp_config) -> None:
        result = runner.invoke(main, ["unmax"])
        assert result.exit_code != 0


# ── reply confirmation names the task ───────────────────────────────


class TestReplyConfirmation:
    """``ilan reply`` echoes the server's confirmation with the task name
    picked out from the surrounding green prose."""

    @staticmethod
    def _forced_console(buf) -> object:
        from rich.console import Console

        return Console(
            file=buf, force_terminal=True, color_system="truecolor",
            no_color=False, width=120,
        )

    def test_task_name_is_bold_and_not_green(self) -> None:
        """The prose is green (SGR 32); the task name is bold (1) cyan (36)."""
        import io

        from ilan import cli as cli_mod

        buf = io.StringIO()
        with patch.object(cli_mod, "console", self._forced_console(buf)):
            cli_mod._print_reply_confirmation(
                "Reply sent to my-task. Agent resumed.", "my-task"
            )
        out = buf.getvalue()
        assert "\x1b[32mReply sent to " in out
        assert "\x1b[1;36mmy-task" in out
        assert "\x1b[32m. Agent resumed." in out

    def test_old_server_message_stays_plain_green(self) -> None:
        """Servers that predate the named confirmation send no ``name``."""
        import io

        from ilan import cli as cli_mod

        buf = io.StringIO()
        with patch.object(cli_mod, "console", self._forced_console(buf)):
            cli_mod._print_reply_confirmation("Reply sent. Agent resumed.", None)
        out = buf.getvalue()
        assert "\x1b[32mReply sent. Agent resumed." in out
        assert "\x1b[1;36m" not in out

    def test_reply_prints_named_confirmation(
        self, runner: CliRunner, tmp_config
    ) -> None:
        client = _make_client()
        client.reply.return_value = {
            "name": "my-task",
            "message": "Reply sent to my-task. Agent resumed.",
        }
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["reply", "aa", "go on"])
        assert result.exit_code == 0
        assert "Reply sent to my-task. Agent resumed." in _strip_ansi(result.output)


# ── --max / --unmax on reply ────────────────────────────────────────


class TestReplyMaxFlags:
    """``ilan reply --max`` switches the task to its backend's max model, then
    posts the reply; ``--unmax`` resets the model first. The switch persists
    (it is the same server-side pin as ``ilan max`` / ``ilan unmax``). When the
    model is already in the requested state the switch is a silent no-op."""

    def _client_for_reply(
        self, model: str | None = None, engine: str = "claude",
        maxed_to: str = "claude-fable-5-2",
    ) -> MagicMock:
        client = _make_client()
        client.get_task.return_value = {
            "task": {"name": "my-task", "model": model, "engine": engine}
        }
        client.reply.return_value = {
            "name": "my-task",
            "message": "Reply sent to my-task. Agent resumed.",
        }
        client.max_task.return_value = {"name": "my-task", "model": maxed_to}
        client.unmax_task.return_value = {"name": "my-task", "model": None}
        return client

    def test_reply_max_switches_then_replies(
        self, runner: CliRunner, tmp_config
    ) -> None:
        client = self._client_for_reply()
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["reply", "my-task", "go on", "--max"])
        assert result.exit_code == 0
        assert "FABLE" in result.output
        client.max_task.assert_called_once_with("my-task")
        client.reply.assert_called_once_with("my-task", "go on")
        # The model switch lands before the reply so this turn runs on Fable.
        names = [c[0] for c in client.method_calls]
        assert names.index("max_task") < names.index("reply")

    def test_re_max_variant(self, runner: CliRunner, tmp_config) -> None:
        client = self._client_for_reply()
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["re", "my-task", "go on", "--max"])
        assert result.exit_code == 0
        client.max_task.assert_called_once_with("my-task")
        client.reply.assert_called_once_with("my-task", "go on")

    def test_task_reply_max_variant(self, runner: CliRunner, tmp_config) -> None:
        client = self._client_for_reply()
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(
                main, ["task", "reply", "my-task", "go on", "--max"]
            )
        assert result.exit_code == 0
        client.max_task.assert_called_once_with("my-task")
        client.reply.assert_called_once_with("my-task", "go on")

    def test_reply_max_on_codex_switches_to_astra(
        self, runner: CliRunner, tmp_config
    ) -> None:
        """A codex task maxes to its own model, not Claude's: the reply used to
        come back with a warning and the model untouched."""
        client = self._client_for_reply(engine="codex", maxed_to="gpt-6.3-astra")
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["reply", "my-task", "go on", "--max"])
        assert result.exit_code == 0
        out = _strip_ansi(result.output)
        assert "ASTRA" in out
        assert "gpt-6.3-astra" in out
        assert "FABLE" not in out
        assert "Reply sent to my-task." in out
        client.max_task.assert_called_once_with("my-task")
        client.reply.assert_called_once_with("my-task", "go on")

    def test_max_on_an_astra_codex_task_is_a_silent_noop(
        self, runner: CliRunner, tmp_config
    ) -> None:
        """Already-maxed is per backend: a codex task on Astra needs no switch,
        even though it is not on the id --max means for claude."""
        client = self._client_for_reply(model="gpt-6.3-astra", engine="codex")
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["reply", "my-task", "go on", "--max"])
        assert result.exit_code == 0
        client.max_task.assert_not_called()
        client.reply.assert_called_once_with("my-task", "go on")

    def test_max_on_a_codex_task_still_pinned_to_fable_switches(
        self, runner: CliRunner, tmp_config
    ) -> None:
        """A task maxed on claude and then switched to codex keeps the Fable
        pin, which codex will not run: --max moves it onto Astra."""
        client = self._client_for_reply(
            model="claude-fable-5-2", engine="codex", maxed_to="gpt-6.3-astra",
        )
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["reply", "my-task", "go on", "--max"])
        assert result.exit_code == 0
        client.max_task.assert_called_once_with("my-task")
        assert "ASTRA" in _strip_ansi(result.output)

    def test_reply_unmax_resets_then_replies(
        self, runner: CliRunner, tmp_config
    ) -> None:
        client = self._client_for_reply(model="claude-fable-5-2")
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["reply", "my-task", "go on", "--unmax"])
        assert result.exit_code == 0
        assert "default model" in result.output
        client.unmax_task.assert_called_once_with("my-task")
        client.reply.assert_called_once_with("my-task", "go on")
        names = [c[0] for c in client.method_calls]
        assert names.index("unmax_task") < names.index("reply")

    def test_max_on_fable_task_is_silent_noop(
        self, runner: CliRunner, tmp_config
    ) -> None:
        """A task already on Fable is left alone: no switch call, no output
        beyond the reply confirmation."""
        client = self._client_for_reply(model="claude-fable-5-2")
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["reply", "my-task", "go on", "--max"])
        assert result.exit_code == 0
        client.max_task.assert_not_called()
        client.reply.assert_called_once_with("my-task", "go on")
        out = _strip_ansi(result.output)
        assert "FABLE" not in out
        assert "Reply sent to my-task." in out

    def test_max_on_legacy_fable_task_switches(
        self, runner: CliRunner, tmp_config
    ) -> None:
        """A task pinned to an older Fable id is not in the requested state:
        --max moves it up to the current one before posting the reply."""
        client = self._client_for_reply(model="claude-fable-5")
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["reply", "my-task", "go on", "--max"])
        assert result.exit_code == 0
        client.max_task.assert_called_once_with("my-task")
        client.reply.assert_called_once_with("my-task", "go on")
        names = [c[0] for c in client.method_calls]
        assert names.index("max_task") < names.index("reply")

    def test_unmax_on_default_model_is_silent_noop(
        self, runner: CliRunner, tmp_config
    ) -> None:
        """A task already on the default model is left alone by --unmax."""
        client = self._client_for_reply(model=None)
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["reply", "my-task", "go on", "--unmax"])
        assert result.exit_code == 0
        client.unmax_task.assert_not_called()
        client.reply.assert_called_once_with("my-task", "go on")
        out = _strip_ansi(result.output)
        assert "default model" not in out
        assert "Reply sent to my-task." in out

    def test_max_and_unmax_are_mutually_exclusive(
        self, runner: CliRunner, tmp_config
    ) -> None:
        client = self._client_for_reply()
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(
                main, ["reply", "my-task", "go on", "--max", "--unmax"]
            )
        assert result.exit_code != 0
        assert "cannot be used together" in _strip_ansi(result.output)
        client.max_task.assert_not_called()
        client.unmax_task.assert_not_called()
        client.reply.assert_not_called()

    def test_max_without_message_errors(
        self, runner: CliRunner, tmp_config
    ) -> None:
        client = self._client_for_reply()
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["reply", "my-task", "--max"])
        assert result.exit_code != 0
        assert "require a response message" in _strip_ansi(result.output)
        client.max_task.assert_not_called()
        client.reply.assert_not_called()

    def test_max_error_aborts_before_reply(
        self, runner: CliRunner, tmp_config
    ) -> None:
        client = self._client_for_reply()
        client.max_task.return_value = {"error": "Task 'my-task' not found"}
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["reply", "my-task", "go on", "--max"])
        assert result.exit_code != 0
        client.reply.assert_not_called()

    def test_plain_reply_touches_no_model(
        self, runner: CliRunner, tmp_config
    ) -> None:
        client = self._client_for_reply()
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["reply", "my-task", "go on"])
        assert result.exit_code == 0
        client.get_task.assert_not_called()
        client.max_task.assert_not_called()
        client.unmax_task.assert_not_called()
        client.reply.assert_called_once_with("my-task", "go on")


# ── a maxed task is marked by its alias shape ───────────────────────


def _alias_span(cell) -> tuple[str, str]:
    """The ``(alias) `` / ``[ALIAS] `` span of a name cell or concise line.

    Returns ``(text, style)``. The alias is the first span that opens with a
    bracket; the pin marker and task number that may precede it do not.
    """
    span = next(sp for sp in cell.spans if cell.plain[sp.start:sp.end][:1] in "([")
    return cell.plain[span.start:span.end], str(span.style)


class TestMaxedAliasMark:
    """A maxed task's alias is ``[GK]`` in red; an ordinary one is ``(gk)`` in pink.

    Shape and colour together are the only mark a maxed task carries in
    `ilan ls`, `ilan dashboard`, the concise line and `ilan info`: no FABLE /
    ASTRA word. The red is the `bold red` the tag itself used to be drawn in,
    and the `ilan max` confirmation still prints the tag in, so the alias took
    over the tag's colour along with its job. What counts as maxed is the
    `max_tag` the server puts on the row — the very string the web app
    renders — so the two views cannot disagree about which tasks are maxed.
    """

    def _row(self, **extra) -> dict:
        row = {"name": "the-task", "alias": "gk", "status": "WORKING",
               "needs_review": False, "maxed": False, "model": None,
               "max_tag": None}
        row.update(extra)
        return row

    def _maxed(self, **extra) -> dict:
        return self._row(maxed=True, model="claude-fable-5-2", max_tag="FABLE",
                         engine="claude", **extra)

    def test_an_ordinary_alias_is_lowercase_in_parentheses(self) -> None:
        assert not _is_maxed(self._row())
        assert _format_alias(self._row()) == "(gk)"

    def test_a_fable_task_on_claude_is_capitals_in_brackets(self) -> None:
        assert _is_maxed(self._maxed())
        assert _format_alias(self._maxed()) == "[GK]"

    def test_an_astra_task_on_codex_gets_the_same_mark(self) -> None:
        """Both backends' max models get the same mark."""
        row = self._row(maxed=True, model="gpt-6.3-astra", max_tag="ASTRA", engine="codex")
        assert _is_maxed(row)
        assert _format_alias(row) == "[GK]"

    def test_the_maxed_alias_is_the_shape_in_the_tags_red(self) -> None:
        plain_text, plain_style = _alias_span(_build_name_cell(self._row()))
        maxed_text, maxed_style = _alias_span(_build_name_cell(self._maxed()))
        assert (plain_text, maxed_text) == ("(gk) ", "[GK] ")
        assert plain_style == ALIAS_STYLE == "bold pink1"
        assert maxed_style == ALIAS_MAXED_STYLE == MAX_TAG_STYLE == "bold red"
        assert _alias_style(self._row()) == ALIAS_STYLE
        assert _alias_style(self._maxed()) == ALIAS_MAXED_STYLE

    def test_the_maxed_colour_is_the_terminal_red_the_tag_used(self) -> None:
        """Read off the constants, not a colour name. `red` is the terminal
        theme's own red (ANSI colour 1), not a fixed palette entry, so the
        alias matches the `ilan max` confirmation's tag on any theme.
        """
        maxed = Style.parse(ALIAS_MAXED_STYLE)
        assert maxed.color == Color.parse("red")
        assert maxed.color.type is ColorType.STANDARD and maxed.color.number == 1
        assert maxed.bold
        assert Style.parse(ALIAS_STYLE).color != maxed.color  # pink stays pink

    def test_the_max_confirmation_prints_the_tag_in_the_same_style(
        self, runner: CliRunner, tmp_config, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """`ilan max` names the model in the tag's style; the alias now uses
        the same constant, so the two cannot drift apart.
        """
        import ilan.cli as cli_mod
        from rich.console import Console

        monkeypatch.setattr(cli_mod, "console", Console(
            width=120, force_terminal=True, color_system="256", no_color=False,
        ))
        client = _make_client()
        client.max_task.return_value = {"name": "the-task", "model": "claude-fable-5-2"}
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["max", "the-task"])
        assert result.exit_code == 0, result.output
        assert "\x1b[1;31mFABLE" in result.output

    def test_the_mark_follows_the_servers_tag_not_the_model_id(self) -> None:
        """The CLI never re-derives maxedness from a model id. A server still
        running older code can report a stale Fable pin on a codex task, which
        it gives no tag because Codex ignores it — and the alias stays
        ``(gk)``, exactly as that server's own tag disappeared.
        """
        row = self._row(model="claude-fable-5-2", engine="codex")
        assert _format_alias(row) == "(gk)"

    def test_an_older_servers_superseded_id_keeps_the_mark_it_tagged(self) -> None:
        """That same older server may still store the Fable id a task was maxed
        on before a bump; it tags it, so the CLI marks it, with no list of
        superseded ids of its own to keep in step."""
        row = self._row(model="claude-fable-5", engine="claude", max_tag="FABLE")
        assert _format_alias(row) == "[GK]"

    def test_the_name_cell_carries_the_mark_and_nothing_else(self) -> None:
        cell = _build_name_cell(self._maxed())
        assert cell.plain == "[GK] the-task"
        assert "FABLE" not in cell.plain and "\n" not in cell.plain

    def test_the_mark_sits_above_the_note_line(self) -> None:
        cell = _build_name_cell(self._maxed(notes="the reminder"))
        assert cell.plain.splitlines() == ["[GK] the-task", "the reminder"]

    def test_the_concise_line_carries_the_same_mark(self) -> None:
        maxed = _build_concise_task_line(self._maxed(status="NEEDS_ATTENTION"))
        plain = _build_concise_task_line(self._row(status="NEEDS_ATTENTION"))
        assert maxed.plain == "[GK] the-task NEEDS_ATTENTION"
        assert plain.plain == "(gk) the-task NEEDS_ATTENTION"
        assert _alias_span(maxed)[1] == ALIAS_MAXED_STYLE
        assert _alias_span(plain)[1] == ALIAS_STYLE

    def test_the_tree_label_carries_the_same_mark(self) -> None:
        node = _TreeNode(name="the-task", row=self._maxed())
        label = _build_tree_label(node, focus_name="x")
        assert label.plain.startswith("[GK] the-task")
        assert _alias_span(label)[1] == ALIAS_MAXED_STYLE

    def test_resolve_row_accepts_the_alias_as_the_listing_prints_it(self) -> None:
        """`ilan info GK`, copied from a maxed row, must find the task."""
        rows = [self._maxed(), self._row(name="other-task", alias="zz")]
        assert _resolve_row(rows, "GK") is rows[0]
        assert _resolve_row(rows, "gk") is rows[0]
        assert _resolve_row(rows, "ZZ") is rows[1]
        assert _resolve_row(rows, "the-task") is rows[0]
        assert _resolve_row(rows, "THE-TASK") is None  # names stay exact

    def test_search_still_finds_a_maxed_task_by_its_lowercase_alias(
        self, runner: CliRunner, tmp_config,
    ) -> None:
        """`ilan search` lowercases the whole concise line, so `gk` matches `[GK]`."""
        client = _make_client()
        client.list_tasks.return_value = {"tasks": [self._maxed()]}
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["search", "gk"])
        assert result.exit_code == 0
        assert "[GK] the-task" in _strip_ansi(result.output)

    def test_ls_output_prints_the_mark_and_never_the_tag(
        self, runner: CliRunner, tmp_config, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import ilan.cli as cli_mod
        from rich.console import Console

        # no_color=False + an explicit colour system: CI sets NO_COLOR, under
        # which Rich keeps bold but drops the colour codes this test counts.
        monkeypatch.setattr(cli_mod, "console", Console(
            width=120, force_terminal=True, color_system="256", no_color=False,
        ))
        stamps = {"created_at": "2026-04-13T00:00:00+00:00",
                  "status_changed_at": "2026-04-13T01:00:00+00:00"}
        client = _make_client()
        client.list_tasks.return_value = {"tasks": [
            {"name": "maxed-task", "alias": "aa", "status": "WORKING", "needs_review": False,
             "maxed": True, "model": "claude-fable-5-2", "max_tag": "FABLE",
             "engine": "claude", **stamps},
            {"name": "astra-task", "alias": "as", "status": "WORKING", "needs_review": False,
             "maxed": True, "model": "gpt-6.3-astra", "max_tag": "ASTRA",
             "engine": "codex", **stamps},
            {"name": "plain-task", "alias": "pp", "status": "WORKING", "needs_review": False,
             "maxed": False, "model": None, "max_tag": None, "engine": "claude", **stamps},
        ]}
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["ls"])
        assert result.exit_code == 0
        out = _strip_ansi(result.output)
        assert "FABLE" not in out and "ASTRA" not in out
        assert "[AA] maxed-task" in out and "[AS] astra-task" in out
        assert "(pp) plain-task" in out
        # The maxed aliases open in the tag's bold red (ANSI 31), the ordinary
        # one in pink1 (256-colour 218); the palette reds and the deeper pink
        # tried before (160, 88, 212) are gone.
        assert result.output.count("\x1b[1;31m[") == 2
        assert result.output.count("\x1b[1;38;5;218m(") == 1
        for gone in ("38;5;160", "38;5;88m", "38;5;212"):
            assert gone not in result.output


# ── task numbers in listings ────────────────────────────────────────


class TestTaskNumberDisplay:
    @staticmethod
    def _row(**overrides) -> dict:
        row = {
            "name": "closed-task",
            "alias": None,
            "number": 12,
            "status": "DONE",
            "needs_review": False,
            "created_at": "2026-04-13T00:00:00+00:00",
            "status_changed_at": "2026-04-13T01:00:00+00:00",
        }
        row.update(overrides)
        return row

    def test_concise_line_shows_number(self) -> None:
        line = _build_concise_task_line(self._row())
        assert line.plain == "12 closed-task DONE"

    def test_name_cell_shows_number(self) -> None:
        assert _build_name_cell(self._row()).plain == "12 closed-task"

    def test_number_is_dim(self) -> None:
        """The number is a quiet handle, not a headline like the alias."""
        cell = _build_name_cell(self._row())
        number_span = next(s for s in cell.spans if cell.plain[s.start:s.end] == "12 ")
        assert number_span.style == NUMBER_STYLE == "dim"

    def test_number_precedes_alias(self) -> None:
        """A DISCARDED task keeps its alias, so both markers show."""
        row = self._row(status="DISCARDED", alias="aa")
        assert _build_name_cell(row).plain == "12 (aa) closed-task"

    def test_number_follows_pin_marker(self) -> None:
        row = self._row(pinned=True)
        assert _build_name_cell(row).plain == f"{PIN_MARKER}12 closed-task"

    def test_live_task_hides_its_number(self) -> None:
        """A revived task keeps its number but cannot be undone by it."""
        row = self._row(status="NEEDS_ATTENTION", alias="aa")
        assert _build_name_cell(row).plain == "(aa) closed-task"
        assert _build_concise_task_line(row).plain == "(aa) closed-task NEEDS_ATTENTION"

    def test_task_closed_before_numbering_shows_none(self) -> None:
        """Tasks already DONE when this shipped have no number to show."""
        row = self._row(number=None)
        assert _build_name_cell(row).plain == "closed-task"

    def test_ls_all_shows_number(self, runner: CliRunner, tmp_config) -> None:
        client = _make_client()
        client.list_tasks.return_value = {"tasks": [self._row()]}
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["ls", "-a"])
        assert result.exit_code == 0
        assert "12 closed-task" in result.output

    def test_search_shows_number(self, runner: CliRunner, tmp_config) -> None:
        client = _make_client()
        client.list_tasks.return_value = {"tasks": [self._row()]}
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["search", "closed-task"])
        assert result.exit_code == 0
        assert "12 closed-task" in result.output

    def test_search_matches_on_number(self, runner: CliRunner, tmp_config) -> None:
        client = _make_client()
        client.list_tasks.return_value = {"tasks": [self._row()]}
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["search", "12"])
        assert result.exit_code == 0
        assert "closed-task" in result.output


# ── ilan add --claude / --codex ─────────────────────────────────────


class TestAddAgent:
    def test_codex_flag_passed_through(self, runner: CliRunner, tmp_config) -> None:
        client = _make_client()
        client.add_task.return_value = {"ok": True}
        with patch("ilan.cli._client", return_value=client), \
             patch("ilan.cli.shutil.which", return_value="/usr/bin/tmux"):
            result = runner.invoke(
                main, ["add", "-n", "codex-task", "-d", "do it", "--codex"]
            )
        assert result.exit_code == 0
        client.add_task.assert_called_once_with(
            "codex-task", "do it", "codex", max_model=False, level=None
        )

    def test_claude_flag_passed_through(self, runner: CliRunner, tmp_config) -> None:
        client = _make_client()
        client.add_task.return_value = {"ok": True}
        with patch("ilan.cli._client", return_value=client), \
             patch("ilan.cli.shutil.which", return_value="/usr/bin/tmux"):
            result = runner.invoke(
                main, ["add", "-n", "claude-task", "-d", "do it", "--claude"]
            )
        assert result.exit_code == 0
        client.add_task.assert_called_once_with(
            "claude-task", "do it", "claude", max_model=False, level=None
        )

    def test_agent_omitted_defaults_to_none(self, runner: CliRunner, tmp_config) -> None:
        client = _make_client()
        client.add_task.return_value = {"ok": True}
        with patch("ilan.cli._client", return_value=client), \
             patch("ilan.cli.shutil.which", return_value="/usr/bin/tmux"):
            result = runner.invoke(main, ["add", "-n", "plain-task", "-d", "do it"])
        assert result.exit_code == 0
        client.add_task.assert_called_once_with(
            "plain-task", "do it", None, max_model=False, level=None
        )

    def test_max_flag_leaves_the_backend_to_the_server(
        self, runner: CliRunner, tmp_config
    ) -> None:
        """Every backend has a max model, so --max no longer picks one: the
        task lands on the `default-backend` the server resolves."""
        client = _make_client()
        client.add_task.return_value = {"ok": True, "model": "claude-fable-5-2"}
        with patch("ilan.cli._client", return_value=client), \
             patch("ilan.cli.shutil.which", return_value="/usr/bin/tmux"):
            result = runner.invoke(
                main, ["add", "-n", "maxed-task", "-d", "do it", "--max"]
            )
        assert result.exit_code == 0
        client.add_task.assert_called_once_with(
            "maxed-task", "do it", None, max_model=True, level=None
        )
        assert "added on FABLE" in _strip_ansi(result.output)

    def test_max_combines_with_codex(
        self, runner: CliRunner, tmp_config
    ) -> None:
        """The pairing used to be rejected as contradictory; codex has its own
        max model now, and the tag reported names it."""
        client = _make_client()
        client.add_task.return_value = {"ok": True, "model": "gpt-6.3-astra"}
        with patch("ilan.cli._client", return_value=client), \
             patch("ilan.cli.shutil.which", return_value="/usr/bin/tmux"):
            result = runner.invoke(
                main, ["add", "-n", "maxed-codex", "-d", "do it", "--codex", "--max"]
            )
        assert result.exit_code == 0
        client.add_task.assert_called_once_with(
            "maxed-codex", "do it", "codex", max_model=True, level=None
        )
        out = _strip_ansi(result.output)
        assert "added on ASTRA" in out
        assert "gpt-6.3-astra" in out

    def test_max_reports_plainly_when_the_server_names_no_model(
        self, runner: CliRunner, tmp_config
    ) -> None:
        """A server too old to report the model it pinned still gets a clean
        confirmation, not a tag guessed from the client's own end."""
        client = _make_client()
        client.add_task.return_value = {"ok": True}
        with patch("ilan.cli._client", return_value=client), \
             patch("ilan.cli.shutil.which", return_value="/usr/bin/tmux"):
            result = runner.invoke(
                main, ["add", "-n", "old-server", "-d", "do it", "--max"]
            )
        assert result.exit_code == 0
        out = _strip_ansi(result.output)
        assert "Task old-server added." in _unwrap(out)
        assert "FABLE" not in out


# ── engine colour in the name cell ──────────────────────────────────

class TestNameCellEngineColour:
    def _row(self, engine: str | None) -> dict:
        row = {"name": "t", "alias": "", "status": "WORKING", "needs_review": False}
        if engine is not None:
            row["engine"] = engine
        return row

    def test_claude_name_uses_orange_style(self) -> None:
        cell = _build_name_cell(self._row(ENGINE_CLAUDE))
        styles = " ".join(str(span.style) for span in cell.spans)
        assert ENGINE_NAME_STYLE[ENGINE_CLAUDE] in styles

    def test_codex_name_uses_blue_style(self) -> None:
        cell = _build_name_cell(self._row(ENGINE_CODEX))
        styles = " ".join(str(span.style) for span in cell.spans)
        assert ENGINE_NAME_STYLE[ENGINE_CODEX] in styles

    def test_missing_engine_defaults_to_claude_style(self) -> None:
        cell = _build_name_cell(self._row(None))
        styles = " ".join(str(span.style) for span in cell.spans)
        assert ENGINE_NAME_STYLE[ENGINE_CLAUDE] in styles


class TestSwitchBackendCommand:
    def test_calls_client_and_reports_transition(
        self, runner: CliRunner, tmp_config
    ) -> None:
        client = _make_client()
        client.switch_backend.return_value = {
            "ok": True,
            "name": "my-task",
            "from_engine": "claude",
            "engine": "codex",
        }
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["task", "switch-backend", "my-task", "codex"])
        assert result.exit_code == 0
        client.switch_backend.assert_called_once_with("my-task", "codex")
        out = _strip_ansi(result.output)
        assert "my-task" in out
        assert "claude" in out and "codex" in out

    def test_error_exits_nonzero(self, runner: CliRunner, tmp_config) -> None:
        client = _make_client()
        client.switch_backend.return_value = {"error": "Task foo is DONE; cannot switch its backend."}
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["task", "switch-backend", "foo", "codex"])
        assert result.exit_code == 1

    def test_top_level_shortcut(self, runner: CliRunner, tmp_config) -> None:
        client = _make_client()
        client.switch_backend.return_value = {
            "ok": True,
            "name": "my-task",
            "from_engine": "claude",
            "engine": "codex",
        }
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["switch-backend", "my-task", "codex"])
        assert result.exit_code == 0
        client.switch_backend.assert_called_once_with("my-task", "codex")
        out = _strip_ansi(result.output)
        assert "my-task" in out
        assert "claude" in out and "codex" in out

    def test_backend_alias(self, runner: CliRunner, tmp_config) -> None:
        client = _make_client()
        client.switch_backend.return_value = {
            "ok": True,
            "name": "my-task",
            "from_engine": "claude",
            "engine": "codex",
        }
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["backend", "my-task", "codex"])
        assert result.exit_code == 0
        client.switch_backend.assert_called_once_with("my-task", "codex")
        out = _strip_ansi(result.output)
        assert "my-task" in out
        assert "claude" in out and "codex" in out


class TestRenameCommand:
    def _rename_client(self) -> MagicMock:
        client = _make_client()
        client.rename_task.return_value = {"old_name": "old-task", "new_name": "new-task"}
        client.reply.return_value = {"message": "replied"}
        return client

    def test_rename_without_description_does_not_reply(
        self, runner: CliRunner, tmp_config
    ) -> None:
        client = self._rename_client()
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["task", "rename", "old-task", "new-task"])
        assert result.exit_code == 0
        client.rename_task.assert_called_once_with("old-task", "new-task")
        client.reply.assert_not_called()

    def test_rename_with_description_replies_to_new_name(
        self, runner: CliRunner, tmp_config
    ) -> None:
        client = self._rename_client()
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(
                main,
                ["task", "rename", "old-task", "new-task", "-d", "keep going"],
            )
        assert result.exit_code == 0
        client.rename_task.assert_called_once_with("old-task", "new-task")
        client.reply.assert_called_once_with("new-task", "keep going")

    def test_top_level_shortcut_with_description(
        self, runner: CliRunner, tmp_config
    ) -> None:
        client = self._rename_client()
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(
                main, ["rename", "old-task", "new-task", "-d", "keep going"]
            )
        assert result.exit_code == 0
        client.rename_task.assert_called_once_with("old-task", "new-task")
        client.reply.assert_called_once_with("new-task", "keep going")

    def test_rename_error_skips_reply(self, runner: CliRunner, tmp_config) -> None:
        client = self._rename_client()
        client.rename_task.return_value = {"error": "no such task"}
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(
                main, ["rename", "old-task", "new-task", "-d", "keep going"]
            )
        assert result.exit_code == 1
        client.reply.assert_not_called()
