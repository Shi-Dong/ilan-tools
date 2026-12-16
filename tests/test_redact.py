"""Tests for secret redaction before uploading messages to GitHub Gist."""

from __future__ import annotations

import pytest

from ilan.gist import _mirrors, format_comment
from ilan.models import LogEntry
from ilan.redact import REDACTED, redact_secrets


@pytest.mark.parametrize(
    "secret",
    [
        "sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123456789",
        "sk-proj-abcdefghijklmnopqrstuvwxyz0123456789",
        "sk-abcdefghijklmnopqrstuvwxyz0123456789",
        "ghp_abcdefghijklmnopqrstuvwxyz0123456789",
        "github_pat_11ABCDEFG0123456789_abcdefghijklmnopqrstuvwxyz",
        "AIzaSyD-0123456789abcdefghijklmnopqrstu",
        "AKIAIOSFODNN7EXAMPLE",
        "xoxb" + "-1234567890-1234567890-abcdefghijklmnop",
        "hf_abcdefghijklmnopqrstuvwxyz0123456789",
        "wandb_v1_abcdefghijklmnopqrstuvwxyz012345",
        "sk_" + "live_51AbCdEfGhIjKlMnOpQrStUvWxYz",
        "npm_abcdefghijklmnopqrstuvwxyz0123456789",
        "glpat-abcdefghijklmnopqrstuvwxyz0123",
        "SG.abcdefghijklmnop.0123456789abcdefghij",
        "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",
    ],
)
def test_redacts_known_provider_tokens(secret: str) -> None:
    text = f"Here is a key: {secret} in a sentence."
    result = redact_secrets(text)
    assert secret not in result
    assert result == f"Here is a key: {REDACTED} in a sentence."


def test_redacts_pem_private_key() -> None:
    pem = (
        "-----BEGIN RSA PRIVATE KEY-----\n"
        "MIIEowIBAAKCAQEA0Z3VS5JJcds3xfn/ygWyF8PbnGy0AHB7\n"
        "-----END RSA PRIVATE KEY-----"
    )
    text = f"Key:\n```pem\n{pem}\n```\nDone."
    result = redact_secrets(text)
    assert "MIIEowIBAAKCAQEA" not in result
    assert result == f"Key:\n```pem\n{REDACTED}\n```\nDone."


def test_redacts_authorization_headers_and_bearer_tokens() -> None:
    assert (
        redact_secrets("Authorization: Bearer supersecretvalue12345")
        == f"Authorization: Bearer {REDACTED}"
    )
    assert (
        redact_secrets("Authorization: Basic dXNlcjpwYXNzMTIzNDU=")
        == f"Authorization: Basic {REDACTED}"
    )
    assert (
        redact_secrets("curl -H 'Bearer my_long_opaque_token_987654321'")
        == f"curl -H 'Bearer {REDACTED}'"
    )


def test_redacts_secret_assignments() -> None:
    assert (
        redact_secrets("export WANDB_API_KEY=0123456789abcdef0123456789abcdef01234567")
        == f"export WANDB_API_KEY={REDACTED}"
    )
    assert (
        redact_secrets('{"api_key": "my_custom_secret_key_12345"}')
        == f'{{"api_key": "{REDACTED}"}}'
    )
    assert (
        redact_secrets("AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY")
        == f"AWS_SECRET_ACCESS_KEY={REDACTED}"
    )
    assert (
        redact_secrets("X-API-Key: custom-token-value-98765")
        == f"X-API-Key: {REDACTED}"
    )


def test_redacts_url_query_params() -> None:
    url = "https://api.example.com/v1/data?api_key=secretvalue12345&limit=10"
    assert (
        redact_secrets(url)
        == f"https://api.example.com/v1/data?api_key={REDACTED}&limit=10"
    )
    url2 = "https://api.example.com/v1/data?foo=bar&access_token=tok_abcdef123456"
    assert (
        redact_secrets(url2)
        == f"https://api.example.com/v1/data?foo=bar&access_token={REDACTED}"
    )


def test_preserves_placeholders_and_benign_text() -> None:
    benign_samples = [
        "export OPENAI_API_KEY=$OPENAI_API_KEY",
        "export GITHUB_TOKEN=${GITHUB_TOKEN}",
        "api_key: <YOUR_API_KEY>",
        "api_key: [REDACTED]",
        "api_key: null",
        "Commit 3df20e6a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6e landed on main.",
        "UUID: 550e8400-e29b-41d4-a716-446655440000",
        "Normal prose without any secrets.",
        "",
    ]
    for sample in benign_samples:
        assert redact_secrets(sample) == sample


def test_format_comment_redacts_secrets_and_mirrors() -> None:
    secret = "ghp_abcdefghijklmnopqrstuvwxyz0123456789"
    entry = LogEntry(
        role="user",
        content=f"Use token {secret} and WANDB_API_KEY=0123456789abcdef0123456789abcdef01234567",
        timestamp="2026-12-16T18:00:00+00:00",
    )
    rendered = format_comment(entry)
    assert secret not in rendered
    assert "0123456789abcdef0123456789abcdef01234567" not in rendered
    assert rendered.count(REDACTED) == 2
    assert _mirrors(rendered, entry)
