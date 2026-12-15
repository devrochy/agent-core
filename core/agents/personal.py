"""El asistente personal solo vive en conexiones restringidas (ADR-0228 §9, ADR-0227 §8, HU-PERS-09).

Un agente de tipo `personal` guarda la agenda y los pagos de una persona: ninguna conexión pública puede tenerlo
habilitado, ni como agente por defecto ni como destino de ruteo. Este módulo da la regla; la aplican el build de la
release (`personal_en_conexion_publica`), el cambio de acceso de la conexión y las altas de instancias.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

from sqlalchemy import text

from core.agents.catalogo_de_tipos import tipo_del_agente
from core.gateway.acceso import ACCESO_PUBLICO

TIPO_PERSONAL = "personal"
CODIGO = "personal_en_conexion_publica"
MENSAJE = (
    "Un asistente personal no puede atender en una conexión pública: restringe el acceso de la conexión a sus "
    "contactos autorizados antes de habilitarlo, o quítalo de esta conexión."
)


def es_personal(agente: Any) -> bool:
    """¿Su tipo es `personal`? Mismo criterio que el resto del catálogo: `source_template` y, si no, su `key`."""
    tipo = tipo_del_agente(agente)
    return tipo is not None and tipo.key == TIPO_PERSONAL


async def acceso_de(session: Any, tenant_id: uuid.UUID, connection_id: uuid.UUID) -> str | None:
    """`publico` o `restringido`; `None` si la conexión no existe en el negocio."""
    return (
        await session.execute(
            text(
                "SELECT acceso FROM channel_connections "
                "WHERE tenant_id = :t AND id = :c AND deleted_at IS NULL"
            ),
            {"t": tenant_id, "c": connection_id},
        )
    ).scalar_one_or_none()


async def personales_habilitados(session: Any, tenant_id: uuid.UUID, connection_id: uuid.UUID) -> list[str]:
    """Keys de los agentes `personal` vivos y habilitados en la conexión."""
    filas = (
        await session.execute(
            text(
                "SELECT a.key, a.source_template FROM agent_instances ai "
                "JOIN agents a ON a.tenant_id = ai.tenant_id AND a.id = ai.agent_id "
                "WHERE ai.tenant_id = :t AND ai.connection_id = :c AND ai.deleted_at IS NULL "
                "AND ai.enabled AND a.deleted_at IS NULL ORDER BY a.key"
            ),
            {"t": tenant_id, "c": connection_id},
        )
    ).all()
    return _personales(filas)


def _personales(filas: Any) -> list[str]:
    return [key for key, plantilla in filas if es_personal(SimpleNamespace(key=key, source_template=plantilla))]


async def personales_de_la_release(session: Any, tenant_id: uuid.UUID, release_id: uuid.UUID) -> list[str]:
    """Keys de los agentes `personal` que lleva una release (las releases son inmutables: lo que congelaron)."""
    filas = (
        await session.execute(
            text(
                "SELECT DISTINCT a.key, a.source_template FROM release_components rc "
                "JOIN agents a ON a.tenant_id = rc.tenant_id AND a.id = rc.agent_id "
                "WHERE rc.tenant_id = :t AND rc.release_id = :r ORDER BY a.key"
            ),
            {"t": tenant_id, "r": release_id},
        )
    ).all()
    return _personales(filas)


async def personales_en_releases_vigentes(session: Any, tenant_id: uuid.UUID, connection_id: uuid.UUID) -> list[str]:
    """Keys de los `personal` que atienden HOY por la release activa o el canary de la conexión. Cada turno corre sobre
    la release congelada, no sobre las instancias: deshabilitar la instancia no los saca hasta publicar otra."""
    filas = (
        await session.execute(
            text(
                "SELECT DISTINCT a.key, a.source_template FROM release_components rc "
                "JOIN channel_connections cc ON cc.tenant_id = rc.tenant_id AND cc.id = rc.connection_id "
                "AND rc.release_id IN (cc.active_release_id, cc.canary_release_id) "
                "JOIN agents a ON a.tenant_id = rc.tenant_id AND a.id = rc.agent_id "
                "WHERE rc.tenant_id = :t AND rc.connection_id = :c ORDER BY a.key"
            ),
            {"t": tenant_id, "c": connection_id},
        )
    ).all()
    return _personales(filas)


async def personales_en_conexion_publica(session: Any, tenant_id: uuid.UUID, connection_id: uuid.UUID) -> list[str]:
    """Keys de los asistentes personales habilitados en una conexión PÚBLICA; vacía si la conexión es restringida."""
    if await acceso_de(session, tenant_id, connection_id) != ACCESO_PUBLICO:
        return []
    return await personales_habilitados(session, tenant_id, connection_id)


async def agentes_personales(session: Any, tenant_id: uuid.UUID, agent_ids: list[uuid.UUID]) -> set[uuid.UUID]:
    """De esos agentes del negocio, los que son de tipo `personal`."""
    if not agent_ids:
        return set()
    filas = (
        await session.execute(
            text(
                "SELECT id, key, source_template FROM agents "
                "WHERE tenant_id = :t AND id = ANY(cast(:ids AS uuid[]))"
            ),
            {"t": tenant_id, "ids": [str(i) for i in agent_ids]},
        )
    ).all()
    return {i for i, key, plantilla in filas if es_personal(SimpleNamespace(key=key, source_template=plantilla))}
