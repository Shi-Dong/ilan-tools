"""Numeric reply references resolve before task-specific CLI operations."""

from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from ilan.cli import main


@pytest.mark.parametrize("prefix", [["reply"], ["re"], ["task", "reply"]])
def test_numeric_reply_uses_task_name(prefix: list[str]) -> None:
    client = MagicMock()
    client.list_tasks.return_value = {
        "tasks": [{"name": "revived-task", "number": 12, "status": "AGENT_FINISHED"}]
    }
    client.reply.return_value = {"ok": True}
    with patch("ilan.cli._client", return_value=client), \
            patch("ilan.cli.cfg.load_last_tail", return_value=[]) as tail:
        result = CliRunner().invoke(main, [*prefix, "12", "hello"])
    assert result.exit_code == 0, result.output
    client.reply.assert_called_once_with("revived-task", "hello")
    if tail.called:
        tail.assert_called_once_with("revived-task")


@pytest.mark.parametrize("status", ["DONE", "DISCARDED"])
def test_numeric_reply_rejects_closed_before_model_switch(status: str) -> None:
    client = MagicMock()
    client.list_tasks.return_value = {
        "tasks": [{"name": "closed-task", "number": 12, "status": status}]
    }
    with patch("ilan.cli._client", return_value=client), \
            patch("ilan.cli._do_max") as switch:
        result = CliRunner().invoke(main, ["reply", "12", "hello", "--max"])
    assert result.exit_code == 1
    assert f"Task is {status}. Cannot reply." in result.output
    client.reply.assert_not_called()
    switch.assert_not_called()


def test_numeric_reply_unknown_number() -> None:
    client = MagicMock()
    client.list_tasks.return_value = {"tasks": []}
    with patch("ilan.cli._client", return_value=client):
        result = CliRunner().invoke(main, ["reply", "99", "hello"])
    assert result.exit_code == 1
    assert "Task 99 not found" in result.output
    client.reply.assert_not_called()


def test_numeric_reply_editor_and_model_switch_use_resolved_name() -> None:
    client = MagicMock()
    client.list_tasks.return_value = {
        "tasks": [{"name": "revived-task", "number": 12, "status": "AGENT_FINISHED"}]
    }
    client.reply.return_value = {"ok": True}
    with patch("ilan.cli._client", return_value=client), \
            patch("ilan.cli._collect_editor_reply", return_value="hello") as editor, \
            patch("ilan.cli._model_switch_needed", return_value=True), \
            patch("ilan.cli._do_max") as switch:
        result = CliRunner().invoke(main, ["reply", "12", "-e", "--max"])
    assert result.exit_code == 0, result.output
    editor.assert_called_once_with("revived-task")
    switch.assert_called_once_with("revived-task")
    client.reply.assert_called_once_with("revived-task", "hello")
