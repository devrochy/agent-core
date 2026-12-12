"""Supresión de los datos de un titular en la vertical (ADR-0164, HU-INMO-09, Ley 1581 de 2012).

`suprimir_titular` anonimiza lo que el pack guarda de una persona y borra su memoria de trabajo en Redis. Es idempotente
y corre en su propia transacción bajo el `tenant_scope` del negocio. Devuelve tablas y conteos, nunca datos.

Cada HU que agrega datos personales registra su anonimizador en `ANONIMIZADORES` (perfil de búsqueda y búsquedas, captaciones,
partes con documento, `oportunidad_eventos`, contratos…); las tablas append-only los habilitan con el
trigger `pack_inmobiliario_solo_anonimizar` (migración 0002), nunca con una RULE (rompería `purge_tenant`, que apaga los triggers con `session_replication_role`). Lo que la
ley obliga a conservar (contratos vigentes, por validar con el abogado, HU-GTM-02) se informa en `conservado`.

Hoy el pack guarda de una persona el vínculo de propietario de un inmueble y de una captación (`propietario_customer_id`)
sus oportunidades con su historia (HU-INMO-20) y, como arrendatario, sus contratos (HU-INMO-23): estos se CONSERVAN (el canon cobrado) y se informan.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from sqlalchemy import func, select, update

from core.db.models import Conversation
from core.db.session import get_session
from core.mcp.types import ResumenSupresion
from core.shared.logger import get_logger
from core.shared.tenant import tenant_scope
from pack_inmobiliario.models import (
    Busqueda,
    Captacion,
    Contrato,
    Inmueble,
    Oportunidad,
    OportunidadEvento,
    PerfilBusqueda,
    Recomendacion,
)

log = get_logger(__name__)

# (sesión, tenant_id, customer_id) -> {tabla: filas anonimizadas}
Anonimizador = Callable[[Any, uuid.UUID, uuid.UUID], Awaitable[dict[str, int]]]


async def _inmuebles(session: Any, tenant_id: uuid.UUID, customer_id: uuid.UUID) -> dict[str, int]:
    """El inmueble es del negocio: se conserva, pero deja de apuntar a la persona."""
    hechas = await session.execute(
        update(Inmueble)
        .where(Inmueble.tenant_id == tenant_id, Inmueble.propietario_customer_id == customer_id)
        .values(propietario_customer_id=None)
    )
    return {Inmueble.__tablename__: hechas.rowcount}


async def _oportunidades(session: Any, tenant_id: uuid.UUID, customer_id: uuid.UUID) -> dict[str, int]:
    """La oportunidad es del negocio (embudo y métricas) y no guarda texto libre de la persona: el vínculo
    `customer_id` se conserva (el `Customer` ya queda anonimizado por el core, ADR-0164). Lo personal está en la
    historia: `oportunidad_eventos.detalle` (notas), append-only que solo admite esta anonimización (trigger de 0002)."""
    propias = select(Oportunidad.id).where(Oportunidad.tenant_id == tenant_id, Oportunidad.customer_id == customer_id)
    eventos = await session.execute(
        update(OportunidadEvento)
        .where(OportunidadEvento.tenant_id == tenant_id, OportunidadEvento.oportunidad_id.in_(propias))
        .values(detalle={})
    )
    return {OportunidadEvento.__tablename__: eventos.rowcount} if eventos.rowcount else {}


async def _captaciones(session: Any, tenant_id: uuid.UUID, customer_id: uuid.UUID) -> dict[str, int]:
    """La captación es del negocio (el inmueble que se ofreció): se conserva, pero deja de apuntar al propietario."""
    # El borrador abierto (aún sin enviar ni autorizar) no es del negocio: se retira con la baja lógica del titular.
    await session.execute(
        update(Captacion)
        .where(
            Captacion.tenant_id == tenant_id,
            Captacion.propietario_customer_id == customer_id,
            Captacion.estado == "borrador",
            Captacion.deleted_at.is_(None),
        )
        .values(deleted_at=func.now(), datos={}, validaciones={})
    )
    hechas = await session.execute(
        update(Captacion)
        .where(Captacion.tenant_id == tenant_id, Captacion.propietario_customer_id == customer_id)
        .values(propietario_customer_id=None)
    )
    return {Captacion.__tablename__: hechas.rowcount}


async def _busquedas(session: Any, tenant_id: uuid.UUID, customer_id: uuid.UUID) -> dict[str, int]:
    """Las búsquedas son estadística del negocio (KPI de búsquedas sin resultado): se conservan sin el vínculo con la
    persona ni la conversación ni los criterios (append-only: solo admite esta anonimización, trigger de 0002)."""
    hechas = await session.execute(
        update(Busqueda)
        .where(Busqueda.tenant_id == tenant_id, Busqueda.customer_id == customer_id)
        .values(customer_id=None, conversation_id=None, parametros={})
    )
    return {Busqueda.__tablename__: hechas.rowcount} if hechas.rowcount else {}


async def _perfiles(session: Any, tenant_id: uuid.UUID, customer_id: uuid.UUID) -> dict[str, int]:
    """El perfil de búsqueda ES de la persona (qué busca, dónde, cuánto paga): se retira con borrado lógico y se anula todo lo
    que la describe (vínculo, criterios, lugar, preferencias aprendidas, alertas). Sin borrado físico (invariante 8)."""
    hechas = await session.execute(
        update(PerfilBusqueda)
        .where(PerfilBusqueda.tenant_id == tenant_id, PerfilBusqueda.customer_id == customer_id)
        .values(
            customer_id=None,
            deleted_at=func.now(),
            estado="cerrado",
            alertas_activas=False,
            tipos=[],
            precio_min=None,
            precio_max=None,
            habitaciones_min=None,
            banos_min=None,
            area_min=None,
            area_max=None,
            caracteristicas_req=[],
            caracteristicas_des=[],
            indispensables=[],
            zonas=[],
            celda_lat=None,
            celda_lng=None,
            lugar_nombre=None,
            lugar_fuente=None,
            radio_m=None,
            radio_min_m=None,
            cercanias={},
            implicitas={},
        )
    )
    return {PerfilBusqueda.__tablename__: hechas.rowcount} if hechas.rowcount else {}


async def _contratos_borradores(session: Any, tenant_id: uuid.UUID, customer_id: uuid.UUID) -> dict[str, int]:
    """Un borrador no cobra nada ni obliga a conservarlo: se retira (borrado lógico). El vínculo al `Customer` queda seudónimo porque el core lo anonimiza (ADR-0164)."""
    hechas = await session.execute(
        update(Contrato)
        .where(
            Contrato.tenant_id == tenant_id,
            Contrato.arrendatario_customer_id == customer_id,
            Contrato.estado == "borrador",
            Contrato.deleted_at.is_(None),
        )
        .values(deleted_at=func.now())
    )
    return {Contrato.__tablename__: hechas.rowcount} if hechas.rowcount else {}


MOTIVO_CONTRATOS = "Contrato de arriendo con cobro vigente: se conserva por obligación contable (validar con el abogado, HU-GTM-02)"


async def _contratos_conservados(session: Any, tenant_id: uuid.UUID, customer_id: uuid.UUID) -> dict[str, str]:
    """Los contratos con cobro (vigentes o terminados) se conservan: son el soporte del canon cobrado. NO se tocan; se
    informan para que quien suprime sepa qué quedó. Un borrador (sin cobro) tampoco guarda datos de la persona más allá del vínculo."""
    cuenta = (
        await session.execute(
            select(func.count()).where(
                Contrato.tenant_id == tenant_id,
                Contrato.arrendatario_customer_id == customer_id,
                Contrato.estado.in_(("vigente", "terminado")),
            )
        )
    ).scalar_one()
    return {Contrato.__tablename__: MOTIVO_CONTRATOS} if cuenta else {}


async def _recomendaciones(session: Any, tenant_id: uuid.UUID, customer_id: uuid.UUID) -> dict[str, int]:
    """La recomendación (puntaje y razones del inmueble) es estadística del negocio y se conserva; lo personal es el `motivo`
    que el cliente escribió. Debe correr ANTES de `_busquedas`, que corta el vínculo con la persona."""
    propias = select(Busqueda.id).where(Busqueda.tenant_id == tenant_id, Busqueda.customer_id == customer_id)
    hechas = await session.execute(
        update(Recomendacion)
        .where(
            Recomendacion.tenant_id == tenant_id,
            Recomendacion.busqueda_id.in_(propias),
            Recomendacion.motivo.is_not(None),
        )
        .values(motivo=None)
    )
    return {Recomendacion.__tablename__: hechas.rowcount} if hechas.rowcount else {}


ANONIMIZADORES: list[Anonimizador] = [
    _inmuebles,
    _captaciones,
    _oportunidades,
    _recomendaciones,  # antes que _busquedas: necesita el vínculo con la persona
    _busquedas,
    _perfiles,
    _contratos_borradores,
]


def clave_redis(tenant_id: uuid.UUID, conversation_id: uuid.UUID, nombre: str) -> str:
    """ÚNICA forma de armar una clave de Redis del pack: el supresor y el purgador del negocio dependen del formato."""
    return f"inmo:{tenant_id}:{conversation_id}:{nombre}"


async def borrar_claves_redis(tenant_id: uuid.UUID, conversaciones: list[uuid.UUID]) -> int:
    """Borra `inmo:{tenant_id}:{conversation_id}:*` de cada conversación del titular (destinos, embedding de la consulta, candidatos y lugar confirmado, conteo de geocodificaciones).

    Un solo recorrido del negocio (`inmo:{tenant_id}:*`), filtrando por conversación en el cliente."""
    from core.memory.working import get_redis

    prefijos = tuple(clave_redis(tenant_id, c, "") for c in conversaciones)
    if not prefijos:
        return 0
    redis = get_redis()
    claves = [c async for c in redis.scan_iter(match=f"inmo:{tenant_id}:*", count=500) if c.startswith(prefijos)]
    return int(await redis.unlink(*claves)) if claves else 0  # claves de Redis, no filas de negocio


async def suprimir_titular(tenant_id: uuid.UUID, customer_id: uuid.UUID) -> ResumenSupresion:
    tablas: dict[str, int] = {}
    conservado: dict[str, str] = {}
    async with tenant_scope(tenant_id):
        async with get_session() as session:
            for anonimizar in ANONIMIZADORES:
                for tabla, filas in (await anonimizar(session, tenant_id, customer_id)).items():
                    tablas[tabla] = tablas.get(tabla, 0) + filas
            conservado.update(await _contratos_conservados(session, tenant_id, customer_id))
            conversaciones = list(
                (
                    await session.execute(
                        select(Conversation.id).where(
                            Conversation.tenant_id == tenant_id, Conversation.customer_id == customer_id
                        )
                    )
                ).scalars()
            )
        # Después del commit: si Redis falla, la base ya quedó suprimida y el hook se puede reintentar.
        claves = await borrar_claves_redis(tenant_id, conversaciones)
    log.info("supresion_titular_inmobiliario", tenant_id=str(tenant_id), tablas=tablas, claves_redis=claves)
    return ResumenSupresion(tablas=tablas, claves_redis=claves, conservado=conservado)
