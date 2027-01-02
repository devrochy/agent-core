"""Foto del pedido para los eventos `order.paid` y `order.delivered` (ADR-0221 §4, HU-FAC-06).

El payload lleva solo ids, canal y montos en texto decimal (convención de `core/shared/events.py`):
nada de datos personales del cliente. La versión `order/1` va en `snapshot`; quien consume (el pack de
facturación) manda a revisión una versión que no reconoce.

Commerce calcula en flotante y guarda `Numeric(12, 2)`; aquí todo se pasa a `Decimal` con dos decimales
antes de serializar. `subtotal` es la suma de los renglones (no el de la cotización, que puede no existir);
`discount` es el de la cotización (0 si no hay) y el consumidor tolera 0,01 de diferencia por redondeo.
"""

from __future__ import annotations

import uuid
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

import structlog
from sqlalchemy import select

from core.db.models import Conversation, Customer
from core.shared.telefono import telefono_de_whatsapp
from pack_commerce.models import Order, OrderItem, Product, ProductVariant, Quote

log = structlog.get_logger()

SNAPSHOT = "order/1"
MONEDA_POR_DEFECTO = "COP"
_DOS = Decimal("0.01")


def _dec(valor: Any) -> Decimal:
    return Decimal(str(valor if valor is not None else 0)).quantize(_DOS, rounding=ROUND_HALF_UP)


def texto_descripcion(nombre_producto: str | None, atributos: dict | None) -> str:
    """Lo que se congela en el renglón: nombre del producto y, si los hay, sus atributos (`talla: M`)."""
    nombre = (nombre_producto or "").strip() or "Producto"
    extra = ", ".join(f"{k}: {v}" for k, v in sorted((atributos or {}).items()) if str(v).strip())
    return f"{nombre} ({extra})" if extra else nombre


async def _es_su_numero(session: Any, order: Order) -> bool:
    """¿Quien escribe por WhatsApp tiene el teléfono de la compra? Sin número (`@lid`) no se sabe: no."""
    externo = (
        await session.execute(
            select(Customer.external_id).where(
                Customer.id == order.customer_id, Customer.tenant_id == order.tenant_id, Customer.channel == "whatsapp"
            )
        )
    ).scalar_one_or_none()
    telefono = telefono_de_whatsapp(externo) if externo else None
    return telefono is not None and telefono == order.buyer_phone


async def descripcion_de_variante(session, variant_id: uuid.UUID, tenant_id: uuid.UUID) -> str:  # type: ignore[no-untyped-def]
    """Descripción vigente de una variante; la usan `crear_pedido` y el respaldo de los pedidos
    anteriores a la migración `crm_0022`, cuyos renglones no tienen descripción congelada."""
    fila = (
        await session.execute(
            select(Product.name, ProductVariant.attributes)
            .join(Product, Product.id == ProductVariant.product_id)
            .where(
                ProductVariant.id == variant_id,
                ProductVariant.tenant_id == tenant_id,
                Product.tenant_id == tenant_id,
            )
        )
    ).first()
    if fila is None:
        return texto_descripcion(None, None)
    return texto_descripcion(fila[0], fila[1])


async def moneda_del_negocio() -> str:
    """Código de moneda de commerce. Nunca lanza: el evento se emite dentro de la transacción que marca el
    pago (también en el webhook de Wompi) y una excepción aquí tumbaría el registro del pago."""
    try:
        from core.plugin_manager import plugin_manager

        config = await plugin_manager.load_config("pack_commerce")
        codigo = str(getattr(config, "currency_code", "") or "").strip().upper()
        return codigo or MONEDA_POR_DEFECTO
    except Exception:
        log.warning("foto_pedido_moneda_respaldo")
        return MONEDA_POR_DEFECTO


def _metodo_para_facturar(order: Order) -> str:
    """Con qué se pagó, si alguien lo registró; si no, lo acordado (adenda de ADR-0231). Una contraentrega conserva el suyo
    aunque se cobre antes: su factura sale una sola vez, de `order.delivered`."""
    if order.payment_method == "efectivo_contraentrega":
        return order.payment_method
    return order.paid_method or order.payment_method


async def construir_foto(session, order: Order) -> dict[str, Any]:  # type: ignore[no-untyped-def]
    """Payload `order/1`. Se arma en la misma transacción que el cambio de estado o de pago."""
    items = (
        await session.execute(
            select(OrderItem)
            .where(OrderItem.order_id == order.id, OrderItem.tenant_id == order.tenant_id)
            .order_by(OrderItem.id)
        )
    ).scalars().all()
    lineas: list[dict[str, Any]] = []
    subtotal = Decimal("0.00")
    for item in items:
        precio = _dec(item.unit_price)
        total_linea = (precio * item.quantity).quantize(_DOS, rounding=ROUND_HALF_UP)
        subtotal += total_linea
        descripcion = item.description or await descripcion_de_variante(session, item.variant_id, order.tenant_id)
        lineas.append(
            {
                "variant_id": str(item.variant_id),
                "description": descripcion,
                "quantity": item.quantity,
                "unit_price": str(precio),
                "line_total": str(total_linea),
            }
        )
    descuento = Decimal("0.00")
    if order.discount is not None:
        # Pedido de mostrador (ADR-0231): no tiene cotización, el descuento vive en el pedido.
        descuento = _dec(order.discount)
    elif order.quote_id is not None:
        quote = (
            await session.execute(
                select(Quote).where(Quote.id == order.quote_id, Quote.tenant_id == order.tenant_id)
            )
        ).scalar_one_or_none()
        if quote is not None:
            descuento = _dec(quote.discount)
    canal = None
    if order.origin == "tienda":
        canal = "tienda"  # antes que la conversación: al vincularlo a WhatsApp sigue siendo una venta de la tienda
    elif order.conversation_id is not None:
        canal = (
            await session.execute(
                select(Conversation.channel).where(
                    Conversation.id == order.conversation_id, Conversation.tenant_id == order.tenant_id
                )
            )
        ).scalar_one_or_none()
    elif order.origin == "mostrador":
        canal = "mostrador"  # ADR-0231: sin conversación, el canal es el mostrador
    # A quién se le entrega la factura. Un pedido de la tienda lo pudo pagar otra persona, y la factura trae los datos de quien
    # compró: va al chat solo si es su mismo número. Si no, queda en la página del pedido (ADR-0235 §11).
    cliente, conversacion = order.customer_id, order.conversation_id
    if order.buyer_customer_id and conversacion is not None and not await _es_su_numero(session, order):
        cliente, conversacion = order.buyer_customer_id, None
    return {
        "snapshot": SNAPSHOT,
        "order_id": str(order.id),
        "public_order_number": order.public_order_number,
        "customer_id": str(cliente),
        # De quién son los datos fiscales, si no son los de `customer_id` (ADR-0235 §11). Nulo fuera de la tienda.
        "fiscal_customer_id": str(order.buyer_customer_id) if order.buyer_customer_id else None,
        "conversation_id": str(conversacion) if conversacion is not None else "",
        "channel": canal or "",
        "payment_method": _metodo_para_facturar(order),
        "currency": await moneda_del_negocio(),
        "subtotal": str(subtotal),
        "discount": str(descuento),
        "total": str(_dec(order.total)),
        "lines": lineas,
    }
