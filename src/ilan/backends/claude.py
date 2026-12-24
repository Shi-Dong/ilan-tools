from __future__ import annotations

import json
import os
from pathlib import Path

from ilan import config as cfg
from ilan.backends.base import Backend, ParsedResult, TokenUsage

_CLAUDE_STATIC_FLAGS = [
    "--dangerously-skip-permissions",
    "--output-format", "json",
]


def _effective_model(model_override: str | None = None) -> str:
    """Return the model string passed to ``claude --model`` for a spawn.

    *model_override* (a maxed task's ``model_override``, already resolved to
    this backend's max model) takes precedence over the configured default;
    ``None`` falls back to config.
    """
    conf = cfg.load()
    return model_override or str(conf["model-claude"])


def _claude_flags(model_override: str | None, effort: str) -> list[str]:
    """Build claude flags, reading the default model from config at call time."""
    return [
        *_CLAUDE_STATIC_FLAGS,
        "--model", _effective_model(model_override),
        "--effort", effort,
    ]


def last_assistant_model(log_path: Path) -> str | None:
    """Return the ``message.model`` of the last assistant entry in a Claude
    Code session log (JSONL), or ``None`` if no such entry exists.

    Claude Code writes one JSON object per line; assistant turns carry
    ``{"message": {"role": "assistant", "model": "...", ...}}``. We scan
    from the end so the cost stays bounded regardless of log length.
    """
    try:
        with open(log_path, "rb") as f:
            lines = f.readlines()
    except OSError:
        return None
    for raw in reversed(lines):
        line = raw.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        message = entry.get("message")
        if not isinstance(message, dict):
            continue
        if message.get("role") != "assistant":
            continue
        model = message.get("model")
        if isinstance(model, str) and model:
            return model
    return None


def _has_text(content: object) -> bool:
    if isinstance(content, str):
        return bool(content)
    if not isinstance(content, list):
        return False
    return any(
        isinstance(block, dict)
        and block.get("type") == "text"
        and isinstance(block.get("text"), str)
        and bool(block["text"])
        for block in content
    )


def _message_usage(message: dict[str, object]) -> TokenUsage | None:
    usage = message.get("usage")
    if not isinstance(usage, dict):
        return None
    input_tokens = usage.get("input_tokens", 0)
    output_tokens = usage.get("output_tokens", 0)
    cache_read = usage.get("cache_read_input_tokens", 0)
    values = (input_tokens, output_tokens, cache_read)
    if any(
        not isinstance(value, int) or isinstance(value, bool) or value < 0
        for value in values
    ):
        return None
    return TokenUsage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_input_tokens=cache_read,
    )


class ClaudeBackend(Backend):
    """Backend for Anthropic's ``claude -p`` CLI (Claude Code)."""

    def build_command(
        self,
        model_override: str | None,
        *,
        effort: str,
        resume: bool,
        session_id: str | None,
    ) -> tuple[list[str], dict[str, str]]:
        # No positional prompt: `claude -p` reads the prompt from stdin.
        cmd = ["claude", "-p", *_claude_flags(model_override, effort)]
        if resume and session_id:
            cmd.extend(["--resume", session_id])

        env = os.environ.copy()
        conf = cfg.load()
        api_key = str(conf.get("api-key-claude", "")).strip()
        env.pop("ANTHROPIC_API_KEY", None)
        env.pop("ANTHROPIC_AUTH_TOKEN", None)
        if not cfg.parse_bool(conf.get("api-key-mode-claude", False)):
            api_key = ""
        if api_key:
            env["ANTHROPIC_API_KEY"] = api_key
        return cmd, env

    def build_attach_command(
        self, session_id: str, model_override: str | None, *, effort: str
    ) -> list[str]:
        return [
            "claude",
            "--resume", session_id,
            "--dangerously-skip-permissions",
            "--model", _effective_model(model_override),
            "--effort", effort,
        ]

    def parse_output(self, out_path: Path) -> ParsedResult | None:
        try:
            with open(out_path) as f:
                result = json.load(f)
        except (json.JSONDecodeError, FileNotFoundError):
            return None
        usage = result.get("usage") or {}
        return ParsedResult(
            session_id=result.get("session_id"),
            result_text=result.get("result", ""),
            is_error=bool(result.get("is_error")),
            input_tokens=usage.get("input_tokens", 0),
            output_tokens=usage.get("output_tokens", 0),
            cache_read_input_tokens=usage.get("cache_read_input_tokens", 0),
            cost_usd=result.get("total_cost_usd", 0.0),
        )

    def find_session_log(self, session_id: str) -> Path | None:
        """Locate the Claude Code session log for the given session ID."""
        claude_dir = Path.home() / ".claude" / "projects"
        if not claude_dir.is_dir():
            return None
        matches = list(claude_dir.glob(f"*/{session_id}.jsonl"))
        return matches[0] if matches else None

    def last_assistant_model(self, log_path: Path) -> str | None:
        return last_assistant_model(log_path)

    def last_turn_cost_usd(self, log_path: Path) -> float | None:
        """Return the per-turn cost delta from Claude Code's ``cost-state`` entries.

        Claude Code persists cumulative ``totalCostUSD`` in ``{"type": "cost-state"}``
        entries at the end of each invocation, and ``--resume`` restores that
        running total. Consequently ``total_cost_usd`` in ``--output-format json``
        is cumulative across the session rather than per-turn. Subtracting the
        previous ``cost-state`` from the latest yields the cost of this turn alone.
        """
        try:
            with open(log_path, "rb") as f:
                lines = f.readlines()
        except OSError:
            return None
        totals: list[float] = []
        for raw in reversed(lines):
            if b"cost-state" not in raw:
                continue
            try:
                entry = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if not isinstance(entry, dict) or entry.get("type") != "cost-state":
                continue
            total = entry.get("totalCostUSD")
            if isinstance(total, bool) or not isinstance(total, (int, float)) or total < 0:
                continue
            totals.append(float(total))
            if len(totals) == 2:
                break
        if len(totals) < 2:
            return None
        latest, previous = totals[0], totals[1]
        if latest < previous:
            return None
        return latest - previous

    def last_assistant_token_usage(self, log_path: Path) -> TokenUsage | None:
        """Return usage from the final text-bearing assistant log entry."""
        try:
            with open(log_path, "rb") as f:
                lines = f.readlines()
        except OSError:
            return None
        for raw in reversed(lines):
            try:
                entry = json.loads(raw)
            except json.JSONDecodeError:
                continue
            message = entry.get("message")
            if not isinstance(message, dict):
                continue
            if message.get("role") != "assistant":
                continue
            if not _has_text(message.get("content")):
                continue
            return _message_usage(message)
        return None
