"""La plataforma vista desde un pack: sesión, negocio, eventos, tareas programadas y procedimientos (ADR-0238).

El pack llama estas funciones; quien las cumple es el core (`core/plataforma.py`), que se conecta solo al importarse
cualquier módulo de `core`. El SDK nunca importa el core. En las pruebas de un pack la cumple
`agentcore_sdk.pruebas.PlataformaDePrueba`.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from contextlib import AbstractAsyncContextManager, contextmanager
from datetime import date, datetime
from typing import TYPE_CHECKING, Any, Protocol
from zoneinfo import ZoneInfo

import structlog

if TYPE_CHECKING:
    from agentcore_contracts import Procedure
    from sqlalchemy.ext.asyncio import AsyncSession

    from agentcore_sdk.modulo import AgentTypeManifest, BaseModule


class PlataformaNoConectada(RuntimeError):
    """Un pack pidió algo de la plataforma en un proceso sin core ni plataforma de prueba."""


class Plataforma(Protocol):
    """Lo que el core cumple. Agregar un método aquí es ampliar lo que un pack puede hacer: se decide en el ADR-0238."""

    def sesion(self) -> AbstractAsyncContextManager[AsyncSession]: ...
    def negocio_actual(self) -> uuid.UUID | None: ...
    def en_negocio(self, tenant_id: uuid.UUID) -> AbstractAsyncContextManager[None]: ...
    async def zona_del_negocio(self, tenant_id: uuid.UUID | None) -> ZoneInfo: ...
    async def moneda_del_negocio(self, session: AsyncSession, tenant_id: uuid.UUID) -> str: ...
    async def negocios_con_pack(self, pack_id: str) -> list[uuid.UUID]: ...
    async def emitir_evento(
        self, session: AsyncSession, *, tenant_id: uuid.UUID, topic: str, dedupe_key: str, payload: dict[str, Any]
    ) -> bool: ...
    async def debe_correr(self, tenant_id: uuid.UUID, tarea: str, *, ahora: datetime) -> bool: ...
    async def registrar_corrida(self, tenant_id: uuid.UUID, tarea: str, *, acciones: int, resumen: str) -> None: ...
    async def registrar_fallo(self, tenant_id: uuid.UUID, tarea: str, *, error_class: str) -> None: ...
    def procedimientos_de(self, pack_id: str) -> list[Procedure]: ...
    def tipo_de_agente(self, modulo: BaseModule) -> AgentTypeManifest | None: ...


_fabrica: Callable[[], Plataforma] | None = None
_actual: Plataforma | None = None


def conectar(fabrica: Callable[[], Plataforma]) -> None:
    """Lo llama el core. La fábrica se resuelve en el primer uso, no aquí: importar `core` no carga la plataforma."""
    global _fabrica
    _fabrica = fabrica


def actual() -> Plataforma:
    global _actual
    if _actual is None:
        if _fabrica is None:
            raise PlataformaNoConectada(
                "Ninguna plataforma conectada. En una prueba, usa `agentcore_sdk.pruebas.PlataformaDePrueba`."
            )
        _actual = _fabrica()
    return _actual


@contextmanager
def usar(plataforma: Plataforma) -> Iterator[Plataforma]:
    """Cambia la plataforma mientras dura el bloque (solo pruebas) y deja la anterior al salir."""
    global _actual
    anterior, _actual = _actual, plataforma
    try:
        yield plataforma
    finally:
        _actual = anterior


# --------------------------------------------------------------------------- lo que usa un pack
def logger(nombre: str) -> Any:
    """Logger estructurado. Lo configura el core al arrancar."""
    return structlog.get_logger(nombre)


def sesion() -> AbstractAsyncContextManager[AsyncSession]:
    """Sesión de base de datos del negocio en curso (RLS, ADR-0012). Confirma al salir y deshace si hay error."""
    return actual().sesion()


def negocio_actual() -> uuid.UUID | None:
    """El negocio en curso, o None. Lo fija la plataforma, nunca el modelo."""
    return actual().negocio_actual()


def en_negocio(tenant_id: uuid.UUID) -> AbstractAsyncContextManager[None]:
    """Fija el negocio en curso mientras dura el bloque (tareas programadas)."""
    return actual().en_negocio(tenant_id)


async def zona_del_negocio(tenant_id: uuid.UUID | None = None) -> ZoneInfo:
    return await actual().zona_del_negocio(tenant_id)


async def hoy_del_negocio(tenant_id: uuid.UUID | None = None) -> date:
    """Día de calendario del negocio (ADR-0202). Es lo que reemplaza a `date.today()`."""
    return datetime.now(await zona_del_negocio(tenant_id)).date()


async def moneda_del_negocio(session: AsyncSession, tenant_id: uuid.UUID) -> str:
    """Código ISO de tres letras; COP si el negocio no tiene moneda o está mal escrita."""
    return await actual().moneda_del_negocio(session, tenant_id)


async def negocios_con_pack(pack_id: str) -> list[uuid.UUID]:
    """Negocios vivos que tienen el pack en algún agente (ADR-0206 §5). Para las tareas programadas."""
    return await actual().negocios_con_pack(pack_id)


async def emitir_evento(
    session: AsyncSession, *, tenant_id: uuid.UUID, topic: str, dedupe_key: str, payload: dict[str, Any]
) -> bool:
    """Evento de dominio en la MISMA transacción (outbox, ADR-0107). True si se insertó; False si ya existía."""
    return await actual().emitir_evento(
        session, tenant_id=tenant_id, topic=topic, dedupe_key=dedupe_key, payload=payload
    )


async def debe_correr(tenant_id: uuid.UUID, tarea: str, *, ahora: datetime) -> bool:
    """¿El negocio tiene encendida esta tarea programada ahora? (ADR-0201)"""
    return await actual().debe_correr(tenant_id, tarea, ahora=ahora)


async def registrar_corrida(tenant_id: uuid.UUID, tarea: str, *, acciones: int, resumen: str) -> None:
    await actual().registrar_corrida(tenant_id, tarea, acciones=acciones, resumen=resumen)


async def registrar_fallo(tenant_id: uuid.UUID, tarea: str, *, error_class: str) -> None:
    await actual().registrar_fallo(tenant_id, tarea, error_class=error_class)


def procedimientos_de(pack_id: str) -> list[Procedure]:
    """Los procedimientos válidos de la carpeta `procedures/` del pack."""
    return actual().procedimientos_de(pack_id)
