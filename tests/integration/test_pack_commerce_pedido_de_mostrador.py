"""HU-MOS-01 · ADR-0230/0231 · `POST /pack/commerce/orders` (pedido de mostrador), contra la BD real.

Precios en el servidor, stock por la puerta única, idempotencia por cabecera, aislamiento entre negocios,
cliente genérico y foto `order/1` sin conversación.
"""

from __future__ import annotations

import os
import uuid

import pytest
from _api_helpers import api_headers, uniq
from sqlalchemy import text

pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.aislamiento,
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

URL = "/api/v1/pack/commerce/orders"


@pytest.fixture(scope="module", autouse=True)
async def _packs_registrados() -> None:
    from core.plugin_manager import plugin_manager

    plugin_manager.scan()
    await plugin_manager.sync_registry()


async def _negocio() -> uuid.UUID:
    from _habilidades import onboard_tenant

    slug = uniq("mos")
    tid, _ = await onboard_tenant(
        name=f"T {slug}", slug=slug, admin_email="admin@local", packs=["pack_commerce"], sembrar_ejemplos=False, plan="premium"
    )
    return tid


async def _variante(tid: uuid.UUID, *, precio: int = 10_000, stock: int = 5) -> uuid.UUID:
    from pack_commerce.models import Inventory, Product, ProductVariant

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid), get_session() as session:
        p = Product(tenant_id=tid, name="Camisa")
        session.add(p)
        await session.flush()
        v = ProductVariant(tenant_id=tid, product_id=p.id, sku=uniq("SKU"), attributes={}, price=precio, active=True)
        session.add(v)
        await session.flush()
        session.add(Inventory(tenant_id=tid, variant_id=v.id, stock_quantity=stock))
        return v.id


async def _stock(tid: uuid.UUID, v: uuid.UUID) -> int:
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid), get_session() as session:
        return (
            await session.execute(
                text("select stock_quantity from pack_commerce_inventory where tenant_id=:t and variant_id=:v"),
                {"t": tid, "v": v},
            )
        ).scalar()


def _cuerpo(v: uuid.UUID, q: int = 2, **extra):
    return {"items": [{"variant_id": str(v), "quantity": q}], **extra}


def _h(headers: dict, clave: str | None = None) -> dict:
    return {**headers, "Idempotency-Key": clave or uniq("clave-mostrador")}


async def test_crea_pedido_con_precio_del_servidor_y_descuenta_stock(app_client) -> None:
    tid = await _negocio()
    v = await _variante(tid, precio=10_000, stock=5)
    headers = await api_headers(app_client, tid)
    r = await app_client.post(URL, json=_cuerpo(v, 2, discount="3000"), headers=_h(headers))
    assert r.status_code == 201, r.text
    o = r.json()
    assert o["origin"] == "mostrador" and o["created_by"]
    assert o["total"] == 17_000 and o["payment_status"] == "pendiente" and o["status"] == "abierto"
    assert o["public_order_number"].startswith("OC-")
    assert await _stock(tid, v) == 3


async def test_el_cliente_no_puede_mandar_precios(app_client) -> None:
    tid = await _negocio()
    v = await _variante(tid)
    headers = await api_headers(app_client, tid)
    body = {"items": [{"variant_id": str(v), "quantity": 1, "unit_price": 1}]}
    r = await app_client.post(URL, json=body, headers=_h(headers))
    assert r.status_code == 422


async def test_idempotencia_misma_clave_un_solo_pedido(app_client) -> None:
    tid = await _negocio()
    v = await _variante(tid, stock=5)
    h = _h(await api_headers(app_client, tid))
    a = await app_client.post(URL, json=_cuerpo(v, 2), headers=h)
    b = await app_client.post(URL, json=_cuerpo(v, 2), headers=h)
    assert a.status_code == 201 and b.status_code == 200
    assert a.json()["id"] == b.json()["id"]
    assert await _stock(tid, v) == 3
    c = await app_client.post(URL, json=_cuerpo(v, 1), headers=h)
    assert c.status_code == 409 and c.json()["error"]["code"] == "idempotency_key_en_uso"


async def test_suprimir_al_titular_borra_la_huella_de_su_pedido(app_client) -> None:
    """La huella sale del nombre y el teléfono: con ella se podría confirmar de quién fue el pedido."""
    from pack_commerce.suprimir import suprimir_titular

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    v = await _variante(tid, stock=5)
    h = _h(await api_headers(app_client, tid))
    cuerpo = _cuerpo(v, 1, customer={"name": "Ana", "phone": "+573001112233"})
    pedido = await app_client.post(URL, json=cuerpo, headers=h)
    # Otro cliente del mismo negocio: su pedido no se toca.
    otro = await app_client.post(URL, json=_cuerpo(v, 1), headers=_h(h))
    assert pedido.status_code == otro.status_code == 201, pedido.text + otro.text

    async def _huella(oid: str) -> str | None:
        async with tenant_scope(tid), get_session() as s:
            sql = text("select custom->>'huella' from pack_commerce_orders where id = :o and tenant_id = :t")
            return (await s.execute(sql, {"o": oid, "t": tid})).scalar_one()

    assert await _huella(pedido.json()["id"])
    async with tenant_scope(tid), get_session() as s:
        cerrar = text("update pack_commerce_orders set status = 'entregado' where tenant_id = :t")
        await s.execute(cerrar, {"t": tid})
    async with tenant_scope(tid):
        await suprimir_titular(tid, uuid.UUID(pedido.json()["customer_id"]))
    assert await _huella(pedido.json()["id"]) is None and await _huella(otro.json()["id"])
    # Un reintento tardío no crea otro pedido ni devuelve el que ya no tiene dueño.
    tarde = await app_client.post(URL, json=cuerpo, headers=h)
    assert tarde.status_code == 409 and await _stock(tid, v) == 3


async def test_sin_stock_rechaza_y_no_cambia_nada(app_client) -> None:
    tid = await _negocio()
    v = await _variante(tid, stock=1)
    headers = await api_headers(app_client, tid)
    r = await app_client.post(URL, json=_cuerpo(v, 3), headers=_h(headers))
    assert r.status_code == 409 and r.json()["error"]["code"] == "sin_stock"
    assert await _stock(tid, v) == 1
    # El interruptor está apagado: la confirmación del cajero no basta.
    r = await app_client.post(URL, json=_cuerpo(v, 3, sell_without_stock=True), headers=_h(headers))
    assert r.status_code == 409 and await _stock(tid, v) == 1


async def test_descuento_mayor_al_subtotal_se_rechaza(app_client) -> None:
    tid = await _negocio()
    v = await _variante(tid, precio=1000)
    headers = await api_headers(app_client, tid)
    r = await app_client.post(URL, json=_cuerpo(v, 1, discount="2000"), headers=_h(headers))
    assert r.status_code == 400 and "discount" in r.json()["error"]["fields"]
    assert await _stock(tid, v) == 5


async def test_producto_de_otro_negocio_se_rechaza(app_client) -> None:
    a, b = await _negocio(), await _negocio()
    va = await _variante(a)
    headers_b = await api_headers(app_client, b)
    r = await app_client.post(URL, json=_cuerpo(va, 1), headers=_h(headers_b))
    assert r.status_code == 400 and r.json()["error"]["code"] == "producto_invalido"
    assert await _stock(a, va) == 5


async def test_cliente_generico_es_uno_por_negocio_y_cliente_nuevo_no_se_duplica(app_client) -> None:
    tid = await _negocio()
    v = await _variante(tid, stock=10)
    headers = await api_headers(app_client, tid)
    a = await app_client.post(URL, json=_cuerpo(v, 1), headers=_h(headers))
    b = await app_client.post(URL, json=_cuerpo(v, 1), headers=_h(headers))
    assert a.json()["customer_id"] == b.json()["customer_id"]
    nuevo = {"name": "Ana", "phone": "+573001112233"}
    c = await app_client.post(URL, json=_cuerpo(v, 1, customer=nuevo), headers=_h(headers))
    d = await app_client.post(URL, json=_cuerpo(v, 1, customer=nuevo), headers=_h(headers))
    assert c.status_code == 201 and c.json()["customer_id"] == d.json()["customer_id"]
    assert c.json()["customer_id"] != a.json()["customer_id"]
    e = await app_client.post(URL, json=_cuerpo(v, 1, customer={"name": "Solo nombre"}), headers=_h(headers))
    assert e.status_code == 400


async def test_foto_del_pedido_sin_conversacion_cuadra_con_el_descuento(app_client) -> None:
    from pack_commerce.foto_pedido import construir_foto
    from pack_commerce.models import Order
    from sqlalchemy import select

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    v = await _variante(tid, precio=10_000)
    headers = await api_headers(app_client, tid)
    r = await app_client.post(URL, json=_cuerpo(v, 2, discount="3000", payment_method="efectivo"), headers=_h(headers))
    oid = uuid.UUID(r.json()["id"])
    async with tenant_scope(tid), get_session() as session:
        order = (await session.execute(select(Order).where(Order.id == oid))).scalar_one()
        foto = await construir_foto(session, order)
    assert foto["conversation_id"] == "" and foto["channel"] == "mostrador"
    assert foto["subtotal"] == "20000.00" and foto["discount"] == "3000.00" and foto["total"] == "17000.00"
    from pack_invoicing import calculo

    assert calculo.leer_foto(foto).cuadra


async def test_el_cliente_generico_no_aparece_en_clientes(app_client) -> None:
    tid = await _negocio()
    v = await _variante(tid, stock=10)
    headers = await api_headers(app_client, tid)
    gen = (await app_client.post(URL, json=_cuerpo(v, 1), headers=_h(headers))).json()["customer_id"]
    real = (
        await app_client.post(URL, json=_cuerpo(v, 1, customer={"name": "Luis", "phone": "+573009998877"}), headers=_h(headers))
    ).json()["customer_id"]
    r = await app_client.get("/api/v1/admin/leads", headers=headers)
    assert r.status_code == 200, r.text
    ids = {x["id"] for x in r.json()["items"]}
    assert gen not in ids and real in ids


async def test_cliente_de_otro_negocio_se_rechaza(app_client) -> None:
    a, b = await _negocio(), await _negocio()
    va, vb = await _variante(a), await _variante(b)
    ha, hb = await api_headers(app_client, a), await api_headers(app_client, b)
    ajeno = (await app_client.post(URL, json=_cuerpo(va, 1, customer={"name": "Eva", "phone": "+573001234567"}), headers=_h(ha))).json()["customer_id"]
    r = await app_client.post(URL, json=_cuerpo(vb, 1, customer={"customer_id": ajeno}), headers=_h(hb))
    assert r.status_code == 400 and r.json()["error"]["code"] == "cliente_invalido"
    assert await _stock(b, vb) == 5


async def test_misma_clave_en_dos_negocios_crea_un_pedido_en_cada_uno(app_client) -> None:
    a, b = await _negocio(), await _negocio()
    va, vb = await _variante(a), await _variante(b)
    clave = uniq("misma-clave")
    ra = await app_client.post(URL, json=_cuerpo(va, 1), headers=_h(await api_headers(app_client, a), clave))
    rb = await app_client.post(URL, json=_cuerpo(vb, 1), headers=_h(await api_headers(app_client, b), clave))
    assert ra.status_code == 201 and rb.status_code == 201 and ra.json()["id"] != rb.json()["id"]


async def test_contacto_que_imita_al_generico_se_rechaza(app_client) -> None:
    tid = await _negocio()
    v = await _variante(tid)
    r = await app_client.post(
        URL, json=_cuerpo(v, 1, customer={"name": "X", "phone": "mostrador:sin-datos"}), headers=_h(await api_headers(app_client, tid))
    )
    assert r.status_code == 400
