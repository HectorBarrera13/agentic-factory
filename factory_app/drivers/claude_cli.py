"""Claude Code (CLI): el acceso "cli" de Anthropic. Usa la suscripcion del usuario por
`claude -p` (factory_app.cli_llm), sin API key."""

from __future__ import annotations

import shutil

from .base import ConnectionProblem, Credentials, Driver, Http, LlmSpec, retry_delay_hint

COMMAND = "claude"
# Alias que el CLI resuelve al ultimo modelo de cada familia (no hay endpoint de listado).
MODELS = ("haiku", "opus", "sonnet")


def build(model: str, creds: Credentials) -> LlmSpec:
    from ..cli_llm import ClaudeCliLlm

    return ClaudeCliLlm, {"model": model}


def fetch_models(http: Http) -> list[dict]:
    if not shutil.which(COMMAND):
        raise ConnectionProblem("NO_CLI", f"no se encontro el ejecutable `{COMMAND}` en el PATH")
    return [{"id": m, "label": f"Claude {m.capitalize()} (alias del CLI)"} for m in MODELS]


DRIVER = Driver(
    id="claude_cli",
    label="Claude Code (CLI · suscripción)",
    description="Usa tu suscripción de Claude por el CLI `claude` (sesión iniciada), sin API "
                "key. Prototipo: cada turno lanza `claude -p` sin herramientas propias.",
    build=build,
    fetch_models=fetch_models,
    temperature_range=(0.0, 1.0),
    sends_temperature=False,  # `claude -p` no expone temperatura
    variant_of="anthropic",
    cli_command=COMMAND,
    # cli_llm escribe el limite de la suscripcion como `retryDelay: Ns`
    retry_hint=retry_delay_hint,
)
