"""OpenAI Codex CLI (`codex`): el acceso "cli" de OpenAI. Usa la suscripcion (ChatGPT) o
login del usuario por el binario `codex` (`factory_app.codex_llm`), sin API key."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable

from .base import (
    ConnectionProblem,
    Credentials,
    Driver,
    Http,
    LlmSpec,
    Options,
    require_cli,
    retry_delay_hint,
)
from .caps import OptionCap
from .options import effort

COMMAND = "codex"
# Niveles de `model_reasoning_effort` en Codex CLI (se excluye `ultra` porque delega subtareas).
EFFORTS: tuple[str, ...] = ("minimal", "low", "medium", "high", "xhigh", "max")

# Inyectable en tests: (executable, subcommand_args) -> (returncode, stdout, stderr).
run_cli: Callable[[str, list[str]], tuple[int, str, str]] | None = None


def _real_run_cli(executable: str, args: list[str]) -> tuple[int, str, str]:
    from ..codex_llm import child_env

    proc = subprocess.run(
        [executable, *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
        env=child_env(),
    )
    return proc.returncode or 0, proc.stdout or "", proc.stderr or ""


def parse_models_output(stdout: str) -> list[dict]:
    """Parsea el JSON de `codex debug models` y extrae modelos visibles con su `effort`."""
    try:
        data = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise ValueError("salida JSON invalida de `codex debug models`") from exc
    raw_models = data.get("models") if isinstance(data, dict) else data
    if not isinstance(raw_models, list):
        raise ValueError("formato inesperado en `codex debug models`")

    models: list[dict] = []
    seen: set[str] = set()
    for item in raw_models:
        if not isinstance(item, dict):
            continue
        if item.get("visibility", "list") != "list":
            continue
        slug = str(item.get("slug") or item.get("id") or "").strip()
        if not slug or slug in seen:
            continue
        seen.add(slug)
        label = str(item.get("display_name") or item.get("name") or slug).strip() or slug
        levels_raw = item.get("supported_reasoning_levels") or []
        offered = {
            str(lvl.get("effort")).strip()
            for lvl in levels_raw
            if isinstance(lvl, dict) and lvl.get("effort")
        }
        tiers = tuple(e for e in EFFORTS if e in offered)
        default_lvl = item.get("default_reasoning_level")
        valid_def = isinstance(default_lvl, str) and default_lvl in tiers
        default = str(default_lvl) if valid_def else None
        caps = {"effort": OptionCap(bool(tiers), tiers or None, default, source="provider")}
        models.append({"id": slug, "label": label, "caps": caps})
    return models


def build(model: str, creds: Credentials, options: Options) -> LlmSpec:
    from ..codex_llm import CodexCliLlm

    return CodexCliLlm, {"model": model, "effort": options.get("effort")}


def _check_login(exe: str, runner: Callable[[str, list[str]], tuple[int, str, str]]) -> None:
    code, stdout, stderr = runner(exe, ["login", "status"])
    detail = f"{stdout}\n{stderr}".strip()
    lower = detail.lower()
    if code != 0 or "not logged in" in lower or "logged out" in lower:
        msg = detail[:300] or "sesion de Codex no iniciada; ejecuta `codex login`"
        raise ConnectionProblem("INVALID_KEY", msg)


def fetch_models(http: Http) -> list[dict]:
    """Verifica la sesion (`codex login status`) y lista los modelos de `codex debug models`."""
    exe = require_cli(COMMAND)
    runner = run_cli or _real_run_cli
    try:
        _check_login(exe, runner)
        code, stdout, stderr = runner(exe, ["debug", "models"])
    except subprocess.TimeoutExpired as exc:
        raise ConnectionProblem("UNREACHABLE", "codex tardo demasiado en responder") from exc
    except OSError as exc:
        raise ConnectionProblem("NO_CLI", f"no se pudo ejecutar `{COMMAND}`: {exc}") from exc

    if code == 0 and stdout.strip():
        try:
            models = parse_models_output(stdout)
            if models:
                return models
        except ValueError:
            pass

    # Respaldo para versiones del CLI sin `debug models`: catalogo models.dev de OpenAI.
    fallback = sorted(
        http.catalog_models(), key=lambda m: str(m.get("created") or ""), reverse=True
    )
    if fallback:
        return fallback
    detail = (stderr or stdout).strip()[:300]
    raise ConnectionProblem("ERROR", detail or "codex no devolvio modelos disponibles")


DRIVER = Driver(
    id="codex_cli",
    label="Codex (CLI · suscripción)",
    description="Usa tu sesión iniciada en OpenAI Codex CLI (`codex`), sin API key. "
                "Ejecuta `codex exec` aislado sin herramientas propias.",
    build=build,
    fetch_models=fetch_models,
    # `codex exec` no expone temperatura; el esfuerzo va por `-c model_reasoning_effort=...`
    options=(effort(EFFORTS),),
    catalog="openai",
    variant_of="openai",
    cli_command=COMMAND,
    transient_markers=("server_error", "overloaded", "temporarily unavailable"),
    error_markers={
        "INVALID_KEY": (
            "not logged in",
            "logged out",
            "codex login",
            "invalid_api_key",
            "token expired",
            "session expired",
        ),
        "QUOTA": (
            "usage_limit_reached",
            "usage limit",
            "insufficient_quota",
            "rate_limit_exceeded",
        ),
        "NO_ACCESS": (
            "model_not_found",
            "does not exist or you do not have access",
            "not supported when using codex with a chatgpt account",
        ),
    },
    retry_hint=retry_delay_hint,
)
