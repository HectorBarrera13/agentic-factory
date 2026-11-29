"""Claude Code (`claude -p`) como LLM "tonto" de ADK: usa la suscripcion, no una API key.

El CLI es un agente con su propio harness (Bash, Edit, MCP, hooks...). Aqui se le quita todo
y se usa solo como modelo: ADK sigue ejecutando las tools acotadas de `tools.py`, con sus
contratos y auditoria. Cada turno de ADK = un proceso `claude -p`:

- `--tools ""`, `--strict-mcp-config` sin config, `--setting-sources ""`,
  `--disable-slash-commands`, `--no-session-persistence`: sin herramientas, MCP, settings,
  hooks de usuario/proyecto, skills ni sesion guardada.
- `--system-prompt-file`: reemplaza el system prompt de Claude Code por el del agente mas la
  lista de tools de ADK. El transcript va por stdin (la linea de comandos de Windows tiene
  un limite de ~32k caracteres).
- `--json-schema`: obliga a responder `{"kind": "text" | "tool_call", ...}`; la llamada a
  tool se emula y la ejecuta ADK, nunca el CLI.
- `cwd` = carpeta temporal vacia (sin CLAUDE.md ni memoria del repo) y el hijo NO hereda
  `ANTHROPIC_API_KEY` (si no, el CLI cobraria por API en vez de usar la suscripcion).

Guardas: si el CLI anuncia o usa una herramienta distinta de `StructuredOutput` (su mecanismo
de salida estructurada), un servidor MCP o un permiso denegado, la respuesta se rechaza.
`--bare` no sirve: exige API key y desactiva el login OAuth de la suscripcion.
"""

from __future__ import annotations

import json
import shutil
import tempfile
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from google.adk.models.llm_response import LlmResponse
from google.genai import types

from . import cli_protocol, errors
from .cli_base import CliLlmBase, OneShot, SessionPlan, Turn, scratch_dir, workdir
from .cli_protocol import (  # noqa: F401 - API publica historica de este modulo
    NEW_PHASE,
    PROTOCOL,
    CliLlmError,
    Spawn,
    build_structured_response,
    content_text,
    declarations,
    join_texts,
    real_spawn,
    render,
    response_schema,
    system_prompt,
    transcript,
)
from .drivers.claude_cli import COMMAND

EXECUTABLE = COMMAND
# La unica "herramienta" que el CLI puede usar: su mecanismo interno de --json-schema.
ALLOWED_CLI_TOOLS = {"StructuredOutput"}
# El hijo no debe autenticarse por API: se usa el login (OAuth) de la suscripcion.
STRIPPED_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")

# Inyectable en tests (ver `cli_protocol.Spawn`); None = subprocess real.
spawn: Spawn | None = None


def find_executable() -> str | None:
    return shutil.which(EXECUTABLE)


# ---------------------------------------------------------------- invocacion
def argv(executable: str, model: str, system_file: str, schema: dict | None,
         session: list[str] | None = None, effort: str | None = None) -> list[str]:
    """`session`: `["--session-id", id]` (crear), `["--resume", id]` (continuar) o None
    (sin sesion guardada: probe, playground)."""
    args = [
        executable, "-p",
        "--model", model,
        "--tools", "",
        "--strict-mcp-config",
        "--setting-sources", "",
        "--disable-slash-commands",
        *(session or ["--no-session-persistence"]),
        "--output-format", "stream-json", "--verbose",
        "--system-prompt-file", system_file,
    ]
    if effort:
        args += ["--effort", effort]
    if schema is not None:
        args += ["--json-schema", json.dumps(schema)]
    return args



def child_env() -> dict:
    return cli_protocol.child_env(STRIPPED_ENV)


# ---------------------------------------------------------------- salida -> respuesta
# ---------------------------------------------------------------- salida -> respuesta
def parse_events(stdout: str) -> dict:
    """Valida el stream-json del CLI y devuelve el evento `result`."""
    result = None
    limit: dict | None = None
    foreign: dict[str | None, str] = {}  # tool_use id -> nombre, de tools que no son del CLI
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        kind = event.get("type")
        if kind == "system" and event.get("subtype") == "init":
            extra = set(event.get("tools") or []) - ALLOWED_CLI_TOOLS
            if extra:
                raise CliLlmError(f"el CLI expuso herramientas propias: {sorted(extra)}")
            if event.get("mcp_servers"):
                raise CliLlmError("el CLI cargo servidores MCP")
        elif kind == "assistant":
            for block in (event.get("message") or {}).get("content") or []:
                if block.get("type") == "tool_use" and block.get("name") not in ALLOWED_CLI_TOOLS:
                    # A veces el modelo intenta llamar directo una tool de la lista: el CLI
                    # no la tiene y responde con error. Solo importa si llega a ejecutarse.
                    foreign[block.get("id")] = block.get("name")
        elif kind == "user":
            for block in (event.get("message") or {}).get("content") or []:
                if (block.get("type") == "tool_result" and block.get("tool_use_id") in foreign
                        and not block.get("is_error")):
                    name = foreign[block["tool_use_id"]]
                    raise CliLlmError(f"el CLI ejecuto la herramienta {name!r}")
        elif kind == "rate_limit_event":
            info = event.get("rate_limit_info") or {}
            if info.get("status") not in (None, "allowed", "allowed_warning"):
                limit = info
        elif kind == "result":
            result = event
    if result is not None and result.get("permission_denials"):
        raise CliLlmError(f"el CLI pidio permisos: {result['permission_denials']}")
    if limit is not None and (result is None or result.get("is_error")):
        raise errors.mark(CliLlmError(_limit_message(limit, result)), errors.ErrorKind.QUOTA,
                          transient=True, retry_after=_limit_delay(limit))
    if result is None:
        raise CliLlmError("el CLI no devolvio un evento result")
    if result.get("is_error"):
        status = result.get("api_error_status") or ""
        detail = result.get("result") or ""
        exc = CliLlmError(f"claude CLI: {result.get('subtype')} {status} {detail}".strip())
        raise _mark_status(exc, status)
    return result


# HTTP de la API que el CLI informa en `api_error_status`: lo que se sabe con certeza
_STATUS_KINDS = {401: (errors.ErrorKind.INVALID_KEY, False),
                 429: (errors.ErrorKind.QUOTA, True),
                 529: (errors.ErrorKind.QUOTA, True)}


def _mark_status(exc: CliLlmError, status: object) -> CliLlmError:
    try:
        known = _STATUS_KINDS.get(int(str(status)))
    except ValueError:
        known = None
    if known is not None:
        errors.mark(exc, known[0], transient=known[1])
    return exc


def _limit_delay(info: dict) -> int | None:
    resets = info.get("resetsAt")
    return max(0, int(float(resets) - time.time())) if resets else None


def _limit_message(info: dict, result: dict | None) -> str:
    """Limite de la suscripcion (ventana de 5 h, semanal...). Se expresa como `rate limit` +
    `retryDelay` para reutilizar el manejo de cuota del orquestador: con espera > 10 min el
    run queda resumible en vez de gastar reintentos."""
    delay = _limit_delay(info)
    detail = (result or {}).get("result") or ""
    hint = f" retryDelay: {delay}s" if delay is not None else ""
    return (f"claude CLI: rate limit de la suscripcion ({info.get('rateLimitType') or '?'}, "
            f"{info.get('status')}){hint} {detail}").strip()


def _usage(result: dict) -> types.GenerateContentResponseUsageMetadata | None:
    usage = result.get("usage") or {}
    if not usage:
        return None
    prompt = sum(int(usage.get(k) or 0) for k in (
        "input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
    output = int(usage.get("output_tokens") or 0)
    return types.GenerateContentResponseUsageMetadata(
        prompt_token_count=prompt, candidates_token_count=output,
        total_token_count=prompt + output,
        cached_content_token_count=int(usage.get("cache_read_input_tokens") or 0),
    )


def to_response(result: dict, tool_names: set[str] | None) -> LlmResponse:
    return build_structured_response(
        str(result.get("result") or ""),
        result.get("structured_output"),
        tool_names,
        _usage(result),
        id_prefix="cli",
    )



# ---------------------------------------------------------------- LLM
def session_args(plan: SessionPlan) -> list[str] | None:
    """`--session-id` (crear), `--resume` (continuar) o nada (efimera: sin persistencia)."""
    if plan.ephemeral or plan.session_id is None:
        return None
    return ["--session-id" if plan.is_new else "--resume", plan.session_id]


class ClaudeCliLlm(CliLlmBase):
    """`model`: alias del CLI (`sonnet`, `opus`, `haiku`) o id completo."""

    provider_id = "claude_cli"
    command = EXECUTABLE
    # registros anteriores a guardar el proveedor
    legacy_providers = (None,)

    def _executable(self) -> str | None:
        return find_executable()

    def _new_session_id(self) -> str:
        return str(uuid.uuid4())

    def _result_session(self, result: dict) -> str | None:
        # el CLI puede reanudar en una copia con otro id: manda el que devuelve
        return result.get("session_id")

    def _to_response(self, result: dict, tool_names: set[str] | None) -> LlmResponse:
        return to_response(result, tool_names)

    @asynccontextmanager
    async def _transport(self, executable: str, turn: Turn,
                         bound: bool) -> AsyncIterator[OneShot]:
        with tempfile.TemporaryDirectory(prefix="factory-claude-cli-") as tmp:
            system_file = Path(tmp) / "system-prompt.md"
            system_file.write_text(turn.system, encoding="utf-8")

            def command(plan: SessionPlan, effort: str | None) -> tuple[list[str], str]:
                return argv(executable, self.model, str(system_file), turn.schema,
                            session_args(plan), effort), plan.body

            yield OneShot(
                self.label, spawn or real_spawn, command, parse_events, child_env(),
                lambda plan: scratch_dir(Path(tmp)) if plan.ephemeral
                else workdir("claude-cli"),
                self.timeout,
            )
