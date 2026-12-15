"""Acceso de una conexión: `GET|PUT /api/v1/admin/connections/{id}/access` (HU-PERS-01, ADR-0228).

Una conexión `publico` atiende a cualquiera (como siempre); una `restringido` solo a sus contactos autorizados.
Cambiarlo cambia a quién atiende el negocio: lo hace el propietario o el master, y queda en `audit_log`.
Solo se restringen los canales cuyo remitente identifica a una persona (WhatsApp por QR o Meta y Telegram); el chat web
y los canales sin remitente estable no se pueden restringir.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select, text

from core.agents import personal
from core.api.deps import Principal, require, require_owner_or_master
from core.api.errors import ApiError
from core.db.models import ChannelConnection, ConnectionAuthorizedContact
from core.db.session import get_owned, get_session
from core.gateway.acceso import ACCESO_PUBLICO, ACCESO_RESTRINGIDO
from core.gateway.connection_types import TELEGRAM, WHATSAPP_META
from core.shared.audit import record_audit
from core.shared.tenant import tenant_scope

router = APIRouter(prefix="/admin/connections", tags=["admin · conexiones"])

TIPOS_RESTRINGIBLES = frozenset({WHATSAPP_META, "whatsapp_waweb", "whatsapp_twilio", TELEGRAM})


class ContactoAutorizado(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    canal: str
    external_id: str
    etiqueta: str | None = None


class AccesoConexion(BaseModel):
    acceso: Literal["publico", "restringido"]
    restringible: bool
    contactos: list[ContactoAutorizado]


class CambiarAcceso(BaseModel):
    model_config = ConfigDict(extra="forbid")

    acceso: Literal["publico", "restringido"]


async def _conexion(principal: Principal, connection_id: uuid.UUID, session) -> ChannelConnection:
    if principal.tenant_id is None:
        raise ApiError.not_found("Conexión no encontrada.")
    conexion = await get_owned(session, ChannelConnection, connection_id, principal.tenant_id)
    if conexion is None or conexion.deleted_at is not None:
        raise ApiError.not_found("Conexión no encontrada.")
    return conexion


async def _respuesta(session, tenant_id: uuid.UUID, conexion: ChannelConnection) -> AccesoConexion:
    contactos = (
        await session.execute(
            select(ConnectionAuthorizedContact)
            .where(
                ConnectionAuthorizedContact.tenant_id == tenant_id,
                ConnectionAuthorizedContact.connection_id == conexion.id,
                ConnectionAuthorizedContact.deleted_at.is_(None),
            )
            .order_by(ConnectionAuthorizedContact.created_at)
        )
    ).scalars().all()
    return AccesoConexion(
        acceso=conexion.acceso,
        restringible=conexion.type_id in TIPOS_RESTRINGIBLES,
        contactos=[ContactoAutorizado.model_validate(c) for c in contactos],
    )


@router.get("/{connection_id}/access", response_model=AccesoConexion)
async def leer_acceso(
    connection_id: uuid.UUID,
    principal: Annotated[Principal, Depends(require("connections"))],
) -> AccesoConexion:
    async with get_session() as session:
        conexion = await _conexion(principal, connection_id, session)
        return await _respuesta(session, conexion.tenant_id, conexion)


@router.put("/{connection_id}/access", response_model=AccesoConexion)
async def cambiar_acceso(
    connection_id: uuid.UUID,
    payload: CambiarAcceso,
    principal: Annotated[Principal, Depends(require("connections", write=True))],
) -> AccesoConexion:
    """Pasa la conexión a `publico` o `restringido`. Lo anterior no se borra: las conversaciones siguen."""
    require_owner_or_master(principal)
    async with get_session() as session:
        conexion = await _conexion(principal, connection_id, session)
        if payload.acceso == ACCESO_RESTRINGIDO and conexion.type_id not in TIPOS_RESTRINGIBLES:
            raise ApiError(409, "no_restringible", "Este tipo de conexión no admite acceso restringido.")
        if payload.acceso == ACCESO_PUBLICO:
            # Serializa con las altas de instancias (`_abrir_escritura`): sin esto, un asistente personal agregado a
            # la vez que este cambio quedaría habilitado en una conexión que ya es pública.
            await session.execute(text("set local lock_timeout = '5s'"))
            await session.execute(
                text(
                    "SELECT 1 FROM channel_connections WHERE tenant_id = :t AND id = :c FOR NO KEY UPDATE"
                ),
                {"t": conexion.tenant_id, "c": connection_id},
            )
            # También los que siguen atendiendo por la release activa o el canary aunque su instancia ya esté apagada.
            if await personal.personales_habilitados(
                session, conexion.tenant_id, connection_id
            ) or await personal.personales_en_releases_vigentes(session, conexion.tenant_id, connection_id):
                raise ApiError(409, personal.CODIGO, personal.MENSAJE)
        previo = conexion.acceso
        conexion.acceso = payload.acceso
        respuesta = await _respuesta(session, conexion.tenant_id, conexion)
    async with tenant_scope(principal.tenant_id):
        await record_audit(
            f"admin:{principal.admin.email}",
            "connection.access_changed",
            input_data={"connection_id": str(connection_id), "de": previo, "a": payload.acceso},
        )
    return respuesta


__all__ = ["router"]
