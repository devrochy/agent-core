"""HU-MOS-03 · Cancelar con motivo y devolver parte de un pedido, contra la BD real.

El inventario vuelve una sola vez y solo lo que de verdad salió, venga el pedido de donde venga.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from typing import Any

import pytest
from _api_helpers import api_headers, uniq
from test_access_dispositivos_core import PW, _colaborador
from test_hu_tda_06_pagos import _avisos, _fila, _llega, _sql
from test_pack_commerce_eventos_de_pedido import _catalogo, _eventos, _pedido
from test_pack_commerce_pedido_de_mostrador import URL, _h, _negocio, _stock, _variante
from test_pack_invoicing_factura import _config, _evento, _una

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


async def _venta(client: Any, h: dict[str, str], *renglones: tuple[uuid.UUID, int], **extra: Any) -> dict[str, Any]:
    cuerpo = {"items": [{"variant_id": str(v), "quantity": q} for v, q in renglones], **extra}
    r = await client.post(URL, json=cuerpo, headers=_h(h))
    assert r.status_code == 201, r.text
    return r.json()


async def _pagar(client: Any, h: dict[str, str], pedido: dict[str, Any]) -> None:
    r = await client.post(
        f"{URL}/{pedido['id']}/payment-status", headers=_h(h), json={"accion": "marcar_pagado", "metodo": "efectivo", "recibido": "9000000"}
    )
    assert r.status_code == 200, r.text


async def _cancelar(client: Any, h: dict[str, str], oid: Any, clave: str | None = None, **k: Any) -> Any:
    return await client.post(f"{URL}/{oid}/cancel", headers=_h(h, clave), json=k)


async def _devolver(
    client: Any, h: dict[str, str], pedido: dict[str, Any], *cuanto: tuple[int, int], clave: str | None = None, **k: Any
) -> Any:
    """`cuanto`: (renglón, cantidad)."""
    items = [{"order_item_id": pedido["line_items"][i]["id"], "quantity": q} for i, q in cuanto]
    return await client.post(
        f"{URL}/{pedido['id']}/returns", headers=_h(h, clave), json={"motivo": "producto_danado", "items": items, **k}
    )


async def _estado(client: Any, h: dict[str, str], oid: Any, estado: str, **k: Any) -> Any:
    return await client.post(f"{URL}/{oid}/status", headers=h, json={"status": estado, **k})


def _error(r: Any) -> tuple[int, str]:
    return r.status_code, r.json()["error"]["code"]


# ------------------------------------------------------------------ cancelar
async def test_cancelar_guarda_quien_cuando_y_por_que_y_repone_una_vez(app_client) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    v = await _variante(tid, stock=5)
    p = await _venta(app_client, h, (v, 2))
    assert await _stock(tid, v) == 3
    clave = uniq("cancelar")
    r = await _cancelar(app_client, h, p["id"], clave, motivo="cliente_desistio")
    assert r.status_code == 200, r.text
    c = r.json()
    assert (c["status"], c["cancel_reason"], c["status_reason"]) == ("cancelado", "cliente_desistio", "El cliente desistió")
    assert c["cancelled_at"] and c["cancelled_by"] == p["created_by"] and c["has_invoice"] is False
    assert await _stock(tid, v) == 5
    # El reintento responde igual y no repone otra vez; con otro contenido se rechaza.
    otra = await _cancelar(app_client, h, p["id"], clave, motivo="cliente_desistio")
    assert (otra.status_code, otra.json()["cancelled_at"]) == (200, c["cancelled_at"])
    assert _error(await _cancelar(app_client, h, p["id"], clave, motivo="sin_stock")) == (409, "idempotency_key_en_uso")
    assert _error(await _cancelar(app_client, h, p["id"], motivo="sin_stock")) == (409, "order_closed")
    assert await _stock(tid, v) == 5
    filas = await _sql(tid, "select input from audit_log where action = 'pedido.cancelar' and input->>'order_id' = :i", i=p["id"])
    assert [f[0]["motivo"] for f in filas] == ["cliente_desistio"]


async def test_cancelar_a_la_vez_repone_una_vez(app_client) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    v = await _variante(tid, stock=5)
    p = await _venta(app_client, h, (v, 2))
    clave = uniq("cancelar")
    rs = await asyncio.gather(
        *(_cancelar(app_client, h, p["id"], clave, motivo="sin_stock") for _ in range(3)),
        _estado(app_client, h, p["id"], "cancelado"),
    )
    assert {r.status_code for r in rs} <= {200, 204, 409}
    assert await _stock(tid, v) == 5


async def test_el_motivo_es_obligatorio_y_dice_el_campo(app_client) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    p = await _venta(app_client, h, (await _variante(tid), 1))
    r = await _cancelar(app_client, h, p["id"])
    assert _error(r) == (400, "missing_reason") and "motivo" in r.json()["error"]["fields"]
    r = await _cancelar(app_client, h, p["id"], motivo="otro", nota="   ")
    assert _error(r) == (400, "missing_note") and "nota" in r.json()["error"]["fields"]
    assert (await _cancelar(app_client, h, p["id"], motivo="porque_si")).status_code == 422
    sin_clave = await app_client.post(f"{URL}/{p['id']}/cancel", headers=h, json={"motivo": "sin_stock"})
    assert sin_clave.status_code == 422
    r = await _cancelar(app_client, h, p["id"], motivo="otro", nota=" Cambió de local ")
    assert (r.status_code, r.json()["status_reason"]) == (200, "Cambió de local")


async def test_uno_entregado_no_se_cancela_aqui(app_client) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    p = await _venta(app_client, h, (await _variante(tid), 1))
    assert (await _estado(app_client, h, p["id"], "entregado")).status_code == 204
    assert _error(await _cancelar(app_client, h, p["id"], motivo="sin_stock")) == (409, "order_delivered")


async def test_vendido_sin_stock_repone_solo_lo_que_salio(app_client) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    v = await _variante(tid, stock=5)
    p = await _venta(app_client, h, (v, 3))
    # Como si al venderlo solo hubiera habido 1: salió 1 de los 3.
    await _sql(tid, "update pack_commerce_order_items set stock_descontado = 1 where order_id = :i", i=uuid.UUID(p["id"]))
    await _pagar(app_client, h, p)
    r = await _devolver(app_client, h, p, (0, 2))
    assert r.status_code == 200, r.text
    assert [(i["quantity"], i["restocked"]) for i in r.json()["returns"][0]["items"]] == [(2, 1)]
    assert await _stock(tid, v) == 3
    assert (await _cancelar(app_client, h, p["id"], motivo="sin_stock")).status_code == 200
    assert await _stock(tid, v) == 3


# ------------------------------------------------------------------ la ruta de siempre
async def test_la_ruta_de_siempre_no_pide_motivo_repone_y_reabrir_vuelve_a_tomar(app_client) -> None:  # type: ignore[no-untyped-def]
    """La app y el panel publicados mandan solo `status`."""
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    v = await _variante(tid, stock=5)
    p = await _venta(app_client, h, (v, 2))
    for estado, queda in (("cancelado", 5), ("cancelado", 5), ("expirado", 5), ("abierto", 3), ("expirado", 5), ("abierto", 3)):
        assert (await _estado(app_client, h, p["id"], estado)).status_code == 204
        assert await _stock(tid, v) == queda, estado
    assert (await _estado(app_client, h, p["id"], "cancelado", motivo="Se fue")).status_code == 204
    d = (await app_client.get(f"{URL}/{p['id']}", headers=h)).json()
    assert (d["status_reason"], d["cancel_reason"], d["cancelled_by"]) == ("Se fue", None, p["created_by"])
    assert (await _estado(app_client, h, p["id"], "abierto")).status_code == 204
    d = (await app_client.get(f"{URL}/{p['id']}", headers=h)).json()
    assert (d["status_reason"], d["cancelled_by"], d["cancelled_at"]) == (None, None, None)


async def test_reabrir_sin_unidades_se_rechaza_y_no_cambia_nada(app_client) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    v = await _variante(tid, stock=2)
    p = await _venta(app_client, h, (v, 2))
    assert (await _cancelar(app_client, h, p["id"], motivo="cliente_desistio")).status_code == 200
    await _venta(app_client, h, (v, 1))
    assert _error(await _estado(app_client, h, p["id"], "abierto")) == (409, "out_of_stock")
    d = (await app_client.get(f"{URL}/{p['id']}", headers=h)).json()
    assert (d["status"], d["cancel_reason"]) == ("cancelado", "cliente_desistio") and await _stock(tid, v) == 1


async def test_un_cancelado_de_antes_se_reabre_sin_mover_el_inventario(app_client) -> None:  # type: ignore[no-untyped-def]
    """Los que se cancelaron antes de esta versión no devolvieron nada."""
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    v = await _variante(tid, stock=2)
    p = await _venta(app_client, h, (v, 2))
    await _sql(tid, "update pack_commerce_orders set status = 'cancelado' where id = :i", i=uuid.UUID(p["id"]))
    assert (await _estado(app_client, h, p["id"], "abierto")).status_code == 204
    assert await _stock(tid, v) == 0


async def test_el_del_agente_tambien_repone_y_un_pago_tardio_lo_vuelve_a_tomar(app_client) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    v = await _catalogo(tid, stock=50)
    p = await _pedido(tid, v, metodo="pago_en_linea")
    await _sql(tid, "update pack_commerce_order_items set stock_descontado = quantity where order_id = :i", i=p["order_id"])
    vendidas = (await _sql(tid, "select sum(quantity) from pack_commerce_order_items where order_id = :i", i=p["order_id"]))[0][0]
    assert (await _estado(app_client, h, p["order_id"], "expirado")).status_code == 204
    assert await _stock(tid, v) == 50 + vendidas
    f = await _fila(tid, p["order_id"])
    await _llega(tid, f.public_order_number, monto=float(f.total))
    f = await _fila(tid, p["order_id"])
    assert (f.status, f.payment_status) == ("abierto", "pagado") and await _stock(tid, v) == 50


async def test_un_pago_por_otro_monto_no_borra_por_que_se_cancelo(app_client) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    p = await _pedido(tid, await _catalogo(tid), metodo="pago_en_linea")
    assert (await _cancelar(app_client, h, p["order_id"], motivo="otro", nota="Se dañó la nevera")).status_code == 200
    f = await _fila(tid, p["order_id"])
    await _llega(tid, f.public_order_number, monto=float(f.total) - 1000)
    f = await _fila(tid, p["order_id"])
    assert (f.status, f.status_reason) == ("cancelado", "Se dañó la nevera")


# ------------------------------------------------------------------ devolver
async def test_devolver_un_renglon_de_tres_conserva_el_estado_y_guarda_el_valor(app_client) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    vs = [await _variante(tid, precio=x, stock=5) for x in (10_000, 20_000, 30_000)]
    p = await _venta(app_client, h, *((v, 2) for v in vs), discount="12000")  # 120.000 menos 10 %
    await _pagar(app_client, h, p)
    i = next(n for n, x in enumerate(p["line_items"]) if x["unit_price"] == 20_000)
    clave = uniq("devolver")
    r = await _devolver(app_client, h, p, (i, 1), clave=clave, motivo="otro", nota="Llegó rota")
    assert r.status_code == 200, r.text
    d = r.json()
    assert (d["status"], d["payment_status"], d["total"], d["paid_method"]) == ("abierto", "pagado", 108_000, "efectivo")
    [dev] = d["returns"]
    assert (dev["amount"], dev["reason"], dev["note"], dev["created_by"]) == (18_000, "otro", "Llegó rota", p["created_by"])
    hechas = {x["id"]: x["returned_quantity"] for x in d["line_items"]}
    assert hechas == {x["id"]: int(n == i) for n, x in enumerate(p["line_items"])}
    assert [await _stock(tid, v) for v in vs] == [3, 4, 3]
    # Reintento: la misma respuesta y el inventario quieto. Otro contenido con la misma clave: rechazado.
    otra = await _devolver(app_client, h, p, (i, 1), clave=clave, motivo="otro", nota="Llegó rota")
    assert (otra.status_code, len(otra.json()["returns"])) == (200, 1)
    assert _error(await _devolver(app_client, h, p, (i, 1), clave=clave)) == (409, "idempotency_key_en_uso")
    assert await _stock(tid, vs[1]) == 4
    lista = (await app_client.get(URL, headers=h)).json()
    assert [x["returned_quantity"] for x in lista[0]["line_items"]] == [None] * 3


async def test_la_misma_clave_en_dos_pedidos_a_la_vez_no_es_un_error_del_servidor(app_client) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    v = await _variante(tid, stock=5)
    pedidos = [await _venta(app_client, h, (v, 1)) for _ in range(2)]
    for p in pedidos:
        await _pagar(app_client, h, p)
    clave = uniq("devolver")
    rs = await asyncio.gather(*(_devolver(app_client, h, p, (0, 1), clave=clave) for p in pedidos))
    assert sorted(r.status_code for r in rs) == [200, 409] and await _stock(tid, v) == 4


async def test_no_se_devuelve_de_mas_ni_en_partes_ni_a_la_vez(app_client) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    v = await _variante(tid, stock=5)
    p = await _venta(app_client, h, (v, 2))
    await _pagar(app_client, h, p)
    r = await _devolver(app_client, h, p, (0, 3))
    assert _error(r) == (400, "return_exceeds_quantity") and p["line_items"][0]["id"] in r.json()["error"]["fields"]
    assert _error(await _devolver(app_client, h, p, (0, 1), (0, 2))) == (400, "return_exceeds_quantity")  # repetido: se suma
    rs = await asyncio.gather(*(_devolver(app_client, h, p, (0, 1)) for _ in range(4)))
    assert sorted(r.status_code for r in rs) == [200, 200, 400, 400]
    assert await _stock(tid, v) == 5


async def test_las_partes_suman_exactamente_lo_pagado(app_client) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    p = await _venta(app_client, h, (await _variante(tid, precio=10_000), 3), discount="10000.01")
    await _pagar(app_client, h, p)
    for _ in range(3):
        r = await _devolver(app_client, h, p, (0, 1))
        assert r.status_code == 200, r.text
    assert round(sum(d["amount"] for d in r.json()["returns"]), 2) == p["total"] == 19_999.99


async def test_cancelar_despues_de_devolver_repone_solo_el_resto(app_client) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    v = await _variante(tid, stock=5)
    p = await _venta(app_client, h, (v, 3))
    await _pagar(app_client, h, p)
    assert (await _devolver(app_client, h, p, (0, 1))).status_code == 200
    assert (await _cancelar(app_client, h, p["id"], motivo="cliente_desistio")).status_code == 200
    assert await _stock(tid, v) == 5
    assert _error(await _devolver(app_client, h, p, (0, 1))) == (409, "order_closed")
    assert (await _estado(app_client, h, p["id"], "abierto")).status_code == 204
    assert await _stock(tid, v) == 3  # lo que ya se había devuelto no se vuelve a tomar


async def test_solo_uno_pagado_y_con_sus_propios_renglones(app_client) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    v = await _variante(tid, stock=5)
    p, otro = await _venta(app_client, h, (v, 1)), await _venta(app_client, h, (v, 1))
    assert _error(await _devolver(app_client, h, p, (0, 1))) == (409, "not_returnable")
    # Entregado y sin pagar tampoco: el cobro y la factura saldrían después por el pedido completo.
    assert (await _estado(app_client, h, p["id"], "entregado")).status_code == 204
    assert _error(await _devolver(app_client, h, p, (0, 1))) == (409, "not_returnable")
    await _pagar(app_client, h, p)
    r = await _devolver(app_client, h, {**p, "line_items": otro["line_items"]}, (0, 1))
    assert _error(r) == (400, "invalid_item")
    sin_motivo = await _devolver(app_client, h, p, (0, 1), motivo=None)
    assert _error(sin_motivo) == (400, "missing_reason")
    assert (await _devolver(app_client, h, p, (0, 1))).json()["status"] == "entregado"
    assert len(await _eventos(tid, "order.delivered", uuid.UUID(p["id"]))) == 1


async def test_una_contraentrega_se_devuelve_solo_despues_de_entregarla(app_client) -> None:  # type: ignore[no-untyped-def]
    """Su factura sale al entregarla, por el pedido completo."""
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    p = await _pedido(tid, await _catalogo(tid), metodo="efectivo_contraentrega")
    detalle = (await app_client.get(f"{URL}/{p['order_id']}", headers=h)).json()
    await _pagar(app_client, h, detalle)
    assert _error(await _devolver(app_client, h, detalle, (0, 1))) == (409, "not_returnable")
    assert (await _estado(app_client, h, p["order_id"], "entregado")).status_code == 204
    r = await _devolver(app_client, h, detalle, (0, 1))
    assert (r.status_code, r.json()["returns"][0]["amount"]) == (200, 35_000)  # la mitad de 80.000 menos 10.000


async def test_registrar_la_devolucion_del_pago_cancela_repone_y_dice_quien(app_client) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    v = await _variante(tid, stock=5)
    p = await _venta(app_client, h, (v, 2))
    await _sql(tid, "update pack_commerce_orders set payment_status = 'en_revision' where id = :i", i=uuid.UUID(p["id"]))
    r = await app_client.post(
        f"{URL}/{p['id']}/payment-status", headers=h, json={"accion": "registrar_devolucion", "nota": "Le devolví"}
    )
    assert r.status_code == 200, r.text
    d = (await app_client.get(f"{URL}/{p['id']}", headers=h)).json()
    assert (d["status"], d["cancelled_by"]) == ("cancelado", p["created_by"]) and await _stock(tid, v) == 5


async def test_un_renglon_sin_dato_no_repone_y_avisa(app_client) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    v = await _variante(tid, stock=5)
    p = await _venta(app_client, h, (v, 1))
    await _pagar(app_client, h, p)
    await _sql(tid, "update pack_commerce_order_items set stock_descontado = null where order_id = :i", i=uuid.UUID(p["id"]))
    r = await _devolver(app_client, h, p, (0, 1))
    assert r.json()["returns"][0]["items"][0]["restocked"] is None
    assert await _stock(tid, v) == 4 and await _avisos(tid, uuid.UUID(p["id"])) == 1


async def test_con_factura_avisa_y_no_la_cambia(app_client) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    await _config(tid)
    h = await api_headers(app_client, tid)
    p = await _venta(app_client, h, (await _variante(tid, precio=40_000), 2))
    await _pagar(app_client, h, p)
    [evento] = await _eventos(tid, "order.paid", uuid.UUID(p["id"]))
    await _evento(tid, "order.paid", evento)
    # Un comprobante interno no es una factura: no pide nota crédito.
    assert (await app_client.get(f"{URL}/{p['id']}", headers=h)).json()["has_invoice"] is False
    await _sql(tid, "update pack_invoicing_invoices set document_type = 'factura_electronica' where order_id = :i", i=uuid.UUID(p["id"]))
    antes = await _una(tid)
    r = await _devolver(app_client, h, p, (0, 1))
    assert r.json()["has_invoice"] is True, r.text
    assert (await _cancelar(app_client, h, p["id"], motivo="cliente_desistio")).json()["has_invoice"] is True
    despues = await _una(tid)
    assert (despues.status, despues.total, despues.lines) == (antes.status, antes.total, antes.lines)


# ------------------------------------------------------------------ permisos, aislamiento y supresión
async def test_solo_lectura_y_otro_negocio_no_pueden(app_client) -> None:  # type: ignore[no-untyped-def]
    tid, otro = await _negocio(), await _negocio()
    h = await api_headers(app_client, tid)
    v = await _variante(tid, stock=5)
    p = await _venta(app_client, h, (v, 2))
    await _pagar(app_client, h, p)
    _, correo = await _colaborador(tid, uniq("mos03-lee"), {"pack_commerce": "read"})
    lector = await api_headers(app_client, tid, email=correo, password=PW)
    ajeno = await api_headers(app_client, otro)
    for quien, codigo in ((lector, 403), (ajeno, 404)):
        assert (await _cancelar(app_client, quien, p["id"], motivo="sin_stock")).status_code == codigo
        assert (await _devolver(app_client, quien, p, (0, 1))).status_code == codigo
    assert await _stock(tid, v) == 3
    assert (await _devolver(app_client, h, p, (0, 1))).status_code == 200
    for tabla in ("pack_commerce_order_returns", "pack_commerce_order_return_items"):
        assert (await _sql(tid, f"select count(*) from {tabla}"))[0][0] == 1
        assert (await _sql(otro, f"select count(*) from {tabla}"))[0][0] == 0


async def test_suprimir_al_titular_borra_lo_que_se_escribio(app_client) -> None:  # type: ignore[no-untyped-def]
    from pack_commerce.suprimir import suprimir_titular

    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    h = await api_headers(app_client, tid)
    p = await _pedido(tid, await _catalogo(tid))
    oid = p["order_id"]
    await _pagar(app_client, h, {"id": oid})
    assert (await _estado(app_client, h, oid, "entregado")).status_code == 204
    detalle = (await app_client.get(f"{URL}/{oid}", headers=h)).json()
    assert (await _devolver(app_client, h, detalle, (0, 1), motivo="otro", nota="Ana Pérez se quejó")).status_code == 200
    async with tenant_scope(tid):
        await suprimir_titular(tid, p["customer_id"])
    [d] = (await app_client.get(f"{URL}/{oid}", headers=h)).json()["returns"]
    assert d["note"] is None and d["reason"] == "otro" and d["amount"] > 0


async def test_suprimir_borra_la_nota_de_uno_cancelado_que_paso_a_vencido(app_client) -> None:  # type: ignore[no-untyped-def]
    from pack_commerce.suprimir import suprimir_titular

    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    h = await api_headers(app_client, tid)
    p = await _pedido(tid, await _catalogo(tid))
    oid, clave = p["order_id"], uniq("cancelar")
    assert (await _cancelar(app_client, h, oid, clave, motivo="otro", nota="Ana Pérez se quejó")).status_code == 200
    assert (await _estado(app_client, h, oid, "expirado")).status_code == 204
    async with tenant_scope(tid):
        await suprimir_titular(tid, p["customer_id"])
    f = await _fila(tid, oid)
    assert (f.status, f.status_reason, f.cancel_request_hash, f.cancel_reason) == ("expirado", None, None, "otro")
    # Un reintento tardío sigue sin cambiar nada.
    assert (await _cancelar(app_client, h, oid, clave, motivo="otro", nota="Ana Pérez se quejó")).json()["status"] == "expirado"
