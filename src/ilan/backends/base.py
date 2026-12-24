from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class TokenUsage:
    """Disjoint token counters for a backend-defined usage scope."""

    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_input_tokens: int = 0


@dataclass
class ParsedResult:
    """Backend-agnostic view of one finished agent turn.

    Every backend parses its own native output format (a single JSON object
    for Claude Code, a JSONL event stream for Codex) down to this common
    shape so the reaper in ``Runner`` never has to know which CLI produced it.
    """

    session_id: str | None
    result_text: str
    is_error: bool
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_input_tokens: int = 0
    cost_usd: float = 0.0


class Backend(ABC):
    """Interface every agent CLI (Claude Code, Codex, …) must implement.

    A backend owns everything CLI-specific: how to build the argv + env for a
    spawn, how to parse the process output, and how to locate/inspect the
    persisted session transcript. ``Runner`` stays backend-agnostic and drives
    these hooks.
    """

    # Replay the unified log after a failed invocation or missing native session.
    replay_failed_turns = False

    def requested_model(self, model_override: str | None, effort: str) -> str | None:
        """Fallback attribution for CLIs whose transcripts do not expose a model."""
        return None

    def encode_prompt(self, prompt: str) -> str:
        """Serialize a prompt for the CLI's stdin."""
        return prompt

    @abstractmethod
    def build_command(
        self,
        model_override: str | None,
        *,
        effort: str,
        resume: bool,
        session_id: str | None,
    ) -> tuple[list[str], dict[str, str]]:
        """Return ``(argv, env)`` for spawning the agent.

        The prompt is NOT part of the argv: ``Runner`` delivers it on the
        process's stdin, so the argv must tell the CLI to read its prompt
        from stdin. Prompts must never travel as arguments — a long catch-up
        transcript can exceed the OS ARG_MAX (E2BIG at exec), and ~1 MB argv
        values crash codex-cli outright (SIGSEGV before any output). When
        *resume* is true and *session_id* is set, the argv must resume that
        native session rather than starting fresh. *effort* is the
        reasoning-effort value this backend's CLI accepts, already translated
        from the task's level by ``models.backend_effort``.
        """

    @abstractmethod
    def build_attach_command(
        self, session_id: str, model_override: str | None, *, effort: str
    ) -> list[str]:
        """Return argv for interactively resuming *session_id* in the CLI's
        own TUI (``ilan attach``). Unlike ``build_command`` this is exec'd in
        the user's terminal with the user's environment."""

    @abstractmethod
    def parse_output(self, out_path: Path) -> ParsedResult | None:
        """Parse the process output file, or ``None`` if it is unreadable."""

    @abstractmethod
    def find_session_log(self, session_id: str) -> Path | None:
        """Locate the on-disk session transcript for *session_id*."""

    @abstractmethod
    def last_assistant_model(self, log_path: Path) -> str | None:
        """Return the model id of the last assistant turn in the transcript."""

    def last_turn_token_usage(self, log_path: Path) -> TokenUsage | None:
        """Return transcript-derived usage for the last completed invocation.

        Most backends already emit invocation-local usage and need no
        transcript adjustment. Backends whose process output reports
        cumulative session counters can override this hook.
        """
        return None

    def last_turn_cost_usd(self, log_path: Path) -> float | None:
        """Return transcript-derived cost for the last completed invocation.

        Backends whose process output reports cumulative session cost across
        ``--resume`` invocations can override this hook to return the delta
        for the latest turn alone. Returning ``None`` keeps ``ParsedResult.cost_usd``.
        """
        return None

    def last_assistant_token_usage(self, log_path: Path) -> TokenUsage | None:
        """Return usage for the final native assistant model message."""
        return None
