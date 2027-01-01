"""Pagar por transferencia un pedido de la tienda, con el agente del negocio por WhatsApp (HU-TDA-15, ADR-0235 §2).

1. La página del pedido pide el enlace (`enlace_de_whatsapp`): abre WhatsApp con un mensaje que trae un código.
2. El agente llama `vincular_pedido_de_tienda` (`vincular`): el servidor busca el código en los mensajes que la persona
   escribió, no en lo que diga el modelo, y une el pedido a esa conversación. Desde ahí sigue `comprobar_transferencia`.

- **El código se deriva del id con la clave de la plataforma,** como el token público: pedirlo otra vez da el mismo y en la
  base solo está su huella. Sirve para una sola conversación.
- **Un código inventado, de otro negocio o ya usado recibe la misma respuesta,** y solo esos cuentan como intento fallido.
- **Una conversación tiene un solo pedido vinculado sin pagar.** También lo garantiza un índice único.
- **La forma de pago se ofrece solo si alguien va a contestar.** Ante cualquier error, no se ofrece.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from core.api.errors import ApiError
from core.config import get_settings
from core.db.session import get_session
from core.security import rate_limit
from core.shared.logger import get_logger
from core.shared.tenant import get_current_tenant_id
from pack_commerce.estados_pedido import (
    TIENDA,
    TRANSFERENCIA,
    otro_vinculado,
    por_transferir,
    vencer_ya,
)
from pack_commerce.models import Order
from pack_commerce.vivos import pedido_vivo

log = get_logger(__name__)

ACCION = "vincular_pedido_de_tienda"
PLAZO_AL_VINCULAR = timedelta(minutes=30)
_CODIGO = re.compile(r"\bPAGO((?:-[A-Z2-7]{4}){4})\b", re.IGNORECASE)
_MENSAJES = 5  # el código puede venir unos mensajes atrás
_CACHE_S = 60
_HORA_S = 3600


class EnlaceDeWhatsApp(BaseModel):
    url: str = Field(description="Abre WhatsApp con el mensaje ya escrito. No lo muestres ni lo guardes: trae un código.")


# ------------------------------------------------------------------ código y mensaje
def codigo_de(order_id: uuid.UUID) -> str:
    """80 bits en base32, en grupos de cuatro: se distingue de una palabra y nadie lo adivina."""
    clave = get_settings().app_secret_key.encode()
    crudo = hmac.new(clave, b"tienda-transferencia:v1:" + order_id.bytes, hashlib.sha256).digest()[:10]
    letras = base64.b32encode(crudo).decode()
    return "PAGO-" + "-".join(letras[i : i + 4] for i in range(0, 16, 4))


def huella_del_codigo(codigo: str) -> str:
    return hashlib.sha256(codigo.upper().encode()).hexdigest()


def mensaje_de(codigo: str) -> str:
    return f"Hola, quiero pagar por transferencia mi pedido de la tienda. Mi código es {codigo}"


def codigo_en(mensajes: list[str]) -> tuple[str, bool] | None:
    """El código más reciente y si venía en el último mensaje. `mensajes` va del más nuevo al más viejo."""
    for posicion, texto in enumerate(mensajes):
        if hallados := _CODIGO.findall(texto or ""):
            return f"PAGO{hallados[-1]}".upper(), posicion == 0
    return None


# ------------------------------------------------------------------ ¿hay quien conteste?
async def quienes_atienden(tenant_id: uuid.UUID, mensaje: str | None = None, *, estricto: bool = False) -> list[Any]:
    """Las conexiones de WhatsApp que recibirían el pedido ahora; la principal primero. Además de contestar, su agente debe
    tener una cuenta a la cual transferir, y el mensaje no debe pasar directo a una persona. Un error es
    «nadie», salvo con `estricto`, que lo propaga."""
    from core.kernel.whatsapp_atiende import whatsapp_que_atiende
    from pack_commerce.formas_de_pago import cuentas_del_agente

    mensaje = mensaje or mensaje_de(codigo_de(uuid.UUID(int=0)))
    salida: list[Any] = []
    try:
        for conexion in await whatsapp_que_atiende(tenant_id, accion=ACCION, mensaje=mensaje, estricto=estricto):
            if not conexion.escala(mensaje) and all([await cuentas_del_agente(a) for a in conexion.agentes]):
                salida.append(conexion)
    except Exception as exc:
        if estricto:
            raise
        log.warning("tienda_transferencia_no_disponible", tenant_id=str(tenant_id), error=type(exc).__name__)
    return salida


async def _su_conexion(tenant_id: uuid.UUID, order: Any) -> uuid.UUID | None:
    """Un pedido vinculado sigue en el mismo WhatsApp: en otro número sería otra conversación y su código no serviría."""
    if order.linked_at is None:
        return None
    from core.db.models import Conversation

    async with get_session() as session:
        return (
            await session.execute(
                select(Conversation.connection_id).where(
                    Conversation.id == order.conversation_id, Conversation.tenant_id == tenant_id
                )
            )
        ).scalar_one_or_none()


async def disponible(tenant_id: uuid.UUID, *, fresca: bool, order: Any = None, estricto: bool = False) -> bool:
    """¿Se puede pagar hoy por transferencia? Con `order`, si ese pedido puede. `fresca=False` acepta la respuesta de hace un
    minuto: es para lo que solo se mira. Con `estricto`, un «no» guardado se vuelve a comprobar y un error se propaga."""
    atienden = await _guardadas(tenant_id, fresca=fresca, estricto=estricto)
    suya = await _su_conexion(tenant_id, order) if atienden and order is not None else None
    return str(suya) in atienden if suya is not None else bool(atienden)


async def _guardadas(tenant_id: uuid.UUID, *, fresca: bool, estricto: bool = False) -> list[str]:
    from redis.exceptions import RedisError

    from core.memory.working import get_redis

    clave = f"tienda:transferencia:{tenant_id}"
    if not fresca:
        try:
            guardadas = await get_redis().get(clave)
        except RedisError:
            guardadas = None
        if guardadas is not None:
            texto = guardadas.decode() if isinstance(guardadas, bytes) else str(guardadas)
            if (ids := texto.split()) or not estricto:
                return ids
    ids = [str(c.connection_id) for c in await quienes_atienden(tenant_id, estricto=estricto)]
    try:
        await get_redis().set(clave, " ".join(ids), ex=_CACHE_S)
    except RedisError:
        pass
    return ids


# ------------------------------------------------------------------ la página pide el enlace
async def enlace_de_whatsapp(tenant_id: uuid.UUID, order: Order) -> EnlaceDeWhatsApp:
    """El enlace de un pedido cuya llave ya se comprobó."""
    codigo = codigo_de(order.id)
    if not por_transferir(order, datetime.now(UTC)):
        raise _no_se_puede()
    # Antes de bloquear el pedido: consulta conexiones, créditos y releases en sus propias sesiones.
    suya = await _su_conexion(tenant_id, order)
    atienden = await quienes_atienden(tenant_id, mensaje_de(codigo))
    conexion = next((c for c in atienden if suya is None or c.connection_id == suya), None)
    if conexion is None:
        raise ApiError(409, "whatsapp_no_disponible", "El negocio no está atendiendo por WhatsApp en este momento.")
    async with get_session() as session:
        actual = await pedido_vivo(session, order.id, tenant_id, bloquear=True)
        if actual is None or not por_transferir(actual, datetime.now(UTC)):
            raise _no_se_puede()
        actual.link_code_hash = huella_del_codigo(codigo)
    return EnlaceDeWhatsApp(url=f"https://wa.me/{conexion.numero}?text={quote(mensaje_de(codigo), safe='')}")


def _no_se_puede() -> ApiError:
    return ApiError(409, "no_se_puede_transferir", "Este pedido ya no se puede pagar por transferencia.")


# ------------------------------------------------------------------ el agente vincula
_NO_SIRVE = {
    "error": "codigo_no_sirve",
    "detail": "Ese código no corresponde a un pedido por pagar.",
    "hint": "Pídele que abra la página de su pedido y toque otra vez el botón de WhatsApp. No adivines el número del pedido.",
}
_VENCIDO = {
    "error": "pedido_no_disponible",
    "detail": "Ese pedido ya no espera un pago: venció, se canceló o ya se pagó.",
    "hint": "Dile que revise la página de su pedido. Si venció y todavía lo quiere, que haga otro en la tienda. Que no transfiera.",
}


_YA_VIO_LAS_CUENTAS = (
    "Las cuentas ya están más arriba en este chat: no las escribas. Si no las encuentra, que toque otra vez el botón de "
    "WhatsApp en la página de su pedido y el sistema las manda de nuevo. Cuando transfiera, que mande la foto del comprobante."
)
_EN_REVISION = {
    "error": "pago_en_revision",
    "detail": "El negocio ya está revisando el comprobante de ese pedido.",
    "hint": "Dile que su comprobante está en revisión y que le avisarán. Que no transfiera otra vez ni haga otro pedido.",
}


def _ocupada(numero: str) -> dict[str, Any]:
    return {
        "error": "otro_pedido_por_pagar",
        "detail": f"Esta conversación ya tiene el pedido {numero} de la tienda por pagar.",
        "hint": f"Sigue con el pedido {numero}. El otro se puede pagar cuando ese se pague, venza o se cancele.",
    }


async def vincular(context: Any) -> dict[str, Any]:
    from core.db.models import Message
    from pack_commerce.skills import _transfer_safe_append

    tenant_id = get_current_tenant_id()
    if tenant_id is None or context.channel != "whatsapp":
        return {"error": "solo_por_whatsapp", "detail": "Un pedido de la tienda se paga por transferencia solo por WhatsApp."}
    conversacion = context.conversation_id
    async with get_session() as session:
        mensajes = (
            await session.execute(
                select(Message.content)
                .where(
                    Message.tenant_id == tenant_id,
                    Message.conversation_id == conversacion,
                    Message.direction == "inbound",
                )
                .order_by(Message.created_at.desc())
                .limit(_MENSAJES)
            )
        ).scalars().all()
    hallado = codigo_en(list(mensajes))
    if hallado is None:
        return {
            "error": "sin_codigo",
            "detail": "No hay un código de pedido en los últimos mensajes.",
            "hint": "Pídele que abra la página de su pedido y toque el botón de WhatsApp: el mensaje ya trae el código.",
        }
    codigo, recien_llegado = hallado
    fallos = (
        rate_limit.Bucket(f"rl:tienda:vincular:fallos:c:{conversacion}", 5, _HORA_S),
        rate_limit.Bucket(f"rl:tienda:vincular:fallos:n:{tenant_id}", 200, _HORA_S),
    )
    usos = rate_limit.Bucket(f"rl:tienda:vincular:c:{conversacion}", 40, _HORA_S)
    if await rate_limit.hit(usos, guards=fallos, name="tienda_vincular", fail_closed=True):
        return {"error": "demasiados_intentos", "detail": "Demasiados intentos. Que pruebe de nuevo en una hora."}
    cuentas = await _transfer_safe_append(context.agent_id)

    async with get_session() as session:
        try:
            async with session.begin_nested():
                salida = await _unir(session, tenant_id, context, codigo, con_cuentas=bool(cuentas))
        except IntegrityError:  # otro mensaje de la misma conversación vinculó otro pedido a la vez
            otro = await otro_vinculado(session, tenant_id, conversacion)
            salida = _ocupada(otro.public_order_number) if otro is not None else dict(_VENCIDO)
    if salida.get("error") == _NO_SIRVE["error"]:
        for cupo in fallos:
            await rate_limit.record(cupo, name="tienda_vincular")
    if "error" in salida:
        return salida
    if recien_llegado or not salida.get("repetido"):
        return salida | await _con_cuentas(context, cuentas)
    return salida | {"hint": f"Llama consultar_estado_pedido con {salida['public_order_number']}. {_YA_VIO_LAS_CUENTAS}"}


async def _unir(
    session: Any, tenant_id: uuid.UUID, context: Any, codigo: str, *, con_cuentas: bool
) -> dict[str, Any]:
    order = (
        await session.execute(
            select(Order)
            .where(
                Order.tenant_id == tenant_id,
                Order.link_code_hash == huella_del_codigo(codigo),
                Order.origin == TIENDA,
                Order.deleted_at.is_(None),
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    # Antes que el vencimiento: quien prueba códigos no debe saber que acertó con el pedido de otro.
    if order is None or (order.linked_at is not None and order.conversation_id != context.conversation_id):
        return dict(_NO_SIRVE)
    ahora = datetime.now(UTC)
    if order.linked_at is not None and order.status == "abierto" and order.payment_status == "en_revision":
        return dict(_EN_REVISION)
    if not por_transferir(order, ahora):
        return dict(_VENCIDO)
    if order.linked_at is not None:
        return _vinculado(order) | {"repetido": True}
    otro = await otro_vinculado(session, tenant_id, context.conversation_id, excepto=order.id)
    if otro is not None and not await vencer_ya(session, otro, ahora):
        return _ocupada(otro.public_order_number)
    if not con_cuentas:  # se la quitaron al agente después de ofrecerla: no se une un pedido que no puede pagar
        return {
            "error": "sin_cuentas",
            "detail": f"No hay una cuenta para que transfieran el pedido {order.public_order_number}.",
            "escalate": True,
        }
    order.customer_id, order.conversation_id = context.customer_id, context.conversation_id
    order.linked_at = ahora
    order.expires_at = max(order.expires_at, ahora + PLAZO_AL_VINCULAR)
    order.status_changed_at = ahora  # la sincronización de la app lo toma como marca de cambio
    await session.flush()
    log.info("tienda_pedido_vinculado", order_id=str(order.id))
    return _vinculado(order)


def _vinculado(order: Any) -> dict[str, Any]:
    """Sin `order_id`: lo fija `consultar_estado_pedido`. La entrega y la ciudad dejan ver si el pedido es de otra persona;
    el nombre, la dirección, el teléfono y el documento no salen."""
    salida = {
        "public_order_number": order.public_order_number,
        "total": float(order.total),
        "entrega": "domicilio" if order.delivery_method == "domicilio" else "recoger en tienda",
        "detalle": f"El pedido {order.public_order_number} quedó unido a esta conversación. Falta el pago.",
        "hint": f"Llama consultar_estado_pedido con {order.public_order_number}. Dile qué pedido es, cómo se entrega y el total, "
        "y pídele confirmar que es el suyo antes de transferir. El sistema manda las cuentas: no las escribas. Cuando "
        "transfiera, que mande la foto del comprobante.",
    }
    if order.delivery_method == "domicilio" and order.delivery_city:
        salida["ciudad"] = order.delivery_city
    return salida


async def _con_cuentas(context: Any, cuentas: str) -> dict[str, Any]:
    from pack_commerce.skills import _AVISO_QR_SIN_IMAGEN, _qr_de_transferencia

    if not cuentas:
        return {}
    qr_url, hay_qr = await _qr_de_transferencia(context.agent_id, context.channel)
    if qr_url:
        return {"_safe_append": cuentas, "_image_url": qr_url}
    return {"_safe_append": f"{cuentas}\n\n{_AVISO_QR_SIN_IMAGEN}" if hay_qr else cuentas}


__all__ = [
    "ACCION",
    "TRANSFERENCIA",
    "EnlaceDeWhatsApp",
    "disponible",
    "enlace_de_whatsapp",
    "vincular",
]
