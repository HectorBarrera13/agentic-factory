"""Protocolo compartido de los LLM "tontos" servidos por un CLI (`claude -p`, `agy`).

El CLI se usa solo como modelo: ADK ejecuta las tools. Aqui vive lo que no depende del CLI:
- request de ADK -> system prompt (instrucciones + protocolo + tools) y transcript etiquetado
- esquema JSON de respuesta (`text` | `tool_call` | `tool_calls`) -> `LlmResponse` de ADK
- error comun (`CliLlmError`), el lanzador de procesos inyectable y el entorno del hijo
"""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from collections.abc import Awaitable, Callable, Iterable

from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types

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

# (argv, stdin, cwd, env, timeout) -> (returncode, stdout, stderr); `real_spawn` o un falso.
Spawn = Callable[[list[str], str, str, dict, float], Awaitable[tuple[int, str, str]]]


class CliLlmError(RuntimeError):
    """El CLI fallo o se salio del modo "modelo". Si quien la lanza sabe el tipo de fallo lo
    anota con `errors.mark`; si no, el texto conserva el mensaje original para que
    `errors.classify` / `errors.is_transient` reconozcan limites, cuota y credenciales."""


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


def child_env(stripped: Iterable[str]) -> dict:
    """Entorno del hijo sin las claves de API: el CLI debe usar la sesion iniciada."""
    drop = set(stripped)
    env = {k: v for k, v in os.environ.items() if k not in drop}
    env["PYTHONIOENCODING"] = "utf-8"
    return env


async def real_spawn(args: list[str], stdin: str, cwd: str, env: dict,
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


def join_texts(texts: list[str]) -> str:
    return "\n\n".join(t for t in texts if t)


def crash_error(label: str, code: int, out: str, err: str, exc: CliLlmError) -> CliLlmError:
    """Error de un CLI que salio con codigo != 0: el motivo real suele estar solo en stderr
    (p. ej. "Invalid API key"), aunque antes emitiera algun evento (`init`)."""
    if not code:
        return exc
    detail = err.strip()[:300]
    if not out.strip() or (detail and "no devolvio un evento result" in str(exc)):
        return CliLlmError(f"{label} salio con {code}: {detail}")
    if detail:  # fallo con su propio motivo (limite, permisos...): se conserva y se suma
        return CliLlmError(f"{exc} ({label} salio con {code}: {detail})")
    return exc
