"""Antigravity protocol and Gemini task lifecycle."""
from __future__ import annotations

import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from ilan import config
from ilan.backends import GeminiBackend
from ilan.cli import _choose_backend
from ilan.models import Task, TaskStatus
from ilan.runner import Runner
from ilan.store import Store


@pytest.mark.parametrize("level,neon,carbon", [
    ("low", "low", "low"), ("medium", "medium", "medium"), ("max", "xhigh", "high"),
])
def test_models(tmp_config: Path, level: str, neon: str, carbon: str) -> None:
    config.save({"gemini-project": "example-project"})
    backend = GeminiBackend()
    for maxed, model in [(False, "gemini-4-neon-" + neon), (True, "gemini-4-carbon-" + carbon)]:
        task = Task(name="test", prompt="hello", engine="gemini", maxed=maxed, reasoning=level)
        with patch.dict(os.environ, {"GEMINI_API_KEY": "inherited", "GOOGLE_API_KEY": "other"}):
            cmd, env = backend.build_command(
                task.model_override, effort=task.effort, resume=True, session_id="session",
            )
        assert cmd[cmd.index("--model") + 1] == model
        assert cmd[-2:] == ["--conversation", "session"]
        assert env["AGY_ADC_AUTH"] == "true"
        assert env["GOOGLE_CLOUD_PROJECT"] == "example-project"
        assert "GEMINI_API_KEY" not in env and "GOOGLE_API_KEY" not in env
        attach = backend.build_attach_command("session", task.model_override, effort=task.effort)
        assert attach[-1] == model
        assert "AGY_ADC_AUTH=true" in attach


def test_project_required(tmp_config: Path) -> None:
    with pytest.raises(ValueError, match="gemini-project"):
        GeminiBackend().build_command(None, effort="low", resume=False, session_id=None)


def test_model_gemini_config_override(tmp_config: Path) -> None:
    config.save({"gemini-project": "example-project", "model-gemini": "gemini-4-hydrogen"})
    backend = GeminiBackend()
    regular = Task(name="reg", prompt="hello", engine="gemini", maxed=False, reasoning="medium")
    maxed = Task(name="mx", prompt="hello", engine="gemini", maxed=True, reasoning="medium")
    cmd, _ = backend.build_command(regular.model_override, effort=regular.effort, resume=False, session_id=None)
    assert cmd[cmd.index("--model") + 1] == "gemini-4-hydrogen-medium"
    cmd_max, _ = backend.build_command(maxed.model_override, effort=maxed.effort, resume=False, session_id=None)
    assert cmd_max[cmd_max.index("--model") + 1] == "gemini-4-carbon-medium"


def test_failed_resume_preserves_cursor(tmp_workdir: Path) -> None:
    store = Store(tmp_workdir)
    task = Task(name="retry", engine="gemini", prompt="hello")
    store.put_task(task)
    store.append_log(task.name, "user", task.prompt)
    store.output_path(task.name).write_text(
        '{"event":"result","result":{"status":"ERROR","error":"quota exceeded"}}'
    )
    runner = Runner(store)
    runner._try_reap(task)
    assert task.status == TaskStatus.ERROR and task.awaiting_catchup
    assert not task.log_cursors
    assert "quota exceeded" in store.stderr_path(task.name).read_text()
    assert "hello" in runner._build_prompt(task)[0]


def test_stream(tmp_path: Path) -> None:
    backend = GeminiBackend()
    out = tmp_path / "events"
    out.write_text('garbage\n{"event":"init"}\n')
    assert backend.parse_output(out) is None
    step = {"event": "step_update", "step_update": {
        "step_index": 4, "state": "DONE",
        "usage": {"input_tokens": 12, "output_tokens": 5, "cache_read_tokens": 3},
    }}
    result = {"event": "result", "result": {
        "conversation_id": "sid", "status": "SUCCESS", "response": "ok",
        "num_turns": 2, "usage": {"input_tokens": 999},
    }}
    out.write_text("\n".join(map(json.dumps, [[], step, step, result])))
    parsed = backend.parse_output(out)
    assert parsed and parsed.session_id == "sid" and parsed.result_text == "ok"
    assert (parsed.input_tokens, parsed.output_tokens, parsed.cache_read_input_tokens) == (12, 5, 3)
    out.write_text('{"event":"result","result":{"status":"ERROR","error":"quota"}}')
    parsed = backend.parse_output(out)
    assert parsed and parsed.is_error and parsed.result_text == "quota"


def test_native_resume_and_branch(
    tmp_config: Path, tmp_workdir: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    config.save({"workdir": str(tmp_workdir), "gemini-project": "example-project"})
    monkeypatch.setenv("HOME", str(tmp_workdir))
    monkeypatch.setenv("PATH", str(tmp_workdir) + os.pathsep + os.environ["PATH"])
    shim = tmp_workdir / "agy"
    shim.write_text("""#!/usr/bin/env python3
import json
import sys
from pathlib import Path

sid = "12345678-1234-1234-1234-123456789abc"
db = Path.home() / ".gemini" / "antigravity-cli" / "conversations" / (sid + ".db")
db.parent.mkdir(parents=True, exist_ok=True)
assert "--print=" in sys.argv
assert "--dangerously-skip-permissions" in sys.argv
prompt = json.load(sys.stdin)["message"]["content"]
if db.exists():
    assert sys.argv[-2:] == ["--conversation", sid]
    assert "follow up" in prompt
else:
    assert "--conversation" not in sys.argv
    assert "opening" in prompt
db.touch()
print(json.dumps({"event": "result", "result": {
    "conversation_id": sid, "status": "SUCCESS", "response": "ok [STATUS: DONE]"}}))
""")
    shim.chmod(0o700)
    store = Store(tmp_workdir)
    runner = Runner(store)
    task = Task(name="demo", prompt="opening", engine="gemini")
    for message in ("opening", "follow up"):
        store.put_task(task)
        store.append_log(task.name, "user", message)
        assert runner.start(task)
        assert runner._procs[task.name].wait(timeout=10) == 0
        runner.reap_finished()
        task = store.get_task("demo")
        assert task and task.status == TaskStatus.AGENT_FINISHED
        assert task.session_id == task.sessions["gemini"]
        assert task.last_assistant_model == "gemini-4-neon-low"
        runner.switch_engine(task, "claude")
        runner.switch_engine(task, "gemini")
        task.cached_replies = ["follow up"]
    child = store.branch_task(task, "child", alias="zz", task_hash="abcdef12", now=task.created_at)
    assert child.awaiting_catchup and not child.session_id


@pytest.mark.parametrize("keys,expected", [
    (["\x1b[A", "\r"], "gemini"), (["\x1b[B", "\r"], "codex"),
    (["\x1b"], None), (["\r"], "claude"),
])
def test_menu(keys: list[str], expected: str | None) -> None:
    with patch("ilan.cli.click.getchar", side_effect=keys):
        assert _choose_backend("claude") == expected
