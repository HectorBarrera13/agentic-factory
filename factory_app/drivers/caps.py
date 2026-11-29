"""Capacidades de un MODELO concreto para las opciones de su driver.

El driver declara lo que su API admite (todas las opciones y niveles posibles). Cada modelo
admite una parte: Claude Sonnet 5.5 tiene esfuerzo low..max y no acepta temperatura; un
GPT tiene temperatura y otros niveles. Esas capacidades salen de varias fuentes, de mas a
menos fiable (ver `merge`):

1. el proveedor, cuando las publica en su listado de modelos ("provider"),
2. el catalogo abierto models.dev ("catalog"),
3. la prueba del modelo ("probe"): una opcion rechazada manda sobre todo lo anterior.

`supported=None` es "no se sabe" (no "no"): la opcion se ofrece completa y la prueba decide.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Literal

from .options import Option

Source = Literal["provider", "catalog", "probe"]


@dataclass(frozen=True)
class OptionCap:
    supported: bool | None = None
    # niveles que acepta el modelo (opciones `choice`); None = todos los del driver
    choices: tuple[str, ...] | None = None
    # nivel que usa el modelo si no se envia nada (informativo para Studio)
    default: str | None = None
    source: Source | None = None

    def spec(self) -> dict:
        return {"supported": self.supported,
                "choices": list(self.choices) if self.choices is not None else None,
                "default": self.default, "source": self.source}


ModelCaps = dict[str, OptionCap]


def from_probe(tested: dict[str, bool]) -> tuple[ModelCaps, ModelCaps]:
    """(rechazos, aceptaciones) de la prueba: el rechazo manda; la aceptacion solo
    completa lo que nadie sabia."""
    rejected = {k: OptionCap(False, source="probe") for k, ok in tested.items() if ok is False}
    accepted = {k: OptionCap(True, source="probe") for k, ok in tested.items() if ok is True}
    return rejected, accepted


def merge(*layers: ModelCaps) -> ModelCaps:
    """Une capas de mas a menos prioritaria, clave por clave: gana la primera que sabe si la
    opcion esta soportada; los niveles y el default se completan con las siguientes."""
    out: ModelCaps = {}
    for layer in layers:
        for key, cap in layer.items():
            have = out.get(key)
            if have is None or have.supported is None:
                base = cap if cap.supported is not None or have is None else have
                out[key] = replace(base,
                                   choices=base.choices if base.choices is not None else (
                                       have.choices if have else None),
                                   default=base.default or (have.default if have else None))
                continue
            if have.supported and have.choices is None and cap.choices is not None:
                out[key] = replace(have, choices=cap.choices)
            if have.supported and have.default is None and cap.default:
                out[key] = replace(out[key], default=cap.default)
    return out


def narrow(option: Option, cap: OptionCap | None) -> Option | None:
    """La opcion tal como la admite este modelo (None = no la admite)."""
    if cap is None or cap.supported is None:
        return option
    if cap.supported is False:
        return None
    if option.kind != "choice" or cap.choices is None:
        return option
    keep = tuple(c for c in option.choices if c == option.unset or c in cap.choices)
    if not any(c != option.unset for c in keep):
        return None
    return replace(option, choices=keep)


def specs(caps: ModelCaps) -> dict[str, dict]:
    return {k: c.spec() for k, c in caps.items()}
