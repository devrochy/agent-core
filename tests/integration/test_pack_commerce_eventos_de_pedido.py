"""ADR-0221 · HU-FAC-06 · `order.paid` con la foto del pedido y `order.delivered`, contra la BD real.

- El payload `order/1` trae snapshot, cliente, conversación, canal, método, moneda, montos en texto decimal y
  renglones congelados; nunca datos personales del cliente.
- Precios y descripción son los del pedido, no los del catálogo de hoy.
- Sin cotización el descuento es 0; con cotización, el de la cotización.
- `order.delivered` sale solo en la transición hacia `entregado` (SSR y API), una vez por pedido; cancelar o
  expirar no lo emite; entregado → abierto → entregado no lo repite.
- Un pedido pagado en línea o por transferencia no admite renglones nuevos; la contraentrega sí.
- Dos negocios: cada evento lleva solo ids de su negocio.
"""

from __future__ import annotations

import os
import uuid
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from _api_helpers import uniq
from sqlalchemy import select, text

pytestmark = [
    pytest.mark.aislamiento,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

_PII = ("full_name", "email", "phone", "id_document", "address", "nombre", "correo", "telefono", "direccion")


@pytest.fixture(scope="module", autouse=True)
async def _packs_registrados() -> None:
    from core.plugin_manager import plugin_manager

    plugin_manager.scan()
    await plugin_manager.sync_registry()


async def _negocio() -> uuid.UUID:
    from _habilidades import onboard_tenant

    slug = uniq("fac06")
    tid, _ = await onboard_tenant(name=f"T {slug}", slug=slug, packs=["pack_commerce"], sembrar_ejemplos=False, plan="premium")
    return tid


async def _catalogo(tid: uuid.UUID, *, precio: float = 40_000, stock: int = 50) -> uuid.UUID:
    from pack_commerce.models import Inventory, Product, ProductVariant

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid), get_session() as session:
        producto = Product(tenant_id=tid, name="Camisa polo")
        session.add(producto)
        await session.flush()
        variante = ProductVariant(
            tenant_id=tid, product_id=producto.id, sku=uniq("SKU"), attributes={"talla": "M"}, price=precio, active=True
        )
        session.add(variante)
        await session.flush()
        session.add(Inventory(tenant_id=tid, variant_id=variante.id, stock_quantity=stock))
        return variante.id


async def _pedido(
    tid: uuid.UUID, variante: uuid.UUID, *, metodo: str = "transferencia", pago: str = "pendiente",
    con_cotizacion: bool = True, descuento: float = 10_000, canal: str = "whatsapp",
) -> dict[str, Any]:
    from pack_commerce.foto_pedido import descripcion_de_variante
    from pack_commerce.models import Order, OrderItem, Quote

    from core.db.models import Conversation, Customer
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid), get_session() as session:
        cliente = Customer(tenant_id=tid, channel=canal, external_id=f"{canal}:{uuid.uuid4().hex[:10]}")
        session.add(cliente)
        await session.flush()
        conv = Conversation(tenant_id=tid, customer_id=cliente.id, channel=canal)
        session.add(conv)
        await session.flush()
        quote_id = None
        if con_cotizacion:
            quote = Quote(
                tenant_id=tid, conversation_id=conv.id, customer_id=cliente.id,
                subtotal=80_000, discount=descuento, total=80_000 - descuento, status="convertida",
            )
            session.add(quote)
            await session.flush()
            quote_id = quote.id
        total = (80_000 - descuento) if con_cotizacion else 80_000
        seq = (await session.execute(text("select coalesce(max(order_seq), 0) + 1 from pack_commerce_orders"))).scalar()
        order = Order(
            tenant_id=tid, quote_id=quote_id, conversation_id=conv.id, customer_id=cliente.id, total=total,
            payment_method=metodo, payment_status=pago, idempotency_key=uuid.uuid4().hex,
            order_seq=seq, public_order_number=f"OC-{seq:04d}",
        )
        session.add(order)
        await session.flush()
        session.add(
            OrderItem(
                tenant_id=tid, order_id=order.id, variant_id=variante, quantity=2, unit_price=40_000,
                description=await descripcion_de_variante(session, variante, tid),
            )
        )
        return {"order_id": order.id, "customer_id": cliente.id, "conversation_id": conv.id}


async def _emitir_pagado(tid: uuid.UUID, order_id: uuid.UUID) -> None:
    from pack_commerce.models import Order
    from pack_commerce.module import CRMModule

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid), get_session() as session:
        order = await session.get(Order, order_id)
        await CRMModule._emitir_pedido_pagado(session, tid, order)


async def _eventos(tid: uuid.UUID, topic: str, order_id: uuid.UUID) -> list[dict[str, Any]]:
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid), get_session() as session:
        filas = (
            await session.execute(
                text("select payload from domain_events where tenant_id = :t and topic = :p and dedupe_key = :k"),
                {"t": tid, "p": topic, "k": f"{topic}:{order_id}"},
            )
        ).all()
    return [f[0] for f in filas]


async def _cambiar_estado_api(tid: uuid.UUID, order_id: uuid.UUID, estado: str) -> None:
    from pack_commerce.admin_api import OrderStatusUpdate, update_order_status

    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        await update_order_status(order_id, OrderStatusUpdate(status=estado), SimpleNamespace(tenant_id=tid, admin=None))


# ------------------------------------------------------------------ order.paid
async def test_order_paid_trae_la_foto_del_pedido_con_montos_en_texto() -> None:
    tid = await _negocio()
    variante = await _catalogo(tid)
    p = await _pedido(tid, variante)
    await _emitir_pagado(tid, p["order_id"])
    [foto] = await _eventos(tid, "order.paid", p["order_id"])
    assert foto["snapshot"] == "order/1"
    assert foto["order_id"] == str(p["order_id"]) and foto["customer_id"] == str(p["customer_id"])
    assert foto["conversation_id"] == str(p["conversation_id"]) and foto["channel"] == "whatsapp"
    assert foto["payment_method"] == "transferencia" and foto["currency"] == "COP"
    assert foto["subtotal"] == "80000.00" and foto["discount"] == "10000.00" and foto["total"] == "70000.00"
    assert all(isinstance(foto[k], str) for k in ("subtotal", "discount", "total"))
    [linea] = foto["lines"]
    assert linea == {
        "variant_id": str(variante), "description": "Camisa polo (talla: M)", "quantity": 2,
        "unit_price": "40000.00", "line_total": "80000.00",
    }
    assert Decimal(foto["subtotal"]) - Decimal(foto["discount"]) == Decimal(foto["total"])
    assert not any(k in foto for k in _PII)


async def test_precio_y_descripcion_son_los_del_pedido_no_los_del_catalogo() -> None:
    from pack_commerce.models import Product, ProductVariant

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    variante = await _catalogo(tid)
    p = await _pedido(tid, variante)
    async with tenant_scope(tid), get_session() as session:
        v = await session.get(ProductVariant, variante)
        v.price = 99_999
        producto = await session.get(Product, v.product_id)
        producto.name = "Otro nombre"
    await _emitir_pagado(tid, p["order_id"])
    [foto] = await _eventos(tid, "order.paid", p["order_id"])
    assert foto["lines"][0]["unit_price"] == "40000.00"
    assert foto["lines"][0]["description"] == "Camisa polo (talla: M)"


async def test_renglon_viejo_sin_descripcion_usa_el_nombre_vigente() -> None:
    from pack_commerce.models import OrderItem

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    variante = await _catalogo(tid)
    p = await _pedido(tid, variante)
    async with tenant_scope(tid), get_session() as session:
        item = (await session.execute(select(OrderItem).where(OrderItem.order_id == p["order_id"]))).scalar_one()
        item.description = None
    await _emitir_pagado(tid, p["order_id"])
    [foto] = await _eventos(tid, "order.paid", p["order_id"])
    assert foto["lines"][0]["description"] == "Camisa polo (talla: M)"


async def test_sin_cotizacion_el_descuento_es_cero() -> None:
    tid = await _negocio()
    variante = await _catalogo(tid)
    p = await _pedido(tid, variante, con_cotizacion=False)
    await _emitir_pagado(tid, p["order_id"])
    [foto] = await _eventos(tid, "order.paid", p["order_id"])
    assert foto["discount"] == "0.00" and foto["subtotal"] == "80000.00" and foto["total"] == "80000.00"


async def test_order_paid_es_idempotente_por_pedido() -> None:
    tid = await _negocio()
    p = await _pedido(tid, await _catalogo(tid))
    await _emitir_pagado(tid, p["order_id"])
    await _emitir_pagado(tid, p["order_id"])
    assert len(await _eventos(tid, "order.paid", p["order_id"])) == 1


async def test_la_moneda_nunca_tumba_el_evento(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from core.plugin_manager import plugin_manager

    async def _falla(*_a, **_k):  # type: ignore[no-untyped-def]
        raise RuntimeError("sin configuración")

    tid = await _negocio()
    p = await _pedido(tid, await _catalogo(tid))
    monkeypatch.setattr(plugin_manager, "load_config", _falla)
    await _emitir_pagado(tid, p["order_id"])
    [foto] = await _eventos(tid, "order.paid", p["order_id"])
    assert foto["currency"] == "COP"


# ------------------------------------------------------------------ order.delivered
async def test_entregado_emite_order_delivered_una_vez_por_pedido() -> None:
    tid = await _negocio()
    p = await _pedido(tid, await _catalogo(tid), metodo="efectivo_contraentrega", pago="pagado")
    await _cambiar_estado_api(tid, p["order_id"], "despachado")
    assert await _eventos(tid, "order.delivered", p["order_id"]) == []
    await _cambiar_estado_api(tid, p["order_id"], "entregado")
    [foto] = await _eventos(tid, "order.delivered", p["order_id"])
    assert foto["snapshot"] == "order/1" and foto["payment_method"] == "efectivo_contraentrega"
    assert foto["lines"][0]["description"] == "Camisa polo (talla: M)"
    # Marcar entregado otra vez, o pasar por abierto y volver, no emite un segundo evento.
    await _cambiar_estado_api(tid, p["order_id"], "entregado")
    await _cambiar_estado_api(tid, p["order_id"], "abierto")
    await _cambiar_estado_api(tid, p["order_id"], "entregado")
    assert len(await _eventos(tid, "order.delivered", p["order_id"])) == 1


async def _estado_de_pago(tid: uuid.UUID, order_id: uuid.UUID) -> str:
    from pack_commerce.models import Order

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid), get_session() as session:
        return (await session.execute(select(Order.payment_status).where(Order.id == order_id))).scalar_one()


async def test_contraentrega_queda_pagada_al_entregar_y_no_antes() -> None:
    tid = await _negocio()
    p = await _pedido(tid, await _catalogo(tid), metodo="efectivo_contraentrega", pago="pendiente")
    await _cambiar_estado_api(tid, p["order_id"], "despachado")
    assert await _estado_de_pago(tid, p["order_id"]) == "pendiente"
    await _cambiar_estado_api(tid, p["order_id"], "entregado")
    assert await _estado_de_pago(tid, p["order_id"]) == "pagado"
    assert await _eventos(tid, "order.paid", p["order_id"]) == []  # la factura sale de `order.delivered`


async def test_entregar_una_transferencia_pendiente_no_la_da_por_pagada() -> None:
    tid = await _negocio()
    p = await _pedido(tid, await _catalogo(tid), metodo="transferencia", pago="pendiente")
    await _cambiar_estado_api(tid, p["order_id"], "entregado")
    assert await _estado_de_pago(tid, p["order_id"]) == "pendiente"


async def test_un_pedido_contra_entrega_no_genera_link_de_pago() -> None:
    from pack_commerce.skills import OrderSkill

    from core.mcp.types import ToolContext
    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    p = await _pedido(tid, await _catalogo(tid), metodo="efectivo_contraentrega", pago="pendiente")
    ctx = ToolContext(
        conversation_id=p["conversation_id"], customer_id=p["customer_id"], channel="whatsapp",
        idempotency_key=uuid.uuid4().hex,
    )
    async with tenant_scope(tid):
        r = await OrderSkill().confirmar_pago_pedido({"order_id": str(p["order_id"])}, ctx)
    assert "error" in r and "link" not in r


@pytest.mark.parametrize("estado", ["cancelado", "expirado", "despachado"])
async def test_sin_entrega_no_hay_order_delivered(estado: str) -> None:
    tid = await _negocio()
    p = await _pedido(tid, await _catalogo(tid), metodo="efectivo_contraentrega", pago="pagado")
    await _cambiar_estado_api(tid, p["order_id"], estado)
    assert await _eventos(tid, "order.delivered", p["order_id"]) == []


async def test_entregado_por_el_ssr_emite_el_mismo_evento(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from pack_commerce import module as m

    async def _admin(_request):  # type: ignore[no-untyped-def]
        return object()

    monkeypatch.setattr(m, "_require_admin", _admin)
    tid = await _negocio()
    p = await _pedido(tid, await _catalogo(tid), metodo="transferencia", pago="pagado")
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        await m.order_update_status(SimpleNamespace(), p["order_id"], "entregado")
        await m.order_update_status(SimpleNamespace(), p["order_id"], "entregado")
    [foto] = await _eventos(tid, "order.delivered", p["order_id"])
    # Para los demás métodos también se emite; el pack de facturación lo ignora porque ya lo cubrió `order.paid`.
    assert foto["payment_method"] == "transferencia"


# ------------------------------------------------------------------ agregar_item_pedido
async def _agregar(tid: uuid.UUID, p: dict[str, Any], variante: uuid.UUID) -> dict[str, Any]:
    from pack_commerce.skills import OrderSkill

    from core.mcp.types import ToolContext
    from core.shared.tenant import tenant_scope

    ctx = ToolContext(
        conversation_id=p["conversation_id"], customer_id=p["customer_id"], idempotency_key=uuid.uuid4().hex,
        channel="whatsapp",
    )
    async with tenant_scope(tid):
        return await OrderSkill().agregar_item_pedido({"order_id": str(p["order_id"]), "items": [{"variant_id": str(variante), "quantity": 1}]}, ctx)


@pytest.mark.parametrize("metodo", ["transferencia", "pago_en_linea"])
async def test_un_pedido_pagado_no_admite_renglones(metodo: str) -> None:
    tid = await _negocio()
    variante = await _catalogo(tid)
    p = await _pedido(tid, variante, metodo=metodo, pago="pagado")
    r = await _agregar(tid, p, variante)
    assert "error" in r and "pagado" in r["error"]


async def test_contraentrega_admite_renglones_y_congela_la_descripcion() -> None:
    from pack_commerce.models import OrderItem

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    variante = await _catalogo(tid)
    p = await _pedido(tid, variante, metodo="efectivo_contraentrega", pago="pagado")
    r = await _agregar(tid, p, variante)
    assert r.get("status") == "updated"
    async with tenant_scope(tid), get_session() as session:
        items = (await session.execute(select(OrderItem).where(OrderItem.order_id == p["order_id"]))).scalars().all()
    assert len(items) == 2 and {i.description for i in items} == {"Camisa polo (talla: M)"}


async def test_pedido_pendiente_si_admite_renglones() -> None:
    tid = await _negocio()
    variante = await _catalogo(tid)
    p = await _pedido(tid, variante, metodo="transferencia", pago="pendiente")
    assert (await _agregar(tid, p, variante)).get("status") == "updated"


# ------------------------------------------------------------------ aislamiento
async def test_dos_negocios_cada_evento_lleva_solo_sus_ids() -> None:
    a, b = await _negocio(), await _negocio()
    pa = await _pedido(a, await _catalogo(a))
    pb = await _pedido(b, await _catalogo(b))
    await _emitir_pagado(a, pa["order_id"])
    await _emitir_pagado(b, pb["order_id"])
    [fa] = await _eventos(a, "order.paid", pa["order_id"])
    [fb] = await _eventos(b, "order.paid", pb["order_id"])
    assert fa["customer_id"] == str(pa["customer_id"]) and fb["customer_id"] == str(pb["customer_id"])
    assert fa["customer_id"] != fb["customer_id"]
    # El evento de un negocio no se ve desde el contexto del otro.
    assert await _eventos(a, "order.paid", pb["order_id"]) == []
    assert await _eventos(b, "order.paid", pa["order_id"]) == []
