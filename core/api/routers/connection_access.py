"""Acceso de una conexión: `GET|PUT /api/v1/admin/connections/{id}/access` (HU-PERS-01, ADR-0228).

Una conexión `publico` atiende a cualquiera (como siempre); una `restringido` solo a sus contactos autorizados.
Cambiarlo cambia a quién atiende el negocio: lo hace el propietario o el master, y queda en `audit_log`.
Solo se restringen los canales cuyo remitente identifica a una persona (WhatsApp por QR o Meta y Telegram); el chat web
y los canales sin remitente estable no se pueden restringir.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Response, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from core.agents import personal
from core.api.deps import Principal, require, require_owner_or_master
from core.api.errors import ApiError
from core.db.models import AuditLog, ChannelConnection, ConnectionAuthorizedContact, utcnow
from core.db.session import get_owned, get_session
from core.gateway import acceso
from core.gateway.acceso import ACCESO_PUBLICO, ACCESO_RESTRINGIDO
from core.gateway.connection_types import TELEGRAM, WHATSAPP_META
from core.shared.audit import record_audit
from core.shared.telefono import e164_estricto
from core.shared.tenant import tenant_scope

VENTANA_RECHAZOS_DIAS = 30  # `audit_log` solo crece: sin cota, la consulta recorrería todo el historial del negocio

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


class ContactoNuevo(BaseModel):
    model_config = ConfigDict(extra="forbid")

    numero: str = Field(max_length=40)  # uno corto responde `numero_invalido`, que dice cómo escribirlo
    etiqueta: str | None = Field(default=None, max_length=80)


class CodigoDeVinculo(BaseModel):
    codigo: str
    expira_en_s: int


class Rechazo(BaseModel):
    canal: str
    remitente: str
    at: datetime


class RechazosRecientes(BaseModel):
    items: list[Rechazo]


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
        (
            await session.execute(
                select(ConnectionAuthorizedContact)
                .where(
                    ConnectionAuthorizedContact.tenant_id == tenant_id,
                    ConnectionAuthorizedContact.connection_id == conexion.id,
                    ConnectionAuthorizedContact.deleted_at.is_(None),
                )
                .order_by(ConnectionAuthorizedContact.created_at)
            )
        )
        .scalars()
        .all()
    )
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


@router.get("/{connection_id}/access/rejections", response_model=RechazosRecientes)
async def rechazos_recientes(
    connection_id: uuid.UUID,
    principal: Annotated[Principal, Depends(require("connections"))],
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
) -> RechazosRecientes:
    """Quién intentó escribir sin estar autorizado (canal, remitente y hora; nunca el contenido). Como el remitente no
    recibe respuesta, esta lista es la única pista de un número mal escrito (ADR-0228 §3)."""
    async with get_session() as session:
        conexion = await _conexion(principal, connection_id, session)
        filas = (
            await session.execute(
                select(AuditLog.input, AuditLog.created_at)
                .where(
                    AuditLog.tenant_id == conexion.tenant_id,
                    AuditLog.action == acceso.ACCION_RECHAZO,
                    AuditLog.input["connection_id"].astext == str(connection_id),
                    AuditLog.created_at >= utcnow() - timedelta(days=VENTANA_RECHAZOS_DIAS),
                )
                .order_by(AuditLog.created_at.desc())
                .limit(limit)
            )
        ).all()
    return RechazosRecientes(
        items=[
            Rechazo(canal=str((i or {}).get("canal", "")), remitente=str((i or {}).get("remitente", "")), at=creado)
            for i, creado in filas
        ]
    )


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
            raise ApiError(
                409, "no_restringible", "Este tipo de conexión no admite acceso restringido."
            )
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
            ) or await personal.personales_en_releases_vigentes(
                session, conexion.tenant_id, connection_id
            ):
                raise ApiError(409, personal.CODIGO, personal.MENSAJE)
        previo = conexion.acceso
        conexion.acceso = payload.acceso
        if payload.acceso == ACCESO_PUBLICO:
            await acceso.invalidar_codigo(conexion.tenant_id, connection_id)
        respuesta = await _respuesta(session, conexion.tenant_id, conexion)
    async with tenant_scope(principal.tenant_id):
        await record_audit(
            f"admin:{principal.admin.email}",
            "connection.access_changed",
            input_data={"connection_id": str(connection_id), "de": previo, "a": payload.acceso},
        )
    return respuesta


_TIPOS_POR_NUMERO = frozenset({WHATSAPP_META, "whatsapp_twilio"})


@router.post(
    "/{connection_id}/access/contacts",
    response_model=ContactoAutorizado,
    status_code=status.HTTP_201_CREATED,
)
async def agregar_contacto(
    connection_id: uuid.UUID,
    payload: ContactoNuevo,
    principal: Annotated[Principal, Depends(require("connections", write=True))],
) -> ContactoAutorizado:
    """Autoriza un número de WhatsApp (Meta o Twilio). En QR y Telegram el alta es por código de vínculo."""
    require_owner_or_master(principal)
    async with get_session() as session:
        conexion = await _conexion(principal, connection_id, session)
        if conexion.type_id in acceso.TIPOS_CON_CODIGO:
            raise ApiError(
                409,
                "usar_codigo",
                "En esta conexión la persona se vincula con un código: genéralo y envíaselo.",
            )
        if conexion.type_id not in _TIPOS_POR_NUMERO:
            raise ApiError(
                409, "no_restringible", "Este tipo de conexión no admite acceso restringido."
            )
        numero = e164_estricto(payload.numero)
        if numero is None:
            raise ApiError(
                422,
                "numero_invalido",
                "Escribe el número completo con el indicativo del país, por ejemplo +573001234567.",
            )
        fila = ConnectionAuthorizedContact(
            tenant_id=conexion.tenant_id,
            connection_id=connection_id,
            canal="whatsapp",
            external_id=f"whatsapp:{numero}",
            etiqueta=payload.etiqueta,
            creado_por=principal.admin.id,
        )
        try:
            async with session.begin_nested():
                session.add(fila)
                await session.flush()
        except IntegrityError:
            raise ApiError(
                409, "contacto_duplicado", "Ese número ya está autorizado en esta conexión."
            ) from None
        respuesta = ContactoAutorizado.model_validate(fila)
    async with tenant_scope(principal.tenant_id):
        await record_audit(
            f"admin:{principal.admin.email}",
            "connection.contact_added",
            input_data={
                "connection_id": str(connection_id),
                "contact_id": str(respuesta.id),
                "canal": "whatsapp",
            },
        )
    return respuesta


@router.delete(
    "/{connection_id}/access/contacts/{contact_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
)
async def quitar_contacto(
    connection_id: uuid.UUID,
    contact_id: uuid.UUID,
    principal: Annotated[Principal, Depends(require("connections", write=True))],
) -> Response:
    """Baja lógica: deja de poder escribir en su próximo mensaje."""
    require_owner_or_master(principal)
    async with get_session() as session:
        conexion = await _conexion(principal, connection_id, session)
        fila = (
            await session.execute(
                select(ConnectionAuthorizedContact).where(
                    ConnectionAuthorizedContact.tenant_id == conexion.tenant_id,
                    ConnectionAuthorizedContact.connection_id == connection_id,
                    ConnectionAuthorizedContact.id == contact_id,
                    ConnectionAuthorizedContact.deleted_at.is_(None),
                )
            )
        ).scalar_one_or_none()
        if fila is None:
            raise ApiError.not_found("Contacto no encontrado.")
        fila.deleted_at = utcnow()
    async with tenant_scope(principal.tenant_id):
        await record_audit(
            f"admin:{principal.admin.email}",
            "connection.contact_removed",
            input_data={"connection_id": str(connection_id), "contact_id": str(contact_id)},
        )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/{connection_id}/access/link-code", response_model=CodigoDeVinculo)
async def generar_codigo_de_vinculo(
    connection_id: uuid.UUID,
    principal: Annotated[Principal, Depends(require("connections", write=True))],
    response: Response,
) -> CodigoDeVinculo:
    """Código de un solo uso (Telegram y QR). Se muestra una vez; generar otro invalida el anterior."""
    require_owner_or_master(principal)
    async with get_session() as session:
        conexion = await _conexion(principal, connection_id, session)
        if conexion.type_id not in acceso.TIPOS_CON_CODIGO:
            raise ApiError(
                409,
                "usar_numero",
                "En esta conexión se autoriza escribiendo el número, no con un código.",
            )
        if conexion.acceso != ACCESO_RESTRINGIDO:
            # En una conexión pública el mensaje con el código entraría al turno normal y llegaría al modelo.
            raise ApiError(
                409,
                "no_restringida",
                "Restringe primero el acceso de la conexión para generar un código.",
            )
        tenant_id = conexion.tenant_id
    codigo = await acceso.generar_codigo(tenant_id, connection_id, principal.admin.id)
    response.headers["Cache-Control"] = "no-store"
    async with tenant_scope(principal.tenant_id):
        await record_audit(
            f"admin:{principal.admin.email}",
            "connection.link_code_created",
            input_data={"connection_id": str(connection_id)},
        )
    return CodigoDeVinculo(codigo=codigo, expira_en_s=acceso.TTL_CODIGO_S)


__all__ = ["router"]
