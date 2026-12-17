"""Tests for ``-r``/``--resend`` on the reply commands."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner
from rich.text import Text

from ilan.cli import main

_REPLY_PREFIXES = [["task", "reply"], ["reply"], ["re"]]


def _mock_client(
    *,
    name: str = "fix-bug",
    reply_every_seconds: int | None = None,
    logs: list[dict] | None = None,
) -> MagicMock:
    client = MagicMock()
    client.get_task.return_value = {
        "task": {
            "name": name,
            "status": "AGENT_FINISHED",
            "reply_every_seconds": reply_every_seconds,
        }
    }
    client.get_logs.return_value = {
        "name": name,
        "logs": logs if logs is not None else [
            {"role": "user", "content": "First prompt"},
            {"role": "assistant", "content": "First answer"},
            {"role": "user", "content": "Please re-run the tests"},
            {"role": "assistant", "content": "Done"},
        ],
    }
    client.reply.return_value = {
        "ok": True,
        "name": name,
        "message": f"Sent reply to {name}.",
    }
    return client


@pytest.mark.parametrize("prefix", _REPLY_PREFIXES)
@pytest.mark.parametrize("flag", ["-r", "--resend"])
@pytest.mark.parametrize("answer", ["\n", "y\n", "Y\n"])
def test_resend_confirms_and_sends_last_user_message(
    tmp_config, prefix: list[str], flag: str, answer: str,
) -> None:
    client = _mock_client()
    with patch("ilan.cli._client", return_value=client):
        result = CliRunner().invoke(main, [*prefix, "fix-bug", flag], input=answer)
    assert result.exit_code == 0, result.output
    assert "Your previous message to the agent is:" in result.output
    assert "Please re-run the tests" in result.output
    assert "Do you wish to send it again? [Y/n]" in result.output
    client.reply.assert_called_once_with("fix-bug", "Please re-run the tests")


def test_resend_decline_aborts_without_sending(tmp_config) -> None:
    client = _mock_client()
    with patch("ilan.cli._client", return_value=client):
        result = CliRunner().invoke(main, ["re", "fix-bug", "-r"], input="n\n")
    assert result.exit_code == 0, result.output
    assert "Aborted." in result.output
    client.reply.assert_not_called()


def test_resend_renders_message_in_italic_light_blue_and_escapes_markup(tmp_config) -> None:
    raw = "Check [bold]foo[/bold] & bar"
    client = _mock_client(logs=[{"role": "user", "content": raw}])
    printed: list[object] = []

    def _capture(*args, **kwargs):
        if args:
            printed.append(args[0])

    with (
        patch("ilan.cli._client", return_value=client),
        patch("ilan.cli.console.print", side_effect=_capture),
    ):
        result = CliRunner().invoke(main, ["re", "fix-bug", "-r"], input="n\n")
    assert result.exit_code == 0, result.output
    styled = [item for item in printed if isinstance(item, Text)]
    assert len(styled) == 1
    assert styled[0].plain == raw
    assert styled[0].style == "italic bright_blue"


@pytest.mark.parametrize("logs", [
    [],
    [{"role": "assistant", "content": "Only assistant"}],
    [{"role": "user", "content": ""}],
])
def test_resend_errors_when_no_previous_user_message(
    tmp_config, logs: list[dict],
) -> None:
    client = _mock_client(logs=logs)
    with patch("ilan.cli._client", return_value=client):
        result = CliRunner().invoke(main, ["re", "fix-bug", "-r"])
    assert result.exit_code == 1
    assert "no previous user message" in result.output.lower()
    client.reply.assert_not_called()


def test_resend_errors_on_looping_task_and_points_to_go(tmp_config) -> None:
    client = _mock_client(reply_every_seconds=1800)
    with patch("ilan.cli._client", return_value=client):
        result = CliRunner().invoke(main, ["re", "fix-bug", "-r"])
    assert result.exit_code == 1
    assert "looping" in result.output.lower()
    assert "-g" in result.output
    client.get_logs.assert_not_called()
    client.reply.assert_not_called()


def test_resend_works_with_level_and_every(tmp_config) -> None:
    client = _mock_client()
    with patch("ilan.cli._client", return_value=client):
        result = CliRunner().invoke(
            main, ["re", "fix-bug", "-r", "--level", "max", "-t", "30m"],
            input="y\n",
        )
    assert result.exit_code == 0, result.output
    client.reply.assert_called_once_with(
        "fix-bug", "Please re-run the tests", every_seconds=1800, level="max",
    )


@pytest.mark.parametrize("prefix", _REPLY_PREFIXES)
@pytest.mark.parametrize("extra", [
    ["hello"], ["-e"], ["-g"], ["-u"], ["-n", "2"],
    ["-m"], ["--no-md"], ["--line-number"], ["--no-line-number"],
])
def test_resend_refuses_incompatible_args_and_flags(
    tmp_config, prefix: list[str], extra: list[str],
) -> None:
    with patch("ilan.cli._client") as client:
        result = CliRunner().invoke(main, [*prefix, "fix-bug", "-r", *extra])
    assert result.exit_code == 1, result.output
    client.assert_not_called()
