"""Integration tests for ilan.server — HTTP routes with a real server."""

from __future__ import annotations

import os
import subprocess
import sys
import json
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

import ilan.server as srv_mod
from ilan import __version__
from ilan.client import Client
from ilan.models import (
    ASTRA_MODEL,
    CANCEL_MESSAGE,
    CANCEL_WINDOW_SECONDS,
    ENGINE_CLAUDE,
    FABLE_MODEL,
    MAX_MODELS,
    LogEntry,
    MaxModel,
    Task,
    TaskStatus,
)
from ilan.server import IlanServer
from ilan.server_state import read_server_info, read_server_owner
from ilan.store import Store

from tests.helpers import get_json as _get, post_json as _post, running_server


def test_wait_until_serving_returns_only_after_recovery(
    tmp_workdir: Path, tmp_config: Path, env_with_mock_claude: None
) -> None:
    """``wait_until_serving`` must not return while ``recover()`` is in flight.

    Every server fixture in the suite depends on this ordering. Without it a
    test seeds its tasks, recovery runs a moment later and reclaims them, and
    the test fails on state it never asked for — which is how this showed up
    originally: an intermittent CI-only failure in an unrelated assertion.
    """
    import ilan.config as cfg_mod

    cfg_mod.save({**cfg_mod.DEFAULTS, "workdir": str(tmp_workdir)})

    server = IlanServer()
    recovery_done = threading.Event()

    def _slow_recover() -> list[str]:
        time.sleep(0.3)
        recovery_done.set()
        return []

    server.runner.recover = _slow_recover  # type: ignore[method-assign]
    server.runner.reap_finished = lambda: None  # type: ignore[method-assign]

    with running_server(server):
        assert recovery_done.is_set(), (
            "wait_until_serving() returned while recover() was still running"
        )


def _delete(server: IlanServer, path: str) -> dict:
    url = f"{server._test_url}{path}"  # type: ignore[attr-defined]
    req = Request(url, method="DELETE")
    try:
        with urlopen(req, timeout=5) as resp:
            return json.loads(resp.read())
    except HTTPError as exc:
        return json.loads(exc.read())


# ── read_server_info ────────────────────────────────────────────────────


class TestReadServerInfo:
    """The pid-file liveness probe, including the cross-user EPERM case."""

    _INFO = {"pid": 12345, "port": 4526}

    def _pid_file(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        pf = tmp_path / "server.pid"
        monkeypatch.setattr("ilan.server_state.pid_file_path", lambda: pf)
        return pf

    def test_missing_pid_file_returns_none(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        self._pid_file(tmp_path, monkeypatch)
        assert read_server_info() is None

    def test_alive_pid_returns_info(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        pf = self._pid_file(tmp_path, monkeypatch)
        pf.write_text(json.dumps(self._INFO))
        monkeypatch.setattr("ilan.server_state.os.kill", lambda pid, sig: None)
        assert read_server_info() == self._INFO
        assert pf.exists()

    def test_permission_error_means_alive_and_keeps_pid_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """EPERM from kill(pid, 0) = pid exists but is owned by another user.

        A client running as a different account than the server must still
        see the server as alive, and must not delete its pid file.
        """
        pf = self._pid_file(tmp_path, monkeypatch)
        pf.write_text(json.dumps(self._INFO))

        def _kill(pid: int, sig: int) -> None:
            raise PermissionError

        monkeypatch.setattr("ilan.server_state.os.kill", _kill)
        assert read_server_info() == self._INFO
        assert pf.exists()

    def test_dead_pid_removes_pid_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        pf = self._pid_file(tmp_path, monkeypatch)
        pf.write_text(json.dumps(self._INFO))

        def _kill(pid: int, sig: int) -> None:
            raise ProcessLookupError

        monkeypatch.setattr("ilan.server_state.os.kill", _kill)
        assert read_server_info() is None
        assert not pf.exists()

    def test_corrupt_json_removes_pid_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        pf = self._pid_file(tmp_path, monkeypatch)
        pf.write_text("not json")
        assert read_server_info() is None
        assert not pf.exists()

    def test_missing_pid_key_removes_pid_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        pf = self._pid_file(tmp_path, monkeypatch)
        pf.write_text(json.dumps({"port": 4526}))
        assert read_server_info() is None
        assert not pf.exists()


# ── server.owner pinning ────────────────────────────────────────────────


class TestServerOwnerPinning:
    """The ``server.owner`` marker that pins server startup to one account."""

    def _owner_file(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        path = tmp_path / "server.owner"
        monkeypatch.setattr("ilan.server_state.server_owner_path", lambda: path)
        return path

    def test_missing_file_means_unpinned(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        self._owner_file(tmp_path, monkeypatch)
        assert read_server_owner() is None

    def test_owner_is_stripped(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        self._owner_file(tmp_path, monkeypatch).write_text("alice\n")
        assert read_server_owner() == "alice"

    def test_blank_file_means_unpinned(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        self._owner_file(tmp_path, monkeypatch).write_text("  \n")
        assert read_server_owner() is None

    def test_main_refuses_other_account(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setattr("ilan.server.read_server_owner", lambda: "alice")
        monkeypatch.setattr("ilan.server.getpass.getuser", lambda: "bob")
        with (
            patch.object(srv_mod, "IlanServer") as server_cls,
            pytest.raises(SystemExit) as excinfo,
        ):
            srv_mod.main()
        assert excinfo.value.code == 1
        server_cls.assert_not_called()
        err = capsys.readouterr().err
        assert "'alice'" in err and "'bob'" in err

    def test_main_starts_for_pinned_account(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr("ilan.server.read_server_owner", lambda: "alice")
        monkeypatch.setattr("ilan.server.getpass.getuser", lambda: "alice")
        with patch.object(srv_mod, "IlanServer") as server_cls:
            srv_mod.main()
        server_cls.return_value.run.assert_called_once()

    def test_main_starts_when_unpinned(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr("ilan.server.read_server_owner", lambda: None)
        with patch.object(srv_mod, "IlanServer") as server_cls:
            srv_mod.main()
        server_cls.return_value.run.assert_called_once()

    def test_client_refuses_to_autostart_for_other_account(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.delenv("ILAN_SERVER_URL", raising=False)
        monkeypatch.setattr("ilan.client.read_server_owner", lambda: "alice")
        monkeypatch.setattr("ilan.client.getpass.getuser", lambda: "bob")
        c = Client()
        with (
            patch.object(Client, "_probe", return_value=None),
            patch.object(Client, "_start_server") as start,
            pytest.raises(RuntimeError, match="pinned to user 'alice'"),
        ):
            c.ensure_server()
        start.assert_not_called()

    def test_client_autostarts_for_pinned_account(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.delenv("ILAN_SERVER_URL", raising=False)
        monkeypatch.setattr("ilan.client.read_server_owner", lambda: "alice")
        monkeypatch.setattr("ilan.client.getpass.getuser", lambda: "alice")
        c = Client()
        info = {"pid": 1, "port": 4526}
        with patch.object(Client, "_probe", return_value=None), \
             patch.object(Client, "_start_server") as start, \
             patch.object(Client, "_wait_for_server", return_value=info):
            assert c.ensure_server() == info
        start.assert_called_once()

    def test_client_uses_running_server_regardless_of_owner(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Pinning restricts *starting* servers, not talking to one."""
        monkeypatch.delenv("ILAN_SERVER_URL", raising=False)
        monkeypatch.setattr("ilan.client.read_server_owner", lambda: "alice")
        monkeypatch.setattr("ilan.client.getpass.getuser", lambda: "bob")
        c = Client()
        info = {"pid": 1, "port": 4526}
        with patch.object(Client, "_probe", return_value=info):
            assert c.ensure_server() == info


# ── Health & Version ────────────────────────────────────────────────────


class TestHealthVersion:
    def test_health(self, ilan_server: IlanServer) -> None:
        resp = _get(ilan_server, "/health")
        assert resp["status"] == "ok"

    def test_version(self, ilan_server: IlanServer) -> None:
        resp = _get(ilan_server, "/version")
        assert resp["version"] == __version__
        assert "commit" in resp


# ── Config ──────────────────────────────────────────────────────────────


class TestConfig:
    def test_get_config(self, ilan_server: IlanServer) -> None:
        resp = _get(ilan_server, "/config")
        assert "config" in resp
        assert resp["config"]["model-claude"] == "claude-opus-5-5"
        assert resp["config"]["model-codex"] == "gpt-6.2-sol"

    def test_set_config(self, ilan_server: IlanServer) -> None:
        resp = _post(ilan_server, "/config/set",
                     {"key": "model-claude", "value": "claude-sonnet-4-6"})
        assert resp.get("ok") is True
        assert resp["value"] == "claude-sonnet-4-6"

        # Verify it persists
        resp = _get(ilan_server, "/config")
        assert resp["config"]["model-claude"] == "claude-sonnet-4-6"

    @pytest.mark.parametrize(
        ("value", "expected"), [("true", True), ("false", False)]
    )
    def test_set_api_key_mode(
        self, ilan_server: IlanServer, value: str, expected: bool
    ) -> None:
        resp = _post(
            ilan_server,
            "/config/set",
            {"key": "api-key-mode", "value": value},
        )
        assert resp.get("ok") is True
        assert resp["value"] is expected
        config = _get(ilan_server, "/config")["config"]
        assert config["api-key-mode"] is expected

    def test_set_config_invalid_key(self, ilan_server: IlanServer) -> None:
        resp = _post(ilan_server, "/config/set", {"key": "bad-key", "value": "x"})
        assert "error" in resp

    @pytest.mark.parametrize(
        ("key", "value"),
        [
            ("dashboard-interval", "3"),
            ("editor", "vim"),
            ("line-number", "true"),
        ],
    )
    def test_set_config_rejects_client_side_key(
        self, ilan_server: IlanServer, key: str, value: str,
    ) -> None:
        """Client-side keys must not be settable via the server."""
        resp = _post(ilan_server, "/config/set", {"key": key, "value": value})
        assert "error" in resp
        assert "client-side" in resp["error"]

    def test_set_config_model_rejects_alias(self, ilan_server: IlanServer) -> None:
        """CLI aliases like 'opus' are not exact model ids; the set must be
        rejected and the previous value kept."""
        resp = _post(ilan_server, "/config/set", {"key": "model-claude", "value": "opus"})
        assert "error" in resp
        assert "model-claude" in resp["error"]
        conf = _get(ilan_server, "/config")["config"]
        assert conf["model-claude"] == "claude-opus-5-5"

    def test_set_config_model_rejects_garbage_codex_id(
        self, ilan_server: IlanServer
    ) -> None:
        resp = _post(ilan_server, "/config/set", {"key": "model-codex", "value": "sol"})
        assert "error" in resp
        assert "model-codex" in resp["error"]
        conf = _get(ilan_server, "/config")["config"]
        assert conf["model-codex"] == "gpt-6.2-sol"

    def test_set_config_model_accepts_exact_ids(
        self, ilan_server: IlanServer
    ) -> None:
        for key, value in (
            ("model-claude", "claude-fable-5-2"),
            ("model-codex", "gpt-5.1-codex-max"),
        ):
            resp = _post(ilan_server, "/config/set", {"key": key, "value": value})
            assert resp.get("ok") is True
            assert resp["value"] == value

    def test_set_config_default_backend_accepts_valid_engines(
        self, ilan_server: IlanServer
    ) -> None:
        for engine in ("codex", "claude"):
            resp = _post(ilan_server, "/config/set", {"key": "default-backend", "value": engine})
            assert resp.get("ok") is True
            assert resp["value"] == engine

    def test_set_config_default_backend_rejects_invalid_value(
        self, ilan_server: IlanServer
    ) -> None:
        resp = _post(ilan_server, "/config/set", {"key": "default-backend", "value": "gpt"})
        assert "error" in resp
        assert "default-backend" in resp["error"]
        # The bad value must not be persisted.
        conf = _get(ilan_server, "/config")["config"]
        assert conf["default-backend"] == "claude"

    def test_effort_is_no_longer_a_config_key(self, ilan_server: IlanServer) -> None:
        resp = _post(ilan_server, "/config/set", {"key": "effort", "value": "low"})
        assert "error" in resp
        assert "effort" not in _get(ilan_server, "/config")["config"]

    def test_set_config_summary_api_url_accepts_http_and_empty(
        self, ilan_server: IlanServer,
    ) -> None:
        resp = _post(
            ilan_server,
            "/config/set",
            {"key": "summary-api-url", "value": "  https://llm.example.com/v1  "},
        )
        assert resp.get("ok") is True
        assert resp["value"] == "https://llm.example.com/v1"

        clear = _post(
            ilan_server,
            "/config/set",
            {"key": "summary-api-url", "value": ""},
        )
        assert clear.get("ok") is True
        assert clear["value"] == ""

    @pytest.mark.parametrize("bad_url", ["not-a-url", "file:///etc/passwd", "ftp://host/v1"])
    def test_set_config_summary_api_url_rejects_invalid_url(
        self, ilan_server: IlanServer, bad_url: str,
    ) -> None:
        resp = _post(
            ilan_server,
            "/config/set",
            {"key": "summary-api-url", "value": bad_url},
        )
        assert "error" in resp
        assert _get(ilan_server, "/config")["config"]["summary-api-url"] == ""

    def test_set_config_summary_keys_strip_whitespace(
        self, ilan_server: IlanServer,
    ) -> None:
        for key, raw, expected in (
            ("summary-model", "  custom-model  ", "custom-model"),
            ("summary-api-key", "  secret-12345  ", "secret-12345"),
            ("summary-reasoning-effort", "  low  ", "low"),
        ):
            resp = _post(ilan_server, "/config/set", {"key": key, "value": raw})
            assert resp.get("ok") is True
            assert resp["value"] == expected


# ── Tasks CRUD ──────────────────────────────────────────────────────────


class TestTasksCRUD:
    def test_add_task(self, ilan_server: IlanServer) -> None:
        resp = _post(ilan_server, "/tasks", {"name": "test-task", "prompt": "Do something"})
        assert resp.get("ok") is True

    def test_add_task_logs_opening_prompt(self, ilan_server: IlanServer) -> None:
        """Creation records the opening prompt so the log always opens with it,
        even if a reply is logged before the first spawn."""
        _post(ilan_server, "/tasks", {"name": "log-open", "prompt": "build X"})
        logs = _get(ilan_server, "/tasks/log-open/logs")["logs"]
        assert [(e["role"], e["content"]) for e in logs] == [("user", "build X")]

    def test_reply_right_after_create_keeps_prompt_first(self, ilan_server: IlanServer) -> None:
        """A reply right after creation is logged after the opening
        prompt, preserving chronological order in the unified log."""
        _post(ilan_server, "/tasks", {"name": "reply-order", "prompt": "build X"})
        _post(ilan_server, "/tasks/reply-order/reply", {"message": "also do Y"})
        logs = _get(ilan_server, "/tasks/reply-order/logs")["logs"]
        assert [(e["role"], e["content"]) for e in logs] == [
            ("user", "build X"),
            ("user", "also do Y"),
        ]

    def test_add_task_defaults_to_claude_engine(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "eng-default", "prompt": "P"})
        task = _get(ilan_server, "/tasks/eng-default")["task"]
        assert task["engine"] == "claude"

    def test_add_task_with_codex_agent(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "eng-codex", "prompt": "P", "agent": "codex"})
        task = _get(ilan_server, "/tasks/eng-codex")["task"]
        assert task["engine"] == "codex"

    def test_add_task_starts_at_the_default_level(self, ilan_server: IlanServer) -> None:
        resp = _post(ilan_server, "/tasks", {"name": "lvl-default", "prompt": "P"})
        assert resp["reasoning"] == "low"
        assert _get(ilan_server, "/tasks/lvl-default")["task"]["reasoning"] == "low"

    def test_add_task_with_level(self, ilan_server: IlanServer) -> None:
        resp = _post(ilan_server, "/tasks", {"name": "lvl-max", "prompt": "P", "level": " MAX "})
        assert resp["reasoning"] == "max"
        assert _get(ilan_server, "/tasks/lvl-max")["task"]["reasoning"] == "max"

    def test_add_task_invalid_level_rejected(self, ilan_server: IlanServer) -> None:
        resp = _post(ilan_server, "/tasks", {"name": "lvl-bad", "prompt": "P", "level": "high"})
        assert "error" in resp
        assert _get(ilan_server, "/tasks/lvl-bad").get("error")

    def test_add_task_invalid_agent_rejected(self, ilan_server: IlanServer) -> None:
        resp = _post(ilan_server, "/tasks", {"name": "eng-bad", "prompt": "P", "agent": "gpt"})
        assert "error" in resp
        assert _get(ilan_server, "/tasks/eng-bad").get("error")

    def test_add_task_uses_config_default_backend(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/config/set", {"key": "default-backend", "value": "codex"})
        _post(ilan_server, "/tasks", {"name": "eng-cfg", "prompt": "P"})
        task = _get(ilan_server, "/tasks/eng-cfg")["task"]
        assert task["engine"] == "codex"

    def test_add_task_with_max_sets_fable_model(self, ilan_server: IlanServer) -> None:
        resp = _post(ilan_server, "/tasks", {"name": "max-task", "prompt": "P", "max": True})
        assert resp.get("ok") is True
        assert resp["model"] == FABLE_MODEL
        task = _get(ilan_server, "/tasks/max-task")["task"]
        assert task["model"] == FABLE_MODEL
        assert task["engine"] == "claude"

    def test_add_task_without_max_has_no_model(self, ilan_server: IlanServer) -> None:
        resp = _post(ilan_server, "/tasks", {"name": "plain-model", "prompt": "P"})
        assert resp["model"] is None
        task = _get(ilan_server, "/tasks/plain-model")["task"]
        assert task["model"] is None

    def test_add_task_with_max_on_codex_sets_astra_model(
        self, ilan_server: IlanServer,
    ) -> None:
        """The pairing used to be rejected: max was Claude-only."""
        resp = _post(
            ilan_server, "/tasks",
            {"name": "max-codex", "prompt": "P", "agent": "codex", "max": True},
        )
        assert resp.get("ok") is True
        assert resp["model"] == ASTRA_MODEL
        task = _get(ilan_server, "/tasks/max-codex")["task"]
        assert task["model"] == ASTRA_MODEL
        assert task["engine"] == "codex"

    def test_add_task_with_max_follows_the_default_backend(
        self, ilan_server: IlanServer,
    ) -> None:
        """No --claude/--codex means the server picks the backend, so it is the
        server that has to pick the matching max model too."""
        _post(ilan_server, "/config/set", {"key": "default-backend", "value": "codex"})
        _post(ilan_server, "/tasks", {"name": "max-default", "prompt": "P", "max": True})
        task = _get(ilan_server, "/tasks/max-default")["task"]
        assert task["engine"] == "codex"
        assert task["model"] == ASTRA_MODEL

    def test_add_duplicate_task(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "dup-task", "prompt": "A"})
        resp = _post(ilan_server, "/tasks", {"name": "dup-task", "prompt": "B"})
        assert "error" in resp

    def test_add_task_short_name(self, ilan_server: IlanServer) -> None:
        resp = _post(ilan_server, "/tasks", {"name": "ab", "prompt": "Too short"})
        assert "error" in resp

    def test_add_task_invalid_chars(self, ilan_server: IlanServer) -> None:
        resp = _post(ilan_server, "/tasks", {"name": "has space", "prompt": "P"})
        assert "error" in resp

    def test_add_task_special_chars(self, ilan_server: IlanServer) -> None:
        resp = _post(ilan_server, "/tasks", {"name": "foo/bar!", "prompt": "P"})
        assert "error" in resp

    def test_add_task_with_underscores_and_dashes(self, ilan_server: IlanServer) -> None:
        resp = _post(ilan_server, "/tasks", {"name": "my_task-1", "prompt": "P"})
        assert resp.get("ok") is True

    def test_list_tasks(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "list-test", "prompt": "P"})
        resp = _get(ilan_server, "/tasks")
        assert "tasks" in resp
        names = [t["name"] for t in resp["tasks"]]
        assert "list-test" in names

    def test_list_tasks_includes_engine(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "engine-list", "prompt": "P", "agent": "codex"})
        resp = _get(ilan_server, "/tasks")
        row = next(t for t in resp["tasks"] if t["name"] == "engine-list")
        assert row["engine"] == "codex"

    # The web app reads `max_tag` off the list row rather than matching model
    # ids itself, so the row has to say the right thing in each of the states
    # the CLI's own note distinguishes.
    def _row(self, ilan_server: IlanServer, name: str) -> dict:
        return next(t for t in _get(ilan_server, "/tasks")["tasks"] if t["name"] == name)

    def test_list_row_tags_a_maxed_claude_task_fable(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "fable-row", "prompt": "P", "max": True})
        row = self._row(ilan_server, "fable-row")
        assert row["max_tag"] == "FABLE"
        assert row["model"] == FABLE_MODEL

    def test_list_row_tags_a_maxed_codex_task_astra(self, ilan_server: IlanServer) -> None:
        _post(
            ilan_server, "/tasks",
            {"name": "astra-row", "prompt": "P", "agent": "codex", "max": True},
        )
        row = self._row(ilan_server, "astra-row")
        assert row["max_tag"] == "ASTRA"
        assert row["model"] == ASTRA_MODEL

    def test_list_row_does_not_tag_a_plain_task(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "plain-row", "prompt": "P"})
        assert self._row(ilan_server, "plain-row")["max_tag"] is None

    @pytest.mark.parametrize(
        ("engine", "model", "tag", "target", "target_model", "target_tag"),
        [
            ("claude", FABLE_MODEL, "FABLE", "codex", ASTRA_MODEL, "ASTRA"),
            ("codex", ASTRA_MODEL, "ASTRA", "claude", FABLE_MODEL, "FABLE"),
        ],
    )
    def test_list_row_translates_max_model_and_tag_on_switch(
        self, ilan_server: IlanServer, engine: str, model: str, tag: str,
        target: str, target_model: str, target_tag: str,
    ) -> None:
        """The CLI and web app see the destination's max model after each switch."""
        _post(
            ilan_server, "/tasks",
            {"name": "switch-max", "prompt": "P", "agent": engine, "max": True},
        )
        _park(ilan_server, "switch-max")
        assert _post(ilan_server, "/tasks/switch-max/switch-backend")["ok"]

        row = self._row(ilan_server, "switch-max")
        assert row["engine"] == target
        assert row["model"] == target_model
        assert row["max_tag"] == target_tag

        assert _post(ilan_server, "/tasks/switch-max/switch-backend")["ok"]
        row = self._row(ilan_server, "switch-max")
        assert row["engine"] == engine
        assert row["model"] == model
        assert row["max_tag"] == tag

    def test_list_tasks_hides_terminal(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "will-done", "prompt": "P"})
        _post(ilan_server, "/tasks/will-done/done")
        resp = _get(ilan_server, "/tasks")
        names = [t["name"] for t in resp["tasks"]]
        assert "will-done" not in names

    def test_list_tasks_all(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "see-all", "prompt": "P"})
        _post(ilan_server, "/tasks/see-all/done")
        resp = _get(ilan_server, "/tasks?all=true")
        names = [t["name"] for t in resp["tasks"]]
        assert "see-all" in names

    def test_list_tasks_is_pinned_first_then_oldest_first(
        self, ilan_server: IlanServer
    ) -> None:
        """The response order is a contract, not an implementation detail.

        ``ilan dashboard`` hands this list straight to its table and the web app
        renders it as-is, so neither re-sorts. A change here silently reorders
        both front ends at once.
        """
        for name in ("first", "second", "third"):
            _post(ilan_server, "/tasks", {"name": name, "prompt": "P"})

        assert [t["name"] for t in _get(ilan_server, "/tasks")["tasks"]] == [
            "first", "second", "third",
        ]

        # Pinning floats a task to the front without disturbing the rest.
        _post(ilan_server, "/tasks/third/pin")
        assert [t["name"] for t in _get(ilan_server, "/tasks")["tasks"]] == [
            "third", "first", "second",
        ]

    def test_list_tasks_keeps_a_pinned_terminal_task(
        self, ilan_server: IlanServer
    ) -> None:
        """Explicitly pinning an already closed task overrides the filter."""
        _post(ilan_server, "/tasks", {"name": "pinned-done", "prompt": "P"})
        _post(ilan_server, "/tasks/pinned-done/done")
        _post(ilan_server, "/tasks/pinned-done/pin")
        names = [t["name"] for t in _get(ilan_server, "/tasks")["tasks"]]
        assert "pinned-done" in names

    def test_done_unpins_task_and_hides_it_from_default_listing(
        self, ilan_server: IlanServer
    ) -> None:
        _post(ilan_server, "/tasks", {"name": "unpin-done", "prompt": "P"})
        _post(ilan_server, "/tasks/unpin-done/pin")
        resp = _post(ilan_server, "/tasks/unpin-done/done")
        assert resp["ok"] is True
        task = _get(ilan_server, "/tasks/unpin-done")["task"]
        assert task["status"] == "DONE"
        assert task["pinned"] is False
        assert ilan_server.store.get_task("unpin-done").pinned is False
        assert "unpin-done" not in [
            t["name"] for t in _get(ilan_server, "/tasks")["tasks"]
        ]
        assert "unpin-done" in [
            t["name"] for t in _get(ilan_server, "/tasks?all=true")["tasks"]
        ]

    def test_get_task(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "get-me", "prompt": "Hello"})
        resp = _get(ilan_server, "/tasks/get-me")
        assert resp["task"]["name"] == "get-me"
        assert resp["task"]["prompt"] == "Hello"

    def test_get_task_by_alias(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "alias-test", "prompt": "P"})
        # Find the alias
        resp = _get(ilan_server, "/tasks/alias-test")
        alias = resp["task"]["alias"]
        if alias:
            resp2 = _get(ilan_server, f"/tasks/{alias}")
            assert resp2["task"]["name"] == "alias-test"

    def test_get_task_by_alias_ignores_case(self, ilan_server: IlanServer) -> None:
        """The listings print a maxed task's alias as ``[GK]``; the same
        letters typed back in either case must reach the task.
        """
        _post(ilan_server, "/tasks", {"name": "alias-case", "prompt": "P"})
        alias = _get(ilan_server, "/tasks/alias-case")["task"]["alias"]
        assert alias  # a fresh server has the whole pool to hand out
        resp = _get(ilan_server, f"/tasks/{alias.upper()}")
        assert resp["task"]["name"] == "alias-case"

    def test_get_task_not_found(self, ilan_server: IlanServer) -> None:
        resp = _get(ilan_server, "/tasks/nonexistent")
        assert "error" in resp

    def test_delete_task(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "del-me", "prompt": "P"})
        resp = _delete(ilan_server, "/tasks/del-me")
        assert resp.get("ok") is True
        resp = _get(ilan_server, "/tasks/del-me")
        assert "error" in resp


# ── Task State Transitions ──────────────────────────────────────────────


class TestTaskStateTransitions:
    def test_done(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "done-test", "prompt": "P"})
        resp = _post(ilan_server, "/tasks/done-test/done")
        assert resp.get("ok") is True
        task = _get(ilan_server, "/tasks/done-test")["task"]
        assert task["status"] == "DONE"
        assert task["alias"] is None

    def test_discard(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "discard-test", "prompt": "P"})
        alias = _get(ilan_server, "/tasks/discard-test")["task"]["alias"]
        resp = _post(ilan_server, "/tasks/discard-test/discard")
        assert resp.get("ok") is True
        task = _get(ilan_server, "/tasks/discard-test")["task"]
        assert task["status"] == "DISCARDED"
        # The alias is kept so the task can be undiscarded by it.
        assert task["alias"] == alias
        assert task["alias"] is not None

    def test_undone(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "undone-test", "prompt": "P"})
        _post(ilan_server, "/tasks/undone-test/done")
        resp = _post(ilan_server, "/tasks/undone-test/undone")
        assert resp.get("ok") is True
        task = _get(ilan_server, "/tasks/undone-test")["task"]
        assert task["status"] == "NEEDS_ATTENTION"
        assert task["alias"] is not None

    def test_undiscard(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "undisc-test", "prompt": "P"})
        alias = _get(ilan_server, "/tasks/undisc-test")["task"]["alias"]
        _post(ilan_server, "/tasks/undisc-test/discard")
        resp = _post(ilan_server, "/tasks/undisc-test/undiscard")
        assert resp.get("ok") is True
        task = _get(ilan_server, "/tasks/undisc-test")["task"]
        assert task["status"] == "NEEDS_ATTENTION"
        # Undiscard restores the original alias rather than minting a new one.
        assert task["alias"] == alias

    def test_undiscard_by_alias(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "undisc-alias", "prompt": "P"})
        alias = _get(ilan_server, "/tasks/undisc-alias")["task"]["alias"]
        assert alias is not None
        _post(ilan_server, "/tasks/undisc-alias/discard")
        # A discarded task is still reachable by its alias.
        resp = _post(ilan_server, f"/tasks/{alias}/undiscard")
        assert resp.get("ok") is True
        assert resp["name"] == "undisc-alias"
        task = _get(ilan_server, "/tasks/undisc-alias")["task"]
        assert task["status"] == "NEEDS_ATTENTION"

    def test_undone_wrong_state(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "bad-undone", "prompt": "P"})
        resp = _post(ilan_server, "/tasks/bad-undone/undone")
        assert "error" in resp

    def test_undiscard_wrong_state(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "bad-undisc", "prompt": "P"})
        resp = _post(ilan_server, "/tasks/bad-undisc/undiscard")
        assert "error" in resp


# ── Task Numbers ───────────────────────────────────────────────────────


class TestTaskNumbers:
    def test_live_task_has_no_number(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "live-task", "prompt": "P"})
        assert _get(ilan_server, "/tasks/live-task")["task"]["number"] is None

    def test_done_mints_number(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "num-done", "prompt": "P"})
        _post(ilan_server, "/tasks/num-done/done")
        assert _get(ilan_server, "/tasks/num-done")["task"]["number"] == 1

    def test_discard_mints_number(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "num-disc", "prompt": "P"})
        _post(ilan_server, "/tasks/num-disc/discard")
        assert _get(ilan_server, "/tasks/num-disc")["task"]["number"] == 1

    def test_numbers_are_sequential(self, ilan_server: IlanServer) -> None:
        for i in range(1, 4):
            _post(ilan_server, "/tasks", {"name": f"seq-{i}", "prompt": "P"})
            _post(ilan_server, f"/tasks/seq-{i}/done")
            assert _get(ilan_server, f"/tasks/seq-{i}")["task"]["number"] == i

    def test_number_survives_undone_and_redone(self, ilan_server: IlanServer) -> None:
        """The whole point: `undone 1` still means the same task next time."""
        _post(ilan_server, "/tasks", {"name": "stable", "prompt": "P"})
        _post(ilan_server, "/tasks/stable/done")
        _post(ilan_server, "/tasks/stable/undone")
        assert _get(ilan_server, "/tasks/stable")["task"]["number"] == 1
        _post(ilan_server, "/tasks/stable/done")
        assert _get(ilan_server, "/tasks/stable")["task"]["number"] == 1

    def test_number_kept_across_done_discard_switch(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "switcher", "prompt": "P"})
        _post(ilan_server, "/tasks/switcher/done")
        _post(ilan_server, "/tasks/switcher/undone")
        _post(ilan_server, "/tasks/switcher/discard")
        assert _get(ilan_server, "/tasks/switcher")["task"]["number"] == 1

    def test_revived_number_not_handed_out_again(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "first", "prompt": "P"})
        _post(ilan_server, "/tasks/first/done")
        _post(ilan_server, "/tasks/first/undone")
        _post(ilan_server, "/tasks", {"name": "second", "prompt": "P"})
        _post(ilan_server, "/tasks/second/done")
        assert _get(ilan_server, "/tasks/second")["task"]["number"] == 2

    def test_undone_by_number(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "by-num-done", "prompt": "P"})
        _post(ilan_server, "/tasks/by-num-done/done")
        resp = _post(ilan_server, "/tasks/1/undone")
        assert resp.get("ok") is True
        assert resp["name"] == "by-num-done"
        assert _get(ilan_server, "/tasks/by-num-done")["task"]["status"] == "NEEDS_ATTENTION"

    def test_undiscard_by_number(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "by-num-disc", "prompt": "P"})
        _post(ilan_server, "/tasks/by-num-disc/discard")
        resp = _post(ilan_server, "/tasks/1/undiscard")
        assert resp.get("ok") is True
        assert resp["name"] == "by-num-disc"

    def test_undone_by_unknown_number(self, ilan_server: IlanServer) -> None:
        resp = _post(ilan_server, "/tasks/99/undone")
        assert "error" in resp

    def test_reply_accepts_number_after_reopening(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "no-num-reply", "prompt": "P"})
        _post(ilan_server, "/tasks/no-num-reply/done")
        _post(ilan_server, "/tasks/no-num-reply/undone")
        resp = _post(ilan_server, "/tasks/1/reply", {"message": "hello"})
        assert resp["ok"] is True
        assert _get(ilan_server, "/tasks/no-num-reply")["task"]["status"] == "WORKING"

    @pytest.mark.parametrize("close", ["done", "discard"])
    def test_reply_by_number_rejects_closed_task(
        self, ilan_server: IlanServer, close: str,
    ) -> None:
        _post(ilan_server, "/tasks", {"name": "closed-reply", "prompt": "P"})
        _post(ilan_server, f"/tasks/closed-reply/{close}")
        before = _get(ilan_server, "/tasks/closed-reply")["task"]
        resp = _post(ilan_server, "/tasks/1/reply", {"message": "hello", "level": "max"})
        assert resp["error"] == f"Task is {before['status']}. Cannot reply."
        assert _get(ilan_server, "/tasks/closed-reply")["task"] == before

    def test_done_rejects_number(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "no-num-done", "prompt": "P"})
        _post(ilan_server, "/tasks/no-num-done/done")
        _post(ilan_server, "/tasks/no-num-done/undone")
        resp = _post(ilan_server, "/tasks/1/done")
        assert "error" in resp
        assert "undone/undiscard" in resp["error"]

    def test_unknown_number_gets_plain_not_found(self, ilan_server: IlanServer) -> None:
        resp = _post(ilan_server, "/tasks/42/reply", {"message": "hello"})
        assert resp["error"] == "Task 42 not found"

    def test_number_in_task_list(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "listed", "prompt": "P"})
        _post(ilan_server, "/tasks/listed/done")
        rows = _get(ilan_server, "/tasks?all=true")["tasks"]
        assert [r["number"] for r in rows if r["name"] == "listed"] == [1]

    def test_all_digit_name_rejected(self, ilan_server: IlanServer) -> None:
        resp = _post(ilan_server, "/tasks", {"name": "123", "prompt": "P"})
        assert "error" in resp
        assert "all digits" in resp["error"]


# ── Task Number Backfill ───────────────────────────────────────────────


class TestTaskNumberBackfill:
    """Tasks closed before numbering existed get numbered at server start."""

    @pytest.fixture()
    def store(self, tmp_workdir: Path, tmp_config: Path) -> Store:
        import ilan.config as cfg_mod

        cfg_mod.save({**cfg_mod.DEFAULTS, "workdir": str(tmp_workdir)})
        return Store(tmp_workdir)

    @staticmethod
    def _put(store: Store, name: str, status: TaskStatus, created_at: str) -> None:
        task = Task(name=name, prompt="P", created_at=created_at)
        task.status = status
        store.put_task(task)

    def test_closed_tasks_numbered_oldest_first(self, store: Store) -> None:
        self._put(store, "newer", TaskStatus.DONE, "2025-01-02T00:00:00+00:00")
        self._put(store, "older", TaskStatus.DISCARDED, "2025-01-01T00:00:00+00:00")

        IlanServer()

        assert store.get_task("older").number == 1  # type: ignore[union-attr]
        assert store.get_task("newer").number == 2  # type: ignore[union-attr]

    def test_live_tasks_left_unnumbered(self, store: Store) -> None:
        self._put(store, "running", TaskStatus.WORKING, "2025-01-01T00:00:00+00:00")

        IlanServer()

        assert store.get_task("running").number is None  # type: ignore[union-attr]

    def test_existing_numbers_untouched(self, store: Store) -> None:
        self._put(store, "kept", TaskStatus.DONE, "2025-01-01T00:00:00+00:00")
        task = store.get_task("kept")
        assert task is not None
        task.number = 7
        store.put_task(task)
        self._put(store, "fresh", TaskStatus.DONE, "2025-01-02T00:00:00+00:00")

        IlanServer()

        assert store.get_task("kept").number == 7  # type: ignore[union-attr]
        assert store.get_task("fresh").number == 8  # type: ignore[union-attr]

    def test_backfilled_number_revives_task(self, ilan_server: IlanServer) -> None:
        """End to end: a backfilled number works as an ``undone`` handle."""
        self._put(ilan_server.store, "legacy", TaskStatus.DONE, "2025-01-01T00:00:00+00:00")
        ilan_server._backfill_task_numbers()

        resp = _post(ilan_server, "/tasks/1/undone")
        assert resp["name"] == "legacy"


# ── Set Alias ──────────────────────────────────────────────────────────


class TestSetAlias:
    def test_set_alias_success(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "alias-set", "prompt": "P"})
        resp = _post(ilan_server, "/tasks/alias-set/alias", {"alias": "aa"})
        assert resp.get("ok") is True
        assert resp["alias"] == "aa"
        task = _get(ilan_server, "/tasks/alias-set")["task"]
        assert task["alias"] == "aa"
        # The task is now reachable by its new alias.
        assert _get(ilan_server, "/tasks/aa")["task"]["name"] == "alias-set"

    def test_set_alias_uppercase_normalized(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "alias-upper", "prompt": "P"})
        resp = _post(ilan_server, "/tasks/alias-upper/alias", {"alias": "SD"})
        assert resp.get("ok") is True
        assert resp["alias"] == "sd"

    def test_set_alias_nonexistent_task(self, ilan_server: IlanServer) -> None:
        resp = _post(ilan_server, "/tasks/no-such-task/alias", {"alias": "aa"})
        assert "error" in resp

    def test_set_alias_rejected_when_done(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "alias-done", "prompt": "P"})
        _post(ilan_server, "/tasks/alias-done/done")
        resp = _post(ilan_server, "/tasks/alias-done/alias", {"alias": "aa"})
        assert "error" in resp
        task = _get(ilan_server, "/tasks/alias-done")["task"]
        assert task["alias"] is None

    def test_set_alias_rejected_when_discarded(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "alias-disc", "prompt": "P"})
        alias = _get(ilan_server, "/tasks/alias-disc")["task"]["alias"]
        _post(ilan_server, "/tasks/alias-disc/discard")
        resp = _post(ilan_server, "/tasks/alias-disc/alias", {"alias": "aa"})
        assert "error" in resp
        # A discarded task keeps its alias, but it can't be reassigned.
        task = _get(ilan_server, "/tasks/alias-disc")["task"]
        assert task["alias"] == alias

    def test_set_alias_wrong_length(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "alias-len", "prompt": "P"})
        before = _get(ilan_server, "/tasks/alias-len")["task"]["alias"]
        resp = _post(ilan_server, "/tasks/alias-len/alias", {"alias": "aaa"})
        assert "error" in resp
        after = _get(ilan_server, "/tasks/alias-len")["task"]["alias"]
        assert after == before

    def test_set_alias_illegal_letter(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "alias-letter", "prompt": "P"})
        before = _get(ilan_server, "/tasks/alias-letter")["task"]["alias"]
        # 'q' is not in the allowed letter-set 'asdfghjkl'.
        resp = _post(ilan_server, "/tasks/alias-letter/alias", {"alias": "qq"})
        assert "error" in resp
        after = _get(ilan_server, "/tasks/alias-letter")["task"]["alias"]
        assert after == before

    def test_set_alias_conflict(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "alias-a", "prompt": "P"})
        _post(ilan_server, "/tasks", {"name": "alias-b", "prompt": "P"})
        # Use alias-b's own (auto-assigned) alias so the conflict is real and
        # deterministic regardless of which aliases were randomly handed out.
        taken = _get(ilan_server, "/tasks/alias-b")["task"]["alias"]
        before = _get(ilan_server, "/tasks/alias-a")["task"]["alias"]
        resp = _post(ilan_server, "/tasks/alias-a/alias", {"alias": taken})
        assert "error" in resp
        task_a = _get(ilan_server, "/tasks/alias-a")["task"]
        assert task_a["alias"] == before

    def test_set_alias_self_no_op(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "alias-self", "prompt": "P"})
        _post(ilan_server, "/tasks/alias-self/alias", {"alias": "kl"})
        resp = _post(ilan_server, "/tasks/alias-self/alias", {"alias": "kl"})
        assert resp.get("ok") is True
        assert resp["alias"] == "kl"


# ── Task Hash ──────────────────────────────────────────────────────────


class TestTaskHash:
    def test_task_gets_hash_on_creation(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "hash-test", "prompt": "P"})
        task = _get(ilan_server, "/tasks/hash-test")["task"]
        assert task["task_hash"] is not None
        assert len(task["task_hash"]) == 8

    def test_task_hash_is_hex(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "hex-test", "prompt": "P"})
        task = _get(ilan_server, "/tasks/hex-test")["task"]
        assert all(c in "0123456789abcdef" for c in task["task_hash"])

    def test_done_calls_tmux_cleanup(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "tmux-done", "prompt": "P"})
        task = _get(ilan_server, "/tasks/tmux-done")["task"]
        task_hash = task["task_hash"]

        with patch("ilan.server.kill_tmux_sessions_by_prefix") as mock_kill:
            _post(ilan_server, "/tasks/tmux-done/done")
            mock_kill.assert_called_once_with(task_hash)

    def test_discard_calls_tmux_cleanup(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "tmux-disc", "prompt": "P"})
        task = _get(ilan_server, "/tasks/tmux-disc")["task"]
        task_hash = task["task_hash"]

        with patch("ilan.server.kill_tmux_sessions_by_prefix") as mock_kill:
            _post(ilan_server, "/tasks/tmux-disc/discard")
            mock_kill.assert_called_once_with(task_hash)

    def test_delete_calls_tmux_cleanup(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "tmux-del", "prompt": "P"})
        task = _get(ilan_server, "/tasks/tmux-del")["task"]
        task_hash = task["task_hash"]

        with patch("ilan.server.kill_tmux_sessions_by_prefix") as mock_kill:
            _delete(ilan_server, "/tasks/tmux-del")
            mock_kill.assert_called_once_with(task_hash)


# ── Reply ───────────────────────────────────────────────────────────────


class TestReply:
    def test_reply_to_working_interrupts_and_resumes(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "reply-wk", "prompt": "P"})
        with patch.object(ilan_server.runner, "reply_to_working") as m:
            resp = _post(ilan_server, "/tasks/reply-wk/reply", {"message": "heads up"})
        assert resp.get("ok") is True
        assert "Interrupted" in resp["message"]
        m.assert_called_once()

    def test_reply_to_needs_attention_restarts_agent(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "reply-na", "prompt": "P"})
        # Manually set to NEEDS_ATTENTION
        with ilan_server.lock:
            task = ilan_server.store.get_task("reply-na")
            task.set_status(TaskStatus.NEEDS_ATTENTION)
            ilan_server.store.put_task(task)

        resp = _post(ilan_server, "/tasks/reply-na/reply", {"message": "fix it"})
        assert resp.get("ok") is True
        assert resp["name"] == "reply-na"
        assert resp["message"] == "Reply sent to reply-na. Agent resumed."

        task = _get(ilan_server, "/tasks/reply-na")["task"]
        assert task["status"] == "WORKING"
        assert "fix it" in task["cached_replies"]

    def test_reply_to_terminal_fails(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "reply-done", "prompt": "P"})
        _post(ilan_server, "/tasks/reply-done/done")
        resp = _post(ilan_server, "/tasks/reply-done/reply", {"message": "too late"})
        assert "error" in resp


class TestCancelWindow:
    """``ilan cancel`` only works within CANCEL_WINDOW_SECONDS of the last user message."""

    @staticmethod
    def _needs_attention(ilan_server: IlanServer, name: str) -> None:
        _post(ilan_server, "/tasks", {"name": name, "prompt": "P"})
        with ilan_server.lock:
            task = ilan_server.store.get_task(name)
            task.set_status(TaskStatus.NEEDS_ATTENTION)
            ilan_server.store.put_task(task)

    @staticmethod
    def _user_message_ago(seconds: int) -> list[LogEntry]:
        sent_at = datetime.now(timezone.utc) - timedelta(seconds=seconds)
        return [
            LogEntry(role="user", content="oops", timestamp=sent_at.isoformat()),
            LogEntry.now("assistant", "on it"),
        ]

    def test_cancel_within_window_is_sent(self, ilan_server: IlanServer) -> None:
        self._needs_attention(ilan_server, "cancel-fresh")
        with patch.object(ilan_server.runner, "start"):
            resp = _post(
                ilan_server, "/tasks/cancel-fresh/reply", {"message": CANCEL_MESSAGE}
            )
        assert resp.get("ok") is True

    def test_cancel_after_window_is_rejected(self, ilan_server: IlanServer) -> None:
        self._needs_attention(ilan_server, "cancel-stale")
        entries = self._user_message_ago(CANCEL_WINDOW_SECONDS + 5)
        with (
            patch.object(ilan_server.store, "read_logs", return_value=entries),
            patch.object(ilan_server.runner, "start") as start,
        ):
            resp = _post(
                ilan_server, "/tasks/cancel-stale/reply", {"message": CANCEL_MESSAGE}
            )
        assert f"within {CANCEL_WINDOW_SECONDS}s" in resp["error"]
        start.assert_not_called()
        task = _get(ilan_server, "/tasks/cancel-stale")["task"]
        assert CANCEL_MESSAGE not in task["cached_replies"]

    def test_plain_reply_after_window_is_sent(self, ilan_server: IlanServer) -> None:
        self._needs_attention(ilan_server, "cancel-plain")
        entries = self._user_message_ago(CANCEL_WINDOW_SECONDS + 5)
        with (
            patch.object(ilan_server.store, "read_logs", return_value=entries),
            patch.object(ilan_server.runner, "start"),
        ):
            resp = _post(ilan_server, "/tasks/cancel-plain/reply", {"message": "hello"})
        assert resp.get("ok") is True


# ── Sleep ───────────────────────────────────────────────────────────────


class TestSleep:
    def _make_task_in_status(
        self, ilan_server: IlanServer, name: str, status: TaskStatus
    ) -> None:
        _post(ilan_server, "/tasks", {"name": name, "prompt": "P"})
        with ilan_server.lock:
            task = ilan_server.store.get_task(name)
            task.set_status(status)
            ilan_server.store.put_task(task)

    def test_sleep_on_needs_attention_caches_and_restarts(
        self, ilan_server: IlanServer
    ) -> None:
        self._make_task_in_status(ilan_server, "sleep-na", TaskStatus.NEEDS_ATTENTION)
        resp = _post(ilan_server, "/tasks/sleep-na/sleep", {"seconds": 5})
        assert resp.get("ok") is True

        task = _get(ilan_server, "/tasks/sleep-na")["task"]
        assert task["status"] == "SLEEPING"
        assert task["sleep_seconds"] == 5
        assert (
            "Sleep 5 seconds and give me a quick report after the sleep finishes."
            in task["cached_replies"]
        )

    def test_sleep_instructions_are_delayed_and_logged(self, ilan_server: IlanServer) -> None:
        self._make_task_in_status(ilan_server, "sleep-instructions", TaskStatus.NEEDS_ATTENTION)
        instructions = "Check the job and restart it if needed."
        client = Client(port=ilan_server._httpd.server_address[1])
        resp = client.sleep_task("sleep-instructions", 43200, description=instructions)
        assert resp.get("ok") is True
        task = _get(ilan_server, "/tasks/sleep-instructions")["task"]
        message = task["cached_replies"][-1]
        assert message.startswith("Sleep 43200 seconds. After the sleep finishes, ")
        assert "Do not start these instructions before waking up." in message
        assert message.endswith(instructions)
        assert task["status"] == "SLEEPING"
        assert task["sleep_seconds"] == 43200
        assert any(entry.content == message for entry in ilan_server.store.read_logs("sleep-instructions"))

    @pytest.mark.parametrize("description", [False, [], {}, 123])
    def test_sleep_rejects_non_string_instructions(self, ilan_server: IlanServer, description: object) -> None:
        self._make_task_in_status(ilan_server, "sleep-invalid", TaskStatus.NEEDS_ATTENTION)
        resp = _post(ilan_server, "/tasks/sleep-invalid/sleep",
                     {"seconds": 5, "description": description})
        assert resp["error"] == "description must be a string"
        task = _get(ilan_server, "/tasks/sleep-invalid")["task"]
        assert task["status"] == "NEEDS_ATTENTION"
        assert task["sleep_seconds"] is None

    def test_sleep_on_agent_finished_caches_and_restarts(
        self, ilan_server: IlanServer
    ) -> None:
        self._make_task_in_status(ilan_server, "sleep-af", TaskStatus.AGENT_FINISHED)
        resp = _post(ilan_server, "/tasks/sleep-af/sleep", {"seconds": 5})
        assert resp.get("ok") is True

        task = _get(ilan_server, "/tasks/sleep-af")["task"]
        assert task["status"] == "SLEEPING"
        assert task["sleep_seconds"] == 5

    def test_sleep_on_working_rejected(self, ilan_server: IlanServer) -> None:
        self._make_task_in_status(ilan_server, "sleep-wk", TaskStatus.WORKING)
        resp = _post(ilan_server, "/tasks/sleep-wk/sleep", {"seconds": 5})
        assert "error" in resp
        assert "WORKING" in resp["error"]

    def test_sleep_on_terminal_rejected(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "sleep-done", "prompt": "P"})
        _post(ilan_server, "/tasks/sleep-done/done")
        resp = _post(ilan_server, "/tasks/sleep-done/sleep", {"seconds": 5})
        assert "error" in resp

    def test_sleep_rejects_non_positive_seconds(
        self, ilan_server: IlanServer
    ) -> None:
        self._make_task_in_status(ilan_server, "sleep-zero", TaskStatus.NEEDS_ATTENTION)
        resp = _post(ilan_server, "/tasks/sleep-zero/sleep", {"seconds": 0})
        assert "error" in resp

    def test_sleep_seconds_cleared_on_exit_sleep_states(
        self, ilan_server: IlanServer
    ) -> None:
        self._make_task_in_status(ilan_server, "sleep-clear", TaskStatus.NEEDS_ATTENTION)
        _post(ilan_server, "/tasks/sleep-clear/sleep", {"seconds": 5})
        # Task is now SLEEPING with sleep_seconds=5. Flip it to NEEDS_ATTENTION
        # via set_status and verify sleep_seconds is dropped.
        with ilan_server.lock:
            task = ilan_server.store.get_task("sleep-clear")
            task.set_status(TaskStatus.NEEDS_ATTENTION)
            ilan_server.store.put_task(task)
        task = _get(ilan_server, "/tasks/sleep-clear")["task"]
        assert task["sleep_seconds"] is None

    def test_done_on_sleeping_task_clears_sleep_seconds(
        self, ilan_server: IlanServer
    ) -> None:
        self._make_task_in_status(ilan_server, "sleep-done", TaskStatus.NEEDS_ATTENTION)
        _post(ilan_server, "/tasks/sleep-done/sleep", {"seconds": 5})
        assert _get(ilan_server, "/tasks/sleep-done")["task"]["sleep_seconds"] == 5

        _post(ilan_server, "/tasks/sleep-done/done")
        task = _get(ilan_server, "/tasks/sleep-done")["task"]
        assert task["status"] == "DONE"
        assert task["sleep_seconds"] is None

    def test_discard_on_sleeping_task_clears_sleep_seconds(
        self, ilan_server: IlanServer
    ) -> None:
        self._make_task_in_status(ilan_server, "sleep-disc", TaskStatus.NEEDS_ATTENTION)
        _post(ilan_server, "/tasks/sleep-disc/sleep", {"seconds": 5})
        assert _get(ilan_server, "/tasks/sleep-disc")["task"]["sleep_seconds"] == 5

        _post(ilan_server, "/tasks/sleep-disc/discard")
        task = _get(ilan_server, "/tasks/sleep-disc")["task"]
        assert task["status"] == "DISCARDED"
        assert task["sleep_seconds"] is None

    def test_reply_on_sleeping_task_resumes_working_and_clears_sleep_seconds(
        self, ilan_server: IlanServer
    ) -> None:
        """``ilan re`` interrupts SLEEPING and resumes ordinary WORKING."""
        self._make_task_in_status(ilan_server, "sleep-re-wk", TaskStatus.NEEDS_ATTENTION)
        _post(ilan_server, "/tasks/sleep-re-wk/sleep", {"seconds": 5})
        # Sleep restarted the agent in its explicit SLEEPING state.
        assert _get(ilan_server, "/tasks/sleep-re-wk")["task"]["status"] == "SLEEPING"
        assert _get(ilan_server, "/tasks/sleep-re-wk")["task"]["sleep_seconds"] == 5

        # reply_to_working spawns ``claude`` which isn't available in the
        # test env; patch it out so we can assert the sleep_seconds
        # bookkeeping without needing a real subprocess.
        with patch.object(ilan_server.runner, "reply_to_working") as m:
            def _fake(task, message):  # type: ignore[no-untyped-def]
                # mirror what _spawn would do on a successful resume
                ilan_server.store.append_log(task.name, "user", message)
                task.set_status(TaskStatus.WORKING)
                ilan_server.store.put_task(task)
            m.side_effect = _fake
            resp = _post(ilan_server, "/tasks/sleep-re-wk/reply", {"message": "stop sleeping"})
        assert resp.get("ok") is True

        task = _get(ilan_server, "/tasks/sleep-re-wk")["task"]
        assert task["status"] == "WORKING"
        assert task["sleep_seconds"] is None


# ── Reply-every (``reply -t``) ──────────────────────────────────────────


class TestReplyEvery:
    """The ``reply -t`` cycle: state, confirmation gate, and the timer."""

    def _make_task_in_status(
        self, ilan_server: IlanServer, name: str, status: TaskStatus
    ) -> None:
        _post(ilan_server, "/tasks", {"name": name, "prompt": "P"})
        with ilan_server.lock:
            task = ilan_server.store.get_task(name)
            task.set_status(status)
            ilan_server.store.put_task(task)

    def _set_cycle(
        self, ilan_server: IlanServer, name: str, *,
        seconds: int = 60, message: str = "keep going",
        next_in: float = 3600.0,
    ) -> None:
        """Plant a reply-every cycle directly in the store.

        ``next_in`` is relative to now; keep it positive unless the test
        holds the server lock, or the background reaper may fire it.
        """
        with ilan_server.lock:
            task = ilan_server.store.get_task(name)
            task.reply_every_seconds = seconds
            task.reply_every_message = message
            task.reply_every_next_at = (
                datetime.now(timezone.utc) + timedelta(seconds=next_in)
            ).isoformat()
            ilan_server.store.put_task(task)

    # ── starting a cycle ────────────────────────────────────────────

    def test_reply_with_every_seconds_starts_cycle(
        self, ilan_server: IlanServer
    ) -> None:
        self._make_task_in_status(ilan_server, "re-t", TaskStatus.NEEDS_ATTENTION)
        resp = _post(
            ilan_server, "/tasks/re-t/reply",
            {"message": "go on", "every_seconds": 3600},
        )
        assert resp.get("ok") is True
        task = _get(ilan_server, "/tasks/re-t")["task"]
        assert task["reply_every_seconds"] == 3600
        assert task["reply_every_message"] == "go on"
        next_at = datetime.fromisoformat(task["reply_every_next_at"])
        assert next_at > datetime.now(timezone.utc)
        assert "go on" in task["cached_replies"]
        assert task["status"] == "WORKING"

    def test_reply_with_every_seconds_on_working_persists_cycle(
        self, ilan_server: IlanServer
    ) -> None:
        _post(ilan_server, "/tasks", {"name": "re-wk-t", "prompt": "P"})
        with patch.object(ilan_server.runner, "reply_to_working") as m:
            # The real reply_to_working persists the task mid-resume;
            # mirror that so the handler's field changes reach the store.
            m.side_effect = lambda task, message: ilan_server.store.put_task(task)
            resp = _post(
                ilan_server, "/tasks/re-wk-t/reply",
                {"message": "go on", "every_seconds": 1200},
            )
        assert resp.get("ok") is True
        m.assert_called_once()
        task = _get(ilan_server, "/tasks/re-wk-t")["task"]
        assert task["reply_every_seconds"] == 1200
        assert task["reply_every_message"] == "go on"

    @pytest.mark.parametrize("bad", [0, -5, "1h", 1.5, 1199])
    def test_reply_rejects_bad_every_seconds(
        self, ilan_server: IlanServer, bad
    ) -> None:
        self._make_task_in_status(ilan_server, "re-bad", TaskStatus.NEEDS_ATTENTION)
        resp = _post(
            ilan_server, "/tasks/re-bad/reply",
            {"message": "go on", "every_seconds": bad},
        )
        assert "error" in resp

    def test_list_rows_include_reply_every_seconds(
        self, ilan_server: IlanServer
    ) -> None:
        _post(ilan_server, "/tasks", {"name": "re-ls", "prompt": "P"})
        self._set_cycle(ilan_server, "re-ls", seconds=60)
        rows = _get(ilan_server, "/tasks")["tasks"]
        row = next(r for r in rows if r["name"] == "re-ls")
        assert row["reply_every_seconds"] == 60

    # ── ending a cycle: the confirmation gate ───────────────────────

    def test_reply_to_active_cycle_returns_challenge(
        self, ilan_server: IlanServer
    ) -> None:
        self._make_task_in_status(ilan_server, "re-ch", TaskStatus.NEEDS_ATTENTION)
        self._set_cycle(ilan_server, "re-ch", seconds=60)
        resp = _post(ilan_server, "/tasks/re-ch/reply", {"message": "hello"})
        assert resp.get("confirm_reply_every") is True
        assert resp["name"] == "re-ch"
        assert resp["reply_every_seconds"] == 60
        # Nothing was delivered and the cycle is untouched.
        task = _get(ilan_server, "/tasks/re-ch")["task"]
        assert task["reply_every_seconds"] == 60
        assert "hello" not in task["cached_replies"]
        assert task["status"] == "NEEDS_ATTENTION"

    def test_override_reply_clears_cycle(self, ilan_server: IlanServer) -> None:
        self._make_task_in_status(ilan_server, "re-ov", TaskStatus.NEEDS_ATTENTION)
        self._set_cycle(ilan_server, "re-ov", seconds=60)
        resp = _post(
            ilan_server, "/tasks/re-ov/reply",
            {"message": "hello", "override_reply_every": True},
        )
        assert resp.get("ok") is True
        task = _get(ilan_server, "/tasks/re-ov")["task"]
        assert task["reply_every_seconds"] is None
        assert task["reply_every_message"] is None
        assert task["reply_every_next_at"] is None
        assert "hello" in task["cached_replies"]

    def test_override_reply_with_every_seconds_replaces_cycle(
        self, ilan_server: IlanServer
    ) -> None:
        self._make_task_in_status(ilan_server, "re-rep", TaskStatus.NEEDS_ATTENTION)
        self._set_cycle(ilan_server, "re-rep", seconds=3600, message="old")
        resp = _post(
            ilan_server, "/tasks/re-rep/reply",
            {"message": "new", "every_seconds": 1800, "override_reply_every": True},
        )
        assert resp.get("ok") is True
        task = _get(ilan_server, "/tasks/re-rep")["task"]
        assert task["reply_every_seconds"] == 1800
        assert task["reply_every_message"] == "new"

    def test_sleep_on_active_cycle_returns_challenge(
        self, ilan_server: IlanServer
    ) -> None:
        self._make_task_in_status(ilan_server, "re-sl", TaskStatus.NEEDS_ATTENTION)
        self._set_cycle(ilan_server, "re-sl", seconds=60)
        resp = _post(ilan_server, "/tasks/re-sl/sleep", {"seconds": 5})
        assert resp.get("confirm_reply_every") is True
        task = _get(ilan_server, "/tasks/re-sl")["task"]
        assert task["reply_every_seconds"] == 60
        assert task["sleep_seconds"] is None

    def test_override_sleep_clears_cycle(self, ilan_server: IlanServer) -> None:
        self._make_task_in_status(ilan_server, "re-sl-ov", TaskStatus.NEEDS_ATTENTION)
        self._set_cycle(ilan_server, "re-sl-ov", seconds=60)
        resp = _post(
            ilan_server, "/tasks/re-sl-ov/sleep",
            {"seconds": 5, "override_reply_every": True},
        )
        assert resp.get("ok") is True
        task = _get(ilan_server, "/tasks/re-sl-ov")["task"]
        assert task["reply_every_seconds"] is None
        assert task["sleep_seconds"] == 5

    # ── ending a cycle: kill / terminal statuses ────────────────────

    def test_kill_clears_cycle(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "re-kill", "prompt": "P"})
        self._set_cycle(ilan_server, "re-kill", seconds=60)
        with patch.object(ilan_server.runner, "kill"), \
             patch("ilan.server.kill_tmux_sessions_by_prefix"):
            resp = _post(ilan_server, "/tasks/re-kill/kill")
        assert resp.get("ok") is True
        task = _get(ilan_server, "/tasks/re-kill")["task"]
        assert task["status"] == "ERROR"
        assert task["reply_every_seconds"] is None

    def test_done_clears_cycle(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "re-done", "prompt": "P"})
        self._set_cycle(ilan_server, "re-done", seconds=60)
        _post(ilan_server, "/tasks/re-done/done")
        task = _get(ilan_server, "/tasks/re-done")["task"]
        assert task["status"] == "DONE"
        assert task["reply_every_seconds"] is None

    def test_discard_clears_cycle(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "re-disc", "prompt": "P"})
        self._set_cycle(ilan_server, "re-disc", seconds=60)
        _post(ilan_server, "/tasks/re-disc/discard")
        task = _get(ilan_server, "/tasks/re-disc")["task"]
        assert task["status"] == "DISCARDED"
        assert task["reply_every_seconds"] is None

    # ── the timer ───────────────────────────────────────────────────

    def test_fire_interrupts_working_task_and_reschedules(
        self, ilan_server: IlanServer
    ) -> None:
        _post(ilan_server, "/tasks", {"name": "fire-wk", "prompt": "P"})
        with patch.object(ilan_server.runner, "reply_to_working") as m:
            m.side_effect = lambda task, message: ilan_server.store.put_task(task)
            # Plant the due timestamp and fire in the same lock hold so the
            # background reaper cannot deliver it first.
            with ilan_server.lock:
                task = ilan_server.store.get_task("fire-wk")
                task.reply_every_seconds = 60
                task.reply_every_message = "keep going"
                task.reply_every_next_at = (
                    datetime.now(timezone.utc) - timedelta(seconds=1)
                ).isoformat()
                ilan_server.store.put_task(task)
                ilan_server._fire_due_replies()
        m.assert_called_once()
        _, message = m.call_args[0]
        assert message == "keep going"
        task = _get(ilan_server, "/tasks/fire-wk")["task"]
        assert task["reply_every_seconds"] == 60
        next_at = datetime.fromisoformat(task["reply_every_next_at"])
        assert next_at > datetime.now(timezone.utc)

    def test_fire_restarts_non_working_task_and_reschedules(
        self, ilan_server: IlanServer
    ) -> None:
        self._make_task_in_status(ilan_server, "fire-na", TaskStatus.NEEDS_ATTENTION)
        with ilan_server.lock:
            task = ilan_server.store.get_task("fire-na")
            task.reply_every_seconds = 60
            task.reply_every_message = "keep going"
            task.reply_every_next_at = (
                datetime.now(timezone.utc) - timedelta(seconds=1)
            ).isoformat()
            ilan_server.store.put_task(task)
            ilan_server._fire_due_replies()
        task = _get(ilan_server, "/tasks/fire-na")["task"]
        assert task["status"] == "WORKING"
        assert "keep going" in task["cached_replies"]
        assert task["reply_every_seconds"] == 60
        next_at = datetime.fromisoformat(task["reply_every_next_at"])
        assert next_at > datetime.now(timezone.utc)

    def test_fire_skips_not_due_cycle(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "fire-later", "prompt": "P"})
        self._set_cycle(ilan_server, "fire-later", seconds=60, next_in=3600)
        with patch.object(ilan_server.runner, "reply_to_working") as m:
            with ilan_server.lock:
                ilan_server._fire_due_replies()
        m.assert_not_called()

    def test_fire_clears_corrupt_next_at(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "fire-bad", "prompt": "P"})
        with ilan_server.lock:
            task = ilan_server.store.get_task("fire-bad")
            task.reply_every_seconds = 60
            task.reply_every_message = "keep going"
            task.reply_every_next_at = "not-a-timestamp"
            ilan_server.store.put_task(task)
            ilan_server._fire_due_replies()
        task = _get(ilan_server, "/tasks/fire-bad")["task"]
        assert task["reply_every_seconds"] is None
        assert task["reply_every_next_at"] is None

    def test_fire_clears_cycle_on_terminal_task(
        self, ilan_server: IlanServer
    ) -> None:
        _post(ilan_server, "/tasks", {"name": "fire-done", "prompt": "P"})
        _post(ilan_server, "/tasks/fire-done/done")
        # Plant a stale cycle on the already-terminal task, bypassing the
        # set_status hook that would normally have cleared it.
        with ilan_server.lock:
            task = ilan_server.store.get_task("fire-done")
            task.reply_every_seconds = 60
            task.reply_every_message = "keep going"
            task.reply_every_next_at = (
                datetime.now(timezone.utc) - timedelta(seconds=1)
            ).isoformat()
            ilan_server.store.put_task(task)
            ilan_server._fire_due_replies()
        task = _get(ilan_server, "/tasks/fire-done")["task"]
        assert task["status"] == "DONE"
        assert task["reply_every_seconds"] is None

    # ── changing a cycle's message in place ─────────────────────────

    def test_set_message_replaces_the_prompt_and_keeps_the_timer(
        self, ilan_server: IlanServer
    ) -> None:
        self._make_task_in_status(ilan_server, "edit-p", TaskStatus.AGENT_FINISHED)
        self._set_cycle(ilan_server, "edit-p", seconds=1200, message="old prompt")
        before = _get(ilan_server, "/tasks/edit-p")["task"]
        resp = _post(
            ilan_server, "/tasks/edit-p/reply-every", {"message": "new prompt"}
        )
        assert resp.get("ok") is True
        assert resp["name"] == "edit-p"
        assert resp["reply_every_message"] == "new prompt"
        assert resp["reply_every_seconds"] == 1200
        assert resp["reply_every_next_at"] == before["reply_every_next_at"]
        after = _get(ilan_server, "/tasks/edit-p")["task"]
        assert after["reply_every_message"] == "new prompt"
        assert after["reply_every_seconds"] == 1200
        assert after["reply_every_next_at"] == before["reply_every_next_at"]

    def test_set_message_sends_nothing_and_logs_nothing(
        self, ilan_server: IlanServer
    ) -> None:
        """The agent has not been told anything yet; the timer will tell it."""
        self._make_task_in_status(ilan_server, "edit-q", TaskStatus.AGENT_FINISHED)
        self._set_cycle(ilan_server, "edit-q", message="old prompt")
        logs_before = len(ilan_server.store.read_logs("edit-q"))
        with patch.object(ilan_server.runner, "reply_to_working") as m:
            _post(ilan_server, "/tasks/edit-q/reply-every", {"message": "new prompt"})
        m.assert_not_called()
        task = _get(ilan_server, "/tasks/edit-q")["task"]
        assert task["status"] == "AGENT_FINISHED"
        assert "new prompt" not in task["cached_replies"]
        assert len(ilan_server.store.read_logs("edit-q")) == logs_before

    def test_the_next_firing_delivers_the_new_prompt(
        self, ilan_server: IlanServer
    ) -> None:
        self._make_task_in_status(ilan_server, "edit-f", TaskStatus.NEEDS_ATTENTION)
        self._set_cycle(ilan_server, "edit-f", seconds=60, message="old prompt")
        _post(ilan_server, "/tasks/edit-f/reply-every", {"message": "new prompt"})
        # Make the timer due and fire it in one lock hold, so the background
        # reaper cannot deliver it first.
        with ilan_server.lock:
            task = ilan_server.store.get_task("edit-f")
            task.reply_every_next_at = (
                datetime.now(timezone.utc) - timedelta(seconds=1)
            ).isoformat()
            ilan_server.store.put_task(task)
            ilan_server._fire_due_replies()
        task = _get(ilan_server, "/tasks/edit-f")["task"]
        assert task["status"] == "WORKING"
        assert task["cached_replies"][-1] == "new prompt"
        assert "old prompt" not in task["cached_replies"]
        assert task["reply_every_message"] == "new prompt"

    def test_set_message_on_a_working_task_is_allowed(
        self, ilan_server: IlanServer
    ) -> None:
        """Looping is about the cycle, not the status the agent is in."""
        _post(ilan_server, "/tasks", {"name": "edit-wk", "prompt": "P"})
        self._set_cycle(ilan_server, "edit-wk", message="old prompt")
        with patch.object(ilan_server.runner, "reply_to_working") as m:
            resp = _post(
                ilan_server, "/tasks/edit-wk/reply-every", {"message": "new prompt"}
            )
        assert resp.get("ok") is True
        m.assert_not_called()
        task = _get(ilan_server, "/tasks/edit-wk")["task"]
        assert task["status"] == "WORKING"
        assert task["reply_every_message"] == "new prompt"

    def test_set_message_resolves_an_alias(self, ilan_server: IlanServer) -> None:
        self._make_task_in_status(ilan_server, "edit-al", TaskStatus.AGENT_FINISHED)
        self._set_cycle(ilan_server, "edit-al", message="old prompt")
        alias = _get(ilan_server, "/tasks/edit-al")["task"]["alias"]
        resp = _post(ilan_server, f"/tasks/{alias}/reply-every", {"message": "new"})
        assert resp.get("ok") is True
        assert resp["name"] == "edit-al"

    def test_set_message_strips_surrounding_whitespace(
        self, ilan_server: IlanServer
    ) -> None:
        self._make_task_in_status(ilan_server, "edit-ws", TaskStatus.AGENT_FINISHED)
        self._set_cycle(ilan_server, "edit-ws", message="old prompt")
        _post(ilan_server, "/tasks/edit-ws/reply-every", {"message": "  new\n"})
        task = _get(ilan_server, "/tasks/edit-ws")["task"]
        assert task["reply_every_message"] == "new"

    def test_set_message_refuses_a_task_that_is_not_looping(
        self, ilan_server: IlanServer
    ) -> None:
        """Starting a cycle is reply -t's job; this only edits one."""
        self._make_task_in_status(ilan_server, "edit-none", TaskStatus.AGENT_FINISHED)
        resp = _post(
            ilan_server, "/tasks/edit-none/reply-every", {"message": "new prompt"}
        )
        assert "not looping" in resp["error"]
        task = _get(ilan_server, "/tasks/edit-none")["task"]
        assert task["reply_every_message"] is None
        assert task["reply_every_seconds"] is None
        assert task["status"] == "AGENT_FINISHED"

    def test_set_message_refuses_a_closed_task(self, ilan_server: IlanServer) -> None:
        """Closing cleared the cycle, so there is nothing left to edit."""
        _post(ilan_server, "/tasks", {"name": "edit-done", "prompt": "P"})
        self._set_cycle(ilan_server, "edit-done", message="old prompt")
        _post(ilan_server, "/tasks/edit-done/done")
        resp = _post(
            ilan_server, "/tasks/edit-done/reply-every", {"message": "new prompt"}
        )
        assert "not looping" in resp["error"]
        task = _get(ilan_server, "/tasks/edit-done")["task"]
        assert task["status"] == "DONE"
        assert task["reply_every_message"] is None

    @pytest.mark.parametrize("body", [{}, {"message": ""}, {"message": "   "},
                                      {"message": None}])
    def test_set_message_requires_text(
        self, ilan_server: IlanServer, body: dict
    ) -> None:
        self._make_task_in_status(ilan_server, "edit-empty", TaskStatus.AGENT_FINISHED)
        self._set_cycle(ilan_server, "edit-empty", message="old prompt")
        resp = _post(ilan_server, "/tasks/edit-empty/reply-every", body)
        expected = "at least 3 characters" if "message" in body else "is required"
        assert expected in resp["error"]
        task = _get(ilan_server, "/tasks/edit-empty")["task"]
        assert task["reply_every_message"] == "old prompt"

    def test_set_message_on_an_unknown_task_is_not_found(
        self, ilan_server: IlanServer
    ) -> None:
        resp = _post(ilan_server, "/tasks/nope/reply-every", {"message": "new"})
        assert "not found" in resp["error"]

    # ── sending now without changing the interval ──────────────────

    @pytest.mark.parametrize("status", [
        TaskStatus.AGENT_FINISHED, TaskStatus.NEEDS_ATTENTION,
        TaskStatus.SLEEPING, TaskStatus.ERROR, TaskStatus.WORKING,
    ])
    def test_go_delivers_saved_message_and_resets_current_interval(
        self, ilan_server: IlanServer, status: TaskStatus,
    ) -> None:
        self._make_task_in_status(ilan_server, "go-loop", status)
        self._set_cycle(ilan_server, "go-loop", seconds=2700, message="saved prompt")
        client = Client(base_url=ilan_server._test_url)
        before = datetime.now(timezone.utc)
        with patch.object(ilan_server.runner, "reply_to_working") as working:
            working.side_effect = lambda task, message: ilan_server.store.put_task(task)
            resp = client.go_reply_every("go-loop")
        after = datetime.now(timezone.utc)
        assert resp.get("ok") is True, resp
        task = _get(ilan_server, "/tasks/go-loop")["task"]
        assert task["reply_every_seconds"] == 2700
        assert task["reply_every_message"] == "saved prompt"
        next_at = datetime.fromisoformat(task["reply_every_next_at"])
        assert before + timedelta(seconds=2700) <= next_at <= after + timedelta(seconds=2700)
        if status.is_running:
            working.assert_called_once()
            assert working.call_args.args[1] == "saved prompt"
            assert "Interrupted" in resp["message"]
        else:
            working.assert_not_called()
            assert task["status"] == "WORKING"
            assert task["cached_replies"][-1] == "saved prompt"
            assert ilan_server.store.read_logs("go-loop")[-1].content == "saved prompt"

    @pytest.mark.parametrize("status", list(TaskStatus))
    def test_go_refuses_every_non_looping_status_without_mutation(
        self, ilan_server: IlanServer, status: TaskStatus,
    ) -> None:
        self._make_task_in_status(ilan_server, "go-plain", status)
        before = _get(ilan_server, "/tasks/go-plain")["task"]
        resp = _post(ilan_server, "/tasks/go-plain/reply-every", {"go": True})
        assert "not looping" in resp["error"]
        assert _get(ilan_server, "/tasks/go-plain")["task"] == before

    @pytest.mark.parametrize("body", [
        {"go": False}, {"go": 1}, {"go": "true"}, {"go": None},
        {"go": True, "message": "new"}, {"go": True, "message": ""},
        {"go": True, "every_seconds": 3600},
        {"go": True, "every_seconds": None},
    ])
    def test_go_rejects_invalid_requests_without_mutation(
        self, ilan_server: IlanServer, body: dict,
    ) -> None:
        self._make_task_in_status(ilan_server, "go-bad", TaskStatus.AGENT_FINISHED)
        self._set_cycle(ilan_server, "go-bad", seconds=2700)
        before = _get(ilan_server, "/tasks/go-bad")["task"]
        resp = _post(ilan_server, "/tasks/go-bad/reply-every", body)
        assert "error" in resp
        assert _get(ilan_server, "/tasks/go-bad")["task"] == before

    def test_go_unknown_task(self, ilan_server: IlanServer) -> None:
        resp = _post(ilan_server, "/tasks/nope/reply-every", {"go": True})
        assert "not found" in resp["error"]

    # ── re-timing a cycle ───────────────────────────────────────────

    def test_retime_changes_the_cadence_and_delivers_the_message_now(
        self, ilan_server: IlanServer
    ) -> None:
        self._make_task_in_status(ilan_server, "rt-na", TaskStatus.AGENT_FINISHED)
        self._set_cycle(ilan_server, "rt-na", seconds=3600, message="keep going")
        logs_before = len(ilan_server.store.read_logs("rt-na"))
        before = datetime.now(timezone.utc)
        resp = _post(ilan_server, "/tasks/rt-na/reply-every", {"every_seconds": 1800})
        after = datetime.now(timezone.utc)
        assert resp.get("ok") is True, resp
        assert resp["name"] == "rt-na"
        assert resp["reply_every_seconds"] == 1800
        assert resp["previous_every_seconds"] == 3600
        assert resp["message"] == "Sent the looping prompt to rt-na. Agent resumed."
        task = _get(ilan_server, "/tasks/rt-na")["task"]
        assert task["status"] == "WORKING"
        assert task["cached_replies"][-1] == "keep going"
        assert task["needs_review"] is False
        assert task["reply_every_seconds"] == 1800
        assert task["reply_every_message"] == "keep going"
        next_at = datetime.fromisoformat(task["reply_every_next_at"])
        assert before + timedelta(seconds=1800) <= next_at
        assert next_at <= after + timedelta(seconds=1800)
        logs = ilan_server.store.read_logs("rt-na")
        assert len(logs) == logs_before + 1
        assert logs[-1].role == "user"
        assert logs[-1].content == "keep going"

    def test_retime_on_a_working_task_interrupts_it_with_the_message(
        self, ilan_server: IlanServer
    ) -> None:
        _post(ilan_server, "/tasks", {"name": "rt-wk", "prompt": "P"})
        self._set_cycle(ilan_server, "rt-wk", seconds=3600, message="keep going")
        with patch.object(ilan_server.runner, "reply_to_working") as m:
            m.side_effect = lambda task, message: ilan_server.store.put_task(task)
            resp = _post(
                ilan_server, "/tasks/rt-wk/reply-every", {"every_seconds": 1200}
            )
        assert resp.get("ok") is True, resp
        assert resp["message"] == (
            "Interrupted rt-wk and resumed it with the looping prompt."
        )
        m.assert_called_once()
        _, message = m.call_args[0]
        assert message == "keep going"
        task = _get(ilan_server, "/tasks/rt-wk")["task"]
        assert task["reply_every_seconds"] == 1200
        assert task["reply_every_message"] == "keep going"
        next_at = datetime.fromisoformat(task["reply_every_next_at"])
        assert next_at <= datetime.now(timezone.utc) + timedelta(seconds=1200)

    def test_retime_to_the_same_cadence_still_delivers_now(
        self, ilan_server: IlanServer
    ) -> None:
        self._make_task_in_status(ilan_server, "rt-same", TaskStatus.NEEDS_ATTENTION)
        self._set_cycle(ilan_server, "rt-same", seconds=1800, message="keep going")
        resp = _post(
            ilan_server, "/tasks/rt-same/reply-every", {"every_seconds": 1800}
        )
        assert resp.get("ok") is True, resp
        assert resp["previous_every_seconds"] == 1800
        task = _get(ilan_server, "/tasks/rt-same")["task"]
        assert task["status"] == "WORKING"
        assert task["cached_replies"][-1] == "keep going"

    def test_retime_refuses_a_task_that_is_not_looping(
        self, ilan_server: IlanServer
    ) -> None:
        """No cycle means no message to re-send; a cycle is started with one."""
        self._make_task_in_status(ilan_server, "rt-none", TaskStatus.AGENT_FINISHED)
        resp = _post(
            ilan_server, "/tasks/rt-none/reply-every", {"every_seconds": 1800}
        )
        assert "not looping" in resp["error"]
        task = _get(ilan_server, "/tasks/rt-none")["task"]
        assert task["status"] == "AGENT_FINISHED"
        assert task["reply_every_seconds"] is None
        assert task["cached_replies"] == []

    @pytest.mark.parametrize("bad", [0, -5, "1h", 1.5, 1199])
    def test_retime_rejects_bad_every_seconds(
        self, ilan_server: IlanServer, bad
    ) -> None:
        self._make_task_in_status(ilan_server, "rt-bad", TaskStatus.AGENT_FINISHED)
        self._set_cycle(ilan_server, "rt-bad", seconds=3600, message="keep going")
        resp = _post(ilan_server, "/tasks/rt-bad/reply-every", {"every_seconds": bad})
        assert "every_seconds must be an integer" in resp["error"]
        task = _get(ilan_server, "/tasks/rt-bad")["task"]
        assert task["reply_every_seconds"] == 3600
        assert task["status"] == "AGENT_FINISHED"

    def test_message_and_cadence_are_not_accepted_together(
        self, ilan_server: IlanServer
    ) -> None:
        self._make_task_in_status(ilan_server, "rt-both", TaskStatus.AGENT_FINISHED)
        self._set_cycle(ilan_server, "rt-both", seconds=3600, message="keep going")
        resp = _post(
            ilan_server, "/tasks/rt-both/reply-every",
            {"message": "new", "every_seconds": 1800},
        )
        assert "not both" in resp["error"]
        task = _get(ilan_server, "/tasks/rt-both")["task"]
        assert task["reply_every_seconds"] == 3600
        assert task["reply_every_message"] == "keep going"
        assert task["status"] == "AGENT_FINISHED"

    def test_retime_on_an_unknown_task_is_not_found(
        self, ilan_server: IlanServer
    ) -> None:
        resp = _post(ilan_server, "/tasks/nope/reply-every", {"every_seconds": 1800})
        assert "not found" in resp["error"]


# ── Logs ────────────────────────────────────────────────────────────────


class TestLogs:
    def test_get_logs_empty(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "log-empty", "prompt": "P"})
        # Isolate the endpoint from the opening prompt logged at creation.
        ilan_server.store.log_path("log-empty").write_text("")
        resp = _get(ilan_server, "/tasks/log-empty/logs")
        assert resp["logs"] == []

    def test_get_logs_with_entries(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "log-full", "prompt": "P"})
        ilan_server.store.log_path("log-full").write_text("")
        ilan_server.store.append_log("log-full", "user", "hello")
        ilan_server.store.append_log("log-full", "assistant", "hi there")
        resp = _get(ilan_server, "/tasks/log-full/logs")
        assert len(resp["logs"]) == 2

    def test_get_log_path(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "log-path-test", "prompt": "P"})
        resp = _get(ilan_server, "/tasks/log-path-test/log-path")
        assert "path" in resp
        assert resp["path"].endswith("log-path-test.jsonl")

    def test_get_log_path_not_found(self, ilan_server: IlanServer) -> None:
        resp = _get(ilan_server, "/tasks/nonexistent/log-path")
        assert "error" in resp

    def test_tail_returns_last_assistant(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "tail-test", "prompt": "P"})
        ilan_server.store.append_log("tail-test", "user", "u1")
        ilan_server.store.append_log("tail-test", "assistant", "a1")
        ilan_server.store.append_log("tail-test", "user", "u2")
        ilan_server.store.append_log("tail-test", "assistant", "a2")
        ilan_server.store.append_log("tail-test", "user", "u3")

        resp = _get(ilan_server, "/tasks/tail-test/tail")
        entries = resp["entries"]
        assert [(e["role"], e["content"]) for e in entries] == [
            ("user", "u2"),
            ("assistant", "a2"),
            ("user", "u3"),
        ]

    def test_tail_last_msg_is_assistant(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "tail-asst-last", "prompt": "P"})
        ilan_server.store.append_log("tail-asst-last", "user", "u1")
        ilan_server.store.append_log("tail-asst-last", "assistant", "a1")
        ilan_server.store.append_log("tail-asst-last", "user", "u2")
        ilan_server.store.append_log("tail-asst-last", "assistant", "a2")

        resp = _get(ilan_server, "/tasks/tail-asst-last/tail")
        entries = resp["entries"]
        assert [(e["role"], e["content"]) for e in entries] == [
            ("user", "u2"),
            ("assistant", "a2"),
        ]

    def test_tail_no_user_before_assistant(self, ilan_server: IlanServer) -> None:
        # Conversation that opens with the assistant — there's no preceding
        # user message to prepend, so we just return the assistant + after.
        _post(ilan_server, "/tasks", {"name": "tail-asst-first", "prompt": "P"})
        ilan_server.store.log_path("tail-asst-first").write_text("")
        ilan_server.store.append_log("tail-asst-first", "assistant", "a1")
        ilan_server.store.append_log("tail-asst-first", "user", "u1")

        resp = _get(ilan_server, "/tasks/tail-asst-first/tail")
        entries = resp["entries"]
        assert [(e["role"], e["content"]) for e in entries] == [
            ("assistant", "a1"),
            ("user", "u1"),
        ]

    def test_tail_empty(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "tail-empty", "prompt": "P"})
        resp = _get(ilan_server, "/tasks/tail-empty/tail")
        assert "warning" in resp

    def test_tail_no_assistant(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "tail-noasst", "prompt": "P"})
        ilan_server.store.append_log("tail-noasst", "user", "only user msg")
        resp = _get(ilan_server, "/tasks/tail-noasst/tail")
        assert "warning" in resp

    def test_tail_n_counts_assistant_messages(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "tail-n", "prompt": "P"})
        ilan_server.store.append_log("tail-n", "user", "u1")
        ilan_server.store.append_log("tail-n", "assistant", "a1")
        ilan_server.store.append_log("tail-n", "user", "u2")
        ilan_server.store.append_log("tail-n", "assistant", "a2")
        ilan_server.store.append_log("tail-n", "user", "u3")

        resp = _get(ilan_server, "/tasks/tail-n/tail?n=1")
        entries = resp["entries"]
        assert [(e["role"], e["content"]) for e in entries] == [
            ("user", "u2"),
            ("assistant", "a2"),
            ("user", "u3"),
        ]

    def test_tail_n_no_assistant_returns_all_history(
        self, ilan_server: IlanServer
    ) -> None:
        """User-only messages do not consume the assistant-message limit."""
        _post(ilan_server, "/tasks", {"name": "tail-n-user", "prompt": "P"})
        ilan_server.store.append_log("tail-n-user", "user", "u1")
        ilan_server.store.append_log("tail-n-user", "user", "u2")

        resp = _get(ilan_server, "/tasks/tail-n-user/tail?n=2")
        entries = resp["entries"]
        assert [(e["role"], e["content"]) for e in entries] == [
            ("user", "P"),
            ("user", "u1"),
            ("user", "u2"),
        ]

    def test_tail_n_larger_than_logs(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "tail-n-big", "prompt": "P"})
        ilan_server.store.log_path("tail-n-big").write_text("")
        ilan_server.store.append_log("tail-n-big", "assistant", "a1")
        ilan_server.store.append_log("tail-n-big", "user", "u1")

        resp = _get(ilan_server, "/tasks/tail-n-big/tail?n=50")
        assert len(resp["entries"]) == 2

    def test_tail_n_empty_logs_warning(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "tail-n-empty", "prompt": "P"})
        ilan_server.store.log_path("tail-n-empty").write_text("")
        resp = _get(ilan_server, "/tasks/tail-n-empty/tail?n=4")
        assert "warning" in resp

    def test_tail_n_invalid(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "tail-n-bad", "prompt": "P"})
        ilan_server.store.append_log("tail-n-bad", "assistant", "a1")

        resp = _get(ilan_server, "/tasks/tail-n-bad/tail?n=abc")
        assert "error" in resp

        resp = _get(ilan_server, "/tasks/tail-n-bad/tail?n=0")
        assert "error" in resp

        resp = _get(ilan_server, "/tasks/tail-n-bad/tail?n=-2")
        assert "error" in resp


class TestLastModel:
    def _make_session_log(self, tmp_path: Path, name: str, lines: list[dict]) -> Path:
        log = tmp_path / f"{name}.jsonl"
        with open(log, "w") as f:
            for entry in lines:
                f.write(json.dumps(entry) + "\n")
        return log

    def _attach_session_log(self, server: IlanServer, name: str, log_path: Path) -> None:
        with server.lock:
            task = server.store.get_task(name)
            task.session_id = log_path.stem
            task.session_log_path = str(log_path)
            server.store.put_task(task)

    def test_last_model_returns_last_assistant_model(
        self, ilan_server: IlanServer, tmp_path: Path
    ) -> None:
        _post(ilan_server, "/tasks", {"name": "lm-basic", "prompt": "P"})
        log = self._make_session_log(tmp_path, "lm-basic", [
            {"message": {"role": "user", "content": "hi"}},
            {"message": {"role": "assistant", "model": "claude-opus-4-7", "content": "a1"}},
            {"message": {"role": "user", "content": "ok"}},
            {"message": {"role": "assistant", "model": "claude-haiku-4-5", "content": "a2"}},
        ])
        self._attach_session_log(ilan_server, "lm-basic", log)

        resp = _get(ilan_server, "/tasks/lm-basic/last-model")
        assert resp["name"] == "lm-basic"
        assert resp["model"] == "claude-haiku-4-5"

    def test_last_model_skips_non_assistant_tail(
        self, ilan_server: IlanServer, tmp_path: Path
    ) -> None:
        _post(ilan_server, "/tasks", {"name": "lm-skip", "prompt": "P"})
        log = self._make_session_log(tmp_path, "lm-skip", [
            {"message": {"role": "assistant", "model": "claude-opus-4-7", "content": "a"}},
            {"message": {"role": "user", "content": "later user msg"}},
            {"someOtherField": "summary or sidechain"},
        ])
        self._attach_session_log(ilan_server, "lm-skip", log)

        resp = _get(ilan_server, "/tasks/lm-skip/last-model")
        assert resp["model"] == "claude-opus-4-7"

    def test_last_model_no_session(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "lm-nosess", "prompt": "P"})
        resp = _get(ilan_server, "/tasks/lm-nosess/last-model")
        assert "error" in resp

    def test_last_model_missing_log_file(
        self, ilan_server: IlanServer, tmp_path: Path
    ) -> None:
        _post(ilan_server, "/tasks", {"name": "lm-missing", "prompt": "P"})
        ghost = tmp_path / "ghost.jsonl"
        self._attach_session_log(ilan_server, "lm-missing", ghost)
        resp = _get(ilan_server, "/tasks/lm-missing/last-model")
        assert "error" in resp

    def test_last_model_no_assistant_entry(
        self, ilan_server: IlanServer, tmp_path: Path
    ) -> None:
        _post(ilan_server, "/tasks", {"name": "lm-noasst", "prompt": "P"})
        log = self._make_session_log(tmp_path, "lm-noasst", [
            {"message": {"role": "user", "content": "hi"}},
        ])
        self._attach_session_log(ilan_server, "lm-noasst", log)
        resp = _get(ilan_server, "/tasks/lm-noasst/last-model")
        assert "error" in resp

    def test_last_model_fast_path_uses_cache(self, ilan_server: IlanServer) -> None:
        """A cached ``last_assistant_model`` is returned without a session log."""
        _post(ilan_server, "/tasks", {"name": "lm-cached", "prompt": "P"})
        with ilan_server.lock:
            task = ilan_server.store.get_task("lm-cached")
            task.last_assistant_model = "claude-sonnet-4-6"
            ilan_server.store.put_task(task)
        resp = _get(ilan_server, "/tasks/lm-cached/last-model")
        assert resp["model"] == "claude-sonnet-4-6"

    def test_last_model_backfills_cache(
        self, ilan_server: IlanServer, tmp_path: Path
    ) -> None:
        """The fallback scan writes the resolved model back onto the task so the
        next lookup is a cache hit."""
        _post(ilan_server, "/tasks", {"name": "lm-backfill", "prompt": "P"})
        log = self._make_session_log(tmp_path, "lm-backfill", [
            {"message": {"role": "assistant", "model": "claude-opus-4-7", "content": "a"}},
        ])
        self._attach_session_log(ilan_server, "lm-backfill", log)
        resp = _get(ilan_server, "/tasks/lm-backfill/last-model")
        assert resp["model"] == "claude-opus-4-7"
        # Cache populated as a side effect of the scan.
        task = ilan_server.store.get_task("lm-backfill")
        assert task.last_assistant_model == "claude-opus-4-7"

    def test_tail_includes_last_assistant_model(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "lm-tail", "prompt": "P"})
        ilan_server.store.append_log("lm-tail", "assistant", "hi")
        with ilan_server.lock:
            task = ilan_server.store.get_task("lm-tail")
            task.last_assistant_model = "claude-opus-4-8"
            ilan_server.store.put_task(task)
        resp = _get(ilan_server, "/tasks/lm-tail/tail")
        assert resp["last_assistant_model"] == "claude-opus-4-8"

    def test_logs_includes_last_assistant_model(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "lm-logs", "prompt": "P"})
        ilan_server.store.append_log("lm-logs", "assistant", "hi")
        with ilan_server.lock:
            task = ilan_server.store.get_task("lm-logs")
            task.last_assistant_model = "claude-opus-4-8"
            ilan_server.store.put_task(task)
        resp = _get(ilan_server, "/tasks/lm-logs/logs")
        assert resp["last_assistant_model"] == "claude-opus-4-8"

    def test_last_model_fast_path_includes_effort(
        self, ilan_server: IlanServer
    ) -> None:
        _post(ilan_server, "/tasks", {"name": "lm-effort", "prompt": "P"})
        with ilan_server.lock:
            task = ilan_server.store.get_task("lm-effort")
            task.last_assistant_model = "claude-opus-4-8"
            task.last_assistant_effort = "xhigh"
            ilan_server.store.put_task(task)
        resp = _get(ilan_server, "/tasks/lm-effort/last-model")
        assert resp["model"] == "claude-opus-4-8"
        assert resp["effort"] == "xhigh"

    def test_last_model_fallback_includes_cached_effort(
        self, ilan_server: IlanServer, tmp_path: Path
    ) -> None:
        """The session-log scan carries no effort, so the fallback reports
        whatever effort was cached on the task."""
        _post(ilan_server, "/tasks", {"name": "lm-effort-fb", "prompt": "P"})
        with ilan_server.lock:
            task = ilan_server.store.get_task("lm-effort-fb")
            task.last_assistant_effort = "medium"
            ilan_server.store.put_task(task)
        log = self._make_session_log(tmp_path, "lm-effort-fb", [
            {"message": {"role": "assistant", "model": "claude-opus-4-7", "content": "a"}},
        ])
        self._attach_session_log(ilan_server, "lm-effort-fb", log)
        resp = _get(ilan_server, "/tasks/lm-effort-fb/last-model")
        assert resp["model"] == "claude-opus-4-7"
        assert resp["effort"] == "medium"

    def test_tail_includes_last_assistant_effort(
        self, ilan_server: IlanServer
    ) -> None:
        _post(ilan_server, "/tasks", {"name": "lm-tail-eff", "prompt": "P"})
        ilan_server.store.append_log("lm-tail-eff", "assistant", "hi")
        with ilan_server.lock:
            task = ilan_server.store.get_task("lm-tail-eff")
            task.last_assistant_model = "claude-opus-4-8"
            task.last_assistant_effort = "xhigh"
            ilan_server.store.put_task(task)
        resp = _get(ilan_server, "/tasks/lm-tail-eff/tail")
        assert resp["last_assistant_effort"] == "xhigh"

    def test_logs_includes_last_assistant_effort(
        self, ilan_server: IlanServer
    ) -> None:
        _post(ilan_server, "/tasks", {"name": "lm-logs-eff", "prompt": "P"})
        ilan_server.store.append_log("lm-logs-eff", "assistant", "hi")
        with ilan_server.lock:
            task = ilan_server.store.get_task("lm-logs-eff")
            task.last_assistant_model = "claude-opus-4-8"
            task.last_assistant_effort = "xhigh"
            ilan_server.store.put_task(task)
        resp = _get(ilan_server, "/tasks/lm-logs-eff/logs")
        assert resp["last_assistant_effort"] == "xhigh"

    def test_last_model_fast_path_includes_budget(
        self, ilan_server: IlanServer
    ) -> None:
        _post(ilan_server, "/tasks", {"name": "lm-budget", "prompt": "P"})
        with ilan_server.lock:
            task = ilan_server.store.get_task("lm-budget")
            task.last_assistant_model = "claude-opus-4-8"
            task.last_assistant_budget = "Team"
            ilan_server.store.put_task(task)
        resp = _get(ilan_server, "/tasks/lm-budget/last-model")
        assert resp["model"] == "claude-opus-4-8"
        assert resp["budget"] == "Team"

    def test_last_model_fallback_includes_cached_budget(
        self, ilan_server: IlanServer, tmp_path: Path
    ) -> None:
        """Like the effort, the budget is absent from the session log, so the
        fallback reports whatever was cached on the task."""
        _post(ilan_server, "/tasks", {"name": "lm-budget-fb", "prompt": "P"})
        with ilan_server.lock:
            task = ilan_server.store.get_task("lm-budget-fb")
            task.last_assistant_budget = "API"
            ilan_server.store.put_task(task)
        log = self._make_session_log(tmp_path, "lm-budget-fb", [
            {"message": {"role": "assistant", "model": "claude-opus-4-7", "content": "a"}},
        ])
        self._attach_session_log(ilan_server, "lm-budget-fb", log)
        resp = _get(ilan_server, "/tasks/lm-budget-fb/last-model")
        assert resp["model"] == "claude-opus-4-7"
        assert resp["budget"] == "API"

    def test_tail_includes_last_assistant_budget(
        self, ilan_server: IlanServer
    ) -> None:
        _post(ilan_server, "/tasks", {"name": "lm-tail-bud", "prompt": "P"})
        ilan_server.store.append_log("lm-tail-bud", "assistant", "hi")
        with ilan_server.lock:
            task = ilan_server.store.get_task("lm-tail-bud")
            task.last_assistant_model = "claude-opus-4-8"
            task.last_assistant_budget = "Team"
            ilan_server.store.put_task(task)
        resp = _get(ilan_server, "/tasks/lm-tail-bud/tail")
        assert resp["last_assistant_budget"] == "Team"

    def test_logs_includes_last_assistant_budget(
        self, ilan_server: IlanServer
    ) -> None:
        _post(ilan_server, "/tasks", {"name": "lm-logs-bud", "prompt": "P"})
        ilan_server.store.append_log("lm-logs-bud", "assistant", "hi")
        with ilan_server.lock:
            task = ilan_server.store.get_task("lm-logs-bud")
            task.last_assistant_model = "claude-opus-4-8"
            task.last_assistant_budget = "Team"
            ilan_server.store.put_task(task)
        resp = _get(ilan_server, "/tasks/lm-logs-bud/logs")
        assert resp["last_assistant_budget"] == "Team"


# ── History URL ────────────────────────────────────────────────────────


class TestHistoryUrl:
    GIST_URL = "https://gist.github.com/u/gid1"

    def _attach_gist(self, server: IlanServer, name: str) -> None:
        with server.lock:
            task = server.store.get_task(name)
            task.gist_id = "gid1"
            task.gist_url = self.GIST_URL
            server.store.put_task(task)

    def test_history_url_unknown_task(self, ilan_server: IlanServer) -> None:
        resp = _get(ilan_server, "/tasks/no-such-task/history-url")
        assert "error" in resp

    def test_history_url_no_gist(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "hu-nogist", "prompt": "P"})
        resp = _get(ilan_server, "/tasks/hu-nogist/history-url")
        assert resp == {"url": None}

    def test_history_url_no_token_returns_gist_page(
        self, ilan_server: IlanServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _post(ilan_server, "/tasks", {"name": "hu-notoken", "prompt": "P"})
        self._attach_gist(ilan_server, "hu-notoken")
        monkeypatch.setattr(srv_mod, "github_token", lambda: "")
        resp = _get(ilan_server, "/tasks/hu-notoken/history-url")
        assert resp == {"url": self.GIST_URL}

    def test_history_url_deep_links_last_comment(
        self, ilan_server: IlanServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _post(ilan_server, "/tasks", {"name": "hu-deep", "prompt": "P"})
        self._attach_gist(ilan_server, "hu-deep")
        deep = f"{self.GIST_URL}?permalink_comment_id=7#gistcomment-7"
        monkeypatch.setattr(srv_mod, "github_token", lambda: "tok")
        monkeypatch.setattr(
            srv_mod,
            "last_comment_url",
            lambda token, gist_id, html_url: deep,
        )
        resp = _get(ilan_server, "/tasks/hu-deep/history-url")
        assert resp == {"url": deep}

    def test_history_url_api_failure_falls_back(
        self, ilan_server: IlanServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _post(ilan_server, "/tasks", {"name": "hu-fail", "prompt": "P"})
        self._attach_gist(ilan_server, "hu-fail")
        monkeypatch.setattr(srv_mod, "github_token", lambda: "tok")

        def boom(token, gist_id, html_url):
            raise RuntimeError("GitHub down")

        monkeypatch.setattr(srv_mod, "last_comment_url", boom)
        resp = _get(ilan_server, "/tasks/hu-fail/history-url")
        assert resp == {"url": self.GIST_URL}


# ── Needs Review ───────────────────────────────────────────────────────


def _set_needs_review(server: IlanServer, name: str) -> None:
    """Set a task to NEEDS_ATTENTION with needs_review=True."""
    with server.lock:
        task = server.store.get_task(name)
        task.set_status(TaskStatus.NEEDS_ATTENTION)
        task.needs_review = True
        server.store.put_task(task)


class TestNeedsReview:
    def test_list_tasks_includes_needs_review(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "nr-list", "prompt": "P"})
        _set_needs_review(ilan_server, "nr-list")
        resp = _get(ilan_server, "/tasks")
        task_row = next(t for t in resp["tasks"] if t["name"] == "nr-list")
        assert task_row["needs_review"] is True

    def test_tail_clears_needs_review(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "nr-tail", "prompt": "P"})
        _set_needs_review(ilan_server, "nr-tail")
        ilan_server.store.append_log("nr-tail", "assistant", "done")

        _get(ilan_server, "/tasks/nr-tail/tail")

        task = _get(ilan_server, "/tasks/nr-tail")["task"]
        assert task["needs_review"] is False

    def test_logs_clears_needs_review(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "nr-logs", "prompt": "P"})
        _set_needs_review(ilan_server, "nr-logs")

        _get(ilan_server, "/tasks/nr-logs/logs")

        task = _get(ilan_server, "/tasks/nr-logs")["task"]
        assert task["needs_review"] is False

    def test_history_url_without_gist_preserves_needs_review(
        self, ilan_server: IlanServer
    ) -> None:
        _post(ilan_server, "/tasks", {"name": "nr-open", "prompt": "P"})
        _set_needs_review(ilan_server, "nr-open")

        resp = _get(ilan_server, "/tasks/nr-open/history-url")

        assert resp == {"url": None}
        task = _get(ilan_server, "/tasks/nr-open")["task"]
        assert task["needs_review"] is True

    def test_history_url_with_gist_clears_needs_review(
        self, ilan_server: IlanServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        gist_url = "https://gist.github.com/u/gid1"
        _post(ilan_server, "/tasks", {"name": "nr-open", "prompt": "P"})
        _set_needs_review(ilan_server, "nr-open")
        with ilan_server.lock:
            task = ilan_server.store.get_task("nr-open")
            task.gist_id = "gid1"
            task.gist_url = gist_url
            ilan_server.store.put_task(task)
        monkeypatch.setattr(srv_mod, "github_token", lambda: "")

        resp = _get(ilan_server, "/tasks/nr-open/history-url")

        assert resp == {"url": gist_url}
        task = _get(ilan_server, "/tasks/nr-open")["task"]
        assert task["needs_review"] is False

    def test_reply_clears_needs_review(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "nr-reply", "prompt": "P"})
        _set_needs_review(ilan_server, "nr-reply")

        _post(ilan_server, "/tasks/nr-reply/reply", {"message": "got it"})

        task = _get(ilan_server, "/tasks/nr-reply")["task"]
        assert task["needs_review"] is False

    def test_new_task_has_no_needs_review(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "nr-fresh", "prompt": "P"})
        resp = _get(ilan_server, "/tasks")
        task_row = next(t for t in resp["tasks"] if t["name"] == "nr-fresh")
        assert task_row["needs_review"] is False

    def test_done_clears_needs_review(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "nr-done", "prompt": "P"})
        _set_needs_review(ilan_server, "nr-done")

        _post(ilan_server, "/tasks/nr-done/done")

        task = _get(ilan_server, "/tasks/nr-done")["task"]
        assert task["needs_review"] is False

    def test_discard_clears_needs_review(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "nr-disc", "prompt": "P"})
        _set_needs_review(ilan_server, "nr-disc")

        _post(ilan_server, "/tasks/nr-disc/discard")

        task = _get(ilan_server, "/tasks/nr-disc")["task"]
        assert task["needs_review"] is False

    def test_unread_restores_needs_review(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "nr-unread", "prompt": "P"})
        _set_needs_review(ilan_server, "nr-unread")
        ilan_server.store.append_log("nr-unread", "assistant", "done")
        _get(ilan_server, "/tasks/nr-unread/tail")

        task = _get(ilan_server, "/tasks/nr-unread")["task"]
        assert task["needs_review"] is False

        resp = _post(ilan_server, "/tasks/nr-unread/unread")
        assert resp.get("ok") is True

        task = _get(ilan_server, "/tasks/nr-unread")["task"]
        assert task["needs_review"] is True

    def test_unread_is_idempotent(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "nr-idem", "prompt": "P"})
        _set_needs_review(ilan_server, "nr-idem")

        resp = _post(ilan_server, "/tasks/nr-idem/unread")
        assert resp.get("ok") is True

        task = _get(ilan_server, "/tasks/nr-idem")["task"]
        assert task["needs_review"] is True


# ── Kill ────────────────────────────────────────────────────────────────


class TestKill:
    def test_kill_non_working_fails(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "kill-idle", "prompt": "P"})
        with ilan_server.lock:
            task = ilan_server.store.get_task("kill-idle")
            task.set_status(TaskStatus.NEEDS_ATTENTION)
            ilan_server.store.put_task(task)
        resp = _post(ilan_server, "/tasks/kill-idle/kill")
        assert "error" in resp

    def test_kill_sleeping_task(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "kill-sleep", "prompt": "P"})
        with ilan_server.lock:
            task = ilan_server.store.get_task("kill-sleep")
            task.sleep_seconds = 300
            task.set_status(TaskStatus.SLEEPING)
            ilan_server.store.put_task(task)

        with patch.object(ilan_server.runner, "kill") as kill:
            resp = _post(ilan_server, "/tasks/kill-sleep/kill")

        assert resp.get("ok") is True
        kill.assert_called_once()
        task = _get(ilan_server, "/tasks/kill-sleep")["task"]
        assert task["status"] == "ERROR"
        assert task["sleep_seconds"] is None


# ── Max / Unmax (Fable model) ───────────────────────────────────────────


class TestMaxUnmax:
    def test_new_task_defaults_to_low_reasoning(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "level-default", "prompt": "P"})
        assert _get(ilan_server, "/tasks/level-default")["task"]["reasoning"] == "low"
        rows = _get(ilan_server, "/tasks")["tasks"]
        assert next(r for r in rows if r["name"] == "level-default")["reasoning"] == "low"

    @pytest.mark.parametrize(("agent", "level", "effort"), [
        ("claude", "low", "low"),
        ("claude", "medium", "medium"),
        ("claude", "max", "max"),
        ("codex", "low", "low"),
        ("codex", "medium", "medium"),
        ("codex", "max", "xhigh"),
    ])
    def test_level_sets_reasoning(
        self, ilan_server: IlanServer, agent: str, level: str, effort: str,
    ) -> None:
        name = f"level-{agent}-{level}"
        _post(ilan_server, "/tasks", {"name": name, "prompt": "P", "agent": agent})
        resp = _post(ilan_server, f"/tasks/{name}/level", {"level": level})
        assert resp == {"ok": True, "name": name, "reasoning": level, "effort": effort}
        assert _get(ilan_server, f"/tasks/{name}")["task"]["reasoning"] == level

    def test_level_accepts_alias(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "level-alias", "prompt": "P"})
        alias = _get(ilan_server, "/tasks/level-alias")["task"]["alias"]
        resp = _post(ilan_server, f"/tasks/{alias}/level", {"level": "low"})
        assert resp["name"] == "level-alias"

    @pytest.mark.parametrize("bad", ["high", "xhigh", "minimal", "none", "", "bogus"])
    def test_level_rejects_other_values(self, ilan_server: IlanServer, bad: str) -> None:
        _post(ilan_server, "/tasks", {"name": "level-bad", "prompt": "P"})
        resp = _post(ilan_server, "/tasks/level-bad/level", {"level": bad})
        assert "error" in resp
        assert _get(ilan_server, "/tasks/level-bad")["task"]["reasoning"] == "low"

    def test_max_sets_fable_model(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "max-test", "prompt": "P"})
        resp = _post(ilan_server, "/tasks/max-test/max")
        assert resp.get("ok") is True
        assert resp["model"] == "claude-fable-5-2"

        task = _get(ilan_server, "/tasks/max-test")["task"]
        assert task["model"] == "claude-fable-5-2"

    def test_unmax_clears_model(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "unmax-test", "prompt": "P"})
        _post(ilan_server, "/tasks/unmax-test/max")
        resp = _post(ilan_server, "/tasks/unmax-test/unmax")
        assert resp.get("ok") is True
        assert resp["model"] is None

        task = _get(ilan_server, "/tasks/unmax-test")["task"]
        assert task["model"] is None

    def test_new_task_has_no_model(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "model-fresh", "prompt": "P"})
        task = _get(ilan_server, "/tasks/model-fresh")["task"]
        assert task["model"] is None

    def test_list_includes_model(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "model-list", "prompt": "P"})
        _post(ilan_server, "/tasks/model-list/max")
        resp = _get(ilan_server, "/tasks")
        row = next(t for t in resp["tasks"] if t["name"] == "model-list")
        assert row["model"] == "claude-fable-5-2"

    def test_max_accepts_alias(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "max-alias", "prompt": "P"})
        alias = _get(ilan_server, "/tasks/max-alias")["task"]["alias"]
        assert alias is not None
        resp = _post(ilan_server, f"/tasks/{alias}/max")
        assert resp.get("ok") is True
        assert resp["name"] == "max-alias"

    def test_max_on_codex_sets_astra_model(self, ilan_server: IlanServer) -> None:
        """Maxing a codex task used to be a no-op with a warning: Fable was
        Claude-only and there was nothing else to pin."""
        _post(ilan_server, "/tasks", {"name": "max-codex", "prompt": "P", "agent": "codex"})
        resp = _post(ilan_server, "/tasks/max-codex/max")
        assert resp.get("ok") is True
        assert resp["model"] == ASTRA_MODEL
        assert "warning" not in resp

        task = _get(ilan_server, "/tasks/max-codex")["task"]
        assert task["model"] == ASTRA_MODEL
        assert task["engine"] == "codex"

    def test_max_after_switch_to_codex_is_idempotent(self, ilan_server: IlanServer) -> None:
        """A maxed task switched to Codex is already on Astra, so maxing it
        again changes nothing."""
        _post(ilan_server, "/tasks", {"name": "max-then-switch", "prompt": "P"})
        _post(ilan_server, "/tasks/max-then-switch/max")  # claude → Fable
        _park(ilan_server, "max-then-switch")
        _post(ilan_server, "/tasks/max-then-switch/switch-backend")  # → codex
        assert _get(ilan_server, "/tasks/max-then-switch")["task"]["model"] == ASTRA_MODEL

        resp = _post(ilan_server, "/tasks/max-then-switch/max")
        assert resp.get("ok") is True
        assert resp["model"] == ASTRA_MODEL

    def test_unmax_after_switch_stays_unmaxed_on_switch_back(
        self, ilan_server: IlanServer,
    ) -> None:
        _post(ilan_server, "/tasks", {"name": "switch-unmax", "prompt": "P", "max": True})
        _park(ilan_server, "switch-unmax")
        _post(ilan_server, "/tasks/switch-unmax/switch-backend")
        _post(ilan_server, "/tasks/switch-unmax/unmax")
        _post(ilan_server, "/tasks/switch-unmax/switch-backend")
        row = next(t for t in _get(ilan_server, "/tasks")["tasks"] if t["name"] == "switch-unmax")
        assert row["engine"] == "claude"
        assert row["model"] is None
        assert row["max_tag"] is None

    def test_unmax_clears_a_maxed_codex_task_too(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "unmax-codex", "prompt": "P", "agent": "codex"})
        _post(ilan_server, "/tasks/unmax-codex/max")
        resp = _post(ilan_server, "/tasks/unmax-codex/unmax")
        assert resp["model"] is None
        assert _get(ilan_server, "/tasks/unmax-codex")["task"]["model"] is None

    def test_max_unknown_task_404(self, ilan_server: IlanServer) -> None:
        resp = _post(ilan_server, "/tasks/does-not-exist/max")
        assert "error" in resp

    def test_unmax_unknown_task_404(self, ilan_server: IlanServer) -> None:
        resp = _post(ilan_server, "/tasks/does-not-exist/unmax")
        assert "error" in resp


# ── Switch backend ──────────────────────────────────────────────────────


def _park(
    server: IlanServer, name: str,
    status: TaskStatus = TaskStatus.AGENT_FINISHED,
) -> None:
    """Move a (fake-spawned) WORKING task to a switchable resting status."""
    with server.lock:
        task = server.store.get_task(name)
        assert task is not None
        task.set_status(status)
        server.store.put_task(task)


class TestSwitchBackend:
    def test_explicit_target(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "sw-three", "prompt": "P", "max": True})
        _park(ilan_server, "sw-three")
        path = "/tasks/sw-three/switch-backend"
        for target in ("gemini", "gemini", "codex", "claude"):
            assert _post(ilan_server, path, {"engine": target})["engine"] == target
            assert _get(ilan_server, "/tasks/sw-three")["task"]["max_tag"] == {
                "gemini": "CARBON", "codex": "ASTRA", "claude": "FABLE",
            }[target]
        assert "error" in _post(ilan_server, path, {"engine": "invalid"})


    def test_toggles_claude_to_codex(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "sw-1", "prompt": "P"})
        _park(ilan_server, "sw-1")
        resp = _post(ilan_server, "/tasks/sw-1/switch-backend")
        assert resp.get("ok") is True
        assert resp["from_engine"] == "claude"
        assert resp["engine"] == "codex"
        task = _get(ilan_server, "/tasks/sw-1")["task"]
        assert task["engine"] == "codex"

    def test_roundtrip_toggles_back(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "sw-2", "prompt": "P"})
        _park(ilan_server, "sw-2")
        _post(ilan_server, "/tasks/sw-2/switch-backend")
        resp = _post(ilan_server, "/tasks/sw-2/switch-backend")
        assert resp["from_engine"] == "codex"
        assert resp["engine"] == "claude"
        task = _get(ilan_server, "/tasks/sw-2")["task"]
        assert task["engine"] == "claude"

    def test_accepts_alias(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "sw-alias", "prompt": "P"})
        _park(ilan_server, "sw-alias")
        alias = _get(ilan_server, "/tasks/sw-alias")["task"]["alias"]
        assert alias is not None
        resp = _post(ilan_server, f"/tasks/{alias}/switch-backend")
        assert resp.get("ok") is True
        assert resp["name"] == "sw-alias"
        assert resp["engine"] == "codex"

    def test_unknown_task_404(self, ilan_server: IlanServer) -> None:
        resp = _post(ilan_server, "/tasks/does-not-exist/switch-backend")
        assert "error" in resp

    def test_rejects_terminal_task(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "sw-done", "prompt": "P"})
        _post(ilan_server, "/tasks/sw-done/done")
        resp = _post(ilan_server, "/tasks/sw-done/switch-backend")
        assert "error" in resp
        assert "DONE" in resp["error"]

    def test_list_reflects_engine_after_switch(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "sw-list", "prompt": "P"})
        _park(ilan_server, "sw-list")
        _post(ilan_server, "/tasks/sw-list/switch-backend")
        resp = _get(ilan_server, "/tasks")
        row = next(t for t in resp["tasks"] if t["name"] == "sw-list")
        assert row["engine"] == "codex"

    def test_rejects_working_task(self, ilan_server: IlanServer) -> None:
        """A WORKING task cannot be switched: the server warns and does
        nothing — the agent is not killed and the engine does not flip."""
        _post(ilan_server, "/tasks", {"name": "sw-working", "prompt": "P"})

        calls: list[str] = []
        ilan_server.runner.kill = lambda t: calls.append("kill")  # type: ignore[method-assign]

        resp = _post(ilan_server, "/tasks/sw-working/switch-backend")
        assert "error" in resp
        assert "WORKING" in resp["error"]
        assert calls == []

        task = _get(ilan_server, "/tasks/sw-working")["task"]
        assert task["status"] == "WORKING"
        assert task["engine"] == "claude"

    def test_rejects_sleeping_task(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "sw-sleeping", "prompt": "P"})
        with ilan_server.lock:
            task = ilan_server.store.get_task("sw-sleeping")
            task.sleep_seconds = 300
            task.set_status(TaskStatus.SLEEPING)
            ilan_server.store.put_task(task)

        resp = _post(ilan_server, "/tasks/sw-sleeping/switch-backend")
        assert "error" in resp
        assert "SLEEPING" in resp["error"]

        task = _get(ilan_server, "/tasks/sw-sleeping")["task"]
        assert task["status"] == "SLEEPING"
        assert task["engine"] == "claude"


# ── Clear Everything ────────────────────────────────────────────────────


class TestClearEverything:
    def test_clear_everything(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "clear-1", "prompt": "P"})
        _post(ilan_server, "/tasks", {"name": "clear-2", "prompt": "P"})
        resp = _post(ilan_server, "/clear-everything")
        assert resp.get("ok") is True

        resp = _get(ilan_server, "/tasks?all=true")
        assert resp["tasks"] == []


# ── 404 ─────────────────────────────────────────────────────────────────


class TestNotFound:
    def test_unknown_route(self, ilan_server: IlanServer) -> None:
        url = f"{ilan_server._test_url}/nonexistent"  # type: ignore[attr-defined]
        req = Request(url)
        try:
            with urlopen(req, timeout=5) as resp:
                data = json.loads(resp.read())
        except HTTPError as exc:
            data = json.loads(exc.read())
        assert "error" in data


# ── Restart ──────────────────────────────────────────────────────────────

class TestRestart:
    """The web app's restart hands off to the CLI's, in a detached child.

    The server cannot restart itself in-process — the new one needs the port
    this one holds — so the test is about the hand-off: what is spawned, how it
    is detached, and that this server is still up to report on it afterwards.
    The child is never really run here; it would stop the test server.
    """

    def _record_spawn(self, monkeypatch: pytest.MonkeyPatch) -> list[tuple]:
        calls: list[tuple] = []

        def fake_popen(argv, **kwargs):
            calls.append((argv, kwargs))
            return object()

        monkeypatch.setattr("ilan.server.subprocess.Popen", fake_popen)
        return calls

    def test_version_reports_the_pid(self, ilan_server: IlanServer) -> None:
        """A restarted server usually has the same version and commit, so the pid
        is the one field a client can use to tell the new process from the old."""
        assert _get(ilan_server, "/version")["pid"] == os.getpid()

    def test_restart_spawns_the_cli_restart_detached(
        self, ilan_server: IlanServer, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        calls = self._record_spawn(monkeypatch)
        resp = _post(ilan_server, "/restart")
        assert resp == {"ok": True, "pid": os.getpid()}

        assert len(calls) == 1, "expected exactly one child to be spawned"
        argv, kwargs = calls[0]
        assert argv == [sys.executable, "-c", "from ilan.cli import main; main()",
                        "server", "restart"], argv
        assert kwargs["start_new_session"] is True, "the child would die with this server"
        assert kwargs["stdin"] is subprocess.DEVNULL
        assert kwargs["stderr"] is subprocess.STDOUT

    def test_restart_does_not_stop_this_server_itself(
        self, ilan_server: IlanServer, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Stopping is the child's job, over HTTP, after the response is out.

        If the handler stopped the server itself, a child that failed to start
        would leave nothing running — and the response could race the
        shutdown. With the spawn stubbed out, the server must still be here.
        """
        self._record_spawn(monkeypatch)
        _post(ilan_server, "/restart")
        assert _get(ilan_server, "/health") == {"status": "ok"}

    def test_a_spawn_failure_is_reported_by_a_server_that_is_still_up(
        self, ilan_server: IlanServer, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        def broken_popen(argv, **kwargs):
            raise OSError("no such interpreter")

        monkeypatch.setattr("ilan.server.subprocess.Popen", broken_popen)
        resp = _post(ilan_server, "/restart")
        assert "error" in resp and "no such interpreter" in resp["error"]
        assert _get(ilan_server, "/health") == {"status": "ok"}


class TestGetTaskMaxTag:
    """The task page reads the same computed model and tag the list row carries.

    Derived in the handler rather than stored: ``to_dict()`` is also the
    on-disk format, and a value that depends on the current max models would
    go stale in a file the moment one of them was bumped.
    """

    def test_a_maxed_claude_task_is_tagged_fable(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "page-fable", "prompt": "P", "max": True})
        task = _get(ilan_server, "/tasks/page-fable")["task"]
        assert task["max_tag"] == "FABLE"
        assert task["model"] == FABLE_MODEL

    def test_a_maxed_codex_task_is_tagged_astra(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks",
              {"name": "page-astra", "prompt": "P", "agent": "codex", "max": True})
        task = _get(ilan_server, "/tasks/page-astra")["task"]
        assert task["max_tag"] == "ASTRA"
        assert task["model"] == ASTRA_MODEL

    def test_a_plain_task_carries_no_tag(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "page-plain", "prompt": "P"})
        assert _get(ilan_server, "/tasks/page-plain")["task"]["max_tag"] is None

    def test_only_the_choice_is_written_to_disk(self, ilan_server: IlanServer) -> None:
        _post(ilan_server, "/tasks", {"name": "page-stored", "prompt": "P", "max": True})
        with ilan_server.lock:
            stored = ilan_server.store.load_tasks()["page-stored"].to_dict()
        assert stored["maxed"] is True
        for derived in ("max_tag", "model"):
            assert derived not in stored, f"derived {derived!r} leaked into the stored task"

    def test_a_maxed_task_follows_a_bump_with_no_re_max(
        self, ilan_server: IlanServer, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Maxed before the next Fable ships, both views report that Fable
        once it does: neither the task nor its file names a model."""
        _post(ilan_server, "/tasks", {"name": "page-bump", "prompt": "P", "max": True})
        monkeypatch.setitem(MAX_MODELS, ENGINE_CLAUDE, MaxModel("claude-fable-6", "FABLE"))
        assert _get(ilan_server, "/tasks/page-bump")["task"]["model"] == "claude-fable-6"
        row = next(t for t in _get(ilan_server, "/tasks")["tasks"] if t["name"] == "page-bump")
        assert (row["model"], row["max_tag"]) == ("claude-fable-6", "FABLE")
