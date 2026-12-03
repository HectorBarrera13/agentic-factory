"""Flujo comun de los LLM servidos por un CLI (`ClaudeCliLlm`, `AgyCliLlm`).

`CliLlmBase.generate_content_async` hace, una sola vez para todos los CLI:
1. traducir la peticion de ADK (`Turn`: transcript, system prompt, esquema de respuesta)
2. decidir como hablar con la sesion del rol (`plan_session` -> `SessionPlan`)
3. enviar por un `Transport` (un proceso por turno o un proceso vivo durante la fase)
4. si reanudar fallo por algo que una sesion nueva si arregla, repetir con una nueva
   (cuota, sobrecarga o credenciales fallarian igual: se propagan y la sesion se conserva)
5. guardar el registro de la sesion en `cli-sessions.json` y devolver el `LlmResponse`

Cada CLI define solo lo suyo: como se arma su linea de comandos, como se leen sus eventos,
como se nombra su sesion y que transporte usa.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar, Protocol

from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse

from . import cli_sessions, credentials, errors
from .cli_protocol import (
    NEW_PHASE,
    CliLlmError,
    Spawn,
    content_text,
    crash_error,
    declarations,
    join_texts,
    response_schema,
    system_prompt,
)


@dataclass(frozen=True)
class Turn:
    """Una peticion de ADK ya traducida para un CLI."""

    texts: list[str]  # un bloque por `content` (base de las huellas de sesion)
    system: str  # instrucciones del agente + protocolo + tools
    schema: dict | None  # esquema de respuesta; None = sin tools, texto libre
    tool_names: set[str] | None
    decls: tuple = ()  # FunctionDeclaration originales (para esquemas estrictos por tool)

    @classmethod
    def of(cls, llm_request: LlmRequest) -> Turn:
        found = declarations(llm_request)
        names = [d.name for d in found if d.name]
        return cls(
            texts=[content_text(c) for c in llm_request.contents],
            system=system_prompt(llm_request),
            schema=response_schema(names) if names else None,
            tool_names=set(names) if names else None,
            decls=tuple(found),
        )


@dataclass(frozen=True)
class SessionPlan:
    """Que se envia y a que sesion.

    `session_id`: la sesion a usar; None = la crea el CLI (agy) o no hay sesion (efimera).
    `include_system`: la sesion aun no tiene las instrucciones (CLIs sin system prompt propio).
    `ephemeral`: probe / playground, sin sesion guardada ni carpeta estable.
    """

    session_id: str | None
    body: str
    is_new: bool
    include_system: bool
    ephemeral: bool = False


class Transport(Protocol):
    """Envia un turno al CLI y devuelve su evento `result` ya validado."""

    async def send(self, plan: SessionPlan, effort: str | None) -> dict: ...


class OneShot:
    """Un proceso del CLI por turno: `command(plan, effort) -> (argv, stdin)`."""

    def __init__(
        self,
        label: str,
        spawn: Spawn,
        command: Callable[[SessionPlan, str | None], tuple[list[str], str]],
        parse: Callable[[str], dict],
        env: dict,
        cwd_for: Callable[[SessionPlan], Path],
        timeout: float,
    ):
        self.label, self.spawn, self.command, self.parse = label, spawn, command, parse
        self.env, self.cwd_for, self.timeout = env, cwd_for, timeout

    async def send(self, plan: SessionPlan, effort: str | None) -> dict:
        args, stdin = self.command(plan, effort)
        try:
            code, out, err = await self.spawn(
                args, stdin, str(self.cwd_for(plan)), self.env, self.timeout)
        except asyncio.TimeoutError as exc:
            raise CliLlmError(f"{self.label} sin respuesta en {int(self.timeout)} s") from exc
        try:
            return self.parse(out)
        except CliLlmError as exc:
            surfaced = crash_error(self.label, code, out, err, exc)
            if surfaced is exc:
                raise
            raise surfaced from None


def workdir(name: str) -> Path:
    """Carpeta vacia y estable para las sesiones guardadas (fuera de cualquier repo)."""
    path = credentials.home() / name / "cwd"
    path.mkdir(parents=True, exist_ok=True)
    return path


def scratch_dir(tmp: Path) -> Path:
    """Carpeta vacia de un turno efimero, dentro de su temporal."""
    path = tmp / "cwd"
    path.mkdir(exist_ok=True)
    return path


class CliLlmBase(BaseLlm):
    """Base de los LLM por CLI. `model`: lo que el CLI acepta en `--model`."""

    timeout: float = 600.0
    # `--effort` del CLI (low..max); None = el de la sesion por defecto
    effort: str | None = None

    # id del driver (registro de sesion) y nombre del ejecutable (mensajes)
    provider_id: ClassVar[str]
    command: ClassVar[str]
    # registros de sesion de un formato anterior que esta clase tambien reanuda
    legacy_providers: ClassVar[tuple[str | None, ...]] = ()

    # ------------------------------------------------------------ lo que define cada CLI
    def _executable(self) -> str | None:
        raise NotImplementedError

    def _transport(self, executable: str, turn: Turn,
                   bound: bool) -> AbstractAsyncContextManager[Transport]:
        """El transporte del turno; al salir se limpian sus temporales."""
        raise NotImplementedError

    def _to_response(self, result: dict, tool_names: set[str] | None) -> LlmResponse:
        raise NotImplementedError

    def _result_session(self, result: dict) -> str | None:
        """Id de sesion que devolvio el CLI (puede diferir del enviado)."""
        return None

    def _new_session_id(self) -> str | None:
        """Id de una sesion nueva; None = la crea el CLI y la devuelve."""
        return None

    def _same_model(self, recorded: str) -> bool:
        return recorded == self.model

    async def _send(self, transport: Transport, plan: SessionPlan) -> dict:
        return await transport.send(plan, self.effort)

    async def _discard(self, executable: str, result: dict) -> None:
        """Limpieza tras un turno efimero (p. ej. conversaciones que el CLI guarda)."""

    # ------------------------------------------------------------ flujo comun
    @property
    def label(self) -> str:
        return f"{self.command} CLI"

    def plan_session(self, record: dict | None, texts: list[str]) -> SessionPlan:
        """- sin registro, otro proveedor u otro modelo -> sesion nueva y toda la fase
        - misma fase y el prefijo ya enviado coincide -> reanudar y solo lo nuevo
        - otra fase (o la fase se repitio desde cero) -> reanudar, fase entera avisada"""
        if (record is None
                or record.get("provider") not in (self.provider_id, *self.legacy_providers)
                or not self._same_model(str(record.get("model") or ""))):
            return SessionPlan(self._new_session_id(), join_texts(texts), True, True)
        sid = record["session_id"]
        sent = int(record.get("sent") or 0)
        same_phase = bool(texts) and record.get("phase") == cli_sessions.fingerprint(texts[:1])
        if (same_phase and 0 < sent < len(texts)
                and record.get("prefix") == cli_sessions.fingerprint(texts[:sent])):
            return SessionPlan(sid, join_texts(texts[sent:]), False, False)
        return SessionPlan(sid, join_texts([NEW_PHASE, *texts]), False, True)

    async def generate_content_async(  # type: ignore[override]
        self, llm_request: LlmRequest, stream: bool = False  # noqa: ARG002
    ) -> AsyncGenerator[LlmResponse, None]:
        executable = self._executable()
        if not executable:
            missing = CliLlmError(f"no se encontro el ejecutable `{self.command}` en el PATH")
            raise errors.mark(missing, errors.ErrorKind.NO_CLI)
        turn = Turn.of(llm_request)
        binding = cli_sessions.current()
        async with self._transport(executable, turn, binding is not None) as transport:
            if binding is None:  # probe / playground: sin sesion guardada
                plan = SessionPlan(None, join_texts(turn.texts), True, True, ephemeral=True)
                result = await self._send(transport, plan)
                await self._discard(executable, result)
            else:
                plan = self.plan_session(cli_sessions.get(*binding), turn.texts)
                try:
                    result = await self._send(transport, plan)
                except CliLlmError as exc:
                    if plan.is_new or errors.classify(exc) in errors.KEEPS_SESSION:
                        raise
                    # la sesion guardada ya no existe (o no se pudo reanudar): una nueva
                    plan = self.plan_session(None, turn.texts)
                    result = await self._send(transport, plan)

        response = self._to_response(result, turn.tool_names)
        if binding is not None:
            self._remember(binding, plan, result, turn.texts, response)
        yield response

    def _remember(self, binding: tuple[Path, str], plan: SessionPlan, result: dict,
                  texts: list[str], response: LlmResponse) -> None:
        sid = self._result_session(result) or plan.session_id
        if not sid:
            return
        sent = [*texts, content_text(response.content)]
        cli_sessions.put(*binding, {
            "session_id": sid,
            "provider": self.provider_id,
            "model": self.model,
            "phase": cli_sessions.fingerprint(texts[:1]),
            "sent": len(sent),
            "prefix": cli_sessions.fingerprint(sent),
        })


__all__ = ["CliLlmBase", "OneShot", "SessionPlan", "Transport", "Turn", "scratch_dir", "workdir"]
