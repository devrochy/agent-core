"""Lo cobrado: la única suma de pagos y abonos vivos.

Un abono sin cuota también es dinero cobrado, así que cuenta en el cierre diario, en la liquidación (y su
comisión), en los reportes y en los resúmenes. Antes cada pantalla hacía su propia suma y solo el cierre
incluía los abonos.

Cuenta solo el dinero recibido. El abono que anota el asistente es lo que el cliente dice que va a pagar: no
mueve caja ni saldo y no suma aquí. Cuando el dinero entra, una persona o la pasarela lo registra y ese sí cuenta.
"""
from __future__ import annotations

import uuid
from collections.abc import Collection
from datetime import datetime
from decimal import Decimal

from sqlalchemy import Select, func, select

from .models import Abono, Pago

REGISTRADO_POR_ASISTENTE = "ia"


async def total_cobrado(
    session,
    tenant_id: uuid.UUID,
    *,
    desde: datetime | None = None,
    hasta: datetime | None = None,
    prestamos: Collection[uuid.UUID] | Select | None = None,
    clientes: Collection[uuid.UUID] | None = None,
) -> Decimal:
    """Suma los pagos y abonos recibidos y sin borrar del negocio en `[desde, hasta)`.

    `prestamos` y `clientes` limitan la suma; una colección vacía da cero y `None` no filtra.
    """
    total = Decimal(0)
    for modelo in (Pago, Abono):
        consulta = select(func.coalesce(func.sum(modelo.valor), 0)).where(
            modelo.tenant_id == tenant_id, modelo.deleted_at.is_(None)
        )
        if modelo is Abono:
            # `is_distinct_from` conserva las filas antiguas sin autor.
            consulta = consulta.where(Abono.registrado_por.is_distinct_from(REGISTRADO_POR_ASISTENTE))
        if desde is not None:
            consulta = consulta.where(modelo.fecha_hora >= desde)
        if hasta is not None:
            consulta = consulta.where(modelo.fecha_hora < hasta)
        if prestamos is not None:
            consulta = consulta.where(modelo.prestamo_id.in_(prestamos))
        if clientes is not None:
            consulta = consulta.where(modelo.cliente_id.in_(clientes))
        total += Decimal(await session.scalar(consulta) or 0)
    return total
