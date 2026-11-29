"""Claude Code (CLI): el acceso "cli" de Anthropic. Usa la suscripcion del usuario por
`claude -p` (factory_app.cli_llm), sin API key."""

from __future__ import annotations

from .base import Credentials, Driver, Http, LlmSpec, Options, require_cli, retry_delay_hint
from .options import EFFORT_SCALE, effort

COMMAND = "claude"
# Alias que el CLI resuelve al ultimo modelo de cada familia (`claude --help`). El CLI no
# dice a que version apunta cada uno: se ofrecen al final, tras los modelos con nombre.
ALIASES = ("fable", "haiku", "opus", "sonnet")
# niveles de `claude --effort` (`claude --help`)
EFFORTS = EFFORT_SCALE


def build(model: str, creds: Credentials, options: Options) -> LlmSpec:
    from ..cli_llm import ClaudeCliLlm

    return ClaudeCliLlm, {"model": model, "effort": options.get("effort")}


def fetch_models(http: Http) -> list[dict]:
    """El CLI no tiene listado: los modelos de Claude del catalogo (`--model` acepta el
    nombre completo) y despues los alias."""
    require_cli(COMMAND)
    named = sorted(http.catalog_models(), key=lambda m: str(m.get("created") or ""),
                   reverse=True)
    aliases = [{"id": a, "label": f"Último {a.capitalize()} (alias del CLI)", "alias": True}
               for a in ALIASES]
    return [*named, *aliases]


DRIVER = Driver(
    id="claude_cli",
    label="Claude Code (CLI · suscripción)",
    description="Usa tu suscripción de Claude por el CLI `claude` (sesión iniciada), sin API "
                "key. Prototipo: cada turno lanza `claude -p` sin herramientas propias.",
    build=build,
    fetch_models=fetch_models,
    # `claude -p` no expone temperatura; el esfuerzo va por `--effort`
    options=(effort(EFFORTS),),
    catalog="anthropic",
    variant_of="anthropic",
    cli_command=COMMAND,
    # login de la suscripcion caducado: "Failed to authenticate ... Run `claude auth login`"
    error_markers={"INVALID_KEY": ("failed to authenticate", "auth login")},
    # cli_llm escribe el limite de la suscripcion como `retryDelay: Ns`
    retry_hint=retry_delay_hint,
)
