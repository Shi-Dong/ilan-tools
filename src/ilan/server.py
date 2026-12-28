"""Background HTTP server that spawns agents and reaps them when they exit.

Started automatically on the first ``ilan`` command and stopped via
``ilan server stop``.  Binds to an ephemeral port on 127.0.0.1 and writes
the PID + port to ``<workdir>/server.pid``.
"""

from __future__ import annotations

import getpass
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

from ilan import __version__, config as cfg, get_git_commit, web
from ilan.gist import GistSyncer, find_entry_comment_url, github_token, last_comment_url
from ilan.oneliner import Summarizer
from ilan.push import PushNotifier
from ilan.models import (
    AGENT_FILES,
    ALIAS_POOL,
    BTW_REASONING,
    CANCEL_MESSAGE,
    CANCEL_WINDOW_SECONDS,
    DEFAULT_ENGINE,
    DEFAULT_REASONING,
    MAX_BOOKMARKS,
    MAX_NOTES_LENGTH,
    MIN_BOOKMARK_PREFIX,
    REASONING_LEVELS,
    REPLY_EVERY_MIN_SECONDS,
    TAP_MESSAGE,
    VALID_ENGINES,
    Bookmark,
    Task,
    TaskStatus,
    bookmarks_matching,
    generate_task_hash,
    is_burnable_name,
    join_notes,
    max_tag,
    new_bookmark_hash,
    other_engine,
    parse_task_number,
    truncate_notes,
    unique_prefixes,
    validate_task_name,
)
from ilan.runner import Runner
from ilan.server_state import pid_file_path, read_server_owner
from ilan.store import Store
from ilan.tmux import kill_tmux_sessions_by_prefix

POLL_INTERVAL = 3  # seconds
DEFAULT_PORT = 4526


# ── URL routing table ────────────────────────────────────────────────

ROUTES: list[tuple[str, str, str]] = [
    ("GET",    r"^/version$",                  "handle_version"),
    ("GET",    r"^/health$",                   "handle_health"),
    # Web app. ``/`` redirects so typing the bare host in a browser lands on
    # the UI; the ``/app/?$`` route must precede the asset route so ``/app/``
    # resolves to index.html instead of being read as an empty filename.
    ("GET",    r"^/$",                         "handle_app_redirect"),
    ("GET",    r"^/app/?$",                    "handle_app_index"),
    ("GET",    r"^/app/(.+)$",                 "handle_app_asset"),
    ("GET",    r"^/canned-messages$",          "handle_canned_messages"),
    ("GET",    r"^/push$",                     "handle_push_status"),
    ("POST",   r"^/push/subscribe$",           "handle_push_subscribe"),
    ("POST",   r"^/push/unsubscribe$",         "handle_push_unsubscribe"),
    ("GET",    r"^/config$",                   "handle_get_config"),
    ("POST",   r"^/config/set$",               "handle_set_config"),
    ("GET",    r"^/agent-file/([^/]+)$",       "handle_get_agent_file"),
    ("POST",   r"^/agent-file/([^/]+)$",       "handle_set_agent_file"),
    ("GET",    r"^/tasks$",                    "handle_list_tasks"),
    ("POST",   r"^/tasks$",                    "handle_add_task"),
    ("GET",    r"^/tasks/([^/]+)$",            "handle_get_task"),
    ("DELETE", r"^/tasks/([^/]+)$",            "handle_delete_task"),
    ("POST",   r"^/tasks/([^/]+)/done$",       "handle_task_done"),
    ("POST",   r"^/tasks/([^/]+)/discard$",    "handle_task_discard"),
    ("POST",   r"^/tasks/([^/]+)/undone$",     "handle_task_undone"),
    ("POST",   r"^/tasks/([^/]+)/undiscard$",  "handle_task_undiscard"),
    ("POST",   r"^/tasks/([^/]+)/unread$",     "handle_task_unread"),
    ("POST",   r"^/tasks/([^/]+)/todo$",       "handle_task_todo"),
    ("POST",   r"^/tasks/([^/]+)/pin$",        "handle_task_pin"),
    ("POST",   r"^/tasks/([^/]+)/unpin$",      "handle_task_unpin"),
    ("POST",   r"^/tasks/([^/]+)/reply$",      "handle_task_reply"),
    ("POST",   r"^/tasks/([^/]+)/reply-every$", "handle_task_set_reply_every"),
    ("POST",   r"^/tasks/([^/]+)/sleep$",      "handle_task_sleep"),
    ("POST",   r"^/tasks/([^/]+)/kill$",       "handle_task_kill"),
    ("POST",   r"^/tasks/([^/]+)/rename$",     "handle_task_rename"),
    ("POST",   r"^/tasks/([^/]+)/alias$",      "handle_task_set_alias"),
    ("POST",   r"^/tasks/([^/]+)/notes$",      "handle_task_set_notes"),
    ("POST",   r"^/tasks/([^/]+)/branch$",     "handle_task_branch"),
    ("POST",   r"^/tasks/([^/]+)/btw$",        "handle_task_btw"),
    ("POST",   r"^/tasks/([^/]+)/max$",        "handle_task_max"),
    ("POST",   r"^/tasks/([^/]+)/unmax$",      "handle_task_unmax"),
    ("POST",   r"^/tasks/([^/]+)/level$",      "handle_task_set_level"),
    ("POST",   r"^/tasks/([^/]+)/switch-backend$", "handle_task_switch_backend"),
    ("GET",    r"^/tasks/([^/]+)/logs$",       "handle_task_logs"),
    ("GET",    r"^/tasks/([^/]+)/log-path$",   "handle_task_log_path"),
    ("GET",    r"^/tasks/([^/]+)/tail$",       "handle_task_tail"),
    ("GET",    r"^/tasks/([^/]+)/path$",       "handle_task_path"),
    ("GET",    r"^/tasks/([^/]+)/last-model$", "handle_task_last_model"),
    ("GET",    r"^/tasks/([^/]+)/history-url$", "handle_task_history_url"),
    ("POST",   r"^/tasks/([^/]+)/bookmarks$",  "handle_task_add_bookmark"),
    ("GET",    r"^/tasks/([^/]+)/bookmarks$",  "handle_task_bookmarks"),
    ("GET",    r"^/bookmarks$",                "handle_list_bookmarks"),
    ("GET",    r"^/bookmarks/([^/]+)$",        "handle_get_bookmark"),
    ("DELETE", r"^/bookmarks/([^/]+)$",        "handle_delete_bookmark"),
    ("POST",   r"^/clear-everything$",         "handle_clear_everything"),
    ("POST",   r"^/stop$",                     "handle_stop"),
    ("POST",   r"^/restart$",                  "handle_restart"),
]


# ── HTTP server subclass ─────────────────────────────────────────────

class _HTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    # socketserver defaults this to 5, which is tiny: a burst of short-lived
    # client connections (e.g. a misbehaving poller) overflows the kernel
    # accept queue, after which new SYNs — including from localhost — are
    # dropped and time out, making a healthy server look completely down.
    request_queue_size = 128

    def __init__(self, addr, handler_cls, ilan: IlanServer):
        super().__init__(addr, handler_cls)
        self.ilan = ilan


# ── Core server ──────────────────────────────────────────────────────

class IlanServer:
    def __init__(self) -> None:
        self.store = Store(cfg.get_workdir())
        self.runner = Runner(self.store)
        self.lock = threading.Lock()
        self._stop_event = threading.Event()
        self._httpd: _HTTPServer | None = None
        # Mirror every conversation to a secret GitHub Gist off the hot path.
        # Wiring the syncer to ``store.on_append`` means any message appended
        # anywhere (server handlers or runner reap) is enqueued automatically.
        self.gist = GistSyncer(self.store, self.lock)
        self.store.on_append = self.gist.enqueue
        # Tells subscribed phones when a task finishes. Fed by the reaper
        # loop below; sends on its own thread, like the Gist syncer.
        self.push = PushNotifier()
        # Writes the one-line summary of each finished turn. Also fed by the
        # reaper loop and also on its own thread: the summary is a model call
        # of several seconds, which must not run under the lock the reaper
        # holds, or every listing, tail and reply waits for it.
        self.summarizer = Summarizer(self.store, self.lock)
        self._backfill_task_numbers()

    def _backfill_task_numbers(self) -> None:
        """Number tasks that were already closed before numbering existed.

        Oldest first, so an existing task list ends up with the numbers it
        would have had if they had been minted all along.
        """
        tasks = self.store.load_tasks()
        pending = sorted(
            (t for t in tasks.values() if t.status.is_terminal and t.number is None),
            key=lambda t: t.created_at,
        )
        if not pending:
            return
        start = self.store.next_task_number()
        for offset, task in enumerate(pending):
            task.number = start + offset
        self.store.save_tasks(tasks)

    # ── lifecycle ────────────────────────────────────────────────

    def run(
        self,
        host: str = "0.0.0.0",
        port: int = DEFAULT_PORT,
        poll_interval: float = 0.5,
    ) -> None:
        # ``shutdown()`` blocks until the serve loop's next ``select()`` tick,
        # so *poll_interval* bounds shutdown latency. Tests pass a small value
        # to keep per-test server teardown cheap.
        handler_cls = _make_handler()
        self._httpd = _HTTPServer((host, port), handler_cls, self)
        actual_port = self._httpd.server_address[1]

        pf = pid_file_path()
        pf.parent.mkdir(parents=True, exist_ok=True)
        with open(pf, "w") as f:
            json.dump({"pid": os.getpid(), "port": actual_port}, f)

        signal.signal(signal.SIGTERM, lambda *_: self.shutdown())
        signal.signal(signal.SIGINT, lambda *_: self.shutdown())

        recovered = self.runner.recover()
        if recovered:
            print(f"Recovered {len(recovered)} task(s): {', '.join(recovered)}")
        # Covers the finishes just recovered, and any whose summary was
        # still being written when the last server stopped.
        self.summarizer.enqueue_missing()

        reaper = threading.Thread(target=self._reaper_loop, daemon=True)
        reaper.start()

        self.gist.start()
        self.push.start()
        self.summarizer.start()

        try:
            self._httpd.serve_forever(poll_interval=poll_interval)
        finally:
            pf.unlink(missing_ok=True)

    def shutdown(self) -> None:
        self._stop_event.set()
        self.gist.stop()
        self.push.stop()
        self.summarizer.stop()
        if self._httpd:
            threading.Thread(target=self._httpd.shutdown, daemon=True).start()

    # The exact command a person would type. It runs the CLI's own restart —
    # stop this server over HTTP, wait for the port, start a fresh one and
    # wait for it — so there is one restart sequence, not a second copy of it
    # here. Invoked through -c because ilan.cli has no __main__ guard.
    RESTART_ARGV: tuple[str, ...] = (
        sys.executable, "-c", "from ilan.cli import main; main()", "server", "restart",
    )

    def restart(self) -> None:
        """Hand the restart to a detached child and return.

        The server cannot restart itself in-process: the new server needs the
        port this one is holding, and nothing that this process spawns can
        outlive it unless it is detached. So a child in its own session runs
        ``ilan server restart`` against us. Its ``/stop`` arrives after the
        HTTP response that triggered this has already been written, which is
        why the handler responds first — and why a failure to *spawn* the
        child (the only failure this method can see) is raised back to the
        handler while this server is still up to report it.

        Running agents are untouched: shutdown never signals them, their
        output goes to files rather than pipes, and the new server recovers
        them from disk.
        """
        workdir = cfg.get_workdir()
        workdir.mkdir(parents=True, exist_ok=True)
        with open(workdir / "server.log", "a") as log_f:
            subprocess.Popen(
                list(self.RESTART_ARGV),
                stdin=subprocess.DEVNULL,
                stdout=log_f,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )

    # ── reaper ───────────────────────────────────────────────────

    def _reaper_loop(self) -> None:
        while not self._stop_event.is_set():
            with self.lock:
                reaped = self.runner.reap_finished()
                self._fire_due_replies()
            # Outside the lock: enqueueing never blocks, but the rule is that
            # nothing on the way to a summary or a phone runs while the
            # server is held. The summarizer writes the summary on its own
            # thread and only then notifies, so the note carries it. Only
            # live finishes notify — a task recovered at startup after
            # finishing while the server was down is reaped by recover(), not
            # here, so a restart cannot replay a night of finishes.
            for task in reaped or []:
                self.summarizer.enqueue(task, then=self.push.notify_finished)
            self._stop_event.wait(POLL_INTERVAL)

    def deliver_cycle_message(self, task: Task, message: str) -> None:
        """Send a ``reply -t`` cycle's *message* to *task*. Caller must hold the lock.

        Behaves like a human reply — a running agent is interrupted and
        resumed with the message, any other live task is restarted with it —
        except that the cycle is left running. The timer uses this for every
        firing, and ``reply -t DURATION`` with no message uses it to re-send
        the cycle's message the moment the cadence changes.
        """
        if task.status.is_running:
            self.runner.reply_to_working(task, message)
            return
        # NEEDS_ATTENTION / AGENT_FINISHED / ERROR
        task.cached_replies.append(message)
        task.needs_review = False
        self.store.append_log(task.name, "user", message)
        self.store.put_task(task)
        self.runner.start(task)

    def _fire_due_replies(self) -> None:
        """Deliver due ``reply -t`` messages. Caller must hold the lock.

        A due cycle is rescheduled ``reply_every_seconds`` later and its
        message handed to ``deliver_cycle_message``; the cycle itself
        goes on.
        """
        now = datetime.now(timezone.utc)
        for task in self.store.load_tasks().values():
            if not task.reply_every_seconds or not task.reply_every_next_at:
                continue
            if task.status.is_terminal:
                # ``set_status`` already clears the cycle on done/discard;
                # this guards tasks persisted before that rule existed.
                task.clear_reply_every()
                self.store.put_task(task)
                continue
            try:
                next_at = datetime.fromisoformat(task.reply_every_next_at)
            except ValueError:
                task.clear_reply_every()
                self.store.put_task(task)
                continue
            if now < next_at:
                continue
            message = task.reply_every_message or ""
            # Reschedule before delivering so a crash mid-send cannot
            # re-fire the same tick on recovery.
            task.reply_every_next_at = (
                now + timedelta(seconds=task.reply_every_seconds)
            ).isoformat()
            self.deliver_cycle_message(task, message)


# ── bookmarks ────────────────────────────────────────────────────────

# What a bookmark hash, or a prefix of one, may be made of.
_HEX_DIGITS = frozenset("0123456789abcdef")


def _bookmark_hashes(tasks: dict[str, Task]) -> list[str]:
    """Every bookmark's hash, across all tasks: the set prefixes are unique in."""
    return [b.hash for task in tasks.values() for b in task.bookmarks]


def _bookmark_row(task: Task, bookmark: Bookmark, prefixes: dict[str, str]) -> dict:
    """A bookmark as the routes return it: with its task, and its unique prefix.

    The task's engine rides along so a client can tint the name the way the
    listings do.
    """
    return {
        "task": task.name,
        "engine": task.engine,
        **bookmark.to_dict(),
        "prefix": prefixes.get(bookmark.hash, bookmark.hash),
    }


# ── Request handler (built via closure to capture IlanServer) ────────

def _make_handler() -> type[BaseHTTPRequestHandler]:

    class Handler(BaseHTTPRequestHandler):
        server: _HTTPServer

        # ── plumbing ─────────────────────────────────────────────

        def _json(self, data: dict, status: int = 200) -> None:
            body = json.dumps(data).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _body(self) -> dict:
            length = int(self.headers.get("Content-Length", 0))
            return json.loads(self.rfile.read(length)) if length else {}

        def _dispatch(self, method: str) -> None:
            path = self.path.split("?")[0]
            for route_method, pattern, handler_name in ROUTES:
                if route_method != method:
                    continue
                m = re.match(pattern, path)
                if m:
                    try:
                        getattr(self, handler_name)(*m.groups())
                    except Exception as exc:
                        self._json({"error": str(exc)}, 500)
                    return
            self._json({"error": "Not found"}, 404)

        def do_GET(self):     self._dispatch("GET")
        def do_POST(self):    self._dispatch("POST")
        def do_DELETE(self):  self._dispatch("DELETE")
        def log_message(self, fmt, *args):  pass  # quiet

        # ── shortcuts ────────────────────────────────────────────

        @property
        def _ilan(self) -> IlanServer:
            return self.server.ilan

        def _get_task_or_404(self, name: str) -> Task | None:
            task = self._ilan.store.get_task_by_name_or_alias(name)
            if task is None:
                self._json({"error": self._not_found_error(name)}, 404)
            return task

        def _get_task_by_ref_or_404(self, ref: str) -> Task | None:
            """Like ``_get_task_or_404`` but also accepts a task number.

            Used by ``undone``, ``undiscard`` and ``reply``. Each caller
            still enforces its own allowed task statuses.
            """
            task = self._ilan.store.get_task_by_name_alias_or_number(ref)
            if task is None:
                self._json({"error": f"Task {ref} not found"}, 404)
            return task

        def _not_found_error(self, name: str) -> str:
            """404 message for *name*, calling out a number used out of place."""
            number = parse_task_number(name)
            if number is not None and (
                numbered := self._ilan.store.get_task_by_number(number)
            ) is not None:
                return (
                    f"Task number {number} is {numbered.name}; numbers only work "
                    f"with undone/undiscard or reply. Use the task name."
                )
            return f"Task {name} not found"

        def _reply_every_confirmation(self, task: Task, body: dict) -> dict | None:
            """Challenge to return when a human message would end a ``reply -t``
            cycle the client hasn't confirmed ending (no ``override_reply_every``
            in *body*). ``None`` means proceed."""
            if not task.reply_every_seconds or body.get("override_reply_every"):
                return None
            return {
                "confirm_reply_every": True,
                "name": task.name,
                "reply_every_seconds": task.reply_every_seconds,
            }

        # ── route handlers ───────────────────────────────────────

        def handle_health(self):
            self._json({"status": "ok"})

        # ── web app ──────────────────────────────────────────────

        def _asset(self, relative: str) -> None:
            data = web.read_asset(relative)
            if data is None:
                self._json({"error": "Not found"}, 404)
                return
            self.send_response(200)
            self.send_header("Content-Type", web.content_type(relative))
            self.send_header("Content-Length", str(len(data)))
            # The assets ship with the server, so an upgrade can change them
            # under a browser that already cached them. Revalidating on every
            # load is cheap over a LAN and avoids a stale app after an update.
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(data)

        def handle_app_redirect(self):
            self.send_response(302)
            self.send_header("Location", "/app/")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def handle_app_index(self):
            self._asset(web.INDEX_FILE)

        def handle_app_asset(self, relative: str):
            self._asset(relative)

        def handle_canned_messages(self):
            """Messages behind ``tap`` and ``cancel``, for the CLI's ``tap`` and
            the web app's equivalents of those two commands."""
            self._json({"tap": cfg.tap_message(), "cancel": CANCEL_MESSAGE})

        # ── push notifications ───────────────────────────────────

        def handle_push_status(self):
            """What a phone needs to subscribe, and how many already have.

            The public key is created on first request, so a server that has
            never been asked carries no key file at all.
            """
            self._json({
                "public_key": self._ilan.push.public_key(),
                "subscriptions": self._ilan.push.subscription_count(),
            })

        def handle_push_subscribe(self):
            """Register the subscription the browser produced. Idempotent."""
            count = self._ilan.push.subscribe(self._body())
            if count is None:
                self._json({"error": "a push subscription needs an https endpoint "
                                     "and p256dh and auth keys"}, 400)
                return
            self._json({"ok": True, "subscriptions": count})

        def handle_push_unsubscribe(self):
            body = self._body()
            removed = self._ilan.push.unsubscribe(body.get("endpoint"))
            self._json({"ok": True, "removed": removed,
                        "subscriptions": self._ilan.push.subscription_count()})

        def handle_version(self):
            # The pid is what lets a client tell a restarted server from the
            # one it asked to restart: version and commit are usually the same
            # on both sides of a restart, and a live answer alone would be
            # ambiguous while the old process is still shutting down.
            self._json({"version": __version__, "commit": get_git_commit(), "pid": os.getpid()})

        def handle_get_config(self):
            self._json({"config": cfg.load()})

        def _agent_file(self, engine: str) -> tuple[str, Path] | None:
            """Resolve *engine*'s instruction file, or answer the error and return None.

            ``default`` means the server's ``default-backend``. Returns the
            file's name in the workdir and the file it really is: it may be a
            symlink to somewhere else, and writing to the target keeps the
            link intact instead of replacing it with a plain file.
            """
            if engine == "default":
                engine = str(cfg.load().get("default-backend", DEFAULT_ENGINE))
            if engine not in AGENT_FILES:
                self._json({"error": f"Unknown backend {engine!r}. "
                                     f"Choose from: {', '.join(AGENT_FILES)}"}, 400)
                return None
            path = cfg.get_workdir() / AGENT_FILES[engine]
            if not path.is_file():
                self._json({"error": f"{path} does not exist on the server."}, 404)
                return None
            return path, path.resolve()

        def handle_get_agent_file(self, engine: str):
            found = self._agent_file(engine)
            if found is None:
                return
            link, path = found
            # Bytes, not read_text: universal newlines would turn CRLF into LF
            # and the round trip would rewrite lines the user never touched.
            data = path.read_bytes()
            self._json({
                "name": link.name,
                "file": str(link),
                "symlink": link.is_symlink(),
                "path": str(path),
                "content": data.decode(),
                "sha256": hashlib.sha256(data).hexdigest(),
            })

        def handle_set_agent_file(self, engine: str):
            """Overwrite the file, unless it changed since the client read it.

            ``base_sha256`` is the hash of the content the client started
            from; a mismatch means someone else wrote the file meanwhile, and
            the write is refused rather than silently undoing their edit.
            """
            body = self._body()
            found = self._agent_file(engine)
            if found is None:
                return
            _, path = found
            if body.get("base_sha256") != hashlib.sha256(path.read_bytes()).hexdigest():
                self._json({"error": f"{path} changed on the server since it "
                                     "was opened; not overwriting it."}, 409)
                return
            data = str(body["content"]).encode()
            path.write_bytes(data)
            self._json({"ok": True, "path": str(path),
                        "sha256": hashlib.sha256(data).hexdigest()})

        def handle_set_config(self):
            body = self._body()
            key, value = body["key"], body["value"]
            if key not in cfg.VALID_KEYS:
                self._json({"error": f"Unknown config key: {key}"}, 400)
                return
            if key in cfg.CLIENT_SIDE_KEYS:
                self._json(
                    {"error": f"'{key}' is a client-side config; set it on the machine "
                              f"running the CLI, not the server."},
                    400,
                )
                return
            if key == "gemini-project" and (
                not isinstance(value, str) or not re.fullmatch(r"[a-z][a-z0-9-]{4,28}[a-z0-9]", value)
            ):
                self._json({"error": "Expected a Google Cloud project ID."}, 400)
                return
            if key == "default-backend" and value not in VALID_ENGINES:
                self._json(
                    {"error": f"Invalid value {value!r} for default-backend. "
                              f"Choose from: {', '.join(VALID_ENGINES)}"},
                    400,
                )
                return
            if key in cfg.MODEL_KEYS and not cfg.is_valid_model_id(key, str(value)):
                self._json(
                    {"error": f"Invalid model id {value!r} for {key}. Use the "
                              f"exact model id the backend CLI accepts (e.g. "
                              f"{cfg.MODEL_ID_EXAMPLES[key]}); aliases like "
                              f"'opus' are rejected."},
                    400,
                )
                return
            if key == "api-key-mode-gemini" and cfg.parse_bool(value):
                self._json(
                    {"error": "Gemini backend does not support API key mode; "
                              "api-key-mode-gemini must be false."},
                    400,
                )
                return
            if key == "tap-message":
                if not isinstance(value, str):
                    self._json({"error": "The tap message must be text."}, 400)
                    return
                value = value.strip()
                # The reply route refuses anything shorter, so saving it would
                # break every tap.
                if 0 < len(value) < 3:
                    self._json(
                        {"error": "The tap message must be at least 3 characters "
                                  "after trimming whitespace."},
                        400,
                    )
                    return
                if value == TAP_MESSAGE:
                    value = ""
            conf = cfg.load()
            if key in cfg.INT_KEYS:
                conf[key] = int(value)
            elif key in cfg.BOOL_KEYS:
                conf[key] = cfg.parse_bool(value)
            else:
                conf[key] = value
            cfg.save(conf)
            self._json({"ok": True, "key": key, "value": conf[key]})

        # ── tasks ────────────────────────────────────────────────

        def handle_list_tasks(self):
            qs = self.path.split("?", 1)[1] if "?" in self.path else ""
            show_all = "all=true" in qs
            with self._ilan.lock:
                tasks = self._ilan.store.load_tasks()

            rows = []
            # Pinned tasks float to the top; within each group, least recently
            # activated first. Activation rather than creation is what puts a
            # task you have just revived with ``undone`` / ``undiscard`` at the
            # bottom, beside the work you are actually holding, instead of back
            # at the spot it occupied before it was closed.
            for t in sorted(tasks.values(), key=lambda t: (not t.pinned, t.activated_at)):
                # A pin overrides the default filter, so a pinned DONE /
                # DISCARDED task stays visible without `-a`; unpinning it is
                # what makes it drop out of the listing again.
                if not show_all and t.status.is_terminal and not t.pinned:
                    continue
                rows.append({
                    "name": t.name,
                    "status": t.status.value,
                    "created_at": t.created_at,
                    "status_changed_at": t.status_changed_at,
                    "alias": t.alias,
                    "former_names": t.former_names,
                    "number": t.number,
                    "needs_review": t.needs_review,
                    "pinned": t.pinned,
                    "cost_usd": t.cost_usd,
                    "sleep_seconds": t.sleep_seconds,
                    "reply_every_seconds": t.reply_every_seconds,
                    "parent_name": t.parent_name,
                    "deleted_ancestors": t.deleted_ancestors,
                    "notes": t.notes,
                    "summary_one_liner": t.summary_one_liner,
                    "todo": t.todo,
                    "maxed": t.maxed,
                    "reasoning": t.reasoning,
                    # The model the next spawn will be told to run instead of
                    # the configured default, resolved now rather than stored,
                    # so it is always the current max model or null.
                    "model": t.model_override,
                    "gist_url": t.gist_url,
                    "engine": t.engine,
                    # The tag ("FABLE", "ASTRA") or null, computed here rather
                    # than in the web app or the CLI: the answer depends on
                    # each backend's max model, and a copy of that anywhere
                    # else would drift the first time one of them moved.
                    "max_tag": max_tag(t.engine, t.maxed),
                })
            self._json({"tasks": rows})

        def handle_add_task(self):
            body = self._body()
            prompt = body["prompt"]
            # An absent name asks for a generated burnable one. A name that is
            # present is validated as usual, so an empty ``-n ""`` is still an
            # error rather than a silent request for a random name.
            name = body.get("name")
            if name is not None:
                name = name.strip()
                err = validate_task_name(name)
                if err:
                    self._json({"error": err}, 400)
                    return
            engine = body.get("agent") or cfg.load().get("default-backend", DEFAULT_ENGINE)
            if engine not in VALID_ENGINES:
                self._json(
                    {"error": f"Unknown agent {engine!r}. Choose from: {', '.join(VALID_ENGINES)}"},
                    400,
                )
                return
            want_max = bool(body.get("max"))
            level = body.get("level")
            if level is not None:
                if not isinstance(level, str) or level.strip().lower() not in REASONING_LEVELS:
                    self._json({"error": "Invalid reasoning level. Use low, medium or max."}, 400)
                    return
                level = level.strip().lower()
            with self._ilan.lock:
                # Minted under the lock so two concurrent unnamed adds can't be
                # handed the same name.
                if name is None:
                    name = self._ilan.store.next_available_burnable_name()
                elif (existing := self._ilan.store.get_task(name)) is not None:
                    self._json(
                        {"error": f"Task {name} already exists (status: {existing.status.value})"},
                        409,
                    )
                    return
                now = datetime.now(timezone.utc).isoformat()
                alias = self._ilan.store.next_available_alias()
                task = Task(
                    name=name,
                    prompt=prompt,
                    created_at=now,
                    status_changed_at=now,
                    alias=alias,
                    task_hash=generate_task_hash(),
                    engine=engine,
                    maxed=want_max,
                    reasoning=level or DEFAULT_REASONING,
                )
                self._ilan.store.put_task(task)
                # Log the opening prompt before spawning so the unified log
                # always opens with the task statement.
                self._ilan.store.append_log(task.name, "user", prompt)
                self._ilan.runner.start(task)
            self._json({
                "ok": True, "name": task.name, "model": task.model_override,
                "reasoning": task.reasoning,
            })

        def handle_get_task(self, name: str):
            with self._ilan.lock:
                task = self._get_task_or_404(name)
            if task:
                # The model and tag are computed here, as on the list row,
                # rather than in to_dict(): that dict is also the on-disk
                # format, and a derived value does not belong in it. Same
                # predicate as `ls`, so the page and the list cannot disagree
                # about which tag to show.
                self._json({"task": {
                    **task.to_dict(),
                    "model": task.model_override,
                    "max_tag": max_tag(task.engine, task.maxed),
                }})

        def handle_delete_task(self, name: str):
            with self._ilan.lock:
                task = self._get_task_or_404(name)
                if task is None:
                    return
                task_hash = task.task_hash
                if task.status.is_running:
                    self._ilan.runner.kill(task)
                self._ilan.store.delete_task(task.name)
            if task_hash:
                kill_tmux_sessions_by_prefix(task_hash)
            self._json({"ok": True, "name": task.name})

        def _assign_number(self, task: Task) -> None:
            """Mint *task*'s number the first time it closes, then leave it be.

            Keeping the number across a revive is the point: ``undone 12``
            has to still mean the same task after it is closed a second time.
            """
            if task.number is None:
                task.number = self._ilan.store.next_task_number()

        def _burn_task(self, task: Task) -> bool:
            """Delete *task* outright when its name marks it burnable.

            Closing a throwaway task means being finished with it, so ``done``
            and ``discard`` remove it and its data instead of leaving a
            ``DONE``/``DISCARDED`` row nobody will ever revive. Returns whether
            the task was burned, so the caller can skip the normal close.

            Must be called with the server lock held; the caller kills the
            task's tmux sessions afterwards, off the lock, exactly as it does
            for a normal close.
            """
            if not is_burnable_name(task.name):
                return False
            if task.status.is_running:
                self._ilan.runner.kill(task)
            self._ilan.store.delete_task(task.name)
            return True

        def handle_task_done(self, name: str):
            with self._ilan.lock:
                task = self._get_task_or_404(name)
                if task is None:
                    return
                burned = self._burn_task(task)
                if not burned:
                    if task.status.is_running:
                        self._ilan.runner.kill(task)
                    task.pinned = False
                    task.set_status(TaskStatus.DONE)
                    task.alias = None
                    task.needs_review = False
                    self._assign_number(task)
                    self._ilan.store.put_task(task)
            if task.task_hash:
                kill_tmux_sessions_by_prefix(task.task_hash)
            self._json({"ok": True, "name": task.name, "removed": burned})

        def handle_task_discard(self, name: str):
            with self._ilan.lock:
                task = self._get_task_or_404(name)
                if task is None:
                    return
                burned = self._burn_task(task)
                if not burned:
                    if task.status.is_running:
                        self._ilan.runner.kill(task)
                    task.set_status(TaskStatus.DISCARDED)
                    # Keep the alias: a DISCARDED task is a recycle-bin entry
                    # that ``undiscard`` can bring back, so it stays reachable
                    # by its short alias (not just its full name).
                    task.needs_review = False
                    self._assign_number(task)
                    self._ilan.store.put_task(task)
            if task.task_hash:
                kill_tmux_sessions_by_prefix(task.task_hash)
            self._json({"ok": True, "name": task.name, "removed": burned})

        def handle_task_undone(self, name: str):
            with self._ilan.lock:
                task = self._get_task_by_ref_or_404(name)
                if task is None:
                    return
                if task.status != TaskStatus.DONE:
                    self._json({"error": f"Task is {task.status.value}, not DONE"}, 409)
                    return
                task.set_status(TaskStatus.NEEDS_ATTENTION)
                task.activated_at = self._ilan.store.next_activation_ts()
                task.alias = self._ilan.store.next_available_alias()
                self._ilan.store.put_task(task)
            self._json({"ok": True, "name": task.name})

        def handle_task_undiscard(self, name: str):
            with self._ilan.lock:
                task = self._get_task_by_ref_or_404(name)
                if task is None:
                    return
                if task.status != TaskStatus.DISCARDED:
                    self._json({"error": f"Task is {task.status.value}, not DISCARDED"}, 409)
                    return
                task.set_status(TaskStatus.NEEDS_ATTENTION)
                task.activated_at = self._ilan.store.next_activation_ts()
                # The task kept its alias through discard; only mint a new one
                # if it somehow has none (e.g. the pool was exhausted at add).
                if task.alias is None:
                    task.alias = self._ilan.store.next_available_alias()
                self._ilan.store.put_task(task)
            self._json({"ok": True, "name": task.name})

        def handle_task_unread(self, name: str):
            with self._ilan.lock:
                task = self._get_task_or_404(name)
                if task is None:
                    return
                if not task.needs_review:
                    task.needs_review = True
                    self._ilan.store.put_task(task)
            self._json({"ok": True, "name": task.name})

        def _set_pinned(self, name: str, pinned: bool):
            with self._ilan.lock:
                task = self._get_task_or_404(name)
                if task is None:
                    return
                if task.pinned != pinned:
                    task.pinned = pinned
                    self._ilan.store.put_task(task)
            self._json({"ok": True, "name": task.name, "pinned": pinned})

        def handle_task_todo(self, name: str) -> None:
            with self._ilan.lock:
                task = self._get_task_or_404(name)
                if task is None:
                    return
                task.todo = not task.todo
                self._ilan.store.put_task(task)
                result = {"ok": True, "name": task.name, "todo": task.todo}
            self._json(result)

        def handle_task_pin(self, name: str):
            self._set_pinned(name, True)

        def handle_task_unpin(self, name: str):
            self._set_pinned(name, False)

        def _cancel_window_error(self, task: Task) -> str | None:
            """Why a cancel of TASK's last user message is refused, or ``None``."""
            last_user = next(
                (e for e in reversed(self._ilan.store.read_logs(task.name))
                 if e.role == "user"),
                None,
            )
            if last_user is None or not last_user.timestamp:
                return f"Task {task.name} has no user message to cancel."
            sent_at = datetime.fromisoformat(last_user.timestamp)
            elapsed = (datetime.now(timezone.utc) - sent_at).total_seconds()
            if elapsed <= CANCEL_WINDOW_SECONDS:
                return None
            return (
                f"Cannot cancel: your last message to {task.name} was sent "
                f"{int(elapsed)}s ago. A message can only be cancelled within "
                f"{CANCEL_WINDOW_SECONDS}s of sending it."
            )

        def handle_task_reply(self, name: str):
            body = self._body()
            message = body.get("message")
            if not isinstance(message, str) or len(message.strip()) < 3:
                self._json(
                    {"error": "Reply must be at least 3 characters after trimming whitespace."},
                    400,
                )
                return
            every_seconds = body.get("every_seconds")
            # ``reply --level``: the task's reasoning level from this reply's
            # own answer on. Checked before anything else changes, so a bad
            # value refuses the reply instead of posting it at the old level.
            level = body.get("level")
            if level is not None:
                level = str(level).strip().lower()
                if level not in REASONING_LEVELS:
                    self._json(
                        {"error": f"Invalid reasoning level {body.get('level')!r}. "
                                  f"Choose from: {', '.join(REASONING_LEVELS)}"},
                        400,
                    )
                    return
            if every_seconds is not None and (
                not isinstance(every_seconds, int)
                or every_seconds < REPLY_EVERY_MIN_SECONDS
            ):
                self._json(
                    {
                        "error": "every_seconds must be an integer >= "
                        f"{REPLY_EVERY_MIN_SECONDS} (20 minutes)"
                    },
                    400,
                )
                return
            with self._ilan.lock:
                task = self._get_task_by_ref_or_404(name)
                if task is None:
                    return
                if task.status.is_terminal:
                    self._json({"error": f"Task is {task.status.value}. Cannot reply."}, 409)
                    return
                if confirm := self._reply_every_confirmation(task, body):
                    self._json(confirm, 409)
                    return
                if message == CANCEL_MESSAGE and (
                    error := self._cancel_window_error(task)
                ):
                    self._json({"error": error}, 409)
                    return

                store = self._ilan.store
                runner = self._ilan.runner

                # Set only now that nothing can refuse the reply (a declined
                # reply -t confirmation changes nothing), and before the agent
                # is resumed below, so the spawn that answers this message is
                # already told the new level — and every one after it.
                if level is not None:
                    task.reasoning = level

                # A plain reply overrides any in-flight sleep: the agent is
                # no longer sleeping on behalf of an earlier ``ilan sleep``,
                # so drop ``sleep_seconds`` in every branch below to make
                # the SLEEPING progress bar disappear.
                task.sleep_seconds = None
                # A human reply likewise ends the current ``reply -t`` cycle;
                # a reply carrying ``every_seconds`` starts a fresh one.
                task.clear_reply_every()
                if every_seconds:
                    task.reply_every_seconds = every_seconds
                    task.reply_every_message = message
                    task.reply_every_next_at = (
                        datetime.now(timezone.utc) + timedelta(seconds=every_seconds)
                    ).isoformat()

                if task.status.is_running:
                    runner.reply_to_working(task, message)
                    self._json({
                        "ok": True,
                        "message": "Interrupted agent and resumed with reply.",
                        "reasoning": task.reasoning,
                        "effort": task.effort,
                    })
                    return

                # NEEDS_ATTENTION / AGENT_FINISHED / ERROR
                task.cached_replies.append(message)
                task.needs_review = False
                store.append_log(task.name, "user", message)
                store.put_task(task)
                runner.start(task)
            self._json({
                "ok": True,
                "name": task.name,
                "message": f"Reply sent to {task.name}. Agent resumed.",
                "reasoning": task.reasoning,
                "effort": task.effort,
            })

        def handle_task_set_reply_every(self, name: str):
            """Change a task's ``reply -t`` cycle in place: its message or its cadence.

            With ``message``, only the message changes. The cycle keeps its
            cadence and the time of its next firing, and nothing is sent
            now: the new text goes out when the timer next fires, and every
            time after that. Nothing is logged either, because the agent has
            not been told anything yet; the log gets the new text when it is
            delivered.

            With ``every_seconds``, the cadence changes and the cycle's
            message is delivered at once, as if the timer had just fired,
            with the next re-send ``every_seconds`` later. That is what
            ``reply -t DURATION`` with no message does. The two are separate
            edits and are not accepted together. With ``go: true``, deliver
            the saved message now and reset the timer using the current
            interval. The interval is read under the lock, so a concurrent
            cadence change cannot be overwritten by a stale client value.

            A task with no cycle is refused for all three operations.
            Starting a cycle is ``reply -t MESSAGE``'s job: it needs
            both a message and a cadence.
            """
            body = self._body()
            go = body.get("go", False)
            if "go" in body and go is not True:
                self._json({"error": "go must be true"}, 400)
                return
            if go and ("message" in body or "every_seconds" in body):
                self._json(
                    {"error": "go cannot be combined with message or every_seconds"},
                    400,
                )
                return
            message = str(body.get("message") or "").strip()
            if "message" in body and (
                not isinstance(body["message"], str) or len(message) < 3
            ):
                self._json(
                    {"error": "Reply must be at least 3 characters after trimming whitespace."},
                    400,
                )
                return
            every_seconds = body.get("every_seconds")
            if every_seconds is not None and message:
                self._json(
                    {"error": "give either message or every_seconds, not both"}, 400
                )
                return
            if every_seconds is None and not message and not go:
                self._json({"error": "message or every_seconds is required"}, 400)
                return
            if every_seconds is not None and (
                not isinstance(every_seconds, int)
                or every_seconds < REPLY_EVERY_MIN_SECONDS
            ):
                self._json(
                    {
                        "error": "every_seconds must be an integer >= "
                        f"{REPLY_EVERY_MIN_SECONDS} (20 minutes)"
                    },
                    400,
                )
                return
            with self._ilan.lock:
                task = self._get_task_or_404(name)
                if task is None:
                    return
                if not task.reply_every_seconds:
                    self._json(
                        {
                            "error": f"Task {task.name} is not looping: there is "
                            "no reply -t cycle to change."
                        },
                        409,
                    )
                    return
                if every_seconds is None and not go:
                    task.reply_every_message = message
                    self._ilan.store.put_task(task)
                    self._json({
                        "ok": True,
                        "name": task.name,
                        "reply_every_message": task.reply_every_message,
                        "reply_every_seconds": task.reply_every_seconds,
                        "reply_every_next_at": task.reply_every_next_at,
                    })
                    return
                previous = task.reply_every_seconds
                if go:
                    every_seconds = previous
                was_running = task.status.is_running
                task.reply_every_seconds = every_seconds
                # Reschedule before delivering, as the timer does, so a crash
                # mid-send cannot fire the same message twice on recovery.
                task.reply_every_next_at = (
                    datetime.now(timezone.utc) + timedelta(seconds=every_seconds)
                ).isoformat()
                self._ilan.deliver_cycle_message(task, task.reply_every_message or "")
            if was_running:
                outcome = f"Interrupted {task.name} and resumed it with the looping prompt."
            else:
                outcome = f"Sent the looping prompt to {task.name}. Agent resumed."
            self._json({
                "ok": True,
                "name": task.name,
                "message": outcome,
                "reply_every_seconds": task.reply_every_seconds,
                "previous_every_seconds": previous,
                "reply_every_next_at": task.reply_every_next_at,
            })

        def handle_task_sleep(self, name: str):
            body = self._body()
            description = body.get("description")
            if description is not None and not isinstance(description, str):
                self._json({"error": "description must be a string"}, 400)
                return
            try:
                seconds = int(body["seconds"])
            except (KeyError, TypeError, ValueError):
                self._json({"error": "seconds (positive integer) is required"}, 400)
                return
            if seconds <= 0:
                self._json({"error": "seconds must be positive"}, 400)
                return
            allowed = (TaskStatus.NEEDS_ATTENTION, TaskStatus.AGENT_FINISHED)
            with self._ilan.lock:
                task = self._get_task_or_404(name)
                if task is None:
                    return
                if task.status not in allowed:
                    allowed_names = ", ".join(s.value for s in allowed)
                    self._json(
                        {"error": f"Task is {task.status.value}. Sleep only works on tasks in: {allowed_names}."},
                        409,
                    )
                    return
                if confirm := self._reply_every_confirmation(task, body):
                    self._json(confirm, 409)
                    return
                message = f"Sleep {seconds} seconds and give me a quick report after the sleep finishes."
                if description:
                    message = (
                        f"Sleep {seconds} seconds. After the sleep finishes, "
                        "follow the instructions below, then give me a quick report. "
                        "Do not start these instructions before waking up.\n\n"
                        f"{description}"
                    )
                task.cached_replies.append(message)
                task.needs_review = False
                task.sleep_seconds = seconds
                # A sleep is a human reply too, so it ends any ``reply -t`` cycle.
                task.clear_reply_every()
                self._ilan.store.append_log(task.name, "user", message)
                self._ilan.store.put_task(task)
                self._ilan.runner.start(task)
            self._json({
                "ok": True,
                "name": task.name,
                "seconds": seconds,
                "message": f"Told {task.name} to sleep {seconds}s.",
            })

        def handle_task_kill(self, name: str):
            with self._ilan.lock:
                task = self._get_task_or_404(name)
                if task is None:
                    return
                if not task.status.is_running:
                    self._json(
                        {"error": f"Task is {task.status.value}, not running"},
                        409,
                    )
                    return
                self._ilan.runner.kill(task)
                task.set_status(TaskStatus.ERROR)
                # ERROR is not terminal, so clear the ``reply -t`` cycle
                # explicitly: a kill must not be undone by the timer.
                task.clear_reply_every()
                self._ilan.store.put_task(task)
            if task.task_hash:
                kill_tmux_sessions_by_prefix(task.task_hash)
            self._json({"ok": True, "name": task.name})

        def handle_task_rename(self, name: str):
            body = self._body()
            new_name = body.get("new_name", "").strip()
            if not new_name:
                self._json({"error": "new_name is required"}, 400)
                return
            if len(new_name) < 3:
                self._json({"error": "Task name must be at least 3 characters"}, 400)
                return
            with self._ilan.lock:
                task = self._get_task_or_404(name)
                if task is None:
                    return
                if self._ilan.store.get_task(new_name) is not None:
                    self._json({"error": f"Task {new_name} already exists"}, 409)
                    return
                old_task_name = task.name
                task = self._ilan.store.rename_task(task.name, new_name)
            # Refresh the task's Gist title off the hot path so it tracks the
            # new name (no-op when mirroring is disabled or no Gist exists yet).
            self._ilan.gist.enqueue(task.name)
            self._json({"ok": True, "old_name": old_task_name, "new_name": task.name})

        def handle_task_set_alias(self, name: str):
            body = self._body()
            new_alias = (body.get("alias") or "").strip().lower()
            with self._ilan.lock:
                task = self._get_task_or_404(name)
                if task is None:
                    return
                # A terminal task's alias is frozen: DONE tasks drop theirs,
                # and a DISCARDED task keeps its alias so it can be undiscarded
                # by it. Either way, reassigning it here is not allowed —
                # restore the task first.
                if task.status.is_terminal:
                    self._json(
                        {"error": (
                            f"Task {task.name} is {task.status.value}; its alias "
                            "can't be changed. Restore it first."
                        )},
                        409,
                    )
                    return
                if new_alias and new_alias == task.alias:
                    self._json({"ok": True, "name": task.name, "alias": task.alias})
                    return
                if new_alias not in ALIAS_POOL:
                    self._json(
                        {"error": (
                            f"Invalid alias {new_alias!r}. An alias must be exactly "
                            "two letters drawn from 'asdfghjkl'."
                        )},
                        400,
                    )
                    return
                tasks = self._ilan.store.load_tasks()
                for other in tasks.values():
                    if other.name != task.name and other.alias == new_alias:
                        self._json(
                            {"error": (
                                f"Alias {new_alias!r} is already in use by task "
                                f"{other.name}."
                            )},
                            409,
                        )
                        return
                task.alias = new_alias
                self._ilan.store.put_task(task)
            self._json({"ok": True, "name": task.name, "alias": task.alias})

        def handle_task_set_notes(self, name: str):
            """Replace a task's note, or with ``append`` add to it.

            Unlike the alias there is no pool to police and no uniqueness to
            enforce, so any text is accepted: anything past
            ``MAX_NOTES_LENGTH`` is cut to fit rather than refused, and the
            response says so via ``truncated`` so a client can tell the user
            it was trimmed. The length is measured *after* stripping, so
            surrounding whitespace never costs part of the budget, and on an
            append it is the combined note that has to fit. A terminal task
            can be annotated too: writing down what a closed task was about is
            exactly the case this command exists for.

            Appending happens here rather than in the client so it is one
            atomic read-modify-write under the lock: two clients appending at
            once both land, instead of the second overwriting the first with a
            note built from a stale read.
            """
            body = self._body()
            note = str(body.get("notes") or "").strip()
            appending = bool(body.get("append"))
            with self._ilan.lock:
                task = self._get_task_or_404(name)
                if task is None:
                    return
                if appending:
                    note = join_notes(task.notes, note)
                truncated = len(note) > MAX_NOTES_LENGTH
                task.notes = truncate_notes(note) or None
                self._ilan.store.put_task(task)
            self._json({
                "ok": True,
                "name": task.name,
                "notes": task.notes,
                "truncated": truncated,
            })

        def handle_task_btw(self, name: str) -> None:
            self.handle_task_branch(name, side_question=True)

        def handle_task_branch(self, name: str, *, side_question: bool = False) -> None:
            body = self._body()
            if side_question and (
                not isinstance(body, dict) or set(body) - {"message"}
            ):
                self._json({"error": "BTW accepts only a message; its name is automatic."}, 400)
                return
            # As on ``POST /tasks``, an absent name asks for a generated burnable
            # one; a name that is present is validated, so an empty ``-n ""``
            # stays an error rather than a silent request for a random name.
            new_name = body.get("new_name")
            engine = body.get("engine")
            if engine is not None and engine not in VALID_ENGINES:
                self._json({"error": "Invalid backend. Use claude, codex or gemini."}, 400)
                return
            level = body.get("level")
            if level is not None:
                if not isinstance(level, str) or level.strip().lower() not in REASONING_LEVELS:
                    self._json({"error": "Invalid reasoning level. Use low, medium or max."}, 400)
                    return
                level = level.strip().lower()
            if new_name is not None:
                new_name = new_name.strip()
                err = validate_task_name(new_name)
                if err:
                    self._json({"error": err}, 400)
                    return
            message = body.get("message")
            if not message or (
                side_question and (not isinstance(message, str) or not message.strip())
            ):
                self._json(
                    {"error": (
                        "Branching requires a first assignment for the child "
                        "task. To continue the parent's work in "
                        "place, reply to the parent instead."
                    )},
                    400,
                )
                return
            with self._ilan.lock:
                parent = self._get_task_or_404(name)
                if parent is None:
                    return
                if new_name is not None and self._ilan.store.get_task(new_name) is not None:
                    self._json({"error": f"Task {new_name} already exists"}, 409)
                    return
                if not parent.session_id:
                    self._json(
                        {"error": (
                            f"Task {parent.name} has no Claude Code session yet. "
                            "Branching requires an established session to inherit."
                        )},
                        409,
                    )
                    return
                if self._ilan.runner.find_session_log(parent.session_id, parent.engine) is None:
                    self._json(
                        {"error": (
                            f"Session log for task {parent.name} not found on disk. "
                            "The session may have been lost; cannot branch."
                        )},
                        409,
                    )
                    return
                alias = self._ilan.store.next_available_alias()
                if alias is None:
                    self._json(
                        {"error": "Alias pool exhausted. Free up an alias before branching."},
                        409,
                    )
                    return
                # Minted last, once the branch is known to be viable, so a
                # refused request draws no name; still under the lock, so two
                # concurrent unnamed branches can't be handed the same one.
                if side_question:
                    new_name = self._ilan.store.next_available_btw_name(parent.name)
                elif new_name is None:
                    new_name = self._ilan.store.next_available_burnable_name()
                now = datetime.now(timezone.utc).isoformat()
                # A branch keeps its parent's reasoning level; a side question
                # starts at the cheapest one. Set before the child's first
                # spawn below, so even its first answer runs at that level.
                child = self._ilan.store.branch_task(
                    parent,
                    new_name,
                    alias=alias,
                    task_hash=generate_task_hash(),
                    now=now,
                    reasoning=BTW_REASONING if side_question else level,
                    engine=engine,
                )
                child.cached_replies.append(message)
                # Every branch carries the child's first assignment, so every
                # child is told up front that the inherited conversation is
                # context to draw on, not work to finish.
                child.awaiting_branch_notice = True
                self._ilan.store.append_log(child.name, "user", message)
                self._ilan.store.put_task(child)
                self._ilan.runner.start(child)
            self._json({
                "ok": True,
                "name": child.name,
                "parent_name": parent.name,
                "reasoning": child.reasoning,
                "engine": child.engine,
            })

        def handle_task_max(self, name: str):
            with self._ilan.lock:
                task = self._get_task_or_404(name)
                if task is None:
                    return
                # Record the choice, not a model: every spawn resolves it to
                # the max model of whichever backend the task is on by then.
                task.maxed = True
                self._ilan.store.put_task(task)
            self._json({"ok": True, "name": task.name, "model": task.model_override})

        def handle_task_unmax(self, name: str):
            with self._ilan.lock:
                task = self._get_task_or_404(name)
                if task is None:
                    return
                task.maxed = False
                self._ilan.store.put_task(task)
            self._json({"ok": True, "name": task.name, "model": task.model_override})

        def handle_task_set_level(self, name: str):
            level = str(self._body().get("level", "")).strip().lower()
            if level not in REASONING_LEVELS:
                self._json(
                    {"error": f"Invalid reasoning level {level!r}. "
                              f"Choose from: {', '.join(REASONING_LEVELS)}"},
                    400,
                )
                return
            with self._ilan.lock:
                task = self._get_task_or_404(name)
                if task is None:
                    return
                # Stored as the level, not a flag value: the next spawn
                # translates it for whichever backend the task is on then.
                task.reasoning = level
                self._ilan.store.put_task(task)
            self._json({"ok": True, "name": task.name, "reasoning": task.reasoning,
                        "effort": task.effort})

        def handle_task_switch_backend(self, name: str):
            with self._ilan.lock:
                task = self._get_task_or_404(name)
                if task is None:
                    return
                if task.status.is_terminal:
                    self._json(
                        {"error": (
                            f"Task {task.name} is {task.status.value}; "
                            "cannot switch its backend."
                        )},
                        409,
                    )
                    return
                # A running task is mid-flight: killing it to flip the backend
                # would either discard the in-flight turn or misattribute its
                # output. Refuse and let the user wait or kill explicitly.
                if task.status.is_running:
                    self._json(
                        {"error": (
                            f"Task {task.name} is {task.status.value}; cannot switch its "
                            "backend while the agent is running. Wait for it "
                            "to finish (or kill it) and try again."
                        )},
                        409,
                    )
                    return
                from_engine = task.engine
                # Older clients send an empty POST for the original two-way toggle.
                body = self._body()
                target = body.get("engine", other_engine(from_engine))
                if target not in VALID_ENGINES:
                    self._json({"error": "Invalid backend"}, 400)
                    return
                self._ilan.runner.switch_engine(task, target)
            self._json({
                "ok": True,
                "name": task.name,
                "from_engine": from_engine,
                "engine": task.engine,
            })

        def handle_task_logs(self, name: str):
            query = parse_qs(self.path.split("?", 1)[1] if "?" in self.path else "")
            mark_read = query.get("mark_read", ["true"])[-1].lower() not in {"false", "0"}
            with self._ilan.lock:
                task = self._get_task_or_404(name)
                if task is None:
                    return
                if mark_read and task.needs_review:
                    task.needs_review = False
                    self._ilan.store.put_task(task)
                entries = self._ilan.store.read_logs(task.name)
            self._json({
                "name": task.name,
                "alias": task.alias,
                "last_assistant_model": task.last_assistant_model,
                "last_assistant_effort": task.last_assistant_effort,
                "last_assistant_budget": task.last_assistant_budget,
                "last_assistant_cost_usd": task.last_assistant_cost_usd,
                "logs": [e.to_dict() for e in entries],
            })

        def handle_task_log_path(self, name: str):
            with self._ilan.lock:
                task = self._get_task_or_404(name)
                if task is None:
                    return
                path = self._ilan.store.log_path(task.name)
            self._json({"path": str(path)})

        def handle_task_tail(self, name: str):
            qs = self.path.split("?", 1)[1] if "?" in self.path else ""
            n: int | None = None
            for part in qs.split("&"):
                if part.startswith("n="):
                    try:
                        n = int(part[2:])
                    except ValueError:
                        self._json({"error": "n must be an integer"}, 400)
                        return
                    if n <= 0:
                        self._json({"error": "n must be positive"}, 400)
                        return

            with self._ilan.lock:
                task = self._get_task_or_404(name)
                if task is None:
                    return
                if task.needs_review:
                    task.needs_review = False
                    self._ilan.store.put_task(task)
                entries = self._ilan.store.read_logs(task.name)

            meta = {
                "name": task.name,
                "alias": task.alias,
                "last_assistant_model": task.last_assistant_model,
                "last_assistant_effort": task.last_assistant_effort,
                "last_assistant_budget": task.last_assistant_budget,
                "last_assistant_cost_usd": task.last_assistant_cost_usd,
            }

            if not entries:
                self._json({**meta, "entries": [], "warning": "No logs yet."})
                return

            if n is not None:
                assistant_indexes = [
                    i for i, entry in enumerate(entries)
                    if entry.role == "assistant"
                ]
                if len(assistant_indexes) <= n:
                    selected = entries
                else:
                    start = assistant_indexes[-n - 1] + 1
                    selected = entries[start:]
                self._json({**meta, "entries": [e.to_dict() for e in selected]})
                return

            last_asst = None
            for i in range(len(entries) - 1, -1, -1):
                if entries[i].role == "assistant":
                    last_asst = i
                    break
            if last_asst is None:
                self._json({**meta, "entries": [], "warning": "No assistant messages yet."})
                return

            # Also include the most recent user message before the last
            # assistant, so the user has the prompt that elicited the reply
            # in view (and can tell the conversation apart at a glance).
            start = last_asst
            for j in range(last_asst - 1, -1, -1):
                if entries[j].role == "user":
                    start = j
                    break

            self._json({**meta, "entries": [e.to_dict() for e in entries[start:]]})

        def handle_task_path(self, name: str):
            with self._ilan.lock:
                task = self._get_task_or_404(name)
            if task is None:
                return
            if not task.session_log_path and task.session_id and (
                log_path := self._ilan.runner.find_session_log(task.session_id, task.engine)
            ):
                task.session_log_path = str(log_path)
                with self._ilan.lock:
                    self._ilan.store.put_task(task)
            if not task.session_log_path:
                self._json({"error": f"No session log path for task {task.name}"}, 404)
                return
            self._json({"path": task.session_log_path})

        def handle_task_last_model(self, name: str):
            with self._ilan.lock:
                task = self._get_task_or_404(name)
            if task is None:
                return
            # Fast path: return the model (and effort/budget) cached at reap time.
            if task.last_assistant_model:
                self._json({
                    "name": task.name,
                    "model": task.last_assistant_model,
                    "effort": task.last_assistant_effort,
                    "budget": task.last_assistant_budget,
                    "cost_usd": task.last_assistant_cost_usd,
                })
                return
            # Fallback for tasks last reaped before the cache existed: resolve
            # from the session log once, then backfill so future lookups are free.
            if not task.session_log_path and task.session_id and (
                log_path := self._ilan.runner.find_session_log(task.session_id, task.engine)
            ):
                task.session_log_path = str(log_path)
                with self._ilan.lock:
                    self._ilan.store.put_task(task)
            if not task.session_log_path:
                self._json({"error": f"No session log path for task {task.name}"}, 404)
                return
            log_file = Path(task.session_log_path)
            if not log_file.exists():
                self._json({"error": f"Session log file missing: {log_file}"}, 404)
                return
            model = self._ilan.runner._backend_for(task.engine).last_assistant_model(log_file)
            if model is None:
                self._json(
                    {"error": f"No assistant message found in session log for task {task.name}"},
                    404,
                )
                return
            task.last_assistant_model = model
            with self._ilan.lock:
                self._ilan.store.put_task(task)
            # The session log carries none of the effort, the paying account or
            # the cost, so this fallback path resolves the model alone; the rest
            # stay whatever was cached.
            self._json({
                "name": task.name,
                "model": model,
                "effort": task.last_assistant_effort,
                "budget": task.last_assistant_budget,
                "cost_usd": task.last_assistant_cost_usd,
            })

        def handle_task_history_url(self, name: str):
            with self._ilan.lock:
                task = self._get_task_or_404(name)
                if task is None:
                    return
                gist_id, gist_url = task.gist_id, task.gist_url
                if gist_id and gist_url and task.needs_review:
                    task.needs_review = False
                    self._ilan.store.put_task(task)
            if not gist_id or not gist_url:
                self._json({"url": None})
                return
            if not (token := github_token()):
                self._json({"url": gist_url})
                return
            try:
                url = last_comment_url(token, gist_id, gist_url)
            except Exception:
                # Network/auth hiccups fall back to the plain Gist page.
                url = gist_url
            self._json({"url": url})

        def handle_task_add_bookmark(self, name: str) -> None:
            """Bookmark the task's latest reply (``ilan bookmark``).

            The bookmark is a permalink to the reply's comment on the Gist
            that mirrors the conversation, so it needs Gist mirroring. The
            task's one-line summary goes with it, or nothing if it has none.
            Any task can be bookmarked, closed ones included, except a branch
            that has not replied since it was branched: the replies in its
            log so far are its parent's.

            The comment is looked up on GitHub off the lock, as ``history-url``
            does. Nothing is saved unless that lookup finds the comment and it
            checks out against the reply: a bookmark pointing at the wrong
            message is worse than an error.
            """
            if not (token := github_token()):
                self._json(
                    {"error": (
                        "Bookmarks need Gist mirroring, which is off: no "
                        "github-token is set. Turn it on with "
                        "`ilan config set github-token <token>`."
                    )},
                    409,
                )
                return
            with self._ilan.lock:
                task = self._get_task_or_404(name)
                if task is None:
                    return
                entries = self._ilan.store.read_logs(task.name)
                index = next(
                    (i for i in range(len(entries) - 1, -1, -1)
                     if entries[i].role == "assistant"),
                    None,
                )
                if index is None:
                    self._json({"error": f"Task {task.name} has no reply to bookmark yet."}, 409)
                    return
                # The first ``gist_branch_point`` entries were copied from the
                # parent when the task was branched: a reply among them is the
                # parent's, not this task's.
                if index < task.gist_branch_point:
                    self._json(
                        {"error": (
                            f"Task {task.name} has no reply of its own yet: it "
                            "has not answered since it was branched."
                        )},
                        409,
                    )
                    return
                task_name = task.name
                reply = entries[index]
                # Read in the same breath as the reply, so the summary and
                # the link describe the same reply even if a new one lands
                # before the bookmark is saved.
                summary = (task.summary_one_liner or "").strip()
                gist_id, gist_url = task.gist_id, task.gist_url
                # How many of the task's mirrored entries follow the reply:
                # negative while the reply itself is not mirrored yet.
                later = task.gist_synced_count - 1 - index
            if not (gist_id and gist_url and later >= 0):
                # Usually the syncer is seconds behind; a task whose Gist does
                # not exist yet is back-filled whole, which takes longer.
                # Either way, nudge it and let the user retry.
                self._ilan.gist.enqueue(task_name)
                self._json(
                    {"error": (
                        f"The latest reply of {task_name} is not on its Gist "
                        "yet. Mirroring runs in the background; try again in "
                        "a moment."
                    )},
                    409,
                )
                return
            try:
                url = find_entry_comment_url(token, gist_id, gist_url, reply, later)
            except Exception as exc:
                self._json(
                    {"error": f"Could not look up the reply's Gist comment on GitHub: {exc}"},
                    502,
                )
                return
            if url is None:
                self._json(
                    {"error": (
                        f"Could not find the comment for the latest reply of "
                        f"{task_name} on its Gist, so nothing was saved."
                    )},
                    502,
                )
                return
            with self._ilan.lock:
                tasks = self._ilan.store.load_tasks()
                task = tasks.get(task_name)
                if task is None:
                    self._json(
                        {"error": (
                            f"Task {task_name} was renamed or removed while it "
                            "was being bookmarked; try again."
                        )},
                        409,
                    )
                    return
                # The same reply bookmarked again is the same bookmark, so
                # it keeps its hash: a prefix already typed still names it.
                same = next((b for b in task.bookmarks if b.url == url), None)
                bookmark = Bookmark(
                    created_at=datetime.now(timezone.utc).isoformat(),
                    url=url,
                    summary=summary,
                    hash=same.hash if same else new_bookmark_hash(_bookmark_hashes(tasks)),
                )
                replaced, evicted = task.add_bookmark(bookmark)
                self._ilan.store.put_task(task)
                prefixes = unique_prefixes(_bookmark_hashes(tasks))
            self._json({
                "ok": True,
                "name": task.name,
                "bookmark": _bookmark_row(task, bookmark, prefixes),
                "replaced": replaced,
                "evicted": [b.to_dict() for b in evicted],
                "count": len(task.bookmarks),
                "limit": MAX_BOOKMARKS,
            })

        def handle_task_bookmarks(self, name: str) -> None:
            """A task's bookmarks, newest first. Closed tasks answer too.

            Each prefix is unique among the bookmarks of every task, since
            that is what ``bookmark-open`` and ``bookmark-rm`` resolve it in.
            """
            with self._ilan.lock:
                task = self._get_task_or_404(name)
                if task is None:
                    return
                prefixes = unique_prefixes(_bookmark_hashes(self._ilan.store.load_tasks()))
            bookmarks = sorted(task.bookmarks, key=lambda b: b.created_at, reverse=True)
            self._json({
                "name": task.name,
                "bookmarks": [_bookmark_row(task, b, prefixes) for b in bookmarks],
            })

        def handle_list_bookmarks(self) -> None:
            """Bookmarks across every task, newest first; ``?n=`` caps the count."""
            query = parse_qs(self.path.split("?", 1)[1] if "?" in self.path else "")
            n: int | None = None
            if "n" in query:
                try:
                    n = int(query["n"][-1])
                except ValueError:
                    self._json({"error": "n must be an integer"}, 400)
                    return
                if n <= 0:
                    self._json({"error": "n must be positive"}, 400)
                    return
            with self._ilan.lock:
                tasks = self._ilan.store.load_tasks()
            prefixes = unique_prefixes(_bookmark_hashes(tasks))
            rows = [
                _bookmark_row(t, b, prefixes)
                for t in tasks.values()
                for b in t.bookmarks
            ]
            rows.sort(key=lambda row: row["created_at"], reverse=True)
            self._json({"bookmarks": rows if n is None else rows[:n]})

        def _resolve_bookmark_or_error(
            self, ref: str, tasks: dict[str, Task],
        ) -> tuple[Task, Bookmark] | None:
            """The one bookmark *ref* names, or ``None`` after answering why not.

            *ref* is a whole hash or a prefix of one, at least
            ``MIN_BOOKMARK_PREFIX`` hex digits; case does not matter. A prefix
            that more than one bookmark starts with is refused with all of
            them listed, never settled by picking one.
            """
            ref = ref.strip().lower()
            if len(ref) < MIN_BOOKMARK_PREFIX or not set(ref) <= _HEX_DIGITS:
                self._json(
                    {"error": (
                        f"{ref!r} is not a bookmark hash: give at least "
                        f"{MIN_BOOKMARK_PREFIX} of its characters (0-9, a-f)."
                    )},
                    400,
                )
                return None
            matches = bookmarks_matching(tasks.values(), ref)
            if not matches:
                self._json({"error": f"No bookmark has a hash starting with {ref}."}, 404)
                return None
            if len(matches) > 1:
                named = ", ".join(f"{b.hash} ({t.name})" for t, b in matches)
                self._json(
                    {"error": (
                        f"{ref} starts {len(matches)} bookmark hashes: {named}. "
                        "Give more of the hash."
                    )},
                    409,
                )
                return None
            return matches[0]

        def handle_get_bookmark(self, ref: str) -> None:
            """The bookmark a hash or unique prefix names (``bookmark-open``)."""
            with self._ilan.lock:
                tasks = self._ilan.store.load_tasks()
                found = self._resolve_bookmark_or_error(ref, tasks)
            if found is None:
                return
            prefixes = unique_prefixes(_bookmark_hashes(tasks))
            self._json({"bookmark": _bookmark_row(*found, prefixes)})

        def handle_delete_bookmark(self, ref: str) -> None:
            """Remove the bookmark a hash or unique prefix names (``bookmark-rm``)."""
            with self._ilan.lock:
                tasks = self._ilan.store.load_tasks()
                found = self._resolve_bookmark_or_error(ref, tasks)
                if found is None:
                    return
                task, bookmark = found
                # Reported with the prefix it had, which is what was typed.
                row = _bookmark_row(task, bookmark, unique_prefixes(_bookmark_hashes(tasks)))
                task.bookmarks = [b for b in task.bookmarks if b.hash != bookmark.hash]
                self._ilan.store.put_task(task)
            self._json({"ok": True, "bookmark": row})

        def handle_clear_everything(self):
            with self._ilan.lock:
                for task in self._ilan.store.load_tasks().values():
                    if task.status.is_running:
                        self._ilan.runner.kill(task)
                self._ilan.store.delete_all()
            self._json({"ok": True})

        def handle_stop(self):
            self._json({"ok": True})
            self._ilan.shutdown()

        def handle_restart(self):
            """Restart the server, as ``ilan server restart`` would.

            Spawn first, respond second: spawning is the only step that can
            fail here, and it fails synchronously, so a refusal can still be
            reported by a server that is still running. The child's stop
            request lands well after this response is on the wire.
            """
            try:
                self._ilan.restart()
            except OSError as exc:
                self._json({"error": f"Could not start the restart: {exc}"}, 500)
                return
            self._json({"ok": True, "pid": os.getpid()})

    return Handler


def main() -> None:
    owner = read_server_owner()
    user = getpass.getuser()
    if owner is not None and user != owner:
        print(
            f"ilan workdir {cfg.get_workdir()} is pinned to user {owner!r} "
            f"(server.owner file); refusing to start a server as {user!r}.",
            file=sys.stderr,
        )
        sys.exit(1)
    server = IlanServer()
    server.run()


if __name__ == "__main__":
    main()
