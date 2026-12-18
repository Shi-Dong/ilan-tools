"""Task summary color toggling through the real HTTP client."""
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from ilan.cli import main
from ilan.client import Client
from ilan.models import Task
from ilan.task_display import _build_status_cell
from tests.test_pin import ilan_server, _post, _list


def test_toggle_persists_and_lists(ilan_server) -> None:
    store = ilan_server.store
    task = Task(name="example", prompt="p", alias="ab", summary_one_liner="Summary")
    store.put_task(task)
    for name, expected in [("ab", True), ("example", False)]:
        code, result = _post(ilan_server, f"/tasks/{name}/todo")
        assert code == 200
        assert result["todo"] is expected
        saved = store.get_task("example")
        assert saved.todo is expected
        assert saved.summary_one_liner == "Summary"
        assert saved.status == task.status
        assert _list(ilan_server)[0]["todo"] is expected
    assert _post(ilan_server, "/tasks/missing/todo")[0] == 404


def test_old_task_defaults_yellow() -> None:
    task = Task(name="old", prompt="p")
    data = task.to_dict()
    del data["todo"]
    assert Task.from_dict(data).todo is False


@pytest.mark.parametrize("todo,color", [(False, "yellow"), (True, "red")])
def test_actual_summary_style(todo: bool, color: str) -> None:
    cell = _build_status_cell({"status": "WORKING", "summary_one_liner": "Summary", "todo": todo})
    span = next(span for span in cell.spans if cell.plain[span.start:span.end] == "Summary")
    assert span.style == f"{color} italic"


@pytest.mark.parametrize("args", [["todo", "ab"], ["task", "todo", "ab"]])
def test_commands_use_real_client(args: list[str], ilan_server, tmp_config) -> None:
    ilan_server.store.put_task(Task(name="example", prompt="p", alias="ab"))
    client = Client()
    client._base_url = ilan_server._test_url
    with patch("ilan.cli._client", return_value=client):
        result = CliRunner().invoke(main, args)
    assert result.exit_code == 0, result.output
    assert "red" in result.output
    assert ilan_server.store.get_task("example").todo is True
