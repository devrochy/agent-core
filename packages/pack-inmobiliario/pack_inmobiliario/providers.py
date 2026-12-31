"""Contribución del pack a la vista global de leads (ADR-0056, HU-INMO-20).

El lead es el `Customer` del core (ADR-0022, ADR-0193): aquí NO hay tabla de leads. El pack aporta a la lista de
Clientes la etapa y el asesor de la oportunidad del cliente, un filtro por etapa y la línea de tiempo con sus cambios.
Si el cliente tiene varias oportunidades se muestra la abierta más reciente, o la última cerrada si no tiene abiertas.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import Select, select

from core.db.models import Admin
from core.db.session import get_session
from core.shared.lead_registry import (
    Cursor,
    LeadColumn,
    LeadFilter,
    LeadRelacion,
    TimelineEvent,
    antes_del_cursor,
    lead_registry,
)
from core.shared.tenant import get_current_tenant_id
from pack_inmobiliario.models import (
    ETAPAS_CERRADAS,
    ETAPAS_OPORTUNIDAD,
    Oportunidad,
    OportunidadEvento,
)

PLUGIN_ID = "pack_inmobiliario"
SOURCE = "pack_inmobiliario.oportunidad"

ETAPAS = (
    ("nuevo", "Nuevo"),
    ("contactado", "Contactado"),
    ("visita", "Visita"),
    ("oferta", "Oferta"),
    ("separado", "Separado"),
    ("cerrado_ganado", "Cerrado ganado"),
    ("cerrado_perdido", "Cerrado perdido"),
)
_ETIQUETA = dict(ETAPAS)
assert tuple(c for c, _ in ETAPAS) == ETAPAS_OPORTUNIDAD  # el catálogo del panel es el del modelo
SIN_ASESOR = "Sin asesor"
_TIPO = {"compra": "Compra", "arriendo": "Arriendo", "captacion": "Captación"}


def _una_por_cliente(filas: list[Oportunidad]) -> dict[uuid.UUID, Oportunidad]:
    """Abierta más reciente; si no hay abiertas, la última cerrada. `filas` viene de la más nueva a la más vieja."""
    elegidas: dict[uuid.UUID, Oportunidad] = {}
    for o in filas:
        actual = elegidas.get(o.customer_id)
        if actual is None or (actual.cerrada_at is not None and o.cerrada_at is None):
            elegidas[o.customer_id] = o
    return elegidas


async def _resolver(customer_ids: list[uuid.UUID]) -> dict[uuid.UUID, dict[str, Any]]:
    if not customer_ids:
        return {}
    tid = get_current_tenant_id()
    async with get_session() as session:
        filas = list(
            (
                await session.execute(
                    select(Oportunidad)
                    .where(
                        Oportunidad.tenant_id == tid,
                        Oportunidad.customer_id.in_(customer_ids),
                        Oportunidad.deleted_at.is_(None),
                    )
                    .order_by(Oportunidad.ultima_actividad_at.desc())
                )
            ).scalars()
        )
        elegidas = _una_por_cliente(filas)
        admin_ids = {o.asesor_admin_id for o in elegidas.values() if o.asesor_admin_id is not None}
        nombres: dict[uuid.UUID, str] = {}
        if admin_ids:
            for admin_id, nombre, correo in (
                await session.execute(select(Admin.id, Admin.nombre, Admin.email).where(Admin.id.in_(admin_ids)))
            ).all():
                nombres[admin_id] = nombre or correo
    return {
        cliente: {
            "inmo_etapa": _ETIQUETA.get(o.etapa, o.etapa),
            "inmo_asesor": nombres.get(o.asesor_admin_id, SIN_ASESOR) if o.asesor_admin_id else SIN_ASESOR,
            "inmo_interes": _TIPO.get(o.tipo, o.tipo),
        }
        for cliente, o in elegidas.items()
    }


async def _filter_query(key: str, value: str) -> Select[Any] | None:
    if key != "inmo_etapa" or value not in _ETIQUETA:
        return None
    return select(Oportunidad.customer_id).where(
        Oportunidad.tenant_id == get_current_tenant_id(), Oportunidad.deleted_at.is_(None), Oportunidad.etapa == value
    )


async def _facet_query(key: str) -> Select[Any] | None:
    if key != "inmo_etapa":
        return None
    # A lo sumo una fila por cliente: la abierta más reciente (o la última cerrada).
    return (
        select(Oportunidad.customer_id, Oportunidad.etapa)
        .where(Oportunidad.tenant_id == get_current_tenant_id(), Oportunidad.deleted_at.is_(None))
        .order_by(Oportunidad.customer_id, Oportunidad.cerrada_at.is_(None).desc(), Oportunidad.ultima_actividad_at.desc())
        .distinct(Oportunidad.customer_id)
    )


async def _con_datos(ids: list[uuid.UUID] | None) -> Select[Any]:
    q = select(Oportunidad.customer_id).where(
        Oportunidad.tenant_id == get_current_tenant_id(), Oportunidad.deleted_at.is_(None)
    )
    if ids is not None:
        q = q.where(Oportunidad.customer_id.in_(ids))
    return q.distinct()


async def _timeline(customer_id: uuid.UUID, cursor: Cursor | None, limit: int) -> list[TimelineEvent]:
    tid = get_current_tenant_id()
    async with get_session() as session:
        filas = (
            await session.execute(
                select(OportunidadEvento, Oportunidad.tipo)
                .join(
                    Oportunidad,
                    (Oportunidad.tenant_id == OportunidadEvento.tenant_id)
                    & (Oportunidad.id == OportunidadEvento.oportunidad_id),
                )
                .where(
                    Oportunidad.tenant_id == tid,
                    Oportunidad.customer_id == customer_id,
                    OportunidadEvento.tipo.in_(("creada", "etapa", "asignacion")),
                    antes_del_cursor(OportunidadEvento.created_at, OportunidadEvento.id, SOURCE, cursor),
                )
                .order_by(OportunidadEvento.created_at.desc(), OportunidadEvento.id.desc())
                .limit(limit)
            )
        ).all()
    eventos: list[TimelineEvent] = []
    for e, tipo in filas:
        if e.tipo == "etapa":
            titulo = f"Oportunidad de {_TIPO.get(tipo, tipo).lower()}: {_ETIQUETA.get(e.etapa_despues or '', e.etapa_despues)}"
        elif e.tipo == "asignacion":
            titulo = "Oportunidad reasignada"
        else:
            titulo = f"Oportunidad de {_TIPO.get(tipo, tipo).lower()} creada"
        eventos.append(
            TimelineEvent(at=e.created_at, source=SOURCE, id=str(e.id), kind="oportunidad", title=titulo)
        )
    return eventos


async def _impide_eliminar(customer_id: uuid.UUID) -> str | None:
    """Una oportunidad abierta sigue en el embudo (ADR-0236)."""
    async with get_session() as session:
        fila = (
            await session.execute(
                select(Oportunidad.id)
                .where(
                    Oportunidad.tenant_id == get_current_tenant_id(),
                    Oportunidad.customer_id == customer_id,
                    Oportunidad.deleted_at.is_(None),
                    Oportunidad.etapa.not_in(ETAPAS_CERRADAS),
                )
                .limit(1)
            )
        ).first()
    return "tiene una oportunidad abierta" if fila else None


lead_registry.register(
    PLUGIN_ID,
    columns=[
        LeadColumn(key="inmo_etapa", label="Etapa"),
        LeadColumn(key="inmo_asesor", label="Asesor"),
        LeadColumn(key="inmo_interes", label="Interés"),
    ],
    resolver=_resolver,
    filters=[LeadFilter(key="inmo_etapa", label="Etapa de la oportunidad", options=ETAPAS)],
    filter_query=_filter_query,
    facet_query=_facet_query,
    timeline=_timeline,
    agent_key="inmobiliaria",
    agent_name="Inmobiliaria",
    impide_eliminar=_impide_eliminar,
    relacion=LeadRelacion(con_datos=_con_datos),
)
