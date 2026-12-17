"""Tests for ``-r``/``--resend`` on the reply commands."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner
from rich.text import Text

from ilan import config as cfg
from ilan.cli import main
from ilan.client import Client
from ilan.models import TaskStatus
from ilan.server import IlanServer
from tests.helpers import get_json, post_json

_REPLY_PREFIXES = [["task", "reply"], ["reply"], ["re"]]


def _mock_client(
    *,
    name: str = "fix-bug",
    status: str = "AGENT_FINISHED",
    reply_every_seconds: int | None = None,
    logs: list[dict] | None = None,
) -> MagicMock:
    client = MagicMock()
    client.get_task.return_value = {
        "task": {
            "name": name,
            "status": status,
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
    client.get_logs.assert_called_once_with("fix-bug", mark_read=False)
    client.reply.assert_called_once_with("fix-bug", "Please re-run the tests")


def test_resend_decline_aborts_without_sending(tmp_config) -> None:
    client = _mock_client()
    with patch("ilan.cli._client", return_value=client):
        result = CliRunner().invoke(main, ["re", "fix-bug", "-r"], input="n\n")
    assert result.exit_code == 0, result.output
    assert "Aborted." in result.output
    client.get_logs.assert_called_once_with("fix-bug", mark_read=False)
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
    [{"role": "user", "content": "   \n\t  "}],
    [{"role": "user", "content": None}],
])
def test_resend_errors_when_no_previous_user_message(
    tmp_config, logs: list[dict],
) -> None:
    client = _mock_client(logs=logs)
    with patch("ilan.cli._client", return_value=client):
        result = CliRunner().invoke(main, ["re", "fix-bug", "-r"])
    assert result.exit_code == 1
    assert "no previous user message" in result.output.lower()
    assert "Do you wish to send it again?" not in result.output
    client.reply.assert_not_called()


def test_resend_skips_trailing_whitespace_only_user_entry(tmp_config) -> None:
    client = _mock_client(logs=[
        {"role": "user", "content": "Real message"},
        {"role": "user", "content": "   \n  "},
    ])
    with patch("ilan.cli._client", return_value=client):
        result = CliRunner().invoke(main, ["re", "fix-bug", "-r"], input="y\n")
    assert result.exit_code == 0, result.output
    client.reply.assert_called_once_with("fix-bug", "Real message")


@pytest.mark.parametrize("short_msg", ["a", "hi", " \nab\t "])
def test_resend_rejects_too_short_message_before_prompt_or_model_switch(
    tmp_config, short_msg: str,
) -> None:
    client = _mock_client(logs=[{"role": "user", "content": short_msg}])
    with (
        patch("ilan.cli._client", return_value=client),
        patch("ilan.cli._do_max") as switch,
    ):
        result = CliRunner().invoke(main, ["re", "fix-bug", "-r", "--max"])
    assert result.exit_code == 1
    assert "at least 3 characters" in result.output
    assert "Do you wish to send it again?" not in result.output
    switch.assert_not_called()
    client.reply.assert_not_called()


@pytest.mark.parametrize("status", ["DONE", "DISCARDED"])
@pytest.mark.parametrize("model_flag", [[], ["--max"], ["--unmax"]])
def test_resend_rejects_closed_task_by_name_before_logs_prompt_or_model_switch(
    tmp_config, status: str, model_flag: list[str],
) -> None:
    client = _mock_client(status=status)
    with (
        patch("ilan.cli._client", return_value=client),
        patch("ilan.cli._do_max") as do_max,
        patch("ilan.cli._do_unmax") as do_unmax,
    ):
        result = CliRunner().invoke(main, ["re", "fix-bug", "-r", *model_flag])
    assert result.exit_code == 1
    assert f"Task is {status}. Cannot reply." in result.output
    assert "Do you wish to send it again?" not in result.output
    client.get_logs.assert_not_called()
    do_max.assert_not_called()
    do_unmax.assert_not_called()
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


def test_resend_does_not_reexpand_at_refs_against_newer_tail(tmp_config) -> None:
    """Stored message already has original quotes expanded; literal @N stays intact."""
    expanded_with_literal_at = "Explain\n\n> Use @1 to quote line 1"
    client = _mock_client(logs=[{"role": "user", "content": expanded_with_literal_at}])
    cfg.save({**cfg.DEFAULTS, "line-number": True})
    cfg.save_last_tail("fix-bug", ["Unrelated newer line 1"])
    with patch("ilan.cli._client", return_value=client):
        result = CliRunner().invoke(main, ["re", "fix-bug", "-r"], input="y\n")
    assert result.exit_code == 0, result.output
    client.reply.assert_called_once_with("fix-bug", expanded_with_literal_at)


def test_resend_end_to_end_preserves_original_expanded_quote(
    ilan_server: IlanServer,
) -> None:
    """A reply sent with @1 is stored expanded and resent with that original quote."""
    post_json(ilan_server, "/tasks", {"name": "quote-task", "prompt": "Start task"})
    task = ilan_server.store.get_task("quote-task")
    assert task is not None
    task.set_status(TaskStatus.AGENT_FINISHED)
    ilan_server.store.put_task(task)

    cfg.save({**cfg.load(), "line-number": True})
    cfg.save_last_tail("quote-task", ["Original line one", "Original line two"])
    client = Client(port=ilan_server._test_port)

    with patch("ilan.cli._client", return_value=client):
        first = CliRunner().invoke(main, ["re", "quote-task", "Explain @1"])
    assert first.exit_code == 0, first.output

    # Simulate the agent finishing and producing a different tail before resend.
    task = ilan_server.store.get_task("quote-task")
    assert task is not None
    task.set_status(TaskStatus.AGENT_FINISHED)
    ilan_server.store.put_task(task)
    cfg.save_last_tail("quote-task", ["Brand new line one"])

    with patch("ilan.cli._client", return_value=client):
        second = CliRunner().invoke(main, ["re", "quote-task", "-r"], input="y\n")
    assert second.exit_code == 0, second.output

    expected = "Explain\n\n> Original line one"
    assert "Original line one" in second.output
    assert "Brand new line one" not in second.output
    user_logs = [
        e.content for e in ilan_server.store.read_logs("quote-task") if e.role == "user"
    ]
    assert user_logs[-2:] == [expected, expected]


def test_get_logs_mark_read_false_preserves_needs_review(
    ilan_server: IlanServer,
) -> None:
    post_json(ilan_server, "/tasks", {"name": "unread-task", "prompt": "Check logs"})
    task = ilan_server.store.get_task("unread-task")
    assert task is not None
    task.set_status(TaskStatus.AGENT_FINISHED)
    task.needs_review = True
    ilan_server.store.put_task(task)

    for qs in ("mark_read=false", "mark_read=0"):
        resp = get_json(ilan_server, f"/tasks/unread-task/logs?{qs}")
        assert len(resp["logs"]) == 1
        reloaded = ilan_server.store.get_task("unread-task")
        assert reloaded is not None and reloaded.needs_review is True

    # Default GET /logs still clears needs_review.
    get_json(ilan_server, "/tasks/unread-task/logs")
    reloaded = ilan_server.store.get_task("unread-task")
    assert reloaded is not None and reloaded.needs_review is False


def test_resend_abort_keeps_unread_task_unread_and_confirm_marks_read(
    ilan_server: IlanServer,
) -> None:
    post_json(ilan_server, "/tasks", {"name": "review-task", "prompt": "Check this"})
    task = ilan_server.store.get_task("review-task")
    assert task is not None
    task.set_status(TaskStatus.AGENT_FINISHED)
    task.needs_review = True
    ilan_server.store.put_task(task)

    client = Client(port=ilan_server._test_port)
    with patch("ilan.cli._client", return_value=client):
        aborted = CliRunner().invoke(main, ["re", "review-task", "-r"], input="n\n")
    assert aborted.exit_code == 0, aborted.output
    reloaded = ilan_server.store.get_task("review-task")
    assert reloaded is not None and reloaded.needs_review is True

    with patch("ilan.cli._client", return_value=client):
        sent = CliRunner().invoke(main, ["re", "review-task", "-r"], input="y\n")
    assert sent.exit_code == 0, sent.output
    reloaded = ilan_server.store.get_task("review-task")
    assert reloaded is not None and reloaded.needs_review is False


def test_resend_alias_reassigned_during_confirm_still_targets_original_task(
    ilan_server: IlanServer,
) -> None:
    """Resolving the canonical name upfront prevents alias reassignment races."""
    post_json(ilan_server, "/tasks", {"name": "task-a", "prompt": "Message for A"})
    post_json(ilan_server, "/tasks", {"name": "task-b", "prompt": "Message for B"})
    for task_name in ("task-a", "task-b"):
        task = ilan_server.store.get_task(task_name)
        assert task is not None
        task.set_status(TaskStatus.AGENT_FINISHED)
        ilan_server.store.put_task(task)
    post_json(ilan_server, "/tasks/task-a/alias", {"alias": "aa"})
    post_json(ilan_server, "/tasks/task-b/alias", {"alias": "bb"})

    def _confirm_and_reassign(*args, **kwargs) -> bool:
        post_json(ilan_server, "/tasks/task-a/alias", {"alias": "cc"})
        post_json(ilan_server, "/tasks/task-b/alias", {"alias": "aa"})
        return True

    client = Client(port=ilan_server._test_port)
    with (
        patch("ilan.cli._client", return_value=client),
        patch("ilan.cli.click.confirm", side_effect=_confirm_and_reassign),
    ):
        result = CliRunner().invoke(main, ["re", "aa", "-r"])
    assert result.exit_code == 0, result.output

    logs_a = [e.content for e in ilan_server.store.read_logs("task-a") if e.role == "user"]
    logs_b = [e.content for e in ilan_server.store.read_logs("task-b") if e.role == "user"]
    assert logs_a == ["Message for A", "Message for A"]
    assert logs_b == ["Message for B"]


@pytest.mark.parametrize("extra_flags", [[], ["-t", "30m"], ["--level", "max"]])
def test_resend_loop_started_during_confirm_refuses_without_override(
    ilan_server: IlanServer, extra_flags: list[str],
) -> None:
    """If a loop starts while sitting at [Y/n], -r refuses with -g and leaves the loop intact."""
    post_json(ilan_server, "/tasks", {"name": "race-loop", "prompt": "Original prompt"})
    task = ilan_server.store.get_task("race-loop")
    assert task is not None
    task.set_status(TaskStatus.AGENT_FINISHED)
    orig_reasoning = task.reasoning
    ilan_server.store.put_task(task)

    confirm_calls = 0

    def _confirm_and_start_loop(*args, **kwargs) -> bool:
        nonlocal confirm_calls
        confirm_calls += 1
        post_json(
            ilan_server,
            "/tasks/race-loop/reply",
            {"message": "Loop prompt", "every_seconds": 1800},
        )
        return True

    client = Client(port=ilan_server._test_port)
    with (
        patch("ilan.cli._client", return_value=client),
        patch("ilan.cli.click.confirm", side_effect=_confirm_and_start_loop),
    ):
        result = CliRunner().invoke(main, ["re", "race-loop", "-r", *extra_flags])
    assert result.exit_code == 1
    assert "looping" in result.output.lower()
    assert "-g" in result.output
    assert confirm_calls == 1

    reloaded = ilan_server.store.get_task("race-loop")
    assert reloaded is not None
    assert reloaded.reply_every_seconds == 1800
    assert reloaded.reply_every_message == "Loop prompt"
    assert reloaded.reasoning == orig_reasoning


@pytest.mark.parametrize("race_kind", ["loop", "done"])
def test_resend_max_race_during_confirm_does_not_mutate_model(
    ilan_server: IlanServer, race_kind: str,
) -> None:
    """If a task starts looping or closes during [Y/n], -r --max refuses without setting maxed."""
    post_json(ilan_server, "/tasks", {"name": "race-max", "prompt": "Original prompt"})
    task = ilan_server.store.get_task("race-max")
    assert task is not None
    task.set_status(TaskStatus.AGENT_FINISHED)
    ilan_server.store.put_task(task)

    def _confirm_and_race(*args, **kwargs) -> bool:
        if race_kind == "loop":
            post_json(
                ilan_server,
                "/tasks/race-max/reply",
                {"message": "Loop prompt", "every_seconds": 1800},
            )
        else:
            post_json(ilan_server, "/tasks/race-max/done")
        return True

    client = Client(port=ilan_server._test_port)
    with (
        patch("ilan.cli._client", return_value=client),
        patch("ilan.cli.click.confirm", side_effect=_confirm_and_race),
    ):
        result = CliRunner().invoke(main, ["re", "race-max", "-r", "--max"])
    assert result.exit_code == 1
    if race_kind == "loop":
        assert "looping" in result.output.lower()
        assert "-g" in result.output
    else:
        assert "Task is DONE. Cannot reply." in result.output

    reloaded = ilan_server.store.get_task("race-max")
    assert reloaded is not None
    assert reloaded.maxed is False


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
