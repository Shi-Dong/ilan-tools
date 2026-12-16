"""Redact API keys, tokens, and other secrets from text before publishing.

Used by :mod:`ilan.gist` to scrub conversation messages before they are posted
to GitHub Gist comments.
"""

from __future__ import annotations

import re

REDACTED = "[REDACTED]"

# High-confidence provider token formats that can be redacted unconditionally
# wherever they appear (prose, code blocks, JSON, shell commands, etc.).
_TOKEN_PATTERNS: tuple[re.Pattern[str], ...] = (
    # Private key PEM blocks
    re.compile(
        r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----"
        r"[\s\S]*?"
        r"-----END (?:[A-Z0-9 ]+ )?PRIVATE KEY-----"
    ),
    # Anthropic & OpenAI API keys
    re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bsk-(?:proj|svcacct|admin)-[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9]{20,}\b"),
    # GitHub personal access tokens & OAuth/app tokens
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{30,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{30,}\b"),
    # Google / Gemini / GCP API keys
    re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),
    # AWS access key IDs
    re.compile(r"\b(?:AKIA|ASIA|AIDA|AROA|AIPA|ANPA|ANVA)[0-9A-Z]{16}\b"),
    # Slack tokens
    re.compile(r"\bxox[baprs]-[0-9A-Za-z-]{10,}\b"),
    # Hugging Face tokens
    re.compile(r"\bhf_[A-Za-z0-9]{20,}\b"),
    # Weights & Biases v1 tokens
    re.compile(r"\bwandb_v1_[A-Za-z0-9_-]{20,}\b"),
    # Stripe keys
    re.compile(r"\b(?:sk|pk|rk)_(?:live|test)_[0-9A-Za-z]{20,}\b"),
    # npm, PyPI, Docker, GitLab, SendGrid, xAI, Groq, Perplexity, Replicate,
    # Linear, Databricks
    re.compile(r"\bnpm_[A-Za-z0-9]{36}\b"),
    re.compile(r"\bpypi-[A-Za-z0-9_-]{50,}\b"),
    re.compile(r"\bdckr_pat_[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bSG\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bxai-[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgsk_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bpplx-[A-Za-z0-9]{20,}\b"),
    re.compile(r"\br8_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\blin_api_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bdapi[a-f0-9]{32}\b"),
    # JSON Web Tokens (three base64url segments starting with eyJ)
    re.compile(
        r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"
    ),
)

# HTTP Authorization headers and Bearer tokens.
_AUTH_HEADER_RE = re.compile(
    r"(?i)(authorization[\"']?\s*[:=]\s*[\"']?(?:bearer|basic|token)\s+)"
    r"([A-Za-z0-9._~+/=-]{8,})"
)
_BEARER_RE = re.compile(r"(\bBearer\s+)([A-Za-z0-9._~+/=-]{16,})")

# Key/value assignments (env vars, JSON, YAML, TOML, headers) whose key name
# clearly identifies an API key, token, or secret.
_ASSIGNMENT_RE = re.compile(
    r"(?i)"
    r"("
    r"(?<![A-Za-z0-9_.-])[A-Za-z0-9_.-]{0,40}"
    r"(?:api[_-]?key|access[_-]?token|auth[_-]?token|refresh[_-]?token|"
    r"secret[_-]?key|access[_-]?key|client[_-]?secret|private[_-]?key|"
    r"github[_-]?token|gh[_-]?token|hf[_-]?token|wandb[_-]?key|"
    r"bearer[_-]?token|bot[_-]?token|signing[_-]?secret)"
    r"[\"']?\s*[:=]\s*[\"']?"
    r")"
    r"([^\s\"'`,;)}\]&]{8,})"
)

# URL query parameters carrying an API key or token.
_QUERY_PARAM_RE = re.compile(
    r"(?i)([?&](?:api[_-]?key|access[_-]?token|auth[_-]?token|token)=)"
    r"([^&\s\"'`<>]{8,})"
)

# Values that look like placeholders, variable references, or already-redacted
# strings rather than real secrets.
_PLACEHOLDER_VALUES = frozenset({
    "redacted",
    "[redacted]",
    "none",
    "null",
    "true",
    "false",
    "changeme",
    "your_api_key",
    "your-api-key",
    "your_token",
    "your-token",
    "placeholder",
})


def _is_placeholder(value: str) -> bool:
    if not value:
        return True
    if value[0] in ("$", "<", "{", "["):
        return True
    lower = value.lower()
    if lower in _PLACEHOLDER_VALUES:
        return True
    if set(value) <= {"*", ".", "x", "X", "-"}:
        return True
    return False


def _redact_group2(match: re.Match[str]) -> str:
    prefix, value = match.group(1), match.group(2)
    if _is_placeholder(value):
        return match.group(0)
    return f"{prefix}{REDACTED}"


def redact_secrets(text: str) -> str:
    """Return *text* with API keys, tokens, and private keys replaced by ``[REDACTED]``."""
    if not text:
        return text
    result = text
    for pattern in _TOKEN_PATTERNS:
        result = pattern.sub(REDACTED, result)
    result = _AUTH_HEADER_RE.sub(_redact_group2, result)
    result = _BEARER_RE.sub(_redact_group2, result)
    result = _ASSIGNMENT_RE.sub(_redact_group2, result)
    result = _QUERY_PARAM_RE.sub(_redact_group2, result)
    return result
