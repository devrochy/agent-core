"""Estados de un pedido: la única puerta para cambiarlos a mano, desde la API y el SSR (ADR-0235 §7).

Un pedido de la tienda sigue una tabla cerrada, porque aparta stock: cancelarlo lo devuelve y reabrirlo lo vuelve a
tomar. Los pedidos del agente y del mostrador conservan sus saltos hasta HU-MOS-03. Quien llama entrega el pedido
bloqueado (`FOR UPDATE`).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from pack_commerce.pagos_pedido import CERRADOS, avisar, reabre_devuelto
from pack_commerce.stock import redescontar, reponer

TIENDA = "tienda"
# El link vence antes que la reserva: así un pago hecho al límite todavía encuentra sus unidades.
MARGEN_DEL_LINK = timedelta(minutes=15)
_PLAZOS = {
    "pago_en_linea": timedelta(minutes=75),
    "transferencia": timedelta(minutes=60),
    "efectivo_contraentrega": timedelta(hours=24),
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


async def cambiar_estado(session: Any, order: Any, nuevo: str, *, actor: uuid.UUID | None = None) -> None:
    antes = order.status
    if reabre_devuelto(order, nuevo):
        raise EstadoNoPermitido("already_refunded", "El pago de este pedido ya se devolvió. Haz un pedido nuevo.")
    if order.origin == TIENDA:
        if nuevo == antes:
            return
        await _de_tienda(session, order, antes, nuevo)
    order.status = nuevo
    order.status_changed_at = datetime.now(UTC)
    if nuevo == "entregado" and antes != "entregado":
        from pack_commerce.module import CRMModule

        await CRMModule._emitir_pedido_entregado(session, order.tenant_id, order, actor)


async def _de_tienda(session: Any, order: Any, antes: str, nuevo: str) -> None:
    if (antes, nuevo) in (("abierto", "despachado"), ("abierto", "entregado"), ("despachado", "entregado")):
        if order.payment_status != "pagado" and order.confirmed_at is None:
            raise EstadoNoPermitido("not_confirmed", "Primero confirma el pedido o espera su pago.")
    elif antes in ("abierto", "despachado") and nuevo == "cancelado":
        await _devolver_stock(session, order)
        if order.payment_status == "pagado":
            await avisar(session, order, "cancelado_pagado", clave=f"{order.id}:{datetime.now(UTC).isoformat()}")
    elif antes in CERRADOS and nuevo == "abierto":
        if not await tomar_de_nuevo(session, order):
            raise EstadoNoPermitido("out_of_stock", "Ya no hay unidades suficientes para reabrir este pedido.")
        if order.payment_status == "rechazado":
            # Vuelve a esperar un pago: lo que alguien decidió sobre el anterior no vale para el próximo.
            order.payment_status = "pendiente"
            order.payment_status_changed_by = None
        order.pago_consulta = None
    else:
        raise EstadoNoPermitido("invalid_transition", f"Un pedido {antes} de la tienda no puede pasar a {nuevo}.")


async def tomar_de_nuevo(session: Any, order: Any) -> bool:
    """Aparta otra vez el stock de un pedido cerrado y le da plazo nuevo. `False` si no alcanza, sin cambiar nada."""
    if not await redescontar(session, order.id):
        return False
    order.expires_at = vence_en(order, datetime.now(UTC))
    order.confirmed_at = order.confirmed_by = None
    return True


async def cerrar_y_reponer(session: Any, order: Any, estado: str, motivo: str) -> None:
    """Cierra un pedido por decisión del sistema (vencer) o por una devolución. Solo la tienda devuelve stock."""
    order.status = estado
    order.status_reason = motivo
    order.status_changed_at = datetime.now(UTC)
    if order.origin == TIENDA:
        await _devolver_stock(session, order)


async def _devolver_stock(session: Any, order: Any) -> None:
    if not await reponer(session, order.id):
        await avisar(session, order, "inventario_sin_dato", clave=str(order.id))
