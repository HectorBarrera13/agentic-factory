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

import asyncio
import json
import os
import shutil
import tempfile
import time
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable
from pathlib import Path

from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types

from . import cli_sessions, credentials

EXECUTABLE = "claude"
# La unica "herramienta" que el CLI puede usar: su mecanismo interno de --json-schema.
ALLOWED_CLI_TOOLS = {"StructuredOutput"}
# El hijo no debe autenticarse por API: se usa el login (OAuth) de la suscripcion.
STRIPPED_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")

PROTOCOL = """\
## Protocolo de respuesta (obligatorio)

Eres el modelo de un agente. NO tienes herramientas propias: el sistema ejecuta las
herramientas listadas abajo y te devuelve su resultado en el siguiente turno.
Esas herramientas NO se pueden invocar directamente: para pedir una, ponla dentro del JSON
de tu respuesta estructurada. Responde SIEMPRE y SOLO con el JSON del esquema:
- Para pedir una herramienta: {"kind": "tool_call", "tool": "<nombre>", "args": {...}}.
- Para pedir varias herramientas independientes en un turno (p. ej. leer varios archivos):
  {"kind": "tool_calls", "calls": [{"tool": "<nombre>", "args": {...}}, ...]}.
  `args` debe cumplir el esquema de parametros de cada herramienta.
- Para terminar: {"kind": "text", "text": "<tu respuesta final completa>"}.
El historial llega como bloques [user], [assistant], [tool_call ...] y [tool_result ...].
"""

# (argv, stdin, cwd, env, timeout) -> (returncode, stdout, stderr). None = subprocess real.
Spawn = Callable[[list[str], str, str, dict, float], Awaitable[tuple[int, str, str]]]
spawn: Spawn | None = None


class CliLlmError(RuntimeError):
    """El CLI fallo o se salio del modo "modelo". El texto conserva el mensaje original para
    que `_is_transient` / `probe.classify` reconozcan rate limits y limites de uso."""


def find_executable() -> str | None:
    return shutil.which(EXECUTABLE)


# ---------------------------------------------------------------- request -> prompt
def _schema_of(decl: types.FunctionDeclaration) -> dict:
    if decl.parameters_json_schema:
        return decl.parameters_json_schema
    if decl.parameters:
        return decl.parameters.model_dump(mode="json", by_alias=True, exclude_none=True)
    return {"type": "object", "properties": {}}


def declarations(llm_request: LlmRequest) -> list[types.FunctionDeclaration]:
    out = []
    for tool in llm_request.config.tools or []:
        out.extend(getattr(tool, "function_declarations", None) or [])
    return out


def _system_text(llm_request: LlmRequest) -> str:
    instruction = llm_request.config.system_instruction
    if isinstance(instruction, types.Content):
        instruction = "\n".join(p.text for p in instruction.parts or [] if p.text)
    elif isinstance(instruction, list):
        instruction = "\n".join(str(x) for x in instruction)
    return str(instruction or "")


def system_prompt(llm_request: LlmRequest) -> str:
    decls = declarations(llm_request)
    if not decls:
        return _system_text(llm_request)
    tools = "\n\n".join(
        f"### {d.name}\n{(d.description or '').strip()}\n"
        f"Parametros (JSON Schema): {json.dumps(_schema_of(d), ensure_ascii=False)}"
        for d in decls
    )
    return f"{_system_text(llm_request)}\n\n{PROTOCOL}\n## Herramientas\n\n{tools}\n"


def _dump(value) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def content_text(content: types.Content) -> str:
    """Un mensaje de ADK como bloques etiquetados (sin ids: la huella debe ser estable)."""
    who = "assistant" if content.role == "model" else "user"
    blocks = []
    for part in content.parts or []:
        if part.thought:
            continue
        if part.text:
            blocks.append(f"[{who}]\n{part.text}")
        elif part.function_call:
            fc = part.function_call
            blocks.append(f"[tool_call {fc.name}]\n{_dump(fc.args or {})}")
        elif part.function_response:
            fr = part.function_response
            blocks.append(f"[tool_result {fr.name}]\n{_dump(fr.response)}")
    return "\n\n".join(blocks)


def render(contents: list[types.Content]) -> str:
    return "\n\n".join(t for t in (content_text(c) for c in contents) if t)


def transcript(llm_request: LlmRequest) -> str:
    return render(llm_request.contents)


def response_schema(names: list[str]) -> dict:
    return {
        "type": "object",
        "properties": {
            "kind": {"enum": ["text", "tool_call", "tool_calls"]},
            "text": {"type": "string"},
            "tool": {"enum": names},
            "args": {"type": "object"},
            "calls": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "tool": {"enum": names},
                        "args": {"type": "object"},
                    },
                    "required": ["tool"],
                },
            },
        },
        "required": ["kind"],
    }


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
    env = {k: v for k, v in os.environ.items() if k not in STRIPPED_ENV}
    env["PYTHONIOENCODING"] = "utf-8"
    return env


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
        raise CliLlmError(_limit_message(limit, result))
    if result is None:
        raise CliLlmError("el CLI no devolvio un evento result")
    if result.get("is_error"):
        status = result.get("api_error_status") or ""
        detail = result.get("result") or ""
        raise CliLlmError(f"claude CLI: {result.get('subtype')} {status} {detail}".strip())
    return result


def _limit_message(info: dict, result: dict | None) -> str:
    """Limite de la suscripcion (ventana de 5 h, semanal...). Se expresa como `rate limit` +
    `retryDelay` para reutilizar el manejo de cuota del orquestador: con espera > 10 min el
    run queda resumible en vez de gastar reintentos."""
    resets = info.get("resetsAt")
    delay = max(0, int(float(resets) - time.time())) if resets else None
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


def build_structured_response(
    raw_text: str,
    structured_output: object,
    tool_names: set[str] | None,
    usage: types.GenerateContentResponseUsageMetadata | None,
    id_prefix: str = "cli",
) -> LlmResponse:
    """Convierte el resultado de un CLI (texto libre o JSON estructurado) en `LlmResponse`."""
    if tool_names is None:  # sin tools: texto libre
        part = types.Part(text=raw_text)
        return LlmResponse(content=types.Content(role="model", parts=[part]),
                           usage_metadata=usage)
    out = structured_output
    if not isinstance(out, dict):
        try:
            out = json.loads(raw_text)
        except (TypeError, json.JSONDecodeError) as exc:
            raise CliLlmError("respuesta del CLI sin JSON estructurado") from exc
    if not isinstance(out, dict):
        raise CliLlmError("respuesta del CLI sin JSON estructurado")
    def _add_call(item: object) -> None:
        if not isinstance(item, dict):
            raise CliLlmError("respuesta tool_calls con elemento invalido")
        name = item.get("tool")
        if name not in tool_names:
            raise CliLlmError(f"el modelo pidio una herramienta desconocida: {name!r}")
        args = item.get("args") if isinstance(item.get("args"), dict) else {}
        parts.append(types.Part(function_call=types.FunctionCall(
            id=f"{id_prefix}-{uuid.uuid4().hex[:12]}", name=name, args=args)))

    parts: list[types.Part] = []
    kind = out.get("kind")
    if kind == "tool_call":
        if out.get("text"):
            parts.append(types.Part(text=str(out["text"])))
        _add_call(out)
    elif kind == "tool_calls":
        calls = out.get("calls")
        if not isinstance(calls, list) or not calls:
            raise CliLlmError("respuesta tool_calls sin lista de llamadas")
        if out.get("text"):
            parts.append(types.Part(text=str(out["text"])))
        for item in calls:
            _add_call(item)
    else:
        parts.append(types.Part(text=str(out.get("text") or "")))
    return LlmResponse(content=types.Content(role="model", parts=parts), usage_metadata=usage)


def to_response(result: dict, tool_names: set[str] | None) -> LlmResponse:
    return build_structured_response(
        str(result.get("result") or ""),
        result.get("structured_output"),
        tool_names,
        _usage(result),
        id_prefix="cli",
    )


# ---------------------------------------------------------------- ejecucion
async def _real_spawn(args: list[str], stdin: str, cwd: str, env: dict,
                      timeout: float) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *args, cwd=cwd, env=env,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(stdin.encode("utf-8")), timeout)
    except BaseException:  # timeout o pausa (cancelacion): no dejar el proceso vivo
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
        raise
    return proc.returncode or 0, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")


NEW_PHASE = ("[sistema]\nEmpieza una fase nueva de este Change Request. Lo anterior en esta "
             "conversacion es tu trabajo en fases previas; sigue el system prompt y el "
             "mensaje de esta fase.")


def _workdir() -> Path:
    """Carpeta vacia y estable para las sesiones guardadas (fuera de cualquier repo)."""
    path = credentials.home() / "claude-cli" / "cwd"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _join(texts: list[str]) -> str:
    return "\n\n".join(t for t in texts if t)


def plan_session(record: dict | None, model: str,
                 texts: list[str]) -> tuple[str, list[str], str, bool]:
    """Decide como hablar con la sesion del rol. `texts`: un bloque por `content` de la fase.

    Devuelve (session_id, argumentos de sesion, stdin, es_nueva):
    - sin registro u otro modelo -> `--session-id` nuevo y toda la fase
    - misma fase y el prefijo ya enviado coincide -> `--resume` y solo lo nuevo
    - otra fase (o la fase se repitio desde cero) -> `--resume` y la fase entera, avisada
    """
    if (record is None or record.get("model") != model
            or record.get("provider") not in (None, "claude_cli")):
        sid = str(uuid.uuid4())
        return sid, ["--session-id", sid], _join(texts), True
    sid = record["session_id"]
    sent = int(record.get("sent") or 0)
    same_phase = bool(texts) and record.get("phase") == cli_sessions.fingerprint(texts[:1])
    if (same_phase and 0 < sent < len(texts)
            and record.get("prefix") == cli_sessions.fingerprint(texts[:sent])):
        return sid, ["--resume", sid], _join(texts[sent:]), False
    return sid, ["--resume", sid], _join([NEW_PHASE, *texts]), False


class ClaudeCliLlm(BaseLlm):
    """`model`: alias del CLI (`sonnet`, `opus`, `haiku`) o id completo."""

    timeout: float = 600.0
    # `--effort` del CLI (low..max); None = el de la sesion por defecto
    effort: str | None = None

    async def generate_content_async(  # type: ignore[override]
        self, llm_request: LlmRequest, stream: bool = False  # noqa: ARG002
    ) -> AsyncGenerator[LlmResponse, None]:
        executable = find_executable()
        if not executable:
            raise CliLlmError("no se encontro el ejecutable `claude` en el PATH")
        names = [d.name for d in declarations(llm_request) if d.name]
        schema = response_schema(names) if names else None
        tool_names = set(names) if names else None
        binding = cli_sessions.current()
        texts = [content_text(c) for c in llm_request.contents]
        with tempfile.TemporaryDirectory(prefix="factory-claude-cli-") as tmp:
            system_file = Path(tmp) / "system-prompt.md"
            system_file.write_text(system_prompt(llm_request), encoding="utf-8")

            async def call(session: list[str] | None, stdin: str, cwd: Path) -> dict:
                run = spawn or _real_spawn
                try:
                    code, out, err = await run(
                        argv(executable, self.model, str(system_file), schema, session,
                             self.effort),
                        stdin, str(cwd), child_env(), self.timeout)
                except asyncio.TimeoutError as exc:
                    raise CliLlmError(
                        f"claude CLI sin respuesta en {int(self.timeout)} s") from exc
                try:
                    return parse_events(out)
                except CliLlmError:
                    if code and not out.strip():
                        raise CliLlmError(
                            f"claude CLI salio con {code}: {err.strip()[:300]}") from None
                    raise

            if binding is None:  # probe / playground: sin sesion guardada
                workdir = Path(tmp) / "cwd"
                workdir.mkdir()
                result = await call(None, render(llm_request.contents), workdir)
                yield to_response(result, tool_names)
                return

            run_dir, role = binding
            sid, session, stdin, new = plan_session(
                cli_sessions.get(run_dir, role), self.model, texts)
            try:
                result = await call(session, stdin, _workdir())
            except CliLlmError as exc:
                if new or "rate limit" in str(exc):
                    raise
                # la sesion guardada ya no existe (o no se pudo reanudar): una nueva
                sid, session, stdin, _new = plan_session(None, self.model, texts)
                result = await call(session, stdin, _workdir())

        response = to_response(result, tool_names)
        sent = [*texts, content_text(response.content)]
        cli_sessions.put(run_dir, role, {
            # el CLI puede reanudar en una copia con otro id: manda el que devuelve
            "session_id": result.get("session_id") or sid,
            "provider": "claude_cli",
            "model": self.model,
            "phase": cli_sessions.fingerprint(texts[:1]),
            "sent": len(sent),
            "prefix": cli_sessions.fingerprint(sent),
        })
        yield response
