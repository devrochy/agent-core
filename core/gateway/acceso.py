"""Acceso restringido a una conexión (HU-PERS-01, ADR-0228, SPEC-61).

Una conexión `restringida` solo atiende a sus contactos autorizados (`connection_authorized_contacts`). El corte
corre al inicio de `_resolve_conversation`, antes de crear cliente, conversación, mensaje, cuota o llamada al LLM.
El rechazo es silencioso hacia el remitente y deja una fila en `audit_log` con dos topes (por remitente y por
conexión) para que un desconocido insistente no llene la tabla. Los topes fallan cerrado: si Redis no responde,
no se audita (el corte sí se aplica).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import uuid
from typing import Any

from sqlalchemy import select

from core.db.models import ConnectionAuthorizedContact
from core.db.session import get_session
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
_PREFIJOS_MEDIA = ("waweb:media:", "webchat:media:")


class _CodigoYaUsado(Exception):
    """Otro mensaje gastó el código entre la lectura y el alta: se deshace esta alta."""


class InboundRestringido(Exception):
    """El remitente no está autorizado en una conexión restringida: se descarta en silencio."""

    def __init__(self, connection_id: uuid.UUID, type_id: str | None = None) -> None:
        super().__init__(str(connection_id))
        self.connection_id = connection_id
        self.type_id = (
            type_id  # decide si el mensaje puede ser un código de vínculo (Telegram y QR)
        )


async def esta_autorizado(
    session: Any, tenant_id: uuid.UUID, connection_id: uuid.UUID, canal: str, external_id: str
) -> bool:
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
            if isinstance(d, dict)
            and str(d.get("redis_key") or "").startswith(tuple(f"{p}{tenant_id}:" for p in _PREFIJOS_MEDIA))
        ]
        if claves:
            from core.memory.working import get_redis

            await get_redis().delete(*claves)
    except Exception:
        log.warning("acceso_media_no_borrada", exc_info=True)


async def rechazar(
    connection_id: uuid.UUID, canal: str, remitente: str, fields: dict[str, str]
) -> bool:
    """Registra el rechazo (con topes) y descarta la media. True si quedó auditado."""
    tenant_id = get_current_tenant_id()
    await _descartar_media(fields, tenant_id)
    if tenant_id is None:
        return False
    por_remitente = Bucket(
        f"acceso:rechazo:{tenant_id}:{connection_id}:{_huella(remitente)}",
        TOPE_RECHAZOS_POR_REMITENTE_HORA,
        _HORA_S,
    )
    por_conexion = Bucket(
        f"acceso:rechazo:{tenant_id}:{connection_id}", TOPE_RECHAZOS_POR_CONEXION_HORA, _HORA_S
    )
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


# ------------------------------------------------------------------ código de vínculo (ADR-0228 §6 y adenda)
TIPOS_CON_CODIGO = frozenset({"telegram", "whatsapp_waweb"})
TTL_CODIGO_S = 600
LONGITUD_CODIGO = 8
_ALFABETO = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # sin 0/O, 1/I/L: se teclea y se lee sin confundir
TOPE_INTENTOS_POR_REMITENTE_HORA = 5
TOPE_INTENTOS_POR_CONEXION_HORA = 100
ACCION_VINCULO = "acceso_vinculado"
_FORMA_CODIGO = re.compile(rf"^[{_ALFABETO}]{{{LONGITUD_CODIGO}}}$")
_INICIO_TELEGRAM = re.compile(r"^/start(?:@\w+)?\s+", re.IGNORECASE)


def normalizar_codigo(texto: str) -> str | None:
    """El código dentro del texto del mensaje (admite `/start <código>` de Telegram, minúsculas, espacios y guiones), o
    `None` si no tiene la forma de un código."""
    limpio = _INICIO_TELEGRAM.sub("", (texto or "").strip())
    limpio = re.sub(r"[\s-]", "", limpio).upper()
    return limpio if _FORMA_CODIGO.fullmatch(limpio) else None


def _firma_del_codigo(tenant_id: uuid.UUID, connection_id: uuid.UUID, codigo: str) -> str:
    """HMAC con el secreto del servidor: un código de ~40 bits con un hash simple se recuperaría de Redis en segundos."""
    from core.config import get_settings

    clave = get_settings().app_secret_key.encode()
    mensaje = f"acceso-vinculo:{tenant_id}:{connection_id}:{codigo}".encode()
    return hmac.new(clave, mensaje, hashlib.sha256).hexdigest()


def _clave_codigo(tenant_id: uuid.UUID, connection_id: uuid.UUID, firma: str) -> str:
    return f"acceso:vinculo:{tenant_id}:{connection_id}:{firma}"


def _clave_vigente(tenant_id: uuid.UUID, connection_id: uuid.UUID) -> str:
    return f"acceso:vinculo:{tenant_id}:{connection_id}:vigente"


async def generar_codigo(
    tenant_id: uuid.UUID, connection_id: uuid.UUID, creado_por: uuid.UUID | None
) -> str:
    """Código de un solo uso para vincular a una persona. Solo hay UNO vivo por conexión: pedir otro invalida el anterior.
    En Redis solo queda su HMAC (nunca el código) con vencimiento corto."""
    from core.memory.working import get_redis

    redis = get_redis()
    codigo = "".join(secrets.choice(_ALFABETO) for _ in range(LONGITUD_CODIGO))
    firma = _firma_del_codigo(tenant_id, connection_id, codigo)
    await redis.set(
        _clave_codigo(tenant_id, connection_id, firma),
        json.dumps({"creado_por": str(creado_por) if creado_por else None}),
        ex=TTL_CODIGO_S,
    )
    # Intercambio atómico: dos pedidos a la vez no dejan dos códigos vivos.
    anterior = await redis.set(
        _clave_vigente(tenant_id, connection_id), firma, ex=TTL_CODIGO_S, get=True
    )
    if anterior:
        previa = anterior.decode() if isinstance(anterior, bytes) else str(anterior)
        if previa != firma:
            await redis.delete(_clave_codigo(tenant_id, connection_id, previa))
    return codigo


async def invalidar_codigo(tenant_id: uuid.UUID, connection_id: uuid.UUID) -> None:
    """Al pasar la conexión a pública el código vigente deja de servir (si no, volvería a valer al re-restringirla)."""
    from core.memory.working import get_redis

    redis = get_redis()
    vigente = await redis.getdel(_clave_vigente(tenant_id, connection_id))
    if vigente:
        firma = vigente.decode() if isinstance(vigente, bytes) else str(vigente)
        await redis.delete(_clave_codigo(tenant_id, connection_id, firma))


async def vincular(
    connection_id: uuid.UUID,
    type_id: str | None,
    canal: str,
    remitente: str,
    fields: dict[str, str],
) -> bool:
    """¿El mensaje de un remitente NO autorizado es un código de vínculo vigente? Si lo es, lo consume y deja al
    remitente como contacto autorizado con el id EXACTO que entregó el canal. Nunca lanza: ante cualquier fallo es un
    rechazo normal (el código no se pierde por una excepción que reintente el stream). Sin respuesta al remitente."""
    if (
        type_id not in TIPOS_CON_CODIGO
        or not remitente
        or (fields.get("media") or "[]") not in ("", "[]")
    ):
        return False
    tenant_id = get_current_tenant_id()
    codigo = normalizar_codigo(fields.get("content", ""))
    if tenant_id is None or codigo is None:
        return False
    try:
        from core.memory.working import get_redis

        por_remitente = Bucket(
            f"acceso:intento:{tenant_id}:{connection_id}:{_huella(remitente)}",
            TOPE_INTENTOS_POR_REMITENTE_HORA,
            _HORA_S,
        )
        por_conexion = Bucket(
            f"acceso:intento:{tenant_id}:{connection_id}", TOPE_INTENTOS_POR_CONEXION_HORA, _HORA_S
        )
        # Antes de tocar el código: así no se puede adivinar sin límite ni agotar el cupo de la conexión de un golpe.
        if await hit(por_remitente, name="acceso_intento_remitente", fail_closed=True):
            return False
        if await hit(por_conexion, name="acceso_intento_conexion", fail_closed=True):
            return False
        firma = _firma_del_codigo(tenant_id, connection_id, codigo)
        redis = get_redis()
        clave = _clave_codigo(tenant_id, connection_id, firma)
        crudo = await redis.get(clave)
        if crudo is None:
            return False
        datos = json.loads(crudo.decode() if isinstance(crudo, bytes) else crudo)
        creado_por = datos.get("creado_por")
        async with get_session() as session:
            if not await esta_autorizado(session, tenant_id, connection_id, canal, remitente):
                session.add(
                    ConnectionAuthorizedContact(
                        tenant_id=tenant_id,
                        connection_id=connection_id,
                        canal=canal,
                        external_id=remitente,
                        creado_por=uuid.UUID(creado_por) if creado_por else None,
                    )
                )
                await session.flush()
            # El código se gasta SOLO ahora, con el alta ya hecha y a punto de confirmarse: si la base falla antes, el
            # código sigue vivo; si dos mensajes llegan a la vez, GETDEL deja pasar a uno y el otro deshace su alta.
            if await redis.execute_command("GETDEL", clave) is None:
                raise _CodigoYaUsado
        await record_audit(
            "sistema",
            ACCION_VINCULO,
            input_data={
                "connection_id": str(connection_id),
                "canal": canal,
                "external_id": remitente,
                "creado_por": creado_por,
            },
        )
        return True
    except Exception as exc:
        # Solo el tipo: el DETAIL de Postgres (IntegrityError) trae el `external_id`, un teléfono o id de Telegram.
        log.warning("acceso_vinculo_fallido", error=type(exc).__name__)
        return False
