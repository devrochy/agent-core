"""Lo que un comprador puede hacer con su pedido: ver en qué va y pagarlo en línea (HU-TDA-08, ADR-0235 §4, §6 y §8).

- **El token es la única llave.** Se busca `(tenant_id, public_token_hash)` dentro del negocio ya resuelto: el número del
  pedido no abre nada y un token de otra tienda responde el mismo 404 que uno inventado.
- **Consultar no cambia nada.** Volver de la pasarela no prueba un pago: `pagado` lo pone solo `aplicar_pago`.
- **Un solo punto pide el link,** en el primer intento y en los reintentos, siempre fuera de una transacción. Si la
  pasarela falla, el pedido sigue ahí y se puede repetir: `create_link` es idempotente por referencia y, antes de crear
  otro, le pregunta a la pasarela si ya pagaron.
- No se devuelve la dirección, el documento, el teléfono ni el correo.
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, Field
from sqlalchemy import select

from core.api.errors import ApiError
from core.db.session import get_session
from core.shared.logger import get_logger
from pack_commerce.estados_pedido import vencimiento_del_link
from pack_commerce.formas_de_pago import PAGO_EN_LINEA
from pack_commerce.foto_pedido import moneda_del_negocio
from pack_commerce.models import Order, OrderItem
from pack_commerce.vivos import pedido_vivo

from . import direccion
from .checkout import huella_del_token

log = get_logger(__name__)

_TOKEN = re.compile(r"[0-9a-f]{64}")

Situacion = Literal[
    "por_pagar", "pago_rechazado", "por_confirmar", "confirmado", "pagado", "en_revision", "devuelto",
    "despachado", "entregado", "cancelado", "vencido",
]


class RenglonDelPedido(BaseModel):
    variante_id: uuid.UUID
    descripcion: str | None
    cantidad: int
    precio: str


class PedidoPublico(BaseModel):
    numero: str
    situacion: Situacion = Field(
        description="`por_pagar` también mientras la pasarela confirma: volver de pagar no es un pago. `en_revision`: el "
        "negocio está mirando un pago."
    )
    pagado: bool = Field(description="El pago está confirmado, aunque el pedido se haya cancelado después.")
    moneda: str
    total: str
    entrega: str
    metodo_pago: str
    vence_en: datetime | None = Field(description="Hasta cuándo se apartan los productos. Nulo: ya no vence.")
    paga_hasta: datetime | None = Field(description="Hasta cuándo se puede pagar en línea.")
    puede_pagar: bool
    renglones: list[RenglonDelPedido]


class PagoDelPedido(BaseModel):
    url: str = Field(description="Página de la pasarela. Al terminar vuelve a `/pedido/{numero}` de la tienda.")


def _situacion(order: Any) -> Situacion:
    if order.payment_status in ("devuelto", "en_revision"):
        return order.payment_status
    if order.status in ("despachado", "entregado", "cancelado"):
        return order.status
    if order.status == "expirado":
        return "vencido"
    if order.payment_status == "pagado":
        return "pagado"
    if order.payment_method == PAGO_EN_LINEA:
        return "pago_rechazado" if order.payment_status == "rechazado" else "por_pagar"
    return "confirmado" if order.confirmed_at is not None else "por_confirmar"


def _paga_hasta(order: Any) -> datetime | None:
    """Mientras se pueda pagar en línea; si no, nulo."""
    if order.payment_method != PAGO_EN_LINEA or _situacion(order) not in ("por_pagar", "pago_rechazado"):
        return None
    return vencimiento_del_link(order)


def _se_puede_pagar(order: Any, ahora: datetime) -> bool:
    hasta = _paga_hasta(order)
    return hasta is not None and ahora < hasta


async def _por_token(session: Any, tenant_id: uuid.UUID, token: str) -> Order:
    order = None
    if _TOKEN.fullmatch(token):
        order = (
            await session.execute(
                select(Order).where(
                    Order.tenant_id == tenant_id,
                    Order.public_token_hash == huella_del_token(token),
                    Order.deleted_at.is_(None),
                )
            )
        ).scalar_one_or_none()
    if order is None:
        raise ApiError(404, "pedido_no_encontrado", "No encontramos ese pedido.")
    return order


async def ver(tenant_id: uuid.UUID, token: str) -> PedidoPublico:
    moneda = await moneda_del_negocio()
    async with get_session() as session:
        order = await _por_token(session, tenant_id, token)
        renglones = (
            await session.execute(
                select(OrderItem)
                .where(OrderItem.tenant_id == tenant_id, OrderItem.order_id == order.id)
                .order_by(OrderItem.description, OrderItem.id)
            )
        ).scalars().all()
        espera = order.status == "abierto" and order.payment_status != "pagado" and order.confirmed_at is None
        return PedidoPublico(
            numero=order.public_order_number,
            situacion=_situacion(order),
            pagado=order.payment_status == "pagado",
            moneda=moneda,
            total=f"{Decimal(str(order.total)):.2f}",
            entrega=order.delivery_method,
            metodo_pago=order.payment_method,
            vence_en=order.expires_at if espera else None,
            paga_hasta=_paga_hasta(order),
            puede_pagar=_se_puede_pagar(order, datetime.now(UTC)),
            renglones=[
                RenglonDelPedido(
                    variante_id=r.variant_id,
                    descripcion=r.description,
                    cantidad=r.quantity,
                    precio=f"{Decimal(str(r.unit_price)):.2f}",
                )
                for r in renglones
            ],
        )


async def pagable(tenant_id: uuid.UUID, token: str) -> Order:
    """El pedido de ese token, si todavía se puede pagar en línea."""
    async with get_session() as session:
        order = await _por_token(session, tenant_id, token)
    if not _se_puede_pagar(order, datetime.now(UTC)):
        raise ApiError(409, "no_se_puede_pagar", "Este pedido ya no se puede pagar en línea.")
    return order


async def pedir_link(tenant_id: uuid.UUID, order: Order, subdominio: str) -> PagoDelPedido:
    """El link vigente del pedido o uno nuevo. Sin ninguna sesión abierta: habla con la pasarela."""
    from core.payments import (
        EN_REVISION,
        SIN_TIEMPO,
        YA_PAGADO,
        PaymentCapabilityError,
        capacidad_de_pagos,
        crear_link_con_vencimiento,
    )

    capacidad = await capacidad_de_pagos()
    vence = vencimiento_del_link(order)
    if capacidad is None or vence is None:
        raise ApiError(409, "no_se_puede_pagar", "El negocio no está recibiendo pagos en línea. Escríbele para acordar el pago.")
    referencia = order.public_order_number
    regreso = f"{direccion.url_de(subdominio)}/pedido/{referencia}"
    try:
        link = await crear_link_con_vencimiento(
            capacidad,
            expires_at=vence,
            return_url=regreso if regreso.startswith("https://") else None,
            reference=referencia,
            amount=float(order.total),
            description=f"Pedido {referencia}",
            method="online",
        )
    except PaymentCapabilityError as exc:
        if exc.code in (YA_PAGADO, EN_REVISION):
            raise ApiError(409, "pago_recibido", "Ya recibimos un pago de este pedido. Lo estamos confirmando.") from exc
        if exc.code == SIN_TIEMPO:
            raise ApiError(409, "sin_tiempo", "Queda muy poco tiempo para pagar este pedido. Haz uno nuevo.") from exc
        log.warning("tienda_link_de_pago_rechazado", order_id=str(order.id), code=exc.code)
        raise _sin_pasarela() from exc
    if not link.url:
        raise _sin_pasarela()
    async with get_session() as session:
        actual = await pedido_vivo(session, order.id, tenant_id, bloquear=True)
        # Pudo pagarse, vencer o reabrirse con otro plazo mientras respondía la pasarela.
        if actual is None or not _se_puede_pagar(actual, datetime.now(UTC)) or actual.expires_at != order.expires_at:
            raise ApiError(409, "no_se_puede_pagar", "Este pedido cambió. Revisa cómo quedó.")
        actual.payment_reference, actual.payment_link_url = referencia, link.url
    return PagoDelPedido(url=link.url)


def _sin_pasarela() -> ApiError:
    return ApiError(
        503, "pasarela_no_disponible", "No pudimos abrir el pago. Tu pedido sigue apartado: intenta de nuevo.", headers={"Retry-After": "5"}
    )
