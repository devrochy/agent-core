"""Desde qué página escribe el cliente, cuando esa página cambia lo que el agente puede hacer (ADR-0235, HU-TDA-12).

El identificador de un visitante del chat web no admite `:`. Con dos (`web:<superficie>:<id>`) lo armó el servidor: la
charla es otra y su superficie viaja con ella, también en un reintento. Aquí solo vive lo del turno en curso: qué
superficie es y sus reglas, que declara un pack (`BaseModule.reglas_de_superficie`). Módulo hoja.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from agentcore_sdk.modulo import ReglasDeSuperficie

from core.shared.tenant import get_current_tenant_id

_DE_SUPERFICIE = re.compile(r"^web:([a-z]{2,20}):[A-Za-z0-9_-]+$")


@dataclass(frozen=True)
class Superficie:
    nombre: str
    reglas: ReglasDeSuperficie
    tenant_id: uuid.UUID | None


_actual: ContextVar[Superficie | None] = ContextVar("superficie", default=None)


def identidad(superficie: str, visitante: str) -> str:
    """El identificador del visitante dentro de una superficie, sin el `web:` del canal."""
    return f"{superficie}:{visitante}"


def nombre_de(external_id: str | None) -> str | None:
    encontrado = _DE_SUPERFICIE.match(external_id or "")
    return encontrado.group(1) if encontrado else None


@contextmanager
def en(superficie: Superficie | None) -> Iterator[None]:
    """`superficie` rige dentro del bloque. `None` la quita: un turno no hereda la de otro."""
    token = _actual.set(superficie)
    try:
        yield
    finally:
        _actual.reset(token)


def fijar(superficie: Superficie | None) -> None:
    """La cambia hasta que termine el bloque `en` que la contiene."""
    _actual.set(superficie)


def vigente() -> Superficie | None:
    """La del turno, solo si es del negocio en contexto."""
    actual = _actual.get()
    return actual if actual is not None and actual.tenant_id == get_current_tenant_id() else None


def reglas() -> ReglasDeSuperficie | None:
    actual = vigente()
    return actual.reglas if actual is not None else None


def cierra_accion(accion: str) -> bool:
    actual = reglas()
    return actual is not None and accion in actual.acciones_cerradas


def cierra_procedimiento(procedure_id: str) -> bool:
    actual = reglas()
    return actual is not None and procedure_id in actual.procedimientos_cerrados


def admite_herramienta(nombre: str, solo_en: str) -> bool:
    """¿La herramienta se puede usar aquí? `solo_en`: la única superficie donde existe ("" = en todas)."""
    actual = vigente()
    if solo_en and (actual is None or actual.nombre != solo_en):
        return False
    return not cierra_accion(nombre)
