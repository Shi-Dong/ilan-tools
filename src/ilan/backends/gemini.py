"""Google Antigravity CLI using Google Cloud application default credentials."""
from __future__ import annotations

import json
import os
from pathlib import Path
from uuid import UUID

from ilan import config as cfg
from ilan.backends.base import Backend, ParsedResult


def project_environment() -> dict[str, str]:
    project = str(cfg.load().get("gemini-project", "")).strip()
    if not project:
        raise ValueError("Set a billing project with ilan config set gemini-project PROJECT_ID")
    return {
        "AGY_ADC_AUTH": "true",
        "GOOGLE_CLOUD_PROJECT": project,
        "GOOGLE_CLOUD_QUOTA_PROJECT": project,
        "GOOGLE_CLOUD_LOCATION": "global",
    }


def _tokens(usage: dict, key: str) -> int:
    value = usage.get(key)
    return value if type(value) is int and value > 0 else 0


class GeminiBackend(Backend):
    replay_failed_turns = True

    def requested_model(self, model_override: str | None, effort: str) -> str:
        base = model_override or str(cfg.load()["model-gemini"])
        return f"{base}-{effort}"

    def encode_prompt(self, prompt: str) -> str:
        return json.dumps({"event": "user", "message": {"content": prompt}}) + "\n"

    def build_command(
        self, model_override: str | None, *, effort: str,
        resume: bool, session_id: str | None,
    ) -> tuple[list[str], dict[str, str]]:
        args = [
            "agy", "--print=", "--input-format", "stream-json",
            "--output-format", "stream-json", "--dangerously-skip-permissions",
            "--model", self.requested_model(model_override, effort),
        ]
        if resume and session_id:
            args.extend(["--conversation", session_id])
        env = {**os.environ, **project_environment()}
        for key in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
            env.pop(key, None)
        return args, env

    def build_attach_command(
        self, session_id: str, model_override: str | None, *, effort: str,
    ) -> list[str]:
        return [
            "env", "-u", "GEMINI_API_KEY", "-u", "GOOGLE_API_KEY",
            *(f"{k}={v}" for k, v in project_environment().items()),
            "agy", "--conversation", session_id,
            "--model", self.requested_model(model_override, effort),
        ]

    def parse_output(self, out_path: Path) -> ParsedResult | None:
        # The result includes earlier turns on resume. Only step updates
        # belong to this invocation. Deduplicate repeated terminal updates.
        steps: dict[int, dict] = {}
        try:
            with out_path.open(errors="replace") as stream:
                for line in stream:
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(event, dict):
                        continue
                    step = event.get("step_update")
                    if isinstance(step, dict) and step.get("state") == "DONE":
                        index = step.get("step_index")
                        if isinstance(index, int) and isinstance(step.get("usage"), dict):
                            steps[index] = step["usage"]
                    if event.get("event") != "result":
                        continue
                    data = event.get("result")
                    if not isinstance(data, dict):
                        continue
                    usage = data.get("usage")
                    if steps:
                        usage = {
                            key: sum(_tokens(item, key) for item in steps.values())
                            for key in ("input_tokens", "output_tokens", "cache_read_tokens")
                        }
                    elif data.get("num_turns", 1) != 1 or not isinstance(usage, dict):
                        usage = {}
                    failed = data.get("status") != "SUCCESS"
                    response = data.get("response") or ""
                    if failed:
                        response = data.get("error") or response or "Antigravity failed"
                    sid = data.get("conversation_id")
                    return ParsedResult(
                        session_id=sid if isinstance(sid, str) else None,
                        result_text=str(response), is_error=failed,
                        input_tokens=_tokens(usage, "input_tokens"),
                        output_tokens=_tokens(usage, "output_tokens"),
                        cache_read_input_tokens=_tokens(usage, "cache_read_tokens"),
                    )
        except OSError:
            return None
        return None

    def find_session_log(self, session_id: str) -> Path | None:
        try:
            if str(UUID(session_id)) != session_id:
                return None
        except ValueError:
            return None
        root = Path.home() / ".gemini" / "antigravity-cli" / "conversations"
        path = root / f"{session_id}.db"
        return path if path.is_file() else None

    def last_assistant_model(self, log_path: Path) -> str | None:
        # Antigravity owns the opaque conversation database.
        return None
