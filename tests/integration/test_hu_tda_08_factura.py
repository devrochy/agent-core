"""HU-TDA-08 · ADR-0235 §11 · La factura se descarga desde la página del pedido, contra la BD real y sin red."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from _api_helpers import capturar_avisos
from test_hu_tda_02_catalogo_publico import URL, _entorno, _packs_registrados, _sql  # noqa: F401
from test_hu_tda_07_checkout import _codigo, _comprado, _tienda, pytestmark, turnstile  # noqa: F401
from test_hu_tda_08_pago_y_estado import _ver
from test_pack_invoicing_entrega import _config


async def _bajar(app_client, t, token: str):
    return await app_client.post(f"{URL}/{t.slug}/pedidos/documento", headers={"X-Pedido-Token": token})


async def _entregado(t, p) -> None:
    """El negocio marcó el pedido como entregado: el evento con su foto real llega a Facturación."""
    from pack_commerce.foto_pedido import construir_foto
    from pack_commerce.vivos import pedido_vivo
    from test_pack_invoicing_factura import _evento

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(t.tid), get_session() as s:
        foto = await construir_foto(s, await pedido_vivo(s, p.fila.id, t.tid))
    await _evento(t.tid, "order.delivered", foto)


async def _emitida(app_client, **config: Any):
    from pack_invoicing import emision

    t = await _tienda()
    await _config(t.tid, allow_final_consumer=True, **config)
    p = await _comprado(app_client, t)
    await _entregado(t, p)
    await emision.procesar_negocio(t.tid)
    return t, p, p.cuerpo["token"]


async def _entrega(t) -> tuple:
    [f] = await _sql(t.tid, "select status, delivery_state, delivery_error, delivered_at from pack_invoicing_invoices")
    return tuple(f)


async def test_se_descarga_desde_la_pagina_y_el_negocio_no_recibe_un_error(app_client, monkeypatch) -> None:
    from pack_invoicing import emision, entrega

    from core.almacenamiento import firmas

    avisos = capturar_avisos(monkeypatch)
    t = await _tienda()
    await _config(t.tid, allow_final_consumer=True)
    p = await _comprado(app_client, t)
    token = p.cuerpo["token"]
    assert (await _ver(app_client, t, token)).json()["documento"] is None
    assert _codigo(await _bajar(app_client, t, token)) == (409, "documento_no_disponible")

    await _entregado(t, p)
    assert (await _ver(app_client, t, token)).json()["documento"] == {"tipo": "comprobante", "listo": False}
    assert _codigo(await _bajar(app_client, t, token)) == (409, "documento_no_disponible")

    await emision.procesar_negocio(t.tid)
    # Sin el cron de entrega: con el asistente en pausa no corre, y la factura ya se puede descargar.
    assert await _entrega(t) == ("emitida", "en_pagina", None, None)
    assert await entrega.procesar_negocio(t.tid) == 0 and avisos == []

    assert (await _ver(app_client, t, token)).json()["documento"] == {"tipo": "comprobante", "listo": True}
    pedidos: list[int] = []
    firmar = firmas.firmar
    monkeypatch.setattr(firmas, "firmar", lambda key, ttl: pedidos.append(ttl) or firmar(key, ttl))
    r = await _bajar(app_client, t, token)
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store" and pedidos == [15 * 60]
    pdf = await app_client.get("/api/v1" + r.json()["url"].split("/api/v1", 1)[1])
    assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF-") and "no-store" in pdf.headers["cache-control"]


async def test_solo_la_llave_de_ese_pedido_en_esa_tienda(app_client) -> None:
    t, _, token = await _emitida(app_client)
    otra, _, ajeno = await _emitida(app_client)
    sin_factura = (await _comprado(app_client, t)).cuerpo["token"]
    assert (await _bajar(app_client, t, token)).status_code == 200
    for malo in (ajeno, uuid.uuid4().hex * 2, ""):
        assert _codigo(await _bajar(app_client, t, malo)) == (404, "pedido_no_encontrado")
    assert _codigo(await _bajar(app_client, otra, token)) == (404, "pedido_no_encontrado")
    assert _codigo(await _bajar(app_client, t, sin_factura)) == (409, "documento_no_disponible")


async def test_el_contrato_exige_negocio_y_no_cruza(app_client) -> None:
    from core.datos_cliente.documento import documento_del_pedido
    from core.shared.tenant import tenant_scope

    t, p, _ = await _emitida(app_client)
    otra = await _tienda()
    with pytest.raises(RuntimeError):
        await documento_del_pedido(p.fila.id)
    async with tenant_scope(otra.tid):
        assert await documento_del_pedido(p.fila.id, enlace_s=60) is None
    async with tenant_scope(t.tid):
        d = await documento_del_pedido(p.fila.id)
        assert d is not None and d.listo and d.enlace is None  # sin pedirlo no se firma


async def test_el_motivo_es_asunto_del_negocio_y_lo_descartado_no_se_ve(app_client) -> None:
    t, _, token = await _emitida(app_client)
    casos = {
        "pendiente_aprobacion": False, "rechazada": False, "requiere_revision": False, "esperando_datos": False, "descartada": None,
    }
    for estado, listo in casos.items():
        await _sql(t.tid, "update pack_invoicing_invoices set status = :e returning id", e=estado)
        d = (await _ver(app_client, t, token)).json()["documento"]
        assert d == (None if listo is None else {"tipo": "comprobante", "listo": False}), estado
        assert _codigo(await _bajar(app_client, t, token)) == (409, "documento_no_disponible")


async def test_si_facturacion_falla_el_pedido_se_ve_igual(app_client, monkeypatch) -> None:
    from pack_invoicing import en_pagina

    t, p, token = await _emitida(app_client)

    async def falla(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("caída")

    monkeypatch.setattr(en_pagina, "documento", falla)
    v = (await _ver(app_client, t, token)).json()
    assert v["numero"] == p.cuerpo["numero"] and v["documento"] is None


async def test_con_la_tienda_pausada_se_descarga(app_client) -> None:
    t, _, token = await _emitida(app_client)
    await _sql(t.tid, "update pack_commerce_storefronts set status = 'pausada' returning id")
    assert (await _bajar(app_client, t, token)).status_code == 200
    assert (await _bajar(app_client, t, "0" * 64)).status_code == 404


async def test_una_que_paso_mas_de_siete_dias_en_cola_no_se_da_por_fallida(app_client, monkeypatch) -> None:
    from pack_invoicing import entrega

    avisos = capturar_avisos(monkeypatch)
    t, *_ = await _emitida(app_client)
    await _sql(t.tid, "update pack_invoicing_invoices set delivery_state = 'pendiente', issued_at = now() - interval '8 days'")
    await entrega.procesar_negocio(t.tid)
    assert await _entrega(t) == ("emitida", "en_pagina", None, None) and avisos == []


async def test_no_se_promete_una_factura_que_no_va_a_salir(app_client) -> None:
    t, _, token = await _emitida(app_client)

    async def documento() -> Any:
        return (await _ver(app_client, t, token)).json()["documento"]

    await _sql(t.tid, "update pack_commerce_orders set status = 'cancelado'")
    assert (await documento())["listo"]  # la ya emitida existe: se descarga
    await _sql(t.tid, "update pack_invoicing_invoices set status = 'pendiente_aprobacion'")
    assert await documento() is None
    await _sql(t.tid, "update pack_commerce_orders set status = 'entregado'")
    assert await documento() == {"tipo": "comprobante", "listo": False}
    await _config(t.tid, enabled=False)
    assert await documento() is None


async def test_las_llaves_inventadas_no_gastan_el_cupo_de_descargas(app_client, monkeypatch) -> None:
    from pack_commerce.tienda import publica

    monkeypatch.setattr(publica, "_DESCARGAS", 1)
    t, _, token = await _emitida(app_client)
    for _ in range(3):
        assert (await _bajar(app_client, t, "0" * 64)).status_code == 404
    assert (await _bajar(app_client, t, token)).status_code == 200
    assert (await _bajar(app_client, t, token)).status_code == 429
