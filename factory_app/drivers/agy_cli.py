"""Antigravity CLI (`agy`): el acceso "cli" de Google Gemini. Usa la suscripcion o login
del usuario por el binario `agy` (`factory_app.agy_llm`), sin API key."""

from __future__ import annotations

import re
import shutil
import subprocess
from collections.abc import Callable

from .base import ConnectionProblem, Credentials, Driver, Http, LlmSpec, Options, retry_delay_hint
from .caps import OptionCap
from .options import effort

COMMAND = "agy"
# niveles de `agy --effort` (`agy --help`)
EFFORTS = ("low", "medium", "high", "xhigh", "max")

# Inyectable en tests: (executable) -> (returncode, stdout, stderr).
run_models: Callable[[str], tuple[int, str, str]] | None = None


def _real_run_models(executable: str) -> tuple[int, str, str]:
    from ..agy_llm import child_env

    proc = subprocess.run(
        [executable, "models"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
        env=child_env(),
    )
    return proc.returncode or 0, proc.stdout or "", proc.stderr or ""


_EFFORT_LABEL_RE = re.compile(rf"\s*\((?:{'|'.join(EFFORTS)})\)\s*$", re.IGNORECASE)


def _split_effort(slug: str) -> tuple[str, str] | None:
    for tier in EFFORTS:
        suffix = f"-{tier}"
        if slug.endswith(suffix):
            return slug[: -len(suffix)], tier
    return None


def parse_models_output(stdout: str) -> list[dict]:
    """Parsea la salida `slug<TAB>Label` de `agy models` e infiere `caps['effort']`.

    Las familias con multiples niveles (`-low`, `-medium`, `-high`...) se agrupan en un
    unico modelo base (`gemini-4-hydrogen`) para no duplicar opciones ni entrar en conflicto
    con `--effort`. Los modelos con una sola variante o sin sufijo conservan su slug exacto
    y marcan `effort` como no configurable.
    """
    entries: list[tuple[str, str]] = []
    tiers_by_base: dict[str, set[str]] = {}
    for line in stdout.splitlines():
        if "\t" not in line:
            continue
        slug, label = (part.strip() for part in line.split("\t", 1))
        if not slug:
            continue
        entries.append((slug, label or slug))
        if split := _split_effort(slug):
            base, tier = split
            tiers_by_base.setdefault(base, set()).add(tier)

    models: list[dict] = []
    seen_bases: set[str] = set()
    for slug, label in entries:
        split = _split_effort(slug)
        if split and len(tiers_by_base.get(split[0], ())) > 1:
            base, _tier = split
            if base in seen_bases:
                continue
            seen_bases.add(base)
            tiers = tuple(e for e in EFFORTS if e in tiers_by_base[base])
            clean_label = _EFFORT_LABEL_RE.sub("", label).strip() or base
            caps = {"effort": OptionCap(True, tiers, source="provider")}
            models.append({"id": base, "label": clean_label, "caps": caps})
        else:
            caps = {"effort": OptionCap(False, source="provider")}
            models.append({"id": slug, "label": label, "caps": caps})
    return models


def build(model: str, creds: Credentials, options: Options) -> LlmSpec:
    from ..agy_llm import AgyCliLlm

    return AgyCliLlm, {"model": model, "effort": options.get("effort")}


def fetch_models(http: Http) -> list[dict]:
    """Lista los modelos reales disponibles en `agy models`."""
    exe = shutil.which(COMMAND)
    if not exe:
        raise ConnectionProblem("NO_CLI", f"no se encontro el ejecutable `{COMMAND}` en el PATH")
    runner = run_models or _real_run_models
    try:
        code, stdout, stderr = runner(exe)
    except subprocess.TimeoutExpired as exc:
        raise ConnectionProblem("UNREACHABLE", "agy models tardo demasiado en responder") from exc
    except OSError as exc:
        raise ConnectionProblem("NO_CLI", f"no se pudo ejecutar `{COMMAND}`: {exc}") from exc

    if code != 0:
        detail = (stderr or stdout).strip()[:300]
        lower = detail.lower()
        if any(tok in lower for tok in ("authentication required", "not authenticated", "login")):
            raise ConnectionProblem("INVALID_KEY", detail or "sesion de agy no iniciada")
        raise ConnectionProblem("ERROR", detail or f"agy models salio con {code}")

    models = parse_models_output(stdout)
    if not models:
        raise ConnectionProblem("ERROR", "agy models no devolvio modelos")
    return models


DRIVER = Driver(
    id="agy_cli",
    label="Antigravity (CLI · suscripción)",
    description="Usa tu sesión iniciada en Antigravity CLI (`agy`), sin API key. "
                "Ejecuta turnos en modo headless estricto con herramientas nativas bloqueadas.",
    build=build,
    fetch_models=fetch_models,
    # `agy` no expone temperatura; el esfuerzo va por `--effort`
    options=(effort(EFFORTS),),
    catalog=None,
    variant_of="gemini",
    cli_command=COMMAND,
    transient_markers=("resource_exhausted", "overloaded", "high demand"),
    error_markers={
        "INVALID_KEY": ("authentication required", "not authenticated"),
        "QUOTA": ("resource_exhausted", "credits", "quota"),
    },
    retry_hint=retry_delay_hint,
)
