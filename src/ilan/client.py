"""Thin HTTP client that talks to the ilan background server.

Auto-starts the server on the first call if it isn't already running.
"""

from __future__ import annotations

import getpass
import json
import os
import subprocess
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from ilan import config as cfg
from ilan import get_git_commit
from ilan.server_state import read_server_info, read_server_owner

SERVER_URL_ENV = "ILAN_SERVER_URL"


class Client:
    """JSON-over-HTTP client for the ilan server.

    Resolution order for the server address:

    1. Explicit *base_url* or *port* passed to ``__init__``.
    2. The ``ILAN_SERVER_URL`` environment variable.
    3. Auto-discover (and auto-start) a local server via the PID file.
    """

    version_mismatch: str | None = None
    """Set after :meth:`ensure_server` if local/remote commits differ."""

    def __init__(self, *, port: int | None = None, base_url: str | None = None) -> None:
        if base_url:
            self._base_url: str | None = base_url.rstrip("/")
            self._remote = True
        elif port:
            self._base_url = f"http://127.0.0.1:{port}"
            self._remote = False
        else:
            env_url = os.environ.get(SERVER_URL_ENV)
            if env_url:
                self._base_url = env_url.rstrip("/")
                self._remote = True
            else:
                self._base_url = None
                self._remote = False

    @property
    def is_remote(self) -> bool:
        return self._remote

    @property
    def base_url(self) -> str | None:
        return self._base_url

    # ── server lifecycle ─────────────────────────────────────────

    def ensure_server(self) -> dict:
        """Return server info, starting a local server if necessary.

        For remote servers (``ILAN_SERVER_URL``), just verifies reachability.
        """
        if self._remote:
            try:
                self.health()
            except Exception as exc:
                raise RuntimeError(
                    f"Cannot reach remote ilan server at {self._base_url}: {exc}"
                ) from exc
            self._check_remote_version()
            return {"url": self._base_url}

        info = self._probe()
        if info:
            return info

        owner = read_server_owner()
        user = getpass.getuser()
        if owner is not None and user != owner:
            raise RuntimeError(
                f"No ilan server is running, and this workdir is pinned to "
                f"user {owner!r} (server.owner file); not auto-starting one "
                f"as {user!r}. Ask {owner!r} to start the server."
            )

        self._start_server()
        return self._wait_for_server()

    def _check_remote_version(self) -> None:
        """Warn if the local ilan commit differs from the remote server's."""
        local_commit = get_git_commit()
        if local_commit is None:
            return
        try:
            resp = self.version()
            server_commit = resp.get("commit")
        except Exception:
            return
        if server_commit is None:
            return
        if local_commit != server_commit:
            self.version_mismatch = (
                f"local={local_commit}, server={server_commit}"
            )

    def _probe(self) -> dict | None:
        info = read_server_info()
        if info is None:
            return None
        try:
            req = Request(f"http://127.0.0.1:{info['port']}/health")
            urlopen(req, timeout=2)
            return info
        except (URLError, OSError):
            return None

    def _start_server(self) -> None:
        workdir = cfg.get_workdir()
        workdir.mkdir(parents=True, exist_ok=True)
        log_path = workdir / "server.log"
        with open(log_path, "a") as log_f:
            subprocess.Popen(
                [sys.executable, "-m", "ilan.server"],
                stdin=subprocess.DEVNULL,
                stdout=log_f,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )

    def _wait_for_server(self, timeout: float = 10) -> dict:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            info = self._probe()
            if info:
                return info
            time.sleep(0.15)
        raise RuntimeError("Timed out waiting for ilan server to start")

    # ── HTTP helpers ─────────────────────────────────────────────

    def _url(self, path: str) -> str:
        if self._base_url is None:
            info = self.ensure_server()
            self._base_url = f"http://127.0.0.1:{info['port']}"
        return f"{self._base_url}{path}"

    def _request(self, method: str, path: str, body: dict | None = None, *, timeout: float = 120) -> dict:
        url = self._url(path)
        data = json.dumps(body).encode() if body else None
        req = Request(url, data=data, method=method)
        if data:
            req.add_header("Content-Type", "application/json")
        try:
            with urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read())
        except HTTPError as exc:
            return json.loads(exc.read())
        except URLError as exc:
            raise ConnectionError(f"Cannot reach ilan server: {exc}") from exc

    def get(self, path: str, *, timeout: float = 120) -> dict:
        return self._request("GET", path, timeout=timeout)

    def post(self, path: str, body: dict | None = None, *, timeout: float = 120) -> dict:
        return self._request("POST", path, body, timeout=timeout)

    def delete(self, path: str) -> dict:
        return self._request("DELETE", path)

    # ── high-level API ───────────────────────────────────────────

    def health(self) -> dict:                    return self.get("/health")
    def version(self) -> dict:                   return self.get("/version")
    def get_config(self) -> dict:                return self.get("/config")
    def set_config(self, key: str, value) -> dict:
        return self.post("/config/set", {"key": key, "value": value})

    def get_canned_messages(self) -> dict:
        """The messages ``tap`` and ``cancel`` send, as this server has them."""
        return self.get("/canned-messages")

    def set_tap_message(self, message: str) -> dict:
        """Customize the server's tap message. An empty one restores the default."""
        return self.post("/tap-message", {"message": message})

    def get_agent_file(self, engine: str) -> dict:
        return self.get(f"/agent-file/{engine}")
    def set_agent_file(self, engine: str, content: str, base_sha256: str) -> dict:
        return self.post(f"/agent-file/{engine}",
                         {"content": content, "base_sha256": base_sha256})

    def list_tasks(self, show_all: bool = False) -> dict:
        path = "/tasks?all=true" if show_all else "/tasks"
        return self.get(path)

    def add_task(
        self, name: str | None, prompt: str, agent: str | None = None,
        max_model: bool = False, level: str | None = None,
    ) -> dict:
        """Create a task. A *name* of ``None`` lets the server mint a burnable one."""
        body: dict = {"prompt": prompt}
        if name is not None:
            body["name"] = name
        if agent is not None:
            body["agent"] = agent
        if max_model:
            body["max"] = True
        if level is not None:
            body["level"] = level
        return self.post("/tasks", body)

    def get_task(self, name: str) -> dict:       return self.get(f"/tasks/{name}")
    def delete_task(self, name: str) -> dict:     return self.delete(f"/tasks/{name}")
    def mark_done(self, name: str) -> dict:      return self.post(f"/tasks/{name}/done")
    def mark_discard(self, name: str) -> dict:   return self.post(f"/tasks/{name}/discard")
    def undone(self, name: str) -> dict:         return self.post(f"/tasks/{name}/undone")
    def undiscard(self, name: str) -> dict:      return self.post(f"/tasks/{name}/undiscard")
    def mark_unread(self, name: str) -> dict:    return self.post(f"/tasks/{name}/unread")
    def todo_task(self, name: str) -> dict:      return self.post(f"/tasks/{name}/todo")
    def pin_task(self, name: str) -> dict:       return self.post(f"/tasks/{name}/pin")
    def unpin_task(self, name: str) -> dict:     return self.post(f"/tasks/{name}/unpin")
    def kill_task(self, name: str) -> dict:      return self.post(f"/tasks/{name}/kill")
    def get_logs(self, name: str, *, mark_read: bool = True) -> dict:
        path = f"/tasks/{name}/logs"
        if not mark_read:
            path += "?mark_read=false"
        return self.get(path)
    def get_log_path(self, name: str) -> dict:   return self.get(f"/tasks/{name}/log-path")
    def get_tail(self, name: str) -> dict:       return self.get(f"/tasks/{name}/tail")
    def get_path(self, name: str) -> dict:       return self.get(f"/tasks/{name}/path")
    def get_last_model(self, name: str) -> dict: return self.get(f"/tasks/{name}/last-model")
    def get_history_url(self, name: str) -> dict: return self.get(f"/tasks/{name}/history-url")
    def add_bookmark(self, name: str) -> dict:   return self.post(f"/tasks/{name}/bookmarks")
    def get_bookmarks(self, name: str) -> dict:  return self.get(f"/tasks/{name}/bookmarks")

    def list_bookmarks(self, num: int | None = None) -> dict:
        """Bookmarks across every task, newest first; *num* caps how many."""
        return self.get("/bookmarks" if num is None else f"/bookmarks?n={num}")

    def get_bookmark(self, ref: str) -> dict:     return self.get(f"/bookmarks/{ref}")
    def remove_bookmark(self, ref: str) -> dict:  return self.delete(f"/bookmarks/{ref}")

    def rename_task(self, old_name: str, new_name: str) -> dict:
        return self.post(f"/tasks/{old_name}/rename", {"new_name": new_name})

    def set_alias(self, name: str, new_alias: str) -> dict:
        return self.post(f"/tasks/{name}/alias", {"alias": new_alias})

    def set_notes(self, name: str, notes: str, *, append: bool = False) -> dict:
        """Replace a task's note, or append to it. An empty *notes* clears it."""
        body: dict = {"notes": notes}
        if append:
            body["append"] = True
        return self.post(f"/tasks/{name}/notes", body)

    def branch_task(
        self, old_name: str, new_name: str | None, message: str,
        *, level: str | None = None,
        engine: str | None = None,
    ) -> dict:
        """Branch a task. A *new_name* of ``None`` lets the server mint a burnable one."""
        body: dict = {"message": message}
        if new_name is not None:
            body["new_name"] = new_name
        if level is not None:
            body["level"] = level
        if engine is not None:
            body["engine"] = engine
        return self.post(f"/tasks/{old_name}/branch", body)

    def btw_task(self, name: str, message: str) -> dict:
        """Create a side-question branch with a unique name derived from its parent."""
        return self.post(f"/tasks/{name}/btw", {"message": message})

    def max_task(self, name: str) -> dict:        return self.post(f"/tasks/{name}/max")
    def unmax_task(self, name: str) -> dict:      return self.post(f"/tasks/{name}/unmax")
    def set_level(self, name: str, level: str) -> dict:
        return self.post(f"/tasks/{name}/level", {"level": level})

    def switch_backend(self, name: str, engine: str) -> dict:
        return self.post(f"/tasks/{name}/switch-backend", {"engine": engine})

    def reply(
        self, name: str, message: str, every_seconds: int | None = None,
        override_reply_every: bool = False, level: str | None = None,
    ) -> dict:
        body: dict = {"message": message}
        if every_seconds is not None:
            body["every_seconds"] = every_seconds
        if level is not None:
            body["level"] = level
        if override_reply_every:
            body["override_reply_every"] = True
        return self.post(f"/tasks/{name}/reply", body)

    def set_reply_every_message(self, name: str, message: str) -> dict:
        """Replace the message a task's ``reply -t`` cycle re-sends.

        The cadence and the next firing time are left as they are, and
        nothing is sent now. Refused by the server if the task is not looping.
        """
        return self.post(f"/tasks/{name}/reply-every", {"message": message})

    def go_reply_every(self, name: str) -> dict:
        """Re-send the looping message now, keeping the current interval."""
        return self.post(f"/tasks/{name}/reply-every", {"go": True})

    def retime_reply_every(self, name: str, every_seconds: int) -> dict:
        """Change the cadence of a task's ``reply -t`` cycle and re-send its message now.

        The next re-send is *every_seconds* from now. Refused by the server if
        the task is not looping.
        """
        return self.post(
            f"/tasks/{name}/reply-every", {"every_seconds": every_seconds}
        )

    def sleep_task(
        self, name: str, seconds: int, override_reply_every: bool = False,
        description: str | None = None,
    ) -> dict:
        body: dict = {"seconds": seconds}
        if description is not None:
            body["description"] = description
        if override_reply_every:
            body["override_reply_every"] = True
        return self.post(f"/tasks/{name}/sleep", body)

    def clear_everything(self) -> dict:          return self.post("/clear-everything")
    def stop_server(self) -> dict:               return self.post("/stop")
