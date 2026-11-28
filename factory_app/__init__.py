"""Paquete de la fabrica. Sin `.env`: proveedores, claves y modelos se configuran en Factory
Studio (Ajustes) y en `.factory/config.toml` del proyecto.

`root_agent` / `app` (playground de ADK) se importan perezosamente: la CLI, los servicios y
Factory Studio no pagan el costo de cargar google-adk si no corren agentes.
"""
from __future__ import annotations

__all__ = ["app", "root_agent"]


def __getattr__(name: str):
    if name in {"root_agent", "app"}:
        from . import agent

        return getattr(agent, name)
    raise AttributeError(f"module 'factory_app' has no attribute {name!r}")
