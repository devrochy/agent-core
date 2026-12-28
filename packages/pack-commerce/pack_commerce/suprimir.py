"""Supresión de los datos de una persona en Comercio (ADR-0164, ADR-0235 §5).

De sus pedidos cerrados se borran nombre, documento, dirección y contacto, y su token deja de abrir. Quedan número, renglones
y montos, que son la contabilidad del negocio. Un pedido en curso se conserva: sin esos datos no se puede entregar.
Repetirlo no cambia nada; al cerrarse el pedido se vuelve a pedir.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta

from sqlalchemy import exists, func, or_, select, text, update

from core.db.models import Customer
from core.db.session import get_session
from core.mcp.types import ResumenSupresion
from pack_commerce.models import Order

# Quien compró y nunca se confirmó no sale en Clientes: nadie en el negocio puede atender su solicitud de borrado.
DIAS_PROVISIONAL = 15
_LOTE = 200
EN_CURSO = ("abierto", "despachado")
MOTIVO_EN_CURSO = "Pedidos en curso: sin nombre, dirección ni teléfono no se pueden entregar. Repite la supresión al cerrarlos."


async def suprimir_titular(tenant_id: uuid.UUID, customer_id: uuid.UUID) -> ResumenSupresion:
    suyos = (
        Order.tenant_id == tenant_id,
        or_(Order.customer_id == customer_id, Order.buyer_customer_id == customer_id),
    )
    async with get_session() as session:
        hechos = await session.execute(
            update(Order)
            .where(*suyos, Order.status.not_in(EN_CURSO))
            .values(
                delivery_full_name=None,
                delivery_id_document=None,
                delivery_address=None,
                delivery_municipality=None,
                delivery_city=None,
                buyer_phone=None,
                buyer_email=None,
                public_token_hash=None,
            )
        )
        # `custom` no está en el modelo: ahí queda la huella de la IP desde la que compró.
        await session.execute(
            text(
                "update pack_commerce_orders set custom = custom - 'origen' where tenant_id = :t "
                "and (customer_id = :c or buyer_customer_id = :c) and status <> all(:abiertos) and custom ? 'origen'"
            ),
            {"t": tenant_id, "c": customer_id, "abiertos": list(EN_CURSO)},
        )
        en_curso = (await session.execute(select(func.count()).where(*suyos, Order.status.in_(EN_CURSO)))).scalar_one()
    return ResumenSupresion(
        tablas={Order.__tablename__: hechos.rowcount} if hechos.rowcount else {},
        conservado={Order.__tablename__: MOTIVO_EN_CURSO} if en_curso else {},
    )


async def olvidar_provisionales(tenant_id: uuid.UUID, *, ahora: datetime) -> int:
    """Suprime a los compradores de la tienda que no llegaron a ser clientes. Se queda el pedido, sin sus datos. No toca a
    quien tenga un pedido en curso o un pago por revisar. Corre dentro del `tenant_scope` del negocio."""
    from core.memory.supresion import suprimir_titular_del_negocio

    pendiente = exists().where(
        Order.tenant_id == tenant_id,
        Order.buyer_customer_id == Customer.id,
        or_(Order.status.in_(EN_CURSO), Order.payment_status.in_(("en_revision", "pagado"))),
    )
    quien = (
        Customer.tenant_id == tenant_id,
        Customer.provisional.is_(True),
        Customer.deleted_at.is_(None),
        Customer.created_at < ahora - timedelta(days=DIAS_PROVISIONAL),
        ~pendiente,
    )
    async with get_session() as session:
        ids = (await session.execute(select(Customer.id).where(*quien).order_by(Customer.created_at).limit(_LOTE))).scalars().all()
    hechos = 0
    for customer_id in ids:
        async with get_session() as session:  # entre tanto pudieron reabrir y confirmar su pedido
            if (await session.execute(select(Customer.id).where(Customer.id == customer_id, *quien))).first() is None:
                continue
        informe = await suprimir_titular_del_negocio(tenant_id, customer_id, actor="system:tienda")
        if informe["fallidos"]:
            continue  # sigue en la lista: se reintenta mañana
        async with get_session() as session:
            await session.execute(
                update(Customer).where(Customer.id == customer_id, *quien).values(name=None, deleted_at=ahora)
            )
        hechos += 1
    return hechos
