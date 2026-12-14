"""Puerta única del stock y del consecutivo de pedidos (ADR-0230 §3 y §7).

Todo descuento de inventario del pack pasa por `descontar`: un solo `UPDATE` condicional, sin lectura
previa, para que dos ventas a la vez por la última unidad no pierdan un descuento (el `max(stock - q, 0)`
con lectura y escritura separadas no era atómico). HU-MOS-09 agrega aquí, en la misma función, la
escritura del movimiento; no habrá un segundo camino que descuente.
"""

from __future__ import annotations

import re
import uuid
from typing import Any

from sqlalchemy import text

from core.shared.tenant import get_current_tenant_id


class SinStock(Exception):
    """No hay unidades suficientes y el negocio no permite vender sin stock."""

    def __init__(self, variant_id: uuid.UUID, pedido: int, disponible: int) -> None:
        super().__init__(f"sin_stock:{variant_id}")
        self.variant_id = variant_id
        self.pedido = pedido
        self.disponible = disponible


async def descontar(session: Any, variant_id: uuid.UUID, cantidad: int, *, permitir_faltante: bool) -> int:
    """Descuenta `cantidad` de la variante y devuelve cuánto se descontó de verdad.

    Con `permitir_faltante=False` y stock insuficiente lanza `SinStock` sin tocar nada. Con
    `permitir_faltante=True` el stock se queda en 0 (nunca negativo) y se devuelve lo que había.
    Una variante ajena al negocio no se toca (devuelve 0).
    """
    tenant = get_current_tenant_id()
    existe = (
        await session.execute(
            text("select 1 from pack_commerce_product_variants where id = :v and tenant_id = :t"),
            {"v": variant_id, "t": tenant},
        )
    ).first()
    if existe is None or cantidad <= 0:
        return 0
    # Garantiza la fila (el único (tenant_id, variant_id) evita duplicados bajo carrera).
    await session.execute(
        text(
            "insert into pack_commerce_inventory (id, tenant_id, variant_id, stock_quantity, source, last_synced_at) "
            "values (gen_random_uuid(), :t, :v, 0, 'manual', now()) "
            "on conflict (tenant_id, variant_id) do nothing"
        ),
        {"v": variant_id, "t": tenant},
    )
    if permitir_faltante:
        # Una sola sentencia: bloquea la fila, lee lo que había y deja max(stock - q, 0).
        previo = (
            await session.execute(
                text(
                    "with old as (select id, stock_quantity as s from pack_commerce_inventory "
                    "where tenant_id = :t and variant_id = :v for update) "
                    "update pack_commerce_inventory i set stock_quantity = greatest(old.s - :q, 0), "
                    "last_synced_at = now() from old where i.id = old.id returning old.s"
                ),
                {"q": cantidad, "t": tenant, "v": variant_id},
            )
        ).scalar()
        return min(int(previo or 0), cantidad)
    actualizado = (
        await session.execute(
            text(
                "update pack_commerce_inventory set stock_quantity = stock_quantity - :q, last_synced_at = now() "
                "where tenant_id = :t and variant_id = :v and stock_quantity >= :q returning stock_quantity"
            ),
            {"q": cantidad, "t": tenant, "v": variant_id},
        )
    ).first()
    if actualizado is None:
        disponible = (
            await session.execute(
                text("select stock_quantity from pack_commerce_inventory where tenant_id = :t and variant_id = :v"),
                {"t": tenant, "v": variant_id},
            )
        ).scalar() or 0
        raise SinStock(variant_id, cantidad, int(disponible))
    return cantidad


def normalizar_prefijo(prefijo: str | None) -> str:
    """Prefijo del número público: mayúsculas, 1-8 alfanuméricos; respaldo `OC`."""
    texto = str(prefijo or "").strip().upper()
    return texto if re.fullmatch(r"[A-Z0-9]{1,8}", texto) else "OC"


async def asignar_numero(session: Any, config: Any) -> tuple[int, str]:
    """Siguiente número de pedido del negocio: contador atómico (ADR-0018) y prefijo configurable.

    Se llama en la misma transacción que inserta el pedido (un rollback deshace el incremento) y
    después de descontar el stock, para tener bloqueada lo menos posible la fila del contador.
    """
    seq = (
        await session.execute(text("select pack_commerce_next_order_seq(:t)"), {"t": get_current_tenant_id()})
    ).scalar()
    return int(seq), f"{normalizar_prefijo(getattr(config, 'order_prefix', None))}-{int(seq):04d}"
