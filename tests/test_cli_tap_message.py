"""``ilan tap-message`` against a real server, through a real editor process."""

from __future__ import annotations

import shlex
import sys
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest
from click.testing import CliRunner, Result

from ilan import config as cfg
from ilan.cli import main
from ilan.client import Client
from ilan.models import TAP_MESSAGE
from ilan.server import IlanServer


@pytest.fixture()
def client(ilan_server: IlanServer) -> Iterator[Client]:
    """A client using *ilan_server* the way ``ILAN_SERVER_URL`` would."""
    remote = Client(base_url=ilan_server._test_url)
    with patch("ilan.cli._client", return_value=remote):
        yield remote


def _edit(tmp_path: Path, body: str) -> Result:
    """Run ``ilan tap-message`` with an editor that executes *body* on path ``p``."""
    script = tmp_path / "editor.py"
    script.write_text(f"import sys\nfrom pathlib import Path\np = Path(sys.argv[1])\n{body}\n")
    editor = shlex.split(shlex.join([sys.executable, str(script)]))
    with patch("ilan.cli._resolve_editor", return_value=editor):
        return CliRunner().invoke(main, ["tap-message"])


def _tap(client: Client) -> str:
    """Return the message ``ilan tap`` would send."""
    task = {"task": {"name": "t", "status": "WORKING"}}
    with patch.object(client, "get_task", return_value=task), \
         patch.object(client, "reply", return_value={"ok": True}) as reply:
        result = CliRunner().invoke(main, ["tap", "t"])
    assert result.exit_code == 0, result.output
    return reply.call_args.args[1]


def test_edit_is_prefilled_and_changes_what_tap_sends(client: Client, tmp_path: Path) -> None:
    result = _edit(
        tmp_path, f"assert p.read_text() == {TAP_MESSAGE!r}\np.write_text('line @1\\n[b]two\\n')",
    )
    assert result.exit_code == 0, result.output
    assert f"on the server at {client.base_url}" in " ".join(result.output.split())
    cfg.save({**cfg.load(), "line-number": True})
    cfg.save_last_tail("t", ["must not be quoted"])
    assert _tap(client) == "line @1\n[b]two"
    # The next edit starts from the customized message.
    assert _edit(tmp_path, "assert p.read_text() == 'line @1\\n[b]two'").exit_code == 0


@pytest.mark.parametrize(("text", "reason"), [
    ("", "empty"), (" \n\t\n", "empty"), ("hi", "shorter than 3"), ("  h \n\n", "shorter than 3"),
])
def test_rejected_save_restores_the_default_with_a_warning(
    client: Client, tmp_path: Path, text: str, reason: str,
) -> None:
    client.set_tap_message("custom")
    result = _edit(tmp_path, f"p.write_text({text!r})")
    assert result.exit_code == 0, result.output
    assert f"Warning: the message was {reason}" in result.output
    assert _tap(client) == TAP_MESSAGE


def test_abandoned_edit_changes_nothing(client: Client, tmp_path: Path) -> None:
    client.set_tap_message("custom")
    assert _edit(tmp_path, "p.write_text('')\nsys.exit(1)").exit_code == 1
    assert _tap(client) == "custom"


def test_unedited_message_is_not_saved(client: Client, tmp_path: Path) -> None:
    with patch.object(client, "set_tap_message") as set_tap_message:
        result = _edit(tmp_path, "pass")
    assert "unchanged" in result.output
    set_tap_message.assert_not_called()


def test_restore(client: Client) -> None:
    client.set_tap_message("custom")
    result = CliRunner().invoke(main, ["tap-message", "restore"])
    assert result.exit_code == 0, result.output
    assert _tap(client) == TAP_MESSAGE


def test_default_text_is_stored_as_unset(client: Client) -> None:
    client.set_tap_message(TAP_MESSAGE + "\n")
    assert not (cfg.get_workdir() / "tap-message.txt").exists()


def test_non_text_is_refused(client: Client) -> None:
    client.set_tap_message("custom")
    assert "error" in client.set_tap_message(5)
    assert _tap(client) == "custom"


def test_tap_message_is_not_a_config_key(client: Client) -> None:
    client.set_tap_message("custom")
    assert "tap-message" not in client.get_config()["config"]
    result = CliRunner().invoke(main, ["config", "set", "-y", "tap-message", "other"])
    assert result.exit_code == 1
    assert _tap(client) == "custom"


def test_config_show_points_to_the_command(client: Client) -> None:
    result = CliRunner().invoke(main, ["config", "show"])
    assert result.exit_code == 0, result.output
    assert "You can edit the message `ilan tap` sends via `ilan tap-message`." in " ".join(result.output.split())
