"""ADR-0230 §3 · puerta única del stock (`pack_commerce.stock.descontar`), contra la BD real.

- Descuento normal y rechazo `SinStock` sin tocar nada.
- Piso en 0 con `permitir_faltante`: devuelve lo realmente descontado.
- Concurrencia: dos ventas por la última unidad, solo una se lleva el stock (sin pérdida de descuentos).
- Aislamiento: una variante de otro negocio no se toca.
- Único (tenant_id, variant_id) en inventario.
"""

from __future__ import annotations

import asyncio
import os
import uuid

import pytest
from _api_helpers import uniq
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

pytestmark = [
    pytest.mark.aislamiento,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]


@pytest.fixture(scope="module", autouse=True)
async def _packs_registrados() -> None:
    from core.plugin_manager import plugin_manager

    plugin_manager.scan()
    await plugin_manager.sync_registry()


async def _negocio() -> uuid.UUID:
    from _habilidades import onboard_tenant

    slug = uniq("stk")
    tid, _ = await onboard_tenant(name=f"T {slug}", slug=slug, packs=["pack_commerce"], sembrar_ejemplos=False, plan="premium")
    return tid


async def _variante(tid: uuid.UUID, stock: int) -> uuid.UUID:
    from pack_commerce.models import Inventory, Product, ProductVariant

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid), get_session() as session:
        producto = Product(tenant_id=tid, name="Camisa")
        session.add(producto)
        await session.flush()
        v = ProductVariant(tenant_id=tid, product_id=producto.id, sku=uniq("SKU"), attributes={}, price=1000, active=True)
        session.add(v)
        await session.flush()
        session.add(Inventory(tenant_id=tid, variant_id=v.id, stock_quantity=stock))
        return v.id


async def _stock(tid: uuid.UUID, variante: uuid.UUID) -> int:
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid), get_session() as session:
        return (
            await session.execute(
                text("select stock_quantity from pack_commerce_inventory where tenant_id=:t and variant_id=:v"),
                {"t": tid, "v": variante},
            )
        ).scalar()


async def _descontar(tid: uuid.UUID, variante: uuid.UUID, q: int, *, falta: bool):
    from pack_commerce.stock import descontar

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid), get_session() as session:
        return await descontar(session, variante, q, permitir_faltante=falta)


async def test_descuenta_y_rechaza_sin_tocar() -> None:
    from pack_commerce.stock import SinStock

    tid = await _negocio()
    v = await _variante(tid, 5)
    assert await _descontar(tid, v, 2, falta=False) == 2
    assert await _stock(tid, v) == 3
    with pytest.raises(SinStock) as exc:
        await _descontar(tid, v, 4, falta=False)
    assert exc.value.disponible == 3
    assert await _stock(tid, v) == 3


async def test_piso_en_cero_devuelve_lo_descontado() -> None:
    tid = await _negocio()
    v = await _variante(tid, 1)
    assert await _descontar(tid, v, 3, falta=True) == 1
    assert await _stock(tid, v) == 0
    assert await _descontar(tid, v, 2, falta=True) == 0
    assert await _stock(tid, v) == 0


async def test_dos_ventas_por_la_ultima_unidad_solo_una_gana() -> None:
    tid = await _negocio()
    v = await _variante(tid, 1)
    resultados = await asyncio.gather(
        _descontar(tid, v, 1, falta=False), _descontar(tid, v, 1, falta=False), return_exceptions=True
    )
    ok = [r for r in resultados if r == 1]
    assert len(ok) == 1 and len(resultados) == 2
    assert await _stock(tid, v) == 0


async def test_concurrencia_no_pierde_descuentos() -> None:
    tid = await _negocio()
    v = await _variante(tid, 10)
    await asyncio.gather(*[_descontar(tid, v, 2, falta=True) for _ in range(5)])
    assert await _stock(tid, v) == 0


async def test_variante_de_otro_negocio_no_se_toca() -> None:
    a, b = await _negocio(), await _negocio()
    va = await _variante(a, 5)
    assert await _descontar(b, va, 2, falta=True) == 0
    assert await _stock(a, va) == 5


async def test_inventario_unico_por_negocio_y_variante() -> None:
    from pack_commerce.models import Inventory

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    v = await _variante(tid, 1)
    with pytest.raises(IntegrityError):
        async with tenant_scope(tid), get_session() as session:
            session.add(Inventory(tenant_id=tid, variant_id=v, stock_quantity=9))
