"""OpenAI Codex CLI (`codex exec`) como LLM "tonto" de ADK: usa la suscripcion, no una API key.

Al igual que `claude -p` y `agy`, `codex` trae su propio arnes de agente (shell, edicion de
archivos, web, MCP, reglas). Aqui se aisla por completo para usarlo solo como modelo (ADK
sigue ejecutando las tools acotadas de `tools.py` con sus contratos y auditoria):

- `-C <carpeta_vacia>` fuera del repo + `--skip-git-repo-check`, `-s read-only`, `-a never`,
  `--ignore-user-config`, `--ignore-rules`, `-c mcp_servers={}` y `--disable shell_tool` /
  `unified_exec` / `view_image`.
- El proceso hijo NO hereda `OPENAI_API_KEY` (usa la sesion iniciada de ChatGPT / Codex).
- `--output-schema <schema.json>`: exige un JSON Schema estricto de OpenAI (`additionalProperties:
  false` y todas las propiedades en `required`) con `kind: "text" | "tool_call" | "tool_calls"`.
- `--json` con prompt por stdin (`-`): evita el limite de ~32k caracteres en Windows y emite
  eventos JSONL (`thread.started`, `item.completed`, `turn.completed`).
- Sesiones por (CR, rol): primer turno `codex exec`, siguientes `codex exec resume <thread_id>`;
  los probes/playground usan `--ephemeral` sin persistir nada en disco.

Guardas: si `codex` llega a emitir un item de herramienta propia (`command_execution`,
`file_change`, `mcp_tool_call`, `web_search`, `collab_tool_call`, `subagent`), la respuesta
se rechaza con `CliLlmError`.
"""

from __future__ import annotations

import json
import shutil
import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from google.adk.models.llm_response import LlmResponse
from google.genai import types

from . import cli_protocol, errors
from .cli_base import CliLlmBase, OneShot, SessionPlan, Turn, scratch_dir, workdir
from .cli_protocol import CliLlmError, Spawn, build_structured_response, real_spawn
from .drivers.codex_cli import COMMAND

EXECUTABLE = COMMAND
# Sin claves de API: el CLI debe usar la suscripcion iniciada (`codex login`).
STRIPPED_ENV = ("OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_ORG_ID", "OPENAI_PROJECT_ID")
DISABLED_FEATURES = ("shell_tool", "unified_exec", "view_image")
FORBIDDEN_ITEMS = frozenset({
    "command_execution",
    "file_change",
    "mcp_tool_call",
    "web_search",
    "collab_tool_call",
    "subagent",
})

CODEX_PREAMBLE = (
    "Ignora cualquier herramienta nativa del entorno (shell, archivos, imagenes, web, MCP): "
    "estan desactivadas. Sigue UNICAMENTE las instrucciones y el protocolo JSON de abajo.\n\n"
)

# Inyectable en tests (ver `cli_protocol.Spawn`); None = subprocess real.
spawn: Spawn | None = None


def find_executable() -> str | None:
    return shutil.which(EXECUTABLE)


def child_env() -> dict:
    return cli_protocol.child_env(STRIPPED_ENV)


# ---------------------------------------------------------------- esquema estricto OpenAI
def _decl_raw_schema(decl: types.FunctionDeclaration) -> dict:
    if decl.parameters_json_schema:
        return dict(decl.parameters_json_schema)
    if decl.parameters:
        return decl.parameters.model_dump(mode="json", by_alias=True, exclude_none=True)
    return {"type": "object", "properties": {}}


def _nullable(schema: dict) -> dict:
    t = schema.get("type")
    is_scalar = isinstance(t, str) and t not in ("object", "array")
    if is_scalar and "enum" not in schema and "anyOf" not in schema:
        return {**schema, "type": [t, "null"]}
    return {"anyOf": [schema, {"type": "null"}]}


def _strict_node(schema: dict) -> dict | None:
    """Convierte un nodo JSON Schema al subconjunto estricto de OpenAI (`strict: true`).
    Devuelve None si contiene un `object` abierto sin `properties` conocidas."""
    if not isinstance(schema, dict):
        return None
    if "anyOf" in schema:
        branches = []
        for b in schema["anyOf"]:
            sb = _strict_node(b)
            if sb is None:
                return None
            branches.append(sb)
        return {"anyOf": branches}
    t = schema.get("type")
    if t == "object" or ("properties" in schema and t is None):
        props = schema.get("properties")
        if not isinstance(props, dict):
            return None
        if not props and schema.get("additionalProperties") not in (None, False):
            return None
        req_orig = set(schema.get("required") or ())
        strict_props: dict[str, Any] = {}
        for k, v in props.items():
            sv = _strict_node(v)
            if sv is None:
                return None
            strict_props[k] = sv if k in req_orig else _nullable(sv)
        return {
            "type": "object",
            "properties": strict_props,
            "required": list(strict_props.keys()),
            "additionalProperties": False,
        }
    if t == "array":
        items = _strict_node(schema.get("items") or {"type": "string"})
        if items is None:
            return None
        return {"type": "array", "items": items}
    if isinstance(t, str):
        keep = {k: v for k, v in schema.items() if k in ("type", "description", "enum")}
        return keep
    if "enum" in schema:
        return {"type": "string", "enum": list(schema["enum"])}
    return None


def strict_response_schema(decls: tuple[types.FunctionDeclaration, ...]) -> dict | None:
    """Esquema JSON estricto para `codex exec --output-schema` compatible con `PROTOCOL`.

    Si todas las tools tienen esquemas de objetos cerrados (caso normal en ADK), valida `args`
    con tipos reales; si alguna tuviera un dict libre, cae en `args_json` (string JSON)."""
    names = [d.name for d in decls if d.name]
    if not names:
        return None

    per_tool_args: list[tuple[str, dict]] = []
    open_object = False
    for d in decls:
        if not d.name:
            continue
        strict_args = _strict_node(_decl_raw_schema(d))
        if strict_args is None or strict_args.get("type") != "object":
            open_object = True
            break
        per_tool_args.append((d.name, strict_args))

    if open_object:
        call_item = {
            "type": "object",
            "properties": {
                "tool": {"type": "string", "enum": names},
                "args_json": {"type": "string"},
            },
            "required": ["tool", "args_json"],
            "additionalProperties": False,
        }
        return {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": ["text", "tool_call", "tool_calls"]},
                "text": {"type": ["string", "null"]},
                "tool": {"anyOf": [{"type": "string", "enum": names}, {"type": "null"}]},
                "args_json": {"type": ["string", "null"]},
                "calls": {"anyOf": [{"type": "array", "items": call_item}, {"type": "null"}]},
            },
            "required": ["kind", "text", "tool", "args_json", "calls"],
            "additionalProperties": False,
        }

    unique_args: list[dict] = []
    seen_keys: set[str] = set()
    call_branches: list[dict] = []
    for name, s_args in per_tool_args:
        sig = json.dumps(s_args, sort_keys=True)
        if sig not in seen_keys:
            seen_keys.add(sig)
            unique_args.append(s_args)
        call_branches.append({
            "type": "object",
            "properties": {
                "tool": {"type": "string", "enum": [name]},
                "args": s_args,
            },
            "required": ["tool", "args"],
            "additionalProperties": False,
        })

    return {
        "type": "object",
        "properties": {
            "kind": {"type": "string", "enum": ["text", "tool_call", "tool_calls"]},
            "text": {"type": ["string", "null"]},
            "tool": {"anyOf": [{"type": "string", "enum": names}, {"type": "null"}]},
            "args": {"anyOf": [*unique_args, {"type": "null"}]},
            "calls": {
                "anyOf": [
                    {"type": "array", "items": {"anyOf": call_branches}},
                    {"type": "null"},
                ]
            },
        },
        "required": ["kind", "text", "tool", "args", "calls"],
        "additionalProperties": False,
    }


def _clean_args(raw_args: object, required_keys: set[str] | None) -> dict:
    if not isinstance(raw_args, dict):
        return {}
    if required_keys is None:
        return dict(raw_args)
    return {k: v for k, v in raw_args.items() if v is not None or k in required_keys}


def _parse_args_json(raw: object) -> dict:
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise CliLlmError("args_json del CLI no es un objeto JSON valido") from exc
    if not isinstance(parsed, dict):
        raise CliLlmError("args_json del CLI debe ser un objeto JSON")
    return parsed


def normalize_structured_output(
    raw_text: str, decls: tuple[types.FunctionDeclaration, ...]
) -> dict | None:
    """Limpia los campos `null` impuestos por el modo estricto de OpenAI antes de pasarlo a
    `build_structured_response`."""
    try:
        data = json.loads(raw_text)
    except (TypeError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    req_by_tool: dict[str, set[str]] = {}
    for d in decls:
        if d.name:
            req_by_tool[d.name] = set(_decl_raw_schema(d).get("required") or ())

    out: dict[str, Any] = {"kind": data.get("kind")}
    if data.get("text") is not None:
        out["text"] = data["text"]
    if data.get("tool") is not None:
        tool_name = str(data["tool"])
        out["tool"] = tool_name
        if "args_json" in data and "args" not in data:
            out["args"] = _parse_args_json(data.get("args_json"))
        else:
            out["args"] = _clean_args(data.get("args"), req_by_tool.get(tool_name))
    if isinstance(data.get("calls"), list):
        cleaned_calls = []
        for item in data["calls"]:
            if isinstance(item, dict):
                t_name = str(item.get("tool") or "")
                c_args = (
                    _parse_args_json(item.get("args_json"))
                    if "args_json" in item and "args" not in item
                    else _clean_args(item.get("args"), req_by_tool.get(t_name))
                )
                cleaned_calls.append({"tool": item.get("tool"), "args": c_args})
            else:
                cleaned_calls.append(item)
        out["calls"] = cleaned_calls
    return out


# ---------------------------------------------------------------- invocacion
def argv(
    executable: str,
    model: str,
    cwd: str,
    schema_file: str | None = None,
    session_id: str | None = None,
    ephemeral: bool = False,
    effort: str | None = None,
) -> list[str]:
    """Construye los argumentos de `codex exec` / `codex exec resume` en modo aislado."""
    args = [executable, "-C", cwd, "-s", "read-only", "-a", "never", "exec"]
    resuming = bool(session_id and not ephemeral)
    if resuming:
        args.append("resume")
    args += [
        "--skip-git-repo-check",
        "--ignore-user-config",
        "--ignore-rules",
        "-c", "mcp_servers={}",
    ]
    for feat in DISABLED_FEATURES:
        args += ["--disable", feat]
    if ephemeral:
        args.append("--ephemeral")
    if model:
        args += ["--model", model]
    if effort:
        args += ["-c", f"model_reasoning_effort={effort}"]
    if schema_file:
        args += ["--output-schema", schema_file]
    args.append("--json")
    if resuming and session_id:
        args.append(session_id)
    args.append("-")
    return args


def build_prompt(system_text: str, body: str, include_system: bool) -> str:
    """Inyecta el system prompt del agente ADK cuando la sesion de Codex aun no lo tiene."""
    if include_system and system_text.strip():
        return (
            f"[instrucciones_del_sistema]\n{CODEX_PREAMBLE}{system_text.strip()}\n\n"
            f"[conversacion]\n{body}"
        )
    return body


# ---------------------------------------------------------------- salida -> respuesta
_STATUS_KINDS = {
    401: (errors.ErrorKind.INVALID_KEY, False),
    403: (errors.ErrorKind.NO_ACCESS, False),
    404: (errors.ErrorKind.NO_ACCESS, False),
    429: (errors.ErrorKind.QUOTA, True),
    503: (errors.ErrorKind.QUOTA, True),
    529: (errors.ErrorKind.QUOTA, True),
}


def _annotate_error(raw_message: str) -> CliLlmError:
    """Extrae detalle/codigo HTTP si el error de Codex viene envuelto en JSON de la API."""
    status: int | None = None
    retry_after: int | None = None
    code_str = ""
    detail = raw_message.strip()
    try:
        parsed = json.loads(detail)
        if isinstance(parsed, dict):
            if isinstance(parsed.get("status"), int):
                status = parsed["status"]
            err_obj = parsed.get("error")
            if isinstance(err_obj, dict):
                code_str = str(err_obj.get("code") or err_obj.get("type") or "")
                msg = str(err_obj.get("message") or "")
                if isinstance(err_obj.get("resets_in_seconds"), int | float):
                    retry_after = max(0, int(err_obj["resets_in_seconds"]))
                if msg:
                    detail = f"{code_str} {msg}".strip()
    except json.JSONDecodeError:
        pass

    hint = f" retryDelay: {retry_after}s" if retry_after is not None else ""
    exc = CliLlmError(f"codex CLI: {status or ''} {detail}{hint}".strip())
    if status in _STATUS_KINDS:
        kind, transient = _STATUS_KINDS[status]
        errors.mark(exc, kind, transient=transient, retry_after=retry_after)
    elif code_str in {"usage_limit_reached", "rate_limit_exceeded", "insufficient_quota"}:
        errors.mark(exc, errors.ErrorKind.QUOTA, transient=True, retry_after=retry_after)
    elif retry_after is not None:
        errors.mark(exc, retry_after=retry_after)
    return exc


def parse_events(stdout: str) -> dict:
    """Valida el stream JSONL de `codex exec --json` y devuelve el resultado consolidado."""
    thread_id: str | None = None
    messages: list[str] = []
    usage: dict | None = None
    completed = False
    last_error: str | None = None

    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        if kind == "thread.started":
            thread_id = event.get("thread_id") or thread_id
        elif kind in ("item.started", "item.updated", "item.completed"):
            item = event.get("item") or {}
            itype = item.get("type")
            if itype in FORBIDDEN_ITEMS:
                raise CliLlmError(f"el CLI ejecuto una herramienta propia ({itype})")
            if kind == "item.completed" and itype == "agent_message":
                text = item.get("text")
                if isinstance(text, str):
                    messages.append(text)
        elif kind == "error":
            if isinstance(event.get("message"), str):
                last_error = event["message"]
        elif kind == "turn.failed":
            err = event.get("error") or {}
            if isinstance(err, dict) and isinstance(err.get("message"), str):
                last_error = err["message"]
            raise _annotate_error(last_error or "turn.failed")
        elif kind == "turn.completed":
            completed = True
            if isinstance(event.get("usage"), dict):
                usage = event["usage"]

    if not completed:
        if last_error:
            raise _annotate_error(last_error)
        raise CliLlmError("el CLI no devolvio un evento result (turn.completed)")

    final_text = messages[-1] if messages else ""
    return {
        "thread_id": thread_id,
        "text": final_text,
        "usage": usage or {},
    }


def _usage(result: dict) -> types.GenerateContentResponseUsageMetadata | None:
    usage = result.get("usage") or {}
    if not usage:
        return None
    prompt = int(usage.get("input_tokens") or 0)
    output = int(usage.get("output_tokens") or 0)
    cached = int(usage.get("cached_input_tokens") or 0)
    return types.GenerateContentResponseUsageMetadata(
        prompt_token_count=prompt,
        candidates_token_count=output,
        total_token_count=prompt + output,
        cached_content_token_count=cached,
    )


def to_response(
    result: dict,
    tool_names: set[str] | None,
    decls: tuple[types.FunctionDeclaration, ...] = (),
) -> LlmResponse:
    raw_text = str(result.get("text") or "")
    structured = result.get("structured_output")
    if structured is None and tool_names is not None:
        structured = normalize_structured_output(raw_text, decls)
    return build_structured_response(
        raw_text,
        structured,
        tool_names,
        _usage(result),
        id_prefix="codex",
    )


class CodexCliLlm(CliLlmBase):
    """`model`: slug devuelto por `codex debug models` o del catalogo OpenAI."""

    provider_id = "codex_cli"
    command = EXECUTABLE

    def _executable(self) -> str | None:
        return find_executable()

    def _result_session(self, result: dict) -> str | None:
        return result.get("thread_id")

    def _to_response(self, result: dict, tool_names: set[str] | None) -> LlmResponse:
        return to_response(result, tool_names)

    @asynccontextmanager
    async def _transport(
        self, executable: str, turn: Turn, bound: bool  # noqa: ARG002
    ) -> AsyncIterator[OneShot]:
        with tempfile.TemporaryDirectory(prefix="factory-codex-cli-") as tmp:
            tmp_dir = Path(tmp)
            schema_file: str | None = None
            strict_schema = strict_response_schema(turn.decls) if turn.tool_names else None
            if strict_schema is not None:
                schema_path = tmp_dir / "schema.json"
                schema_path.write_text(json.dumps(strict_schema), encoding="utf-8")
                schema_file = str(schema_path)

            def cwd_for(plan: SessionPlan) -> Path:
                return scratch_dir(tmp_dir) if plan.ephemeral else workdir("codex-cli")

            def command(plan: SessionPlan, effort: str | None) -> tuple[list[str], str]:
                prompt = build_prompt(turn.system, plan.body, plan.include_system)
                sid = None if plan.is_new else plan.session_id
                return (
                    argv(
                        executable,
                        self.model,
                        str(cwd_for(plan)),
                        schema_file=schema_file,
                        session_id=sid,
                        ephemeral=plan.ephemeral,
                        effort=effort,
                    ),
                    prompt,
                )

            def parse(stdout: str) -> dict:
                res = parse_events(stdout)
                if turn.tool_names is not None:
                    res["structured_output"] = normalize_structured_output(
                        str(res.get("text") or ""), turn.decls
                    )
                return res

            yield OneShot(
                self.label,
                spawn or real_spawn,
                command,
                parse,
                child_env(),
                cwd_for,
                self.timeout,
            )
