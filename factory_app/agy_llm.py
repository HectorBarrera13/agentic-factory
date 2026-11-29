"""Antigravity CLI (`agy`) como LLM "tonto" de ADK: usa la suscripcion, no una API key.

A diferencia de `claude -p`, `agy` no tiene `--tools ""`, `--system-prompt-file`,
`--session-id` ni `--no-session-persistence`. Aqui se aisla para usarlo solo como modelo
(ADK sigue ejecutando las tools acotadas de `tools.py` con sus contratos y auditoria):

- `--settings <archivo>`: `toolPermission: "strict"`, `allowNonWorkspaceAccess: false`,
  `modelProvider: ""`, `disableSlashCommands: true` y `permissions.deny` sobre comandos,
  archivos, web y MCP.
- `--input-format stream-json --output-format stream-json`: prompts NDJSON por stdin (evita
  el limite de ~32k caracteres en Windows) y eventos `init` / `step_update` / `result`.
- `--json-schema <archivo.json>`: obliga a responder `{"kind": "text" | "tool_call", ...}` en
  `result.structured_output`; las llamadas a tool las ejecuta ADK, nunca el CLI.
- `cwd` = carpeta vacia fuera del repo y el hijo NO hereda `GEMINI_API_KEY` ni
  `GOOGLE_API_KEY`.
- Como no hay `--system-prompt-file`, las instrucciones del agente ADK se inyectan como
  encabezado del primer turno (y en cambios de fase).

Guardas: si un `step_update` ejecuta una herramienta sin error (`step_type == "tool"`) o
lanza un subagente (`subagent_info`), o si `result.status != "SUCCESS"`, la respuesta se
rechaza.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile
from collections.abc import AsyncGenerator, Awaitable, Callable
from pathlib import Path
from typing import Any

from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types

from . import cli_sessions, credentials, probe
from .cli_llm import (
    NEW_PHASE,
    CliLlmError,
    Spawn,
    _join,
    _real_spawn,
    build_structured_response,
    content_text,
    declarations,
    render,
    response_schema,
    system_prompt,
)
from .drivers.agy_cli import EFFORTS

EXECUTABLE = "agy"
# El hijo no debe usar claves Gemini API: usa la sesion iniciada de Antigravity.
STRIPPED_ENV = ("GEMINI_API_KEY", "GOOGLE_API_KEY")

STRICT_SETTINGS: dict = {
    "toolPermission": "strict",
    "allowNonWorkspaceAccess": False,
    "modelProvider": "",
    "disableSlashCommands": True,
    "permissions": {
        "deny": [
            "command(*)",
            "read_file(*)",
            "write_file(*)",
            "read_url(*)",
            "execute_url(*)",
            "mcp(*)",
        ],
    },
}

AGY_PREAMBLE = (
    "Ignora las herramientas nativas de Antigravity (archivos, terminal, navegador, subagentes, "
    "MCP): estan bloqueadas. Sigue UNICAMENTE las instrucciones y el protocolo de abajo.\n\n"
)

# Inyectable en tests (misma firma que cli_llm.Spawn); None = subprocess real.
spawn: Spawn | None = None
# Inyectable en tests para sesiones persistentes por fase; None = _PersistentAgySession.
open_session: Callable[..., Any] | None = None
# Inyectable en tests: (executable, conversation_id) -> None.
cleanup: Callable[[str, str], Awaitable[None]] | None = None

_USAGE_KEYS = ("input_tokens", "output_tokens", "cache_read_tokens", "total_tokens")
_STREAM_LINE_LIMIT = 16 * 1024 * 1024
_SESSION_RESOURCE_KEY = "agy_session"


def find_executable() -> str | None:
    return shutil.which(EXECUTABLE)


def child_env() -> dict:
    env = {k: v for k, v in os.environ.items() if k not in STRIPPED_ENV}
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _base_model(model: str) -> str:
    """Quita el sufijo de esfuerzo (`-low`, `-medium`, ...) si existe."""
    for tier in EFFORTS:
        suffix = f"-{tier}"
        if model.endswith(suffix):
            return model[: -len(suffix)]
    return model


def _normalize_model_effort(model: str, effort: str | None) -> tuple[str, str | None]:
    """Si llega un slug con sufijo de esfuerzo junto a `--effort`, usa el slug base para
    evitar el error `conflicts with --effort` de `agy`."""
    return (_base_model(model), effort) if effort else (model, effort)


def argv(
    executable: str,
    model: str,
    settings_file: str,
    schema_file: str | None = None,
    conversation_id: str | None = None,
    effort: str | None = None,
    timeout: float = 600.0,
) -> list[str]:
    """Construye los argumentos de `agy` en modo headless NDJSON."""
    model, effort = _normalize_model_effort(model, effort)
    args = [
        executable,
        "--input-format", "stream-json",
        "--output-format", "stream-json",
        "--model", model,
        "--disable-slash-commands",
        "--settings", settings_file,
        "--print-timeout", f"{int(timeout)}s",
    ]
    if conversation_id:
        args += ["--conversation", conversation_id]
    if effort:
        args += ["--effort", effort]
    if schema_file:
        args += ["--json-schema", schema_file]
    return args


def stream_input(text: str) -> str:
    """Empaqueta un turno para `--input-format stream-json`."""
    return json.dumps({"event": "user", "message": {"content": text}}, ensure_ascii=False) + "\n"


def build_prompt(system_text: str, body: str, include_system: bool) -> str:
    """Inyecta el system prompt del agente ADK al inicio cuando la sesion aun no lo tiene."""
    if include_system and system_text.strip():
        return (
            f"[instrucciones_del_sistema]\n{AGY_PREAMBLE}{system_text.strip()}\n\n"
            f"[conversacion]\n{body}"
        )
    return body


# ---------------------------------------------------------------- salida -> respuesta
def _inspect_event(event: dict, init_conv_id: str | None) -> tuple[str | None, dict | None]:
    """Valida un evento NDJSON de `agy`; devuelve `(init_conv_id, result_payload)`."""
    kind = event.get("event")
    if kind == "init":
        return event.get("conversation_id") or init_conv_id, None
    if kind == "step_update":
        su = event.get("step_update") or {}
        if su.get("subagent_info"):
            raise CliLlmError("el CLI lanzo un subagente propio")
        if su.get("step_type") == "tool" and su.get("state") == "DONE":
            info = su.get("tool_info") or {}
            if not info.get("error"):
                name = su.get("tool_name") or info.get("name") or "?"
                raise CliLlmError(f"el CLI ejecuto la herramienta {name!r}")
    elif kind == "result":
        payload = event.get("result")
        if isinstance(payload, dict):
            return init_conv_id, payload
    return init_conv_id, None


def _validate_result(result: dict | None, init_conv_id: str | None) -> dict:
    if result is None:
        raise CliLlmError("el CLI no devolvio un evento result")
    status = result.get("status") or "ERROR"
    if status != "SUCCESS":
        detail = result.get("error") or result.get("response") or ""
        raise CliLlmError(f"agy CLI: {status} {detail}".strip())
    if not result.get("conversation_id") and init_conv_id:
        return {**result, "conversation_id": init_conv_id}
    return result


def parse_events(stdout: str) -> dict:
    """Valida el stream-json de `agy` y devuelve el payload `result`."""
    result: dict | None = None
    init_conv_id: str | None = None
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        init_conv_id, found = _inspect_event(event, init_conv_id)
        if found is not None:
            result = found
    return _validate_result(result, init_conv_id)


def _usage(result: dict) -> types.GenerateContentResponseUsageMetadata | None:
    usage = result.get("usage") or {}
    if not usage:
        return None
    prompt = int(usage.get("input_tokens") or 0)
    output = int(usage.get("output_tokens") or 0)
    total = int(usage.get("total_tokens") or (prompt + output))
    cached = int(usage.get("cache_read_tokens") or 0)
    return types.GenerateContentResponseUsageMetadata(
        prompt_token_count=prompt,
        candidates_token_count=output,
        total_token_count=total,
        cached_content_token_count=cached,
    )


def to_response(result: dict, tool_names: set[str] | None) -> LlmResponse:
    """Convierte el `result` de `agy` en un `LlmResponse` de ADK."""
    return build_structured_response(
        str(result.get("response") or ""),
        result.get("structured_output"),
        tool_names,
        _usage(result),
        id_prefix="agy",
    )


# ---------------------------------------------------------------- ejecucion y sesion
def _workdir() -> Path:
    """Carpeta vacia y estable para las sesiones guardadas (fuera de cualquier repo)."""
    path = credentials.home() / "agy-cli" / "cwd"
    path.mkdir(parents=True, exist_ok=True)
    return path


def plan_session(
    record: dict | None,
    model: str,
    texts: list[str],
) -> tuple[str | None, str, bool, bool]:
    """Decide como hablar con la conversacion de `agy` del rol.

    Devuelve `(conversation_id, body, is_new, include_system)`:
    - sin registro, otro proveedor u otro modelo -> conversacion nueva (`None`) y toda la fase
    - misma fase y el prefijo ya enviado coincide -> `--conversation <id>` y solo lo nuevo
    - otra fase (o la fase se repitio) -> `--conversation <id>`, fase entera e instrucciones
    """
    if (
        record is None
        or _base_model(str(record.get("model") or "")) != _base_model(model)
        or record.get("provider") != "agy_cli"
    ):
        return None, _join(texts), True, True
    sid = record["session_id"]
    sent = int(record.get("sent") or 0)
    same_phase = bool(texts) and record.get("phase") == cli_sessions.fingerprint(texts[:1])
    if (
        same_phase
        and 0 < sent < len(texts)
        and record.get("prefix") == cli_sessions.fingerprint(texts[:sent])
    ):
        return sid, _join(texts[sent:]), False, False
    return sid, _join([NEW_PHASE, *texts]), False, True


async def _real_cleanup(executable: str, conversation_id: str) -> None:
    """Elimina conversaciones efimeras (`probe`, playground) que `agy` guarda en disco."""
    try:
        proc = await asyncio.create_subprocess_exec(
            executable, "conversations", "clean", "--yes", conversation_id,
            env=child_env(),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            await asyncio.wait_for(proc.wait(), 10.0)
        except BaseException:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
    except OSError:
        pass


class _PersistentAgySession:
    """Proceso `agy --input-format stream-json` vivo durante una fase para evitar el
    arranque en frio (~18-20 s) en cada llamada a herramienta."""

    def __init__(
        self,
        executable: str,
        model: str,
        effort: str | None,
        schema: dict | None,
        conversation_id: str | None,
        cwd: Path,
        timeout: float = 600.0,
        key: tuple[str, str | None, str, str] | None = None,
    ):
        self.executable = executable
        self.model = model
        self.effort = effort
        self.schema = schema
        self.conversation_id = conversation_id
        self.cwd = cwd
        self.timeout = timeout
        schema_key = json.dumps(schema, sort_keys=True) if schema is not None else ""
        self.key = key or (model, effort, schema_key, str(cwd))
        self._tmp: tempfile.TemporaryDirectory[str] | None = None
        self._proc: asyncio.subprocess.Process | None = None
        self._prev_usage: dict[str, int] = {}

    @property
    def alive(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    async def start(self) -> None:
        if self.alive:
            return
        self._tmp = tempfile.TemporaryDirectory(prefix="factory-agy-cli-")
        tmp_dir = Path(self._tmp.name)
        settings_file = tmp_dir / "settings.json"
        settings_file.write_text(json.dumps(STRICT_SETTINGS), encoding="utf-8")
        schema_file: str | None = None
        if self.schema is not None:
            schema_path = tmp_dir / "schema.json"
            schema_path.write_text(json.dumps(self.schema), encoding="utf-8")
            schema_file = str(schema_path)
        self._proc = await asyncio.create_subprocess_exec(
            *argv(
                self.executable,
                self.model,
                str(settings_file),
                schema_file,
                self.conversation_id,
                self.effort,
                self.timeout,
            ),
            cwd=str(self.cwd),
            env=child_env(),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=_STREAM_LINE_LIMIT,
        )

    def _delta_usage(self, payload: dict) -> dict:
        """En sesiones persistentes `agy` reporta usage acumulativo; devuelve el delta."""
        usage = payload.get("usage")
        if not isinstance(usage, dict) or not usage:
            return payload
        delta = dict(usage)
        for k in _USAGE_KEYS:
            cur = int(usage.get(k) or 0)
            prev = self._prev_usage.get(k, 0)
            delta[k] = max(0, cur - prev)
            self._prev_usage[k] = cur
        return {**payload, "usage": delta}

    async def send_turn(self, prompt_text: str, timeout: float) -> dict:
        if not self.alive or self._proc is None or not self._proc.stdin or not self._proc.stdout:
            raise CliLlmError("sesion persistente de agy cerrada")
        proc = self._proc
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        result: dict | None = None
        init_conv_id = self.conversation_id
        try:
            proc.stdin.write(stream_input(prompt_text).encode("utf-8"))
            await asyncio.wait_for(proc.stdin.drain(), max(0.1, deadline - loop.time()))
            while True:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise asyncio.TimeoutError
                raw = await asyncio.wait_for(proc.stdout.readline(), remaining)
                if not raw:
                    err_text = ""
                    if proc.stderr is not None:
                        try:
                            err_bytes = await asyncio.wait_for(proc.stderr.read(), 1.0)
                            err_text = err_bytes.decode("utf-8", "replace").strip()
                        except Exception:  # noqa: BLE001
                            err_text = ""
                    code = proc.returncode
                    await self.aclose()
                    if err_text:
                        code_label = code if code is not None else "?"
                        raise CliLlmError(f"agy CLI salio con {code_label}: {err_text[:300]}")
                    raise CliLlmError("el CLI no devolvio un evento result")
                line = raw.decode("utf-8", "replace").strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                init_conv_id, found = _inspect_event(event, init_conv_id)
                if found is not None:
                    result = found
                    break
            validated = _validate_result(result, init_conv_id)
        except asyncio.TimeoutError as exc:
            await self.aclose()
            raise CliLlmError(f"agy CLI sin respuesta en {int(timeout)} s") from exc
        except CliLlmError:
            await self.aclose()
            raise
        except BaseException:
            await self.aclose()
            raise
        self.conversation_id = validated.get("conversation_id") or self.conversation_id
        return self._delta_usage(validated)

    async def aclose(self) -> None:
        proc, self._proc = self._proc, None
        if proc is not None:
            if proc.stdin is not None:
                try:
                    proc.stdin.close()
                except Exception:  # noqa: BLE001
                    pass
            if proc.returncode is None:
                try:
                    await asyncio.wait_for(proc.wait(), 2.0)
                except Exception:  # noqa: BLE001
                    try:
                        proc.kill()
                        await proc.wait()
                    except Exception:  # noqa: BLE001
                        pass
        self._cleanup_tmp()

    def close_sync(self) -> None:
        proc, self._proc = self._proc, None
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass
        self._cleanup_tmp()

    def _cleanup_tmp(self) -> None:
        tmp, self._tmp = self._tmp, None
        if tmp is not None:
            try:
                tmp.cleanup()
            except Exception:  # noqa: BLE001
                pass


class AgyCliLlm(BaseLlm):
    """`model`: slug devuelto por `agy models` (p. ej. `gemini-3.8-flash`)."""

    timeout: float = 600.0
    effort: str | None = None

    async def generate_content_async(  # type: ignore[override]
        self,
        llm_request: LlmRequest,
        stream: bool = False,  # noqa: ARG002
    ) -> AsyncGenerator[LlmResponse, None]:
        executable = find_executable()
        if not executable:
            raise CliLlmError("no se encontro el ejecutable `agy` en el PATH")
        names = [d.name for d in declarations(llm_request) if d.name]
        schema = response_schema(names) if names else None
        tool_names = set(names) if names else None
        binding = cli_sessions.current()
        texts = [content_text(c) for c in llm_request.contents]
        sys_text = system_prompt(llm_request)

        if binding is None or spawn is not None:
            with tempfile.TemporaryDirectory(prefix="factory-agy-cli-") as tmp:
                tmp_dir = Path(tmp)
                settings_file = tmp_dir / "settings.json"
                settings_file.write_text(json.dumps(STRICT_SETTINGS), encoding="utf-8")
                schema_file: str | None = None
                if schema is not None:
                    schema_path = tmp_dir / "schema.json"
                    schema_path.write_text(json.dumps(schema), encoding="utf-8")
                    schema_file = str(schema_path)

                async def run_once(
                    conversation_id: str | None, prompt_text: str, cwd: Path, effort: str | None
                ) -> dict:
                    run = spawn or _real_spawn
                    try:
                        code, out, err = await run(
                            argv(
                                executable,
                                self.model,
                                str(settings_file),
                                schema_file,
                                conversation_id,
                                effort,
                                self.timeout,
                            ),
                            stream_input(prompt_text),
                            str(cwd),
                            child_env(),
                            self.timeout,
                        )
                    except asyncio.TimeoutError as exc:
                        raise CliLlmError(
                            f"agy CLI sin respuesta en {int(self.timeout)} s"
                        ) from exc
                    try:
                        return parse_events(out)
                    except CliLlmError as exc:
                        if code and err.strip() and (
                            not out.strip() or "no devolvio un evento result" in str(exc)
                        ):
                            raise CliLlmError(
                                f"agy CLI salio con {code}: {err.strip()[:300]}"
                            ) from None
                        raise

                async def call(conversation_id: str | None, prompt_text: str, cwd: Path) -> dict:
                    try:
                        return await run_once(conversation_id, prompt_text, cwd, self.effort)
                    except CliLlmError as exc:
                        if (
                            self.effort
                            and _base_model(self.model) != self.model
                            and "invalid model selection" in str(exc).lower()
                        ):
                            return await run_once(conversation_id, prompt_text, cwd, None)
                        raise

                if binding is None:  # probe / playground: sin sesion guardada en cli-sessions.json
                    workdir = tmp_dir / "cwd"
                    workdir.mkdir()
                    prompt = build_prompt(sys_text, render(llm_request.contents), True)
                    result = await call(None, prompt, workdir)
                    if conv_id := result.get("conversation_id"):
                        if cleanup is not None:
                            await cleanup(executable, conv_id)
                        elif spawn is None:
                            await _real_cleanup(executable, conv_id)
                    yield to_response(result, tool_names)
                    return

                run_dir, role = binding
                sid, body, new, include_sys = plan_session(
                    cli_sessions.get(run_dir, role), self.model, texts
                )
                try:
                    result = await call(sid, build_prompt(sys_text, body, include_sys), _workdir())
                except CliLlmError as exc:
                    if new or probe.classify(exc) in ("QUOTA", "INVALID_KEY"):
                        raise
                    sid, body, _new, include_sys = plan_session(None, self.model, texts)
                    result = await call(sid, build_prompt(sys_text, body, include_sys), _workdir())
        else:
            run_dir, role = binding
            cwd = _workdir()
            schema_key = json.dumps(schema, sort_keys=True) if schema is not None else ""
            expected_key = (self.model, self.effort, schema_key, str(cwd))
            sid, body, new, include_sys = plan_session(
                cli_sessions.get(run_dir, role), self.model, texts
            )

            async def send_persistent(
                conversation_id: str | None,
                prompt_text: str,
                is_new: bool,
                effort_override: str | None,
                store_key: tuple[str, str | None, str, str],
            ) -> dict:
                session = cli_sessions.get_resource(_SESSION_RESOURCE_KEY)
                reuse = (
                    session is not None
                    and session.alive
                    and session.key == store_key
                    and not is_new
                    and conversation_id == session.conversation_id
                )
                if not reuse:
                    if session is not None:
                        cli_sessions.pop_resource(_SESSION_RESOURCE_KEY)
                        await session.aclose()
                    factory = open_session or _PersistentAgySession
                    session = factory(
                        executable,
                        self.model,
                        effort_override,
                        schema,
                        conversation_id,
                        cwd,
                        self.timeout,
                        key=store_key,
                    )
                    await session.start()
                    cli_sessions.set_resource(_SESSION_RESOURCE_KEY, session)
                try:
                    return await session.send_turn(prompt_text, self.timeout)
                except Exception:
                    if cli_sessions.get_resource(_SESSION_RESOURCE_KEY) is session:
                        cli_sessions.pop_resource(_SESSION_RESOURCE_KEY)
                    await session.aclose()
                    raise

            async def call_persistent(
                conversation_id: str | None, prompt_text: str, is_new: bool
            ) -> dict:
                try:
                    return await send_persistent(
                        conversation_id, prompt_text, is_new, self.effort, expected_key
                    )
                except CliLlmError as exc:
                    if (
                        self.effort
                        and _base_model(self.model) != self.model
                        and "invalid model selection" in str(exc).lower()
                    ):
                        return await send_persistent(
                            conversation_id, prompt_text, is_new, None, expected_key
                        )
                    raise

            try:
                result = await call_persistent(
                    sid, build_prompt(sys_text, body, include_sys), new
                )
            except CliLlmError as exc:
                if new or probe.classify(exc) in ("QUOTA", "INVALID_KEY"):
                    raise
                sid, body, new_again, include_sys = plan_session(None, self.model, texts)
                result = await call_persistent(
                    sid, build_prompt(sys_text, body, include_sys), new_again
                )

        response = to_response(result, tool_names)
        conv_id = result.get("conversation_id") or sid
        if conv_id:
            sent = [*texts, content_text(response.content)]
            cli_sessions.put(
                run_dir,
                role,
                {
                    "session_id": conv_id,
                    "provider": "agy_cli",
                    "model": self.model,
                    "phase": cli_sessions.fingerprint(texts[:1]),
                    "sent": len(sent),
                    "prefix": cli_sessions.fingerprint(sent),
                },
            )
        yield response
