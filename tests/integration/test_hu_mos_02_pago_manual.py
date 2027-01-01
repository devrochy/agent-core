"""HU-MOS-02 · `POST /orders/{id}/payment-status` con `metodo`, contra la BD real.

Los pedidos de mostrador se crean por la API, como lo hace un cajero. Cambio calculado en el servidor, un solo
`order.paid` aunque se repita, y el método real decide la factura.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from decimal import Decimal
from typing import Any

import pytest
from _api_helpers import api_headers, uniq
from test_access_dispositivos_core import PW, _colaborador
from test_hu_tda_06_pagos import _avisos, _fila, _llega, _sql
from test_pack_commerce_comprobantes import _pedido_con_comprobante
from test_pack_commerce_eventos_de_pedido import (
    _agregar,
    _cambiar_estado_api,
    _catalogo,
    _eventos,
    _pedido,
)
from test_pack_commerce_pedido_de_mostrador import URL, _cuerpo, _h, _negocio, _variante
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


async def _venta(client: Any, tid: uuid.UUID, h: dict[str, str], *, precio: int = 38_000, **extra: Any) -> uuid.UUID:
    v = await _variante(tid, precio=precio)
    r = await client.post(URL, json=_cuerpo(v, 1, **extra), headers=_h(h))
    assert r.status_code == 201, r.text
    return uuid.UUID(r.json()["id"])


async def _pagar(client: Any, h: dict[str, str], order_id: uuid.UUID, clave: str | None = None, **k: Any) -> Any:
    cuerpo = {"accion": "marcar_pagado", **k}
    return await client.post(f"{URL}/{order_id}/payment-status", headers=_h(h, clave), json=cuerpo)


def _codigo(r: Any) -> tuple[int, str]:
    return r.status_code, r.json()["error"]["code"]


async def _auditorias(tid: uuid.UUID, order_id: uuid.UUID) -> list[Any]:
    return await _sql(
        tid,
        "select input from audit_log where action = 'pedido.pago.marcar_pagado' and input->>'order_id' = :i",
        i=str(order_id),
    )


async def test_efectivo_calcula_el_cambio_y_guarda_quien_y_cuando(app_client) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    oid = await _venta(app_client, tid, h)
    r = await _pagar(app_client, h, oid, metodo="efectivo", recibido="50000")
    assert r.status_code == 200, r.text
    c = r.json()
    assert (c["payment_status"], c["paid_method"], c["cash_received"], c["cash_change"]) == ("pagado", "efectivo", 50_000, 12_000)
    detalle = (await app_client.get(f"{URL}/{oid}", headers=h)).json()
    assert detalle["cash_change"] == 12_000 and detalle["paid_at"]
    f = await _fila(tid, oid)
    assert f.paid_by is not None and f.paid_by == f.payment_status_changed_by
    assert len(await _eventos(tid, "order.paid", oid)) == 1
    [a] = await _auditorias(tid, oid)
    assert (a[0]["metodo"], a[0]["recibido"], a[0]["cambio"]) == ("efectivo", 50_000, 12_000)


@pytest.mark.parametrize("metodo", ["datafono", "transferencia"])
async def test_otros_metodos_guardan_la_referencia(app_client, metodo: str) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    oid = await _venta(app_client, tid, h)
    r = await _pagar(app_client, h, oid, metodo=metodo, referencia="  R-778 ")
    assert r.status_code == 200, r.text
    assert (r.json()["paid_method"], r.json()["paid_reference"], r.json()["cash_change"]) == (metodo, "R-778", None)
    [foto] = await _eventos(tid, "order.paid", oid)
    assert foto["payment_method"] == metodo and "R-778" not in str(foto)
    # Lo acordado no se toca.
    assert (await _fila(tid, oid)).payment_method == "efectivo"


async def test_efectivo_insuficiente_y_datos_que_faltan_o_sobran(app_client) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    oid = await _venta(app_client, tid, h)
    casos: list[tuple[dict[str, Any], str]] = [
        ({"metodo": "efectivo", "recibido": "37999.99"}, "insufficient_cash"),
        ({"metodo": "efectivo"}, "missing_cash"),
        ({"metodo": "datafono"}, "missing_reference"),
        ({"metodo": "datafono", "referencia": "   "}, "missing_reference"),
        ({"metodo": "datafono", "referencia": "R", "recibido": "50000"}, "invalid_cash"),
        ({"recibido": "50000"}, "missing_method"),
        ({"metodo": "efectivo", "recibido": "50000", "proof_id": str(uuid.uuid4())}, "invalid_method"),
        ({"metodo": "efectivo", "recibido": "50000", "accion": "confirmar"}, "invalid_method"),
    ]
    for cuerpo, codigo in casos:
        assert _codigo(await _pagar(app_client, h, oid, **cuerpo)) == (400, codigo), cuerpo
    for recibido in ("-1", "99999999999999", "38000.001"):
        assert (await _pagar(app_client, h, oid, metodo="efectivo", recibido=recibido)).status_code == 422
    sin_clave = await app_client.post(
        f"{URL}/{oid}/payment-status", headers=h, json={"accion": "marcar_pagado", "metodo": "efectivo", "recibido": "50000"}
    )
    assert _codigo(sin_clave) == (400, "missing_idempotency_key")
    f = await _fila(tid, oid)
    assert (f.payment_status, f.paid_method, f.cash_received, f.payment_idempotency_key) == ("pendiente", None, None, None)
    assert await _eventos(tid, "order.paid", oid) == []


async def test_valor_exacto_no_deja_cambio(app_client) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    oid = await _venta(app_client, tid, h)
    r = await _pagar(app_client, h, oid, metodo="efectivo", recibido="38000")
    assert r.status_code == 200 and r.json()["cash_change"] == 0


async def test_reintento_no_cobra_dos_veces_y_ya_pagado_da_409(app_client) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    oid = await _venta(app_client, tid, h)
    clave = uniq("clave-de-pago")
    a = await _pagar(app_client, h, oid, clave, metodo="efectivo", recibido="50000")
    antes = await _fila(tid, oid)
    b = await _pagar(app_client, h, oid, clave, metodo="efectivo", recibido="50000.00")
    assert a.status_code == b.status_code == 200 and a.json() == b.json()
    assert _codigo(await _pagar(app_client, h, oid, clave, metodo="efectivo", recibido="60000")) == (409, "idempotency_key_en_uso")
    assert _codigo(await _pagar(app_client, h, oid, metodo="efectivo", recibido="50000")) == (409, "already_paid")
    assert await _fila(tid, oid) == antes
    assert len(await _eventos(tid, "order.paid", oid)) == 1 and len(await _auditorias(tid, oid)) == 1


@pytest.mark.parametrize("misma", [True, False])
async def test_dos_envios_a_la_vez_un_solo_pago(app_client, misma: bool) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    oid = await _venta(app_client, tid, h)
    claves = [uniq("clave-de-pago")] * 2 if misma else [uniq("clave-de-pago"), uniq("clave-de-pago")]
    rs = await asyncio.gather(*(_pagar(app_client, h, oid, c, metodo="efectivo", recibido="50000") for c in claves))
    assert sorted(r.status_code for r in rs) == ([200, 200] if misma else [200, 409])
    assert len(await _eventos(tid, "order.paid", oid)) == 1 and len(await _auditorias(tid, oid)) == 1


async def test_reintento_no_da_por_bueno_un_comprobante_que_llego_en_medio(app_client) -> None:  # type: ignore[no-untyped-def]
    from pack_commerce.models import PaymentProof

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    h = await api_headers(app_client, tid)
    oid = await _venta(app_client, tid, h)
    clave = uniq("clave-de-pago")
    assert (await _pagar(app_client, h, oid, clave, metodo="efectivo", recibido="50000")).status_code == 200
    async with tenant_scope(tid), get_session() as s:
        s.add(PaymentProof(tenant_id=tid, order_id=oid, image_key="t/x.jpg", image_sha256=uuid.uuid4().hex * 2, extracted={}, match={}, status="en_revision"))
    r = await _pagar(app_client, h, oid, clave, metodo="efectivo", recibido="50000")
    assert r.status_code == 200 and [p["status"] for p in r.json()["items"]] == ["en_revision"]


async def test_con_un_comprobante_o_un_pago_en_revision_no_se_registra_otro(app_client) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    con_comprobante, _ = await _pedido_con_comprobante(tid)
    r = await _pagar(app_client, h, con_comprobante, metodo="efectivo", recibido="999999", nota="x")
    assert _codigo(r) == (409, "proof_pending")
    p = await _pedido(tid, await _catalogo(tid), pago="en_revision")
    r = await _pagar(app_client, h, p["order_id"], metodo="efectivo", recibido="999999", nota="x")
    assert _codigo(r) == (409, "payment_in_review")
    assert (await _fila(tid, p["order_id"])).paid_method is None


async def test_pedido_cancelado_no_se_paga(app_client) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    oid = await _venta(app_client, tid, h)
    await _cambiar_estado_api(tid, oid, "cancelado")
    assert _codigo(await _pagar(app_client, h, oid, metodo="efectivo", recibido="50000")) == (409, "order_closed")


async def test_sin_metodo_todo_sigue_como_antes(app_client) -> None:  # type: ignore[no-untyped-def]
    """El panel y la app publicados mandan solo la acción, sin clave, y pueden repetirla."""
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    oid = await _venta(app_client, tid, h)
    for _ in range(2):
        r = await app_client.post(f"{URL}/{oid}/payment-status", headers=h, json={"accion": "marcar_pagado"})
        assert r.status_code == 200 and r.json()["payment_status"] == "pagado" and r.json()["paid_method"] is None
    [foto] = await _eventos(tid, "order.paid", oid)
    assert foto["payment_method"] == "efectivo"


async def test_devolver_el_dinero_no_borra_quien_cobro(app_client) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    oid = await _venta(app_client, tid, h)
    clave = uniq("clave-de-pago")
    await _pagar(app_client, h, oid, clave, metodo="efectivo", recibido="50000")
    cobro = await _fila(tid, oid)
    await _cambiar_estado_api(tid, oid, "cancelado")
    r = await app_client.post(f"{URL}/{oid}/payment-status", headers=h, json={"accion": "registrar_devolucion", "nota": "x"})
    assert r.status_code == 200, r.text
    f = await _fila(tid, oid)
    assert (f.paid_by, f.paid_at, f.cash_received) == (cobro.paid_by, cobro.paid_at, Decimal("50000.00"))
    assert f.payment_status_changed_at > f.paid_at
    # Un reintento tardío del cobro no vuelve a pagarlo.
    r = await _pagar(app_client, h, oid, clave, metodo="efectivo", recibido="50000")
    assert r.status_code == 200 and r.json()["payment_status"] == "devuelto"


async def test_la_factura_sigue_el_metodo_con_el_que_se_pago(app_client) -> None:  # type: ignore[no-untyped-def]
    for metodo, extra, estado in (
        ("efectivo", {"recibido": "50000"}, "emitiendo"),
        ("transferencia", {"referencia": "T-1"}, "pendiente_aprobacion"),
    ):
        tid = await _negocio()
        await _config(tid, mode="automatico", allow_final_consumer=True)
        h = await api_headers(app_client, tid)
        oid = await _venta(app_client, tid, h, payment_method="efectivo")
        assert (await _pagar(app_client, h, oid, metodo=metodo, **extra)).status_code == 200
        [foto] = await _eventos(tid, "order.paid", oid)
        await _evento(tid, "order.paid", foto)
        assert (await _una(tid)).status == estado, metodo


async def test_contraentrega_cobrada_antes_se_factura_una_vez_y_no_crece(app_client) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    await _config(tid, mode="automatico")
    h = await api_headers(app_client, tid)
    variante = await _catalogo(tid)
    p = await _pedido(tid, variante, metodo="efectivo_contraentrega")
    assert (await _pagar(app_client, h, p["order_id"], metodo="efectivo", recibido="70000")).status_code == 200
    assert "error" in await _agregar(tid, p, variante)
    await _cambiar_estado_api(tid, p["order_id"], "entregado")
    [pagado] = await _eventos(tid, "order.paid", p["order_id"])
    [entregado] = await _eventos(tid, "order.delivered", p["order_id"])
    await _evento(tid, "order.paid", pagado)
    await _evento(tid, "order.delivered", entregado)
    await _una(tid)  # exige que haya exactamente una
    assert (await _fila(tid, p["order_id"])).cash_received == Decimal("70000.00")


async def test_solo_lectura_y_otro_negocio_no_registran_pagos(app_client) -> None:  # type: ignore[no-untyped-def]
    tid, otro = await _negocio(), await _negocio()
    h = await api_headers(app_client, tid)
    oid = await _venta(app_client, tid, h)
    _, correo = await _colaborador(tid, uniq("mos02-lee"), {"pack_commerce": "read"})
    lector = await api_headers(app_client, tid, email=correo, password=PW)
    assert (await app_client.get(f"{URL}/{oid}", headers=lector)).status_code == 200
    assert (await _pagar(app_client, lector, oid, metodo="efectivo", recibido="50000")).status_code == 403
    # Un pedido ajeno no existe para el otro negocio (404, como en todo Comercio).
    ajeno = await api_headers(app_client, otro)
    assert (await _pagar(app_client, ajeno, oid, metodo="efectivo", recibido="50000")).status_code == 404
    assert (await _fila(tid, oid)).payment_status == "pendiente"


async def test_suprimir_al_titular_borra_la_referencia(app_client) -> None:  # type: ignore[no-untyped-def]
    from pack_commerce.suprimir import suprimir_titular

    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    h = await api_headers(app_client, tid)
    p = await _pedido(tid, await _catalogo(tid))
    r = await _pagar(app_client, h, p["order_id"], metodo="transferencia", referencia="Ana Pérez")
    assert r.status_code == 200, r.text
    await _cambiar_estado_api(tid, p["order_id"], "entregado")
    async with tenant_scope(tid):
        await suprimir_titular(tid, p["customer_id"])
    f = await _fila(tid, p["order_id"])
    assert f.paid_reference is None and f.paid_method == "transferencia"


async def test_un_pago_en_linea_despues_del_cobro_avisa_una_vez(app_client) -> None:  # type: ignore[no-untyped-def]
    """El agente crea links también para pedidos acordados por transferencia: si el cliente paga el link, es otro dinero."""
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    p = await _pedido(tid, await _catalogo(tid), metodo="transferencia")
    assert (await _pagar(app_client, h, p["order_id"], metodo="efectivo", recibido="70000")).status_code == 200
    numero = (await _fila(tid, p["order_id"])).public_order_number
    for _ in range(2):  # la pasarela repite el aviso
        await _llega(tid, numero, monto=70_000, pago="lnk-1")
    f = await _fila(tid, p["order_id"])
    assert f.payment_status == "pagado" and f.paid_method == "efectivo"
    assert await _avisos(tid, p["order_id"]) == 1
    assert len(await _eventos(tid, "order.paid", p["order_id"])) == 1
