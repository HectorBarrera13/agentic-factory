"""Opciones de modelo declaradas por cada driver (temperatura, esfuerzo, ...).

Cada driver dice QUE opciones admite, con su tipo, rango o valores, valor por defecto y
ayuda. Con eso:

- la config se valida (`Option.check`),
- Studio dibuja los controles sin conocer al proveedor (`Option.spec`),
- antes de cada llamada se resuelve que se envia de verdad (`resolve`): el valor pedido
  recortado al rango nativo, sin las opciones que el modelo rechazo en su prueba y sin las
  que una regla del driver desactiva (p. ej. Anthropic ignora la temperatura con esfuerzo).

Una opcion que el driver no declara se conserva en la config pero no se envia: un rol
puede heredar una opcion pensada para otro proveedor sin romper nada.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

Scalar = bool | float | int | str

# palabras que, junto al nombre de la opcion, delatan que el proveedor la rechazo
REJECTION_WORDS = ("unsupported", "not support", "does not support", "only the default",
                   "deprecated", "not allowed", "invalid")


@dataclass(frozen=True)
class Preset:
    label: str
    value: Scalar


@dataclass(frozen=True)
class Option:
    key: str
    label: str
    kind: Literal["number", "choice", "bool"]
    # valor si nadie lo elige; None = no se envia salvo que se elija
    default: Scalar | None = None
    help: str = ""
    # number: rango nativo (se recorta al enviar), paso y rango aceptado en la config
    min: float | None = None
    max: float | None = None
    step: float | None = None
    accept: tuple[float, float] | None = None
    # choice: valores posibles, su texto y el valor que significa "no enviar nada"
    choices: tuple[str, ...] = ()
    choice_labels: Mapping[str, str] = field(default_factory=dict)
    unset: str | None = None
    presets: tuple[Preset, ...] = ()
    # campo de GenerateContentConfig de ADK; None = el driver lo traduce en su `build`
    config_field: str | None = None
    # textos del error del proveedor que nombran esta opcion (por defecto, su clave)
    error_terms: tuple[str, ...] = ()

    def check(self, value: Any) -> Scalar:
        """Valida un valor de la config (ValueError con un motivo legible)."""
        if self.kind == "bool":
            if not isinstance(value, bool):
                raise ValueError(f"{self.key}: debe ser true o false")
            return value
        if self.kind == "number":
            if isinstance(value, bool) or not isinstance(value, int | float):
                raise ValueError(f"{self.key}: debe ser un numero")
            lo, hi = self.accept or (self.min, self.max)
            if (lo is not None and value < lo) or (hi is not None and value > hi):
                raise ValueError(f"{self.key}: fuera de rango ({lo}–{hi})")
            return float(value)
        if value not in self.choices:
            raise ValueError(f"{self.key}: valor {value!r} no valido ({', '.join(self.choices)})")
        return value

    def to_send(self, value: Any) -> Scalar | None:
        """Lo que se envia para `value` (None = nada): recortado al rango nativo."""
        try:
            value = self.check(value)
        except ValueError:
            return None
        if self.kind == "number":
            lo = self.min if self.min is not None else value
            hi = self.max if self.max is not None else value
            return min(max(value, lo), hi)
        if self.kind == "choice" and value == self.unset:
            return None
        return value

    def rejected_by(self, text: str) -> bool:
        """El mensaje de error dice que el proveedor no acepta esta opcion."""
        t = text.lower()
        terms = self.error_terms or (self.key,)
        return any(term in t for term in terms) and any(w in t for w in REJECTION_WORDS)

    def spec(self) -> dict:
        """Descripcion para Studio (solo datos: la UI no sabe de proveedores)."""
        out: dict[str, Any] = {"key": self.key, "label": self.label, "kind": self.kind,
                               "default": self.default, "help": self.help}
        if self.kind == "number":
            out.update(min=self.min, max=self.max, step=self.step,
                       presets=[{"label": p.label, "value": p.value} for p in self.presets])
        if self.kind == "choice":
            out.update(choices=[{"value": c, "label": self.choice_labels.get(c, c)}
                                for c in self.choices], unset=self.unset)
        return out


@dataclass(frozen=True)
class Rule:
    """Si `when` cumple `op value`, la opcion `disables` no se envia (con su motivo)."""

    when: str
    op: Literal["==", "!="]
    value: Scalar
    disables: str
    reason: str

    def active(self, values: Mapping[str, Any]) -> bool:
        if self.when not in values:
            return False
        equal = values[self.when] == self.value
        return equal if self.op == "==" else not equal

    def spec(self) -> dict:
        return {"when": self.when, "op": self.op, "value": self.value,
                "disables": self.disables, "reason": self.reason}


@dataclass(frozen=True)
class Resolved:
    requested: dict[str, Any]  # lo pedido (config + defaults del driver)
    effective: dict[str, Scalar]  # lo que se envia
    notes: dict[str, str]  # por que una opcion pedida no se envia


def resolve(options: tuple[Option, ...], rules: tuple[Rule, ...], requested: Mapping[str, Any],
            unsupported: set[str] | frozenset[str] = frozenset()) -> Resolved:
    declared = {o.key: o for o in options}
    asked = {o.key: o.default for o in options if o.default is not None}
    asked.update({k: v for k, v in requested.items() if v is not None})
    effective: dict[str, Scalar] = {}
    notes: dict[str, str] = {}
    for key, value in asked.items():
        opt = declared.get(key)
        if opt is None:
            notes[key] = "este proveedor no la admite"
        elif key in unsupported:
            notes[key] = "el modelo la rechazo en su prueba"
        elif (sent := opt.to_send(value)) is not None:
            effective[key] = sent
        elif opt.kind != "choice" or value != opt.unset:
            notes[key] = "valor no valido para este proveedor"
    for rule in rules:
        if rule.disables in effective and rule.active(effective):
            effective.pop(rule.disables)
            notes[rule.disables] = rule.reason
    return Resolved(dict(asked), effective, notes)


# ---------------------------------------------------------------- opciones comunes
DEFAULT_TEMPERATURE = 0.2


def temperature(native_max: float) -> Option:
    """Temperatura estandar: la config acepta 0–2 y se recorta al rango del proveedor."""
    return Option(
        key="temperature",
        label="Temperatura",
        kind="number",
        default=DEFAULT_TEMPERATURE,
        help="Baja = respuestas más estables; los roles de la fábrica son deterministas.",
        min=0.0,
        max=native_max,
        step=0.05,
        accept=(0.0, 2.0),
        presets=(Preset("Determinista", 0.0), Preset("Bajo", 0.2), Preset("Equilibrado", 0.7)),
        config_field="temperature",
        error_terms=("temperature",),
    )


# Escala `low..max` de `--effort`/`output_config.effort` (Claude API, `claude`, `agy`)
EFFORT_SCALE: tuple[str, ...] = ("low", "medium", "high", "xhigh", "max")

EFFORT_LABELS = {"default": "Por defecto", "none": "Sin razonar", "minimal": "Mínimo",
                 "low": "Bajo", "medium": "Medio", "high": "Alto", "xhigh": "Muy alto",
                 "max": "Máximo"}


def effort(levels: tuple[str, ...]) -> Option:
    """Esfuerzo de razonamiento: los niveles que acepta la API del driver (cada modelo
    admite una parte, ver caps.py). "default" = no enviar nada (lo decide el modelo)."""
    return Option(
        key="effort",
        label="Esfuerzo",
        kind="choice",
        default="default",
        help="Cuánto razona el modelo antes de responder: más esfuerzo = más tokens y tiempo.",
        choices=("default", *levels),
        choice_labels={c: EFFORT_LABELS.get(c, c) for c in ("default", *levels)},
        unset="default",
        error_terms=("effort", "reasoning", "thinking"),
    )
