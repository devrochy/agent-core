"""Dónde está publicado un agente y dónde atiende por defecto (enmienda 2026-12-19 de ADR-0200).

El agente por defecto que ve el turno es el de la release congelada (activa o canary), no el del borrador: el
2026-12-15 el borrador ya tenía otro por defecto, pero la release activa seguía con el agente que el dueño pausó
y la conexión se quedó cuatro días sin responder. Por eso se mira cada release a la que apuntan las conexiones y
se elige el por defecto con la misma regla del camino caliente (`ReleaseCongelada.foco(None)`, con sus respaldos
`routing.defaultAgent` y especialista único).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING

from sqlalchemy import text

from core.shared.logger import get_logger

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

log = get_logger(__name__)


@dataclass(frozen=True)
class AtencionPorDefecto:
    """Una release publicada (activa o canary) en la que está el agente."""

    connection_id: uuid.UUID
    conexion: str  # `channel_connections.label`; puede venir vacío
    release_number: int
    carril: str  # stable | canary


async def donde_atiende_por_defecto(
    session: AsyncSession, tenant_id: uuid.UUID, agent_id: uuid.UUID
) -> list[AtencionPorDefecto]:
    """Las releases activas o canary de las conexiones vivas del negocio cuyo agente por defecto es `agent_id`.
    Filtro explícito por `tenant_id` además de RLS. Una release que no se puede leer o sin por defecto
    (`ErrorDeRelease`) no cuenta: ahí el turno ya falla cerrado por otro camino."""
    from core.releases.cargar import ErrorDeRelease, cargar_release

    filas = (
        await session.execute(
            text(
                "SELECT id, label, active_release_id, canary_release_id FROM channel_connections "
                "WHERE tenant_id = :t AND deleted_at IS NULL "
                "AND (active_release_id IS NOT NULL OR canary_release_id IS NOT NULL) ORDER BY created_at, id"
            ),
            {"t": tenant_id},
        )
    ).all()
    encontradas: list[AtencionPorDefecto] = []
    for connection_id, label, activa, canary in filas:
        for release_id, carril in ((activa, "stable"), (canary, "canary")):
            if release_id is None:
                continue
            release = await cargar_release(session, tenant_id, release_id)
            if release is None:
                continue
            try:
                por_defecto = release.foco(None)
            except ErrorDeRelease:
                continue
            if por_defecto.agent_id == agent_id:
                encontradas.append(
                    AtencionPorDefecto(
                        connection_id=connection_id,
                        conexion=str(label or ""),
                        release_number=release.number,
                        carril=carril,
                    )
                )
    return encontradas


async def donde_esta_publicado(
    session: AsyncSession, tenant_id: uuid.UUID, agent_id: uuid.UUID
) -> list[AtencionPorDefecto]:
    """Las releases activas o canary de las conexiones vivas del negocio que congelan al agente, sea o no el de por
    defecto: el turno lo puede atender desde ahí aunque el borrador ya no lo tenga. Filtro explícito por
    `tenant_id` además de RLS."""
    filas = (
        await session.execute(
            text(
                "SELECT DISTINCT c.id, c.label, r.number, "
                "CASE WHEN r.id = c.active_release_id THEN 'stable' ELSE 'canary' END AS carril, c.created_at "
                "FROM release_components rc "
                "JOIN channel_connections c ON c.tenant_id = rc.tenant_id AND c.id = rc.connection_id "
                "JOIN connection_releases r ON r.tenant_id = rc.tenant_id AND r.id = rc.release_id "
                "WHERE rc.tenant_id = :t AND rc.agent_id = :a AND c.deleted_at IS NULL "
                "AND rc.release_id IN (c.active_release_id, c.canary_release_id) "
                "ORDER BY c.created_at, c.id, r.number"
            ),
            {"t": tenant_id, "a": agent_id},
        )
    ).all()
    return [
        AtencionPorDefecto(connection_id=f[0], conexion=str(f[1] or ""), release_number=int(f[2]), carril=str(f[3]))
        for f in filas
    ]


def describir(atenciones: list[AtencionPorDefecto]) -> str:
    """«en «WhatsApp» (versión 13)» o la lista de conexiones, para el mensaje del `Conflicto`."""
    vistas: list[str] = []
    for a in atenciones:
        nombre = f"«{a.conexion}»" if a.conexion.strip() else "una conexión sin nombre"
        version = f"versión {a.release_number}" + (", en prueba" if a.carril == "canary" else "")
        vista = f"{nombre} ({version})"
        if vista not in vistas:
            vistas.append(vista)
    if len(vistas) == 1:
        return vistas[0]
    return ", ".join(vistas[:-1]) + " y " + vistas[-1]
