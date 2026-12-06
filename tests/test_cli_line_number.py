"""Tests for line-number mode: numbered tail output + ``@N`` expansion on reply."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

import ilan.config as cfg
from ilan.cli import _expand_at_refs, main


@pytest.fixture()
def runner() -> CliRunner:
    return CliRunner()


def _make_client() -> MagicMock:
    client = MagicMock()
    client.ensure_server.return_value = {}
    client.version_mismatch = None
    client.is_remote = False
    client.get_last_model.return_value = {"model": "claude-opus-4-8"}
    return client


def _enable_line_number(tmp_config: Path) -> None:
    tmp_config.parent.mkdir(parents=True, exist_ok=True)
    with open(tmp_config, "w") as f:
        json.dump({"line-number": True, "markdown": False}, f)


# ── tail rendering ───────────────────────────────────────────────────


class TestTailLineNumbers:
    def _logs(self) -> dict:
        return {
            "logs": [
                {"role": "assistant", "content": "hello\nworld",
                 "timestamp": "2026-04-13T00:00:00+00:00"},
                {"role": "user", "content": "thanks",
                 "timestamp": "2026-04-13T00:00:01+00:00"},
                {"role": "assistant", "content": "second msg\nsecond line",
                 "timestamp": "2026-04-13T00:00:02+00:00"},
            ],
        }

    def test_off_config_no_numbers(self, runner: CliRunner, tmp_config: Path) -> None:
        cfg.save({**cfg.DEFAULTS, "line-number": False})
        client = _make_client()
        client.get_logs.return_value = self._logs()
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["tail", "my-task", "-n", "3"])
        assert result.exit_code == 0
        assert "[1]" not in result.output
        assert "[2]" not in result.output

    def test_on_numbers_assistant_lines_only(self, runner: CliRunner, tmp_config: Path) -> None:
        _enable_line_number(tmp_config)
        client = _make_client()
        client.get_logs.return_value = self._logs()
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["tail", "my-task", "-n", "3"])
        assert result.exit_code == 0
        # Continuous numbering across the two assistant messages.
        assert "[1]" in result.output
        assert "[2]" in result.output
        assert "[3]" in result.output
        assert "[4]" in result.output
        assert "hello" in result.output
        assert "world" in result.output
        assert "second msg" in result.output
        # User lines must not be numbered.
        thanks_line = [l for l in result.output.splitlines() if "thanks" in l][0]
        assert "[" not in thanks_line or "[bold green]" in thanks_line  # only the User label bracket

    def test_on_caches_lines_for_reply(self, runner: CliRunner, tmp_config: Path) -> None:
        _enable_line_number(tmp_config)
        client = _make_client()
        client.get_logs.return_value = self._logs()
        with patch("ilan.cli._client", return_value=client):
            runner.invoke(main, ["tail", "my-task", "-n", "3"])
        cached = cfg.load_last_tail("my-task")
        assert cached == ["hello", "world", "second msg", "second line"]

    def test_on_with_no_n_uses_tail_endpoint(self, runner: CliRunner, tmp_config: Path) -> None:
        _enable_line_number(tmp_config)
        client = _make_client()
        client.get_tail.return_value = {
            "entries": [
                {"role": "assistant", "content": "only\nmsg",
                 "timestamp": "2026-04-13T00:00:00+00:00"},
            ],
        }
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["tail", "my-task"])
        assert result.exit_code == 0
        assert "[1]" in result.output
        assert "[2]" in result.output
        assert cfg.load_last_tail("my-task") == ["only", "msg"]


# ── @N expansion ─────────────────────────────────────────────────────


class TestExpandAtRefs:
    def test_replaces_in_range(self) -> None:
        lines = ["first", "second", "third"]
        out = _expand_at_refs("see @2 please", lines)
        assert out == "see\n\n> second\n\nplease"

    def test_a_lone_ref_is_just_the_blockquote(self) -> None:
        assert _expand_at_refs("@1", ["only"]) == "> only"

    def test_a_trailing_ref_ends_the_message(self) -> None:
        out = _expand_at_refs("what about @1", ["only"])
        assert out == "what about\n\n> only"

    def test_a_leading_ref_opens_the_message(self) -> None:
        out = _expand_at_refs("@1 why?", ["only"])
        assert out == "> only\n\nwhy?"

    def test_multiple_refs(self) -> None:
        lines = ["a", "b", "c"]
        out = _expand_at_refs("@1 and @3", lines)
        assert out == "> a\n\nand\n\n> c"

    def test_adjacent_refs_stay_separate_quotes(self) -> None:
        """Nothing but a space between two refs is still two blocks, not a
        blockquote whose second line ran into the first."""
        out = _expand_at_refs("@1 @2", ["a", "b"])
        assert out == "> a\n\n> b"

    def test_every_quoted_line_stands_alone(self) -> None:
        out = _expand_at_refs("compare @1 with @2 now", ["a", "b"])
        assert out.splitlines() == ["compare", "", "> a", "", "with", "", "> b", "", "now"]

    def test_an_empty_cached_line_has_no_trailing_space(self) -> None:
        assert _expand_at_refs("@2", ["a", ""]) == ">"

    def test_the_rest_of_the_message_keeps_its_layout(self) -> None:
        """Only the whitespace at the seam is rewritten; the user's own
        paragraph breaks and indentation survive."""
        out = _expand_at_refs("@1\n\nrun it:\n\n    ilan ls\n", ["a"])
        assert out == "> a\n\nrun it:\n\n    ilan ls\n"

    def test_out_of_range_left_alone(self) -> None:
        lines = ["only"]
        out = _expand_at_refs("@5 doesn't exist", lines)
        assert out == "@5 doesn't exist"

    def test_a_message_with_nothing_to_expand_is_untouched(self) -> None:
        """No substitution means no reflow: whitespace the user typed is
        still theirs."""
        assert _expand_at_refs("  @5 spaced  ", ["only"]) == "  @5 spaced  "

    def test_out_of_range_ref_survives_alongside_a_good_one(self) -> None:
        out = _expand_at_refs("@1 not @9", ["a"])
        assert out == "> a\n\nnot @9"

    def test_no_cache_passes_through(self) -> None:
        assert _expand_at_refs("@1 x", []) == "@1 x"

    def test_ignores_email_like_patterns(self) -> None:
        lines = ["the-line"]
        out = _expand_at_refs("reach user@1 via dm", lines)
        # The `@1` here is attached to an identifier on the left, so no replacement.
        assert out == "reach user@1 via dm"

    def test_no_digits_after_at_not_replaced(self) -> None:
        lines = ["x"]
        assert _expand_at_refs("just @word not a ref", lines) == "just @word not a ref"


class TestReplyExpansion:
    def test_off_no_expansion(self, runner: CliRunner, tmp_config: Path) -> None:
        cfg.save({**cfg.DEFAULTS, "line-number": False})
        cfg.save_last_tail("my-task", ["cached-line"])
        client = _make_client()
        client.reply.return_value = {"message": "ok"}
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["reply", "my-task", "see @1"])
        assert result.exit_code == 0
        client.reply.assert_called_once_with("my-task", "see @1")

    def test_on_expands_refs(self, runner: CliRunner, tmp_config: Path) -> None:
        _enable_line_number(tmp_config)
        cfg.save_last_tail("my-task", ["first line", "second line"])
        client = _make_client()
        client.reply.return_value = {"message": "ok"}
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["reply", "my-task", "clarify @2"])
        assert result.exit_code == 0
        client.reply.assert_called_once_with("my-task", "clarify\n\n> second line")

    def test_on_but_no_cache_passthrough(self, runner: CliRunner, tmp_config: Path) -> None:
        _enable_line_number(tmp_config)
        client = _make_client()
        client.reply.return_value = {"message": "ok"}
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["reply", "never-tailed", "hi @3"])
        assert result.exit_code == 0
        client.reply.assert_called_once_with("never-tailed", "hi @3")

    def test_re_shortcut_also_expands(self, runner: CliRunner, tmp_config: Path) -> None:
        _enable_line_number(tmp_config)
        cfg.save_last_tail("t", ["foo"])
        client = _make_client()
        client.reply.return_value = {"message": "ok"}
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["re", "t", "re: @1"])
        assert result.exit_code == 0
        client.reply.assert_called_once_with("t", "re:\n\n> foo")


class TestBranchExpansion:
    """``ilan task branch`` should expand ``@N`` against the parent's cached tail."""

    def _branch_resp(self) -> dict:
        return {"name": "child", "parent_name": "parent"}

    def test_off_no_expansion(self, runner: CliRunner, tmp_config: Path) -> None:
        cfg.save({**cfg.DEFAULTS, "line-number": False})
        cfg.save_last_tail("parent", ["cached-line"])
        client = _make_client()
        client.branch_task.return_value = self._branch_resp()
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(
                main, ["task", "branch", "parent", "-n", "child", "-d", "see @1"]
            )
        assert result.exit_code == 0
        client.branch_task.assert_called_once_with("parent", "child", "see @1")

    def test_description_expands_refs(self, runner: CliRunner, tmp_config: Path) -> None:
        _enable_line_number(tmp_config)
        cfg.save_last_tail("parent", ["first line", "second line"])
        client = _make_client()
        client.branch_task.return_value = self._branch_resp()
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(
                main,
                ["task", "branch", "parent", "-n", "child", "-d", "redo @1 and @2"],
            )
        assert result.exit_code == 0
        client.branch_task.assert_called_once_with(
            "parent", "child", "redo\n\n> first line\n\nand\n\n> second line"
        )

    def test_file_input_expands_refs(
        self, runner: CliRunner, tmp_config: Path, tmp_path: Path
    ) -> None:
        _enable_line_number(tmp_config)
        cfg.save_last_tail("parent", ["alpha", "beta"])
        msg_file = tmp_path / "msg.txt"
        msg_file.write_text("dig into @2 please")
        client = _make_client()
        client.branch_task.return_value = self._branch_resp()
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(
                main,
                ["task", "branch", "parent", "-n", "child", "-f", str(msg_file)],
            )
        assert result.exit_code == 0
        client.branch_task.assert_called_once_with(
            "parent", "child", "dig into\n\n> beta\n\nplease"
        )

    def test_no_message_is_refused(self, runner: CliRunner, tmp_config: Path) -> None:
        """Branching requires the child's first assignment, so there is
        nothing to expand and the client is never called."""
        _enable_line_number(tmp_config)
        cfg.save_last_tail("parent", ["x"])
        client = _make_client()
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(
                main, ["task", "branch", "parent", "-n", "child"]
            )
        assert result.exit_code != 0
        client.branch_task.assert_not_called()

    def test_shortcut_branch_also_expands(
        self, runner: CliRunner, tmp_config: Path
    ) -> None:
        _enable_line_number(tmp_config)
        cfg.save_last_tail("parent", ["only-line"])
        client = _make_client()
        client.branch_task.return_value = self._branch_resp()
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(
                main, ["branch", "parent", "-n", "child", "-d", "fix @1"]
            )
        assert result.exit_code == 0
        client.branch_task.assert_called_once_with(
            "parent", "child", "fix\n\n> only-line"
        )

    def test_uses_parent_tail_not_child(
        self, runner: CliRunner, tmp_config: Path
    ) -> None:
        """The cached tail must be looked up by the parent's name, not the child's."""
        _enable_line_number(tmp_config)
        cfg.save_last_tail("parent", ["from-parent"])
        cfg.save_last_tail("child", ["from-child"])
        client = _make_client()
        client.branch_task.return_value = self._branch_resp()
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(
                main, ["task", "branch", "parent", "-n", "child", "-d", "see @1"]
            )
        assert result.exit_code == 0
        client.branch_task.assert_called_once_with(
            "parent", "child", "see\n\n> from-parent"
        )


# ── config set for line-number ───────────────────────────────────────


class TestSetConfigLineNumber:
    def test_bool_config_roundtrips(self, tmp_config: Path) -> None:
        cfg.save({**cfg.DEFAULTS, "line-number": cfg.parse_bool("true")})
        assert cfg.load()["line-number"] is True
        cfg.save({**cfg.DEFAULTS, "line-number": cfg.parse_bool("false")})
        assert cfg.load()["line-number"] is False


# ── client-side routing for ``ilan config set`` ─────────────────────


class TestClientSideConfigSet:
    def test_line_number_writes_local_not_server(self, runner: CliRunner, tmp_config: Path) -> None:
        """``ilan config set line-number true`` must never hit the server."""
        client = _make_client()
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(
                main,
                ["config", "set", "line-number", "true"],
                input="y\n",
            )
        assert result.exit_code == 0
        client.set_config.assert_not_called()
        assert cfg.load()["line-number"] is True
        assert "client-side config" in result.output
        assert "this client" in result.output

    def test_line_number_false_writes_local(self, runner: CliRunner, tmp_config: Path) -> None:
        cfg.save({**cfg.DEFAULTS, "line-number": True})
        client = _make_client()
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(
                main,
                ["config", "set", "--yes", "line-number", "false"],
            )
        assert result.exit_code == 0
        client.set_config.assert_not_called()
        assert cfg.load()["line-number"] is False

    def test_declining_client_side_prompt_does_not_write(
        self, runner: CliRunner, tmp_config: Path,
    ) -> None:
        cfg.save({**cfg.DEFAULTS, "line-number": False})
        client = _make_client()
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(
                main,
                ["config", "set", "line-number", "true"],
                input="n\n",
            )
        assert result.exit_code != 0
        client.set_config.assert_not_called()
        assert cfg.load()["line-number"] is False

    def test_server_side_key_still_routes_to_server(self, runner: CliRunner, tmp_config: Path) -> None:
        """Non-client-side keys continue to go through the server."""
        client = _make_client()
        client.set_config.return_value = {
            "ok": True,
            "key": "model-claude",
            "value": "claude-sonnet-4-6",
        }
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(
                main,
                ["config", "set", "model-claude", "claude-sonnet-4-6"],
                input="y\n",
            )
        assert result.exit_code == 0
        client.set_config.assert_called_once_with(
            "model-claude", "claude-sonnet-4-6"
        )
        assert "server-side config" in result.output
        assert "connected ilan server" in result.output

    def test_declining_server_side_prompt_does_not_write(
        self, runner: CliRunner, tmp_config: Path,
    ) -> None:
        client = _make_client()
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(
                main,
                ["config", "set", "model-claude", "claude-sonnet-4-6"],
                input="n\n",
            )
        assert result.exit_code != 0
        client.set_config.assert_not_called()

    @pytest.mark.parametrize(
        ("key", "value", "expected"),
        [
            ("dashboard-interval", "7", 7),
            ("editor", "vim", "vim"),
        ],
    )
    def test_locally_consumed_keys_write_local(
        self,
        runner: CliRunner,
        tmp_config: Path,
        key: str,
        value: str,
        expected: object,
    ) -> None:
        client = _make_client()
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(
                main,
                ["config", "set", "--yes", key, value],
            )
        assert result.exit_code == 0
        client.set_config.assert_not_called()
        assert cfg.load()[key] == expected

    def test_show_overlays_client_side_keys(self, runner: CliRunner, tmp_config: Path) -> None:
        """``config show`` should surface the local value for client-side keys,
        not whatever stale value the server reports."""
        cfg.save({**cfg.DEFAULTS, "line-number": True})
        client = _make_client()
        # Server reports the stale default.
        client.get_config.return_value = {"config": {**cfg.DEFAULTS, "line-number": False}}
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["config", "show"])
        assert result.exit_code == 0
        # The row for line-number must show True (local), not False (server).
        line = [l for l in result.output.splitlines() if "line-number" in l][0]
        assert "True" in line

    def test_client_side_keys_set_matches_bool_keys(self) -> None:
        """Sanity check: every client-side bool toggle lives in BOOL_KEYS too."""
        assert cfg.CLIENT_SIDE_KEYS <= cfg.VALID_KEYS


# ── time-zone aliases via ``config set`` ────────────────────────────


class TestTimeZoneAliasSet:
    def test_alias_writes_resolved_iana_locally(self, runner: CliRunner, tmp_config: Path) -> None:
        """``ilan config set time-zone tokyo`` stores the resolved IANA name, no server hit."""
        client = _make_client()
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(
                main,
                ["config", "set", "--yes", "time-zone", "tokyo"],
            )
        assert result.exit_code == 0
        client.set_config.assert_not_called()
        assert cfg.load()["time-zone"] == "Asia/Tokyo"
        assert "client-side" in result.output

    @pytest.mark.parametrize(
        "alias,expected",
        [
            ("china", "Asia/Shanghai"),
            ("beijing", "Asia/Shanghai"),
            ("shanghai", "Asia/Shanghai"),
            ("wuhan", "Asia/Shanghai"),
            ("japan", "Asia/Tokyo"),
            ("korea", "Asia/Seoul"),
            ("uk", "Europe/London"),
            ("london", "Europe/London"),
            ("pacific", "US/Pacific"),
            ("western", "US/Pacific"),
            ("atlantic", "US/Eastern"),
            ("eastern", "US/Eastern"),
        ],
    )
    def test_all_aliases_via_config_set(self, runner: CliRunner, tmp_config: Path, alias: str, expected: str) -> None:
        client = _make_client()
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(
                main,
                ["config", "set", "--yes", "time-zone", alias],
            )
        assert result.exit_code == 0
        assert cfg.load()["time-zone"] == expected

    def test_alias_is_case_insensitive(self, runner: CliRunner, tmp_config: Path) -> None:
        client = _make_client()
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(
                main,
                ["config", "set", "--yes", "time-zone", "TOKYO"],
            )
        assert result.exit_code == 0
        assert cfg.load()["time-zone"] == "Asia/Tokyo"

    def test_raw_iana_name_still_accepted(self, runner: CliRunner, tmp_config: Path) -> None:
        client = _make_client()
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(
                main,
                ["config", "set", "--yes", "time-zone", "Europe/Paris"],
            )
        assert result.exit_code == 0
        assert cfg.load()["time-zone"] == "Europe/Paris"

    def test_no_top_level_set_command(self, runner: CliRunner, tmp_config: Path) -> None:
        """There must be no ``ilan set`` shorthand — only ``ilan config set``."""
        result = runner.invoke(main, ["set", "time-zone", "tokyo"])
        assert result.exit_code != 0


# ── --line-number / --no-line-number flag overrides ─────────────────


class TestTailFlagOverride:
    """The ``--line-number`` / ``--no-line-number`` flags override the config
    on a per-invocation basis when tailing a task's output."""

    def _logs(self) -> dict:
        return {
            "logs": [
                {"role": "assistant", "content": "alpha\nbeta",
                 "timestamp": "2026-04-13T00:00:00+00:00"},
            ],
        }

    def test_tail_flag_enables_when_config_off(
        self, runner: CliRunner, tmp_config: Path
    ) -> None:
        cfg.save({**cfg.DEFAULTS, "line-number": False, "markdown": False})
        client = _make_client()
        client.get_logs.return_value = self._logs()
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(
                main, ["tail", "my-task", "-n", "1", "--line-number"]
            )
        assert result.exit_code == 0
        assert "[1]" in result.output
        assert "[2]" in result.output
        # Config wasn't touched — still default off.
        assert cfg.load()["line-number"] is False

    def test_tail_flag_disables_when_config_on(
        self, runner: CliRunner, tmp_config: Path
    ) -> None:
        _enable_line_number(tmp_config)
        client = _make_client()
        client.get_logs.return_value = self._logs()
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(
                main, ["tail", "my-task", "-n", "1", "--no-line-number"]
            )
        assert result.exit_code == 0
        assert "[1]" not in result.output
        assert "[2]" not in result.output

    def test_task_tail_flag_enables(
        self, runner: CliRunner, tmp_config: Path
    ) -> None:
        client = _make_client()
        client.get_logs.return_value = self._logs()
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(
                main, ["task", "tail", "my-task", "-n", "1", "--line-number"]
            )
        assert result.exit_code == 0
        assert "[1]" in result.output

    def test_no_line_number_drops_panel_chrome(
        self, runner: CliRunner, tmp_config: Path
    ) -> None:
        """``--no-line-number`` also drops the Rich Panel box around each
        entry so the output is easy to copy out of the terminal without
        picking up box-drawing characters."""
        _enable_line_number(tmp_config)
        client = _make_client()
        client.get_logs.return_value = {
            "logs": [
                {"role": "assistant", "content": "hello\nworld",
                 "timestamp": "2026-04-13T00:00:00+00:00"},
                {"role": "user", "content": "thanks",
                 "timestamp": "2026-04-13T00:00:01+00:00"},
            ],
        }
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(
                main, ["tail", "my-task", "-n", "2", "--no-line-number"]
            )
        assert result.exit_code == 0
        # No box-drawing characters anywhere in the output.
        for ch in "╭╮╰╯│":
            assert ch not in result.output, f"unexpected {ch!r} in output"
        # Role labels still survive as plain-text headers so attribution
        # remains visible when -n surfaces multiple entries.
        assert "Assistant" in result.output
        assert "User" in result.output
        # Body content is printed flush-left, ready to copy.
        assert "hello" in result.output
        assert "world" in result.output
        assert "thanks" in result.output

    def test_line_number_keeps_panel_chrome(
        self, runner: CliRunner, tmp_config: Path
    ) -> None:
        """Sanity check: ``--line-number`` still renders the Panel border."""
        client = _make_client()
        client.get_logs.return_value = self._logs()
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(
                main, ["tail", "my-task", "-n", "1", "--line-number"]
            )
        assert result.exit_code == 0
        # Some box-drawing character must appear (Rich Panel border).
        assert any(ch in result.output for ch in "╭╮╰╯│"), (
            "expected Panel box-drawing chars when --line-number is on"
        )


class TestReplyFlagOverride:
    """``ilan re`` / ``ilan reply`` accept ``--line-number`` only in
    tail-display mode (no response provided)."""

    def _logs(self) -> dict:
        return {
            "logs": [
                {"role": "assistant", "content": "x\ny",
                 "timestamp": "2026-04-13T00:00:00+00:00"},
            ],
        }

    def test_re_no_message_flag_enables(
        self, runner: CliRunner, tmp_config: Path
    ) -> None:
        client = _make_client()
        client.get_logs.return_value = self._logs()
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(
                main, ["re", "my-task", "-n", "1", "--line-number"]
            )
        assert result.exit_code == 0
        assert "[1]" in result.output
        client.reply.assert_not_called()

    def test_re_no_message_no_flag_disables(
        self, runner: CliRunner, tmp_config: Path
    ) -> None:
        _enable_line_number(tmp_config)
        client = _make_client()
        client.get_logs.return_value = self._logs()
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(
                main, ["re", "my-task", "-n", "1", "--no-line-number"]
            )
        assert result.exit_code == 0
        assert "[1]" not in result.output

    def test_re_with_message_and_flag_errors(
        self, runner: CliRunner, tmp_config: Path
    ) -> None:
        client = _make_client()
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(
                main, ["re", "my-task", "some response", "--no-line-number"]
            )
        assert result.exit_code != 0
        # Console may wrap the message; check a stable substring.
        assert "cannot be used when a response" in result.output.replace("\n", " ")
        client.reply.assert_not_called()

    def test_re_with_message_and_line_number_flag_errors(
        self, runner: CliRunner, tmp_config: Path
    ) -> None:
        client = _make_client()
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(
                main, ["re", "my-task", "some response", "--line-number"]
            )
        assert result.exit_code != 0
        client.reply.assert_not_called()

    def test_reply_with_message_and_flag_errors(
        self, runner: CliRunner, tmp_config: Path
    ) -> None:
        client = _make_client()
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(
                main, ["reply", "my-task", "some response", "--no-line-number"]
            )
        assert result.exit_code != 0
        client.reply.assert_not_called()

    def test_task_reply_with_message_and_flag_errors(
        self, runner: CliRunner, tmp_config: Path
    ) -> None:
        client = _make_client()
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(
                main, ["task", "reply", "my-task", "msg", "--line-number"]
            )
        assert result.exit_code != 0
        client.reply.assert_not_called()

    def test_re_no_message_no_response_still_calls_reply_when_message_given(
        self, runner: CliRunner, tmp_config: Path
    ) -> None:
        """Regression: without the flag, providing a message still works."""
        client = _make_client()
        client.reply.return_value = {"message": "ok"}
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["re", "my-task", "some response"])
        assert result.exit_code == 0
        client.reply.assert_called_once_with("my-task", "some response")


class TestLsFlagOverride:
    """``ilan ls`` accepts ``--line-number`` only when a task name is given."""

    def _logs(self) -> dict:
        return {
            "logs": [
                {"role": "assistant", "content": "p\nq",
                 "timestamp": "2026-04-13T00:00:00+00:00"},
            ],
        }

    def test_ls_with_name_flag_enables(
        self, runner: CliRunner, tmp_config: Path
    ) -> None:
        client = _make_client()
        client.get_logs.return_value = self._logs()
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(
                main, ["ls", "my-task", "-n", "1", "--line-number"]
            )
        assert result.exit_code == 0
        assert "[1]" in result.output

    def test_ls_no_name_with_flag_errors(
        self, runner: CliRunner, tmp_config: Path
    ) -> None:
        client = _make_client()
        client.list_tasks.return_value = {"tasks": []}
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["ls", "--line-number"])
        assert result.exit_code != 0
        assert "requires a task name" in result.output.replace("\n", " ")

    def test_task_ls_no_name_with_flag_errors(
        self, runner: CliRunner, tmp_config: Path
    ) -> None:
        client = _make_client()
        client.list_tasks.return_value = {"tasks": []}
        with patch("ilan.cli._client", return_value=client):
            result = runner.invoke(main, ["task", "ls", "--no-line-number"])
        assert result.exit_code != 0
        assert "requires a task name" in result.output.replace("\n", " ")
