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


async def reponer(session: Any, order_id: uuid.UUID) -> bool:
    """Devuelve al inventario lo que descontó cada renglón del pedido, ya bloqueado por quien llama.

    El dato pasa de `stock_descontado` a `stock_repuesto`: repetirlo no devuelve dos veces y `redescontar` sabe cuánto
    volver a tomar. `False` si algún renglón no tiene el dato (anterior a `crm_0023`): ese no se toca y alguien tiene
    que revisar el inventario.
    """
    for renglon, variante, cantidad in await _renglones(session, order_id, "stock_descontado"):
        await _sumar(session, variante, cantidad)
        await _mover(session, renglon, "stock_repuesto = stock_descontado, stock_descontado = 0")
    sin_dato = await session.execute(
        text(
            "select 1 from pack_commerce_order_items "
            "where tenant_id = :t and order_id = :o and stock_descontado is null limit 1"
        ),
        {"t": get_current_tenant_id(), "o": order_id},
    )
    return sin_dato.first() is None


async def reponer_parte(session: Any, renglon: uuid.UUID, cantidad: int) -> int | None:
    """Devuelve al inventario parte de un renglón de un pedido ya bloqueado, sin pasar de lo que descontó. `None` si el
    renglón no tiene el dato. No toca `stock_repuesto`: si el pedido se cancela y se reabre, lo devuelto no se vuelve a
    tomar."""
    fila = (
        await session.execute(
            text("select variant_id, stock_descontado from pack_commerce_order_items where tenant_id = :t and id = :i"),
            {"t": get_current_tenant_id(), "i": renglon},
        )
    ).one()
    if fila.stock_descontado is None:
        return None
    vuelve = min(cantidad, fila.stock_descontado)
    if vuelve > 0:
        await _sumar(session, fila.variant_id, vuelve)
        await session.execute(
            text("update pack_commerce_order_items set stock_descontado = stock_descontado - :q where tenant_id = :t and id = :i"),
            {"t": get_current_tenant_id(), "i": renglon, "q": vuelve},
        )
    return vuelve


async def _sumar(session: Any, variante: uuid.UUID, cantidad: int) -> None:
    await session.execute(
        text(
            "insert into pack_commerce_inventory (id, tenant_id, variant_id, stock_quantity, source, last_synced_at) "
            "values (gen_random_uuid(), :t, :v, :q, 'manual', now()) on conflict (tenant_id, variant_id) do update "
            "set stock_quantity = pack_commerce_inventory.stock_quantity + :q, last_synced_at = now()"
        ),
        {"t": get_current_tenant_id(), "v": variante, "q": cantidad},
    )


async def redescontar(session: Any, order_id: uuid.UUID) -> bool:
    """Vuelve a tomar todo lo que el pedido había devuelto, o nada. `False` si no alcanza."""
    try:
        async with session.begin_nested():
            for renglon, variante, cantidad in await _renglones(session, order_id, "stock_repuesto"):
                if await descontar(session, variante, cantidad, permitir_faltante=False) != cantidad:
                    raise SinStock(variante, cantidad, 0)  # la variante ya no existe
                await _mover(session, renglon, "stock_descontado = stock_repuesto, stock_repuesto = null")
    except SinStock:
        return False
    return True


async def _renglones(session: Any, order_id: uuid.UUID, columna: str) -> list[Any]:
    """En orden de variante, como la venta: dos pedidos con las mismas variantes no se bloquean entre sí."""
    return list(
        (
            await session.execute(
                text(
                    f"select id, variant_id, {columna} from pack_commerce_order_items "
                    f"where tenant_id = :t and order_id = :o and {columna} > 0 order by variant_id, id"
                ),
                {"t": get_current_tenant_id(), "o": order_id},
            )
        ).all()
    )


async def _mover(session: Any, renglon: uuid.UUID, cambio: str) -> None:
    await session.execute(
        text(f"update pack_commerce_order_items set {cambio} where tenant_id = :t and id = :i"),
        {"t": get_current_tenant_id(), "i": renglon},
    )


class StockCambio(Exception):
    """El inventario ya no es el que mostraba la pantalla."""

    def __init__(self, actual: int) -> None:
        super().__init__(f"stock_cambio:{actual}")
        self.actual = actual


async def fijar(session: Any, variant_id: uuid.UUID, nuevo: int, *, visto: int | None) -> None:
    """Guarda el stock que escribió una persona sin pisar lo que se movió mientras editaba (ADR-0235, adenda).

    Con `visto` igual a `nuevo` no toca nada: solo cambió el nombre o el precio. Si difieren, guarda solo si el
    inventario sigue en `visto`. Sin `visto` (APK anterior) escribe el valor, como siempre.
    """
    if visto is not None and visto == nuevo:
        return
    datos = {"t": get_current_tenant_id(), "v": variant_id, "n": nuevo, "w": visto}
    if visto is None or visto == 0:  # sin fila de inventario, la pantalla mostraba 0
        await session.execute(
            text(
                "insert into pack_commerce_inventory (id, tenant_id, variant_id, stock_quantity, source, last_synced_at) "
                "values (gen_random_uuid(), :t, :v, 0, 'manual', now()) on conflict (tenant_id, variant_id) do nothing"
            ),
            datos,
        )
    condicion = "" if visto is None else " and stock_quantity = :w"
    guardado = await session.execute(
        text(
            "update pack_commerce_inventory set stock_quantity = :n, last_synced_at = now() "
            f"where tenant_id = :t and variant_id = :v{condicion}"
        ),
        datos,
    )
    if visto is not None and guardado.rowcount == 0:
        actual = (
            await session.execute(
                text("select stock_quantity from pack_commerce_inventory where tenant_id = :t and variant_id = :v"), datos
            )
        ).scalar()
        raise StockCambio(int(actual or 0))
