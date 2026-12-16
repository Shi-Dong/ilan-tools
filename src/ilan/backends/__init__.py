from ilan.backends.base import Backend, ParsedResult, TokenUsage
from ilan.backends.claude import ClaudeBackend
from ilan.backends.codex import CodexBackend
from ilan.backends.gemini import GeminiBackend
from ilan.models import ENGINE_CLAUDE, ENGINE_CODEX, ENGINE_GEMINI, VALID_ENGINES

BACKENDS: dict[str, type[Backend]] = {
    ENGINE_CLAUDE: ClaudeBackend,
    ENGINE_CODEX: CodexBackend,
    ENGINE_GEMINI: GeminiBackend,
}
if set(BACKENDS) != set(VALID_ENGINES):
    raise RuntimeError("Missing backend registration")

__all__ = [
    "BACKENDS",
    "GeminiBackend",
    "Backend",
    "ParsedResult",
    "TokenUsage",
    "ClaudeBackend",
    "CodexBackend",
]
