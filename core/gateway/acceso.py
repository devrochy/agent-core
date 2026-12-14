"""Acceso restringido a una conexión (HU-PERS-01, ADR-0228, SPEC-61).

Una conexión `restringida` solo atiende a sus contactos autorizados (`connection_authorized_contacts`). El corte
corre al inicio de `_resolve_conversation`, antes de crear cliente, conversación, mensaje, cuota o llamada al LLM.
El rechazo es silencioso hacia el remitente y deja una fila en `audit_log` con dos topes (por remitente y por
conexión) para que un desconocido insistente no llene la tabla. Los topes fallan cerrado: si Redis no responde,
no se audita (el corte sí se aplica).
"""

from __future__ import annotations

import hashlib
import json
import uuid
from typing import Any

from sqlalchemy import select

from core.db.models import ConnectionAuthorizedContact
from core.security.rate_limit import Bucket, hit
from core.shared.audit import record_audit
from core.shared.logger import get_logger
from core.shared.tenant import get_current_tenant_id

log = get_logger(__name__)

ACCION_RECHAZO = "acceso_rechazado"
ACCESO_PUBLICO = "publico"
ACCESO_RESTRINGIDO = "restringido"
TOPE_RECHAZOS_POR_REMITENTE_HORA = 3
TOPE_RECHAZOS_POR_CONEXION_HORA = 200
_HORA_S = 3600
_PREFIJO_MEDIA = "waweb:media:"


class InboundRestringido(Exception):
    """El remitente no está autorizado en una conexión restringida: se descarta en silencio."""

    def __init__(self, connection_id: uuid.UUID) -> None:
        super().__init__(str(connection_id))
        self.connection_id = connection_id


async def esta_autorizado(session: Any, tenant_id: uuid.UUID, connection_id: uuid.UUID, canal: str, external_id: str) -> bool:
    """Comparación exacta con el id que entrega el canal, dentro del negocio y de la conexión."""
    fila = (
        await session.execute(
            select(ConnectionAuthorizedContact.id)
            .where(
                ConnectionAuthorizedContact.tenant_id == tenant_id,
                ConnectionAuthorizedContact.connection_id == connection_id,
                ConnectionAuthorizedContact.canal == canal,
                ConnectionAuthorizedContact.external_id == external_id,
                ConnectionAuthorizedContact.deleted_at.is_(None),
            )
            .limit(1)
        )
    ).first()
    return fila is not None


def _huella(valor: str) -> str:
    return hashlib.sha256(valor.encode()).hexdigest()[:16]


async def _descartar_media(fields: dict[str, str], tenant_id: uuid.UUID | None) -> None:
    """Borra de Redis la media que el conector dejó para un mensaje que no se va a procesar."""
    if tenant_id is None:
        return
    try:
        descriptores = json.loads(fields.get("media") or "[]")
        claves = [
            str(d.get("redis_key"))
            for d in descriptores
            if isinstance(d, dict) and str(d.get("redis_key") or "").startswith(f"{_PREFIJO_MEDIA}{tenant_id}:")
        ]
        if claves:
            from core.memory.working import get_redis

            await get_redis().delete(*claves)
    except Exception:
        log.warning("acceso_media_no_borrada", exc_info=True)


async def rechazar(connection_id: uuid.UUID, canal: str, remitente: str, fields: dict[str, str]) -> bool:
    """Registra el rechazo (con topes) y descarta la media. True si quedó auditado."""
    tenant_id = get_current_tenant_id()
    await _descartar_media(fields, tenant_id)
    if tenant_id is None:
        return False
    por_remitente = Bucket(
        f"acceso:rechazo:{tenant_id}:{connection_id}:{_huella(remitente)}", TOPE_RECHAZOS_POR_REMITENTE_HORA, _HORA_S
    )
    por_conexion = Bucket(f"acceso:rechazo:{tenant_id}:{connection_id}", TOPE_RECHAZOS_POR_CONEXION_HORA, _HORA_S)
    if await hit(por_remitente, name="acceso_rechazo_remitente", fail_closed=True):
        return False
    if await hit(por_conexion, name="acceso_rechazo_conexion", fail_closed=True):
        return False
    await record_audit(
        "sistema",
        ACCION_RECHAZO,
        input_data={"connection_id": str(connection_id), "canal": canal, "remitente": remitente},
    )
    return True
