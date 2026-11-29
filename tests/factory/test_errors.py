"""Clasificacion unica de errores de proveedor (factory_app.errors)."""

from __future__ import annotations

import json

import pytest

from factory_app import errors
from factory_app.cli_llm import CliLlmError, parse_events
from factory_app.drivers import ConnectionProblem
from factory_app.errors import ErrorKind


def test_error_kind_is_stored_as_plain_text():
    assert json.dumps({"status": ErrorKind.QUOTA}) == '{"status": "QUOTA"}'
    assert ErrorKind.INVALID_KEY == "INVALID_KEY"


@pytest.mark.parametrize(
    ("message", "kind", "transient"),
    [
        ("anthropic.RateLimitError: 429 Too Many Requests", ErrorKind.QUOTA, True),
        ("se usaron 4290 tokens de contexto", ErrorKind.ERROR, False),  # no es un 429
        ("HTTP 4291: algo raro", ErrorKind.ERROR, False),
        ("litellm.AuthenticationError: invalid api key", ErrorKind.INVALID_KEY, False),
    ],
)
def test_numeric_codes_only_match_as_whole_numbers(message, kind, transient):
    exc = RuntimeError(message)
    assert errors.classify(exc) is kind
    assert errors.is_transient(exc) is transient


def test_expired_claude_login_is_an_invalid_key():
    """Texto real de `claude -p` con el login de la suscripcion caducado."""
    exc = CliLlmError(
        "claude CLI: success  Failed to authenticate: this login reached its time limit and "
        "cannot be renewed. Run `claude auth login` to sign in again")
    assert errors.classify(exc) is ErrorKind.INVALID_KEY
    assert not errors.is_transient(exc)


def test_declared_kind_wins_over_the_text():
    exc = errors.mark(RuntimeError("429 en el texto"), ErrorKind.INVALID_KEY, transient=False,
                      retry_after=5)
    assert errors.classify(exc) is ErrorKind.INVALID_KEY
    assert errors.is_transient(exc) is False
    assert errors.retry_hint(exc) == 5


def test_connection_problem_carries_its_kind():
    problem = ConnectionProblem("NO_CLI", "no se encontro el ejecutable")
    assert problem.kind is ErrorKind.NO_CLI
    assert errors.classify(problem) is ErrorKind.NO_CLI


def test_unrelated_kind_attribute_falls_back_to_text():
    exc = RuntimeError("resource_exhausted")
    exc.kind = "algo-ajeno"  # type: ignore[attr-defined]
    assert errors.classify(exc) is ErrorKind.QUOTA


@pytest.mark.parametrize(
    ("status", "kind", "transient"),
    [(529, ErrorKind.QUOTA, True), ("401", ErrorKind.INVALID_KEY, False)],
)
def test_claude_api_error_status_is_declared(status, kind, transient):
    stdout = json.dumps({"type": "result", "subtype": "error", "is_error": True,
                         "api_error_status": status, "result": "fallo"})
    with pytest.raises(CliLlmError) as info:
        parse_events(stdout)
    assert errors.classify(info.value) is kind
    assert errors.is_transient(info.value) is transient
