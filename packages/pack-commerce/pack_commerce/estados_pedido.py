"""Estados de un pedido: la única puerta para cambiarlos a mano, desde la API y el SSR (ADR-0235 §7).

Cerrar un pedido (`cancelado` o `expirado`) devuelve su stock y reabrirlo lo vuelve a tomar, venga de donde venga
(HU-MOS-03). El de la tienda sigue además una tabla cerrada de cambios; los del agente y del mostrador conservan sus
saltos, porque la app y el panel publicados los usan. Quien llama entrega el pedido bloqueado (`FOR UPDATE`).
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from pack_commerce.models import Order, PaymentProof
from pack_commerce.pagos_pedido import CERRADOS, avisar, reabre_devuelto
from pack_commerce.stock import redescontar, reponer
from pack_commerce.tienda import comprador

TIENDA = "tienda"
CONTRAENTREGA = "efectivo_contraentrega"
TRANSFERENCIA = "transferencia"
MotivoCancelacion = Literal["cliente_desistio", "sin_stock", "error_captura", "otro"]
# Lo que se lee en `status_reason`; con `otro`, lo que escribió la persona.
_MOTIVOS_DE_CANCELACION = {
    "cliente_desistio": "El cliente desistió",
    "sin_stock": "Sin stock",
    "error_captura": "Error al registrarlo",
}
# El link vence antes que la reserva: así un pago hecho al límite todavía encuentra sus unidades.
MARGEN_DEL_LINK = timedelta(minutes=15)
_PLAZOS = {
    "pago_en_linea": timedelta(minutes=75),
    TRANSFERENCIA: timedelta(minutes=60),
    CONTRAENTREGA: timedelta(hours=24),
}


class EstadoNoPermitido(Exception):
    """`code` es estable (contrato de la API); el mensaje es para la persona."""

    def __init__(self, code: str, mensaje: str) -> None:
        super().__init__(mensaje)
        self.code = code
        self.mensaje = mensaje


def vence_en(order: Any, ahora: datetime) -> datetime | None:
    """Hasta cuándo aparta stock un pedido de la tienda que se crea o se reabre `ahora`. Pagado, no vence."""
    if order.origin != TIENDA or order.payment_status == "pagado":
        return None
    return ahora + _PLAZOS.get(order.payment_method, timedelta(minutes=60))


def vencimiento_del_link(order: Any) -> datetime | None:
    """El `expires_at` que se le pide a la pasarela para este pedido."""
    return order.expires_at - MARGEN_DEL_LINK if order.expires_at else None


async def cambiar_estado(
    session: Any, order: Any, nuevo: str, *, actor: uuid.UUID | None = None, motivo: str | None = None
) -> None:
    antes = order.status
    if reabre_devuelto(order, nuevo):
        raise EstadoNoPermitido("already_refunded", "El pago de este pedido ya se devolvió. Haz un pedido nuevo.")
    if nuevo == antes:
        return  # repetirlo no cambia quién lo cerró, cuándo ni por qué
    if order.origin == TIENDA:
        await _de_tienda(session, order, antes, nuevo)
    elif nuevo in CERRADOS and antes not in CERRADOS:
        await _devolver_stock(session, order)
    elif antes in CERRADOS and nuevo not in CERRADOS:
        # Los cerrados antes de HU-MOS-03 no devolvieron nada: tampoco vuelven a tomar.
        if not await redescontar(session, order.id):
            raise EstadoNoPermitido("out_of_stock", "Ya no hay unidades suficientes para reabrir este pedido.")
    if nuevo == "cancelado":
        order.cancel_reason, order.cancelled_by, order.cancelled_at = None, actor, datetime.now(UTC)
        if order.payment_status == "pagado":
            await avisar(session, order, "cancelado_pagado", clave=f"{order.id}:{datetime.now(UTC).isoformat()}")
    if nuevo == "cancelado" and motivo:
        order.status_reason = motivo
    elif antes in CERRADOS and nuevo not in CERRADOS:
        olvidar_cierre(order)
    if order.linked_at is not None and antes in CERRADOS and nuevo == "abierto":
        try:
            async with session.begin_nested():
                order.status = nuevo
        except IntegrityError as exc:  # su conversación vinculó otro pedido mientras se reabría
            raise _conversacion_ocupada() from exc
    order.status = nuevo
    order.status_changed_at = datetime.now(UTC)
    if nuevo == "entregado" and antes != "entregado":
        from pack_commerce.module import CRMModule

        await CRMModule._emitir_pedido_entregado(session, order.tenant_id, order, actor)


async def cancelar(
    session: Any, order: Any, motivo: MotivoCancelacion, *, nota: str | None, actor: uuid.UUID | None, clave: str
) -> bool:
    """Cancela un pedido sin entregar y deja por qué, quién y cuándo. `False` si es un reintento: no cambia nada, aunque
    entre tanto lo hayan reabierto."""
    texto = nota if motivo == "otro" else _MOTIVOS_DE_CANCELACION[motivo] + (f": {nota}" if nota else "")
    contenido = hashlib.sha256(f"{motivo}:{nota or ''}".encode()).hexdigest()
    if order.cancel_idempotency_key == clave:
        if order.cancel_request_hash not in (None, contenido):  # nula si se suprimieron los datos del cliente
            raise EstadoNoPermitido("idempotency_key_en_uso", "Esa clave ya se usó con otro contenido.")
        return False
    if order.status in CERRADOS:
        raise EstadoNoPermitido("order_closed", f"Este pedido ya está {order.status}.")
    if order.status == "entregado":
        raise EstadoNoPermitido("order_delivered", "Este pedido ya se entregó. Registra una devolución.")
    await cambiar_estado(session, order, "cancelado", actor=actor, motivo=texto)
    order.cancel_reason = motivo
    order.cancel_idempotency_key, order.cancel_request_hash = clave, contenido
    return True


async def _de_tienda(session: Any, order: Any, antes: str, nuevo: str) -> None:
    if (antes, nuevo) in (("abierto", "despachado"), ("abierto", "entregado"), ("despachado", "entregado")):
        if order.payment_status != "pagado" and order.confirmed_at is None:
            raise EstadoNoPermitido("not_confirmed", "Primero confirma el pedido o espera su pago.")
    elif antes in ("abierto", "despachado") and nuevo == "cancelado":
        order.status_reason = None  # el de esta cancelación lo pone quien llama, si lo hay
        await _devolver_stock(session, order)
    elif antes in CERRADOS and nuevo == "abierto":
        if sin_datos_del_comprador(order):
            raise EstadoNoPermitido("buyer_data_deleted", "Los datos de este comprador ya se borraron. Haz un pedido nuevo.")
        if order.linked_at is not None and order.payment_status != "pagado" and (
            otro := await otro_vinculado(session, order.tenant_id, order.conversation_id, excepto=order.id)
        ):
            raise _conversacion_ocupada(otro.public_order_number)
        if not await tomar_de_nuevo(session, order):
            raise EstadoNoPermitido("out_of_stock", "Ya no hay unidades suficientes para reabrir este pedido.")
        if order.payment_status == "rechazado":
            # Vuelve a esperar un pago: lo que alguien decidió sobre el anterior no vale para el próximo.
            order.payment_status = "pendiente"
            order.payment_status_changed_by = None
        order.pago_consulta = None
        order.payment_link_url = None  # el link vencía con el plazo anterior
    else:
        raise EstadoNoPermitido("invalid_transition", f"Un pedido {antes} de la tienda no puede pasar a {nuevo}.")


def _conversacion_ocupada(numero: str = "") -> EstadoNoPermitido:
    cual = f": {numero}" if numero else ""
    return EstadoNoPermitido(
        "conversation_busy", f"Quien paga este pedido por WhatsApp ya tiene otro por pagar{cual}. Primero ciérralo."
    )


def sin_datos_del_comprador(order: Any) -> bool:
    """Compró en la tienda y sus datos ya se suprimieron: no hay a quién entregarle."""
    return order.buyer_customer_id is not None and order.buyer_phone is None


def por_transferir(order: Any, ahora: datetime) -> bool:
    """El pedido de la tienda espera una transferencia: la misma regla para dar el código, vincular y alargar el plazo."""
    return (
        order.origin == TIENDA
        and order.payment_method == TRANSFERENCIA
        and order.status == "abierto"
        and order.deleted_at is None
        and order.payment_status in ("pendiente", "rechazado")
        and order.pago_consulta != "no_llego"
        and order.expires_at is not None
        and order.expires_at > ahora
        and not sin_datos_del_comprador(order)
    )


async def otro_vinculado(
    session: Any, tenant_id: uuid.UUID, conversation_id: uuid.UUID | None, *, excepto: uuid.UUID | None = None
) -> Any | None:
    """El pedido de la tienda sin pagar que ya tiene esa conversación. La misma condición del índice único de `crm_0029`."""
    consulta = select(Order).where(
        Order.tenant_id == tenant_id,
        Order.conversation_id == conversation_id,
        Order.linked_at.is_not(None),
        Order.status == "abierto",
        Order.payment_status != "pagado",
        Order.deleted_at.is_(None),
    )
    if excepto is not None:
        consulta = consulta.where(Order.id != excepto)
    return (await session.execute(consulta.limit(1))).scalar_one_or_none()


async def vencer_ya(session: Any, order: Any, ahora: datetime) -> bool:
    """Cierra un pedido por transferencia al que se le pasó el plazo, sin esperar el cron. `False` si no está vencido o si
    alguien lo tiene bloqueado: quien llama ya bloqueó otro pedido y no debe esperar. `True` también si entre tanto otro lo
    cerró o quedó pagado: ya no ocupa la conversación."""
    libre = (
        await session.execute(
            select(Order)
            .where(Order.id == order.id, Order.tenant_id == order.tenant_id)
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if libre is not None and (libre.status != "abierto" or libre.payment_status == "pagado"):
        return True
    if (
        libre is None
        or libre.payment_method != TRANSFERENCIA
        or libre.payment_status not in ("pendiente", "rechazado")
        or libre.expires_at is None
        or libre.expires_at > ahora
    ):
        return False
    await cerrar_y_reponer(session, libre, "expirado", "Venció sin pago ni confirmación")
    await session.flush()  # antes de unir el otro: los dos comparten el índice único
    return True


def admite_confirmar(order: Any) -> bool:
    """Solo el contra entrega de la tienda espera al negocio: en línea confirma el pago, y los demás no vencen."""
    return order.origin == TIENDA and order.payment_method == CONTRAENTREGA and order.payment_status != "pagado"


async def confirmar(session: Any, order: Any, *, actor: uuid.UUID | None, reabrir: bool = False) -> bool:
    """El negocio acepta el pedido: queda quién y cuándo, y ya no vence. `False` si ya estaba confirmado: manda el
    primero. `reabrir` vale para uno vencido, que vuelve a tomar su stock; uno cancelado lo cerró una persona."""
    if not admite_confirmar(order):
        raise EstadoNoPermitido("confirmation_not_needed", "Este pedido no necesita que lo confirmes.")
    if order.status == "expirado" and reabrir:
        await cambiar_estado(session, order, "abierto", actor=actor)
    if order.status == "expirado":
        raise EstadoNoPermitido("order_expired", "Este pedido ya venció y sus productos volvieron al inventario.")
    if order.status == "cancelado":
        raise EstadoNoPermitido("order_closed", "Este pedido está cancelado. Si quieres atenderlo, primero reábrelo.")
    if order.confirmed_at is not None:
        return False
    order.confirmed_at = datetime.now(UTC)
    order.confirmed_by = actor
    await comprador.contar(session, order)
    return True


async def tomar_de_nuevo(session: Any, order: Any) -> bool:
    """Aparta otra vez el stock de un pedido cerrado y le da plazo nuevo. `False` si no alcanza, sin cambiar nada."""
    if not await redescontar(session, order.id):
        return False
    order.expires_at = vence_en(order, datetime.now(UTC))
    order.confirmed_at = order.confirmed_by = None
    olvidar_cierre(order)
    return True


def olvidar_cierre(order: Any) -> None:
    """El pedido se reabrió: el motivo y el autor eran del cierre. La clave se queda, por si llega tarde un reintento."""
    order.status_reason = order.cancel_reason = order.cancelled_by = order.cancelled_at = None


async def cerrar_y_reponer(
    session: Any, order: Any, estado: str, motivo: str, *, actor: uuid.UUID | None = None
) -> None:
    """Cierra un pedido abierto por decisión del sistema (vencer) o por una devolución del pago, y devuelve su stock."""
    order.status = estado
    order.status_reason = motivo
    order.status_changed_at = datetime.now(UTC)
    if estado == "cancelado":
        order.cancel_reason, order.cancelled_by, order.cancelled_at = None, actor, order.status_changed_at
    await _devolver_stock(session, order)
    if order.origin == TIENDA:
        if estado == "expirado" and order.pago_consulta != "no_llego" and await _quedo_incompleta(session, order):
            await avisar(session, order, "transferencia_incompleta", clave=str(order.id))


async def _quedo_incompleta(session: Any, order: Any) -> bool:
    """¿Transfirieron una parte y el pedido venció así? El negocio tiene plata que no es suya."""
    if order.payment_method != TRANSFERENCIA or order.payment_status != "rechazado":
        return False
    filas = await session.execute(
        select(PaymentProof.match["motivos"]).where(
            PaymentProof.tenant_id == order.tenant_id,
            PaymentProof.order_id == order.id,
            PaymentProof.status == "rechazado",
            PaymentProof.reviewed_at.is_(None),  # si alguien ya lo miró, ya sabe qué pasó con esa plata
            PaymentProof.deleted_at.is_(None),
        )
    )
    return ["monto_menor"] in filas.scalars().all()


async def _devolver_stock(session: Any, order: Any) -> None:
    if not await reponer(session, order.id):
        await avisar(session, order, "inventario_sin_dato", clave=str(order.id))
