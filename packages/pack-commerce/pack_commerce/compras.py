"""Qué pedidos cuentan como compra de un cliente: una sola regla para Clientes y para la clasificación."""

from __future__ import annotations

from typing import Any

from sqlalchemy import ColumnElement, and_, func, or_, select

from pack_commerce.models import Order, OrderReturn

SIN_COMPRA = ("cancelado", "expirado")


def valor_devuelto() -> ColumnElement[Any]:
    """Lo devuelto de cada pedido (subconsulta correlacionada con `Order`)."""
    return func.coalesce(
        select(func.sum(OrderReturn.amount))
        .where(OrderReturn.tenant_id == Order.tenant_id, OrderReturn.order_id == Order.id)
        .correlate(Order)
        .scalar_subquery(),
        0,
    )


def es_compra() -> ColumnElement[bool]:
    """Fuera los cancelados, los vencidos, los de pago devuelto y los que se devolvieron completos."""
    devuelto = valor_devuelto()
    return and_(
        Order.status.not_in(SIN_COMPRA),
        Order.payment_status != "devuelto",
        or_(devuelto == 0, devuelto < Order.total),
    )
