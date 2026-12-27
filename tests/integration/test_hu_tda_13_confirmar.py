"""HU-TDA-13: el negocio confirma o rechaza un pedido contra entrega de la tienda (ADR-0235 §7), contra la BD real.

- Confirmado, queda quién y cuándo, y no vence. Manda el primero que confirma.
- Uno vencido solo se recupera si se pide y hay stock para todo.
- Confirmar y vencer a la vez dejan un solo ganador y el stock cuadrado.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import timedelta
from typing import Any

import pytest
from _api_helpers import api_headers
from sqlalchemy import text
from test_hu_tda_06_pagos import _fila, _packs_registrados, _sql  # noqa: F401
from test_hu_tda_06_vencimiento import (  # noqa: F401
    ENTREGA,
    LINEA,
    _de_tienda,
    _estado,
    _renglon,
    _stock,
    _vencer,
    pasarela,
)
from test_pack_commerce_eventos_de_pedido import _negocio

pytestmark = [
    pytest.mark.aislamiento,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]


async def _confirmar(client: Any, h: dict[str, str], order_id: uuid.UUID, **cuerpo: Any) -> Any:
    return await client.post(f"/api/v1/pack/commerce/orders/{order_id}/confirm", headers=h, json=cuerpo)


async def _en_lista(client: Any, h: dict[str, str], order_id: uuid.UUID) -> dict[str, Any]:
    r = await client.get("/api/v1/pack/commerce/orders", headers=h)
    return next(o for o in r.json() if o["id"] == str(order_id))


def _codigo(r: Any) -> tuple[int, str]:
    return r.status_code, r.json()["error"]["code"]


async def test_confirmar_guarda_quien_y_cuando_y_ya_no_vence(app_client, pasarela, monkeypatch) -> None:  # type: ignore[no-untyped-def]  # noqa: F811
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    p = await _de_tienda(tid, metodo=ENTREGA)  # el plazo ya pasó, pero el cron todavía no: se puede confirmar
    assert (await _en_lista(app_client, h, p["order_id"]))["awaiting_confirmation"] is True

    r = await _confirmar(app_client, h, p["order_id"])
    assert r.status_code == 200
    assert r.json()["awaiting_confirmation"] is False and r.json()["confirmed_at"]
    antes = await _fila(tid, p["order_id"])
    [(admin,)] = await _sql(tid, "select confirmed_by from pack_commerce_orders where id = :i", i=p["order_id"])
    assert admin is not None and r.json()["confirmed_by"] == str(admin)

    assert (await _confirmar(app_client, h, p["order_id"])).status_code == 200  # repetir no cambia nada
    assert (await _fila(tid, p["order_id"])).confirmed_at == antes.confirmed_at
    assert await _vencer(monkeypatch, tid) == {}
    assert await _stock(tid, p["variante"]) == 10
    assert (await _estado(app_client, h, p["order_id"], "despachado")).status_code == 204


async def test_rechazar_con_motivo_cancela_y_devuelve_el_stock(app_client) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    p = await _de_tienda(tid, metodo=ENTREGA, status_reason="viejo")
    ruta = f"/api/v1/pack/commerce/orders/{p['order_id']}/status"
    r = await app_client.post(ruta, headers=h, json={"status": "cancelado", "motivo": "  No llegamos a esa zona  "})
    assert r.status_code == 204
    pedido = await _en_lista(app_client, h, p["order_id"])
    assert (pedido["status"], pedido["status_reason"]) == ("cancelado", "No llegamos a esa zona")
    assert await _stock(tid, p["variante"]) == 12
    [(actor, datos)] = await _sql(tid, "select actor, input from audit_log where action = 'pedido.cancelar'")
    assert "@" in actor and datos["con_motivo"] is True and "zona" not in str(datos)
    # Confirmar uno que otra persona rechazó no lo recupera, ni pidiéndolo.
    assert _codigo(await _confirmar(app_client, h, p["order_id"], reabrir=True)) == (409, "order_closed")
    assert await _stock(tid, p["variante"]) == 12
    # Reabrirlo borra el motivo, y la app instalada, que no manda ninguno, no deja el anterior.
    assert (await _estado(app_client, h, p["order_id"], "abierto")).status_code == 204
    assert (await _en_lista(app_client, h, p["order_id"]))["status_reason"] is None
    assert (await _estado(app_client, h, p["order_id"], "cancelado")).status_code == 204
    assert (await _en_lista(app_client, h, p["order_id"]))["status_reason"] is None


async def test_llegar_tarde_se_explica_y_reabre_solo_si_hay_stock(app_client, pasarela, monkeypatch) -> None:  # type: ignore[no-untyped-def]  # noqa: F811
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    p = await _de_tienda(tid, metodo=ENTREGA)
    assert await _vencer(monkeypatch, tid) == {"vencido": 1}
    vencido = await _en_lista(app_client, h, p["order_id"])
    assert (vencido["awaiting_confirmation"], vencido["can_reopen_and_confirm"]) == (False, True)
    assert vencido["status_reason"]

    assert _codigo(await _confirmar(app_client, h, p["order_id"])) == (409, "order_expired")
    await _sql(tid, "update pack_commerce_inventory set stock_quantity = 1 where variant_id = :v", v=p["variante"])
    assert _codigo(await _confirmar(app_client, h, p["order_id"], reabrir=True)) == (409, "out_of_stock")
    f = await _fila(tid, p["order_id"])
    assert (f.status, f.confirmed_at, await _stock(tid, p["variante"])) == ("expirado", None, 1)

    await _sql(tid, "update pack_commerce_inventory set stock_quantity = 5 where variant_id = :v", v=p["variante"])
    r = await _confirmar(app_client, h, p["order_id"], reabrir=True)
    assert r.status_code == 200
    assert (r.json()["status"], r.json()["status_reason"], bool(r.json()["confirmed_at"])) == ("abierto", None, True)
    assert (await _stock(tid, p["variante"]), await _renglon(tid, p["order_id"])) == (3, (2, None))


@pytest.mark.parametrize(
    "campos", [{"origin": "agente"}, {"origin": "mostrador"}, {"metodo": LINEA}, {"payment_status": "pagado"}]
)
async def test_lo_que_no_se_confirma(campos: dict[str, Any], app_client) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    p = await _de_tienda(tid, **{"metodo": ENTREGA, **campos})
    pedido = await _en_lista(app_client, h, p["order_id"])
    assert (pedido["awaiting_confirmation"], pedido["can_reopen_and_confirm"]) == (False, False)
    assert _codigo(await _confirmar(app_client, h, p["order_id"])) == (409, "confirmation_not_needed")
    assert (await _fila(tid, p["order_id"])).confirmed_at is None


async def test_solo_lectura_y_otro_negocio_no_confirman(app_client) -> None:  # type: ignore[no-untyped-def]
    from test_catalogo_tipos_api import _colaborador

    tid, otro = await _negocio(), await _negocio()
    p = await _de_tienda(tid, metodo=ENTREGA)
    lectura = await _colaborador(app_client, tid, {"pack_commerce": "read"}, rol="member")
    assert (await _confirmar(app_client, lectura, p["order_id"])).status_code == 403
    assert (await _estado(app_client, lectura, p["order_id"], "cancelado")).status_code == 403
    ajeno = await api_headers(app_client, otro)
    assert (await _confirmar(app_client, ajeno, p["order_id"], reabrir=True)).status_code == 404
    f = await _fila(tid, p["order_id"])
    assert (f.status, f.confirmed_at, await _stock(tid, p["variante"])) == ("abierto", None, 10)


async def test_confirmar_y_vencer_a_la_vez_dejan_un_solo_ganador(app_client, pasarela, monkeypatch) -> None:  # type: ignore[no-untyped-def]  # noqa: F811
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    for _ in range(6):
        p = await _de_tienda(tid, metodo=ENTREGA, hace=timedelta(minutes=5))
        r, _v = await asyncio.gather(_confirmar(app_client, h, p["order_id"]), _vencer(monkeypatch, tid))
        f = await _fila(tid, p["order_id"])
        if r.status_code == 200:
            assert (f.status, f.confirmed_at is not None, await _stock(tid, p["variante"])) == ("abierto", True, 10)
        else:
            assert _codigo(r) == (409, "order_expired")
            assert (f.status, f.confirmed_at, await _stock(tid, p["variante"])) == ("expirado", None, 12)


@pytest.mark.parametrize("gana", ["confirmar", "vencer"])
async def test_el_que_espera_el_bloqueo_ve_lo_que_decidio_el_otro(gana: str, pasarela) -> None:  # type: ignore[no-untyped-def]  # noqa: F811
    """El orden, forzado: el segundo se queda esperando el `FOR UPDATE` y decide con el pedido ya cambiado."""
    from datetime import UTC, datetime

    from pack_commerce.estados_pedido import EstadoNoPermitido, cerrar_y_reponer, confirmar
    from pack_commerce.vencimiento import _resolver
    from pack_commerce.vivos import pedido_vivo

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    p = await _de_tienda(tid, metodo=ENTREGA)

    async def _confirma() -> str:
        async with tenant_scope(tid), get_session() as s:
            order = await pedido_vivo(s, p["order_id"], tid, bloquear=True)
            try:
                await confirmar(s, order, actor=None)
            except EstadoNoPermitido as exc:
                return exc.code
            return "confirmado"

    async def _vence() -> str:
        async with tenant_scope(tid):
            return await _resolver(tid, p["order_id"], None, datetime.now(UTC))

    async with tenant_scope(tid), get_session() as session:
        order = await pedido_vivo(session, p["order_id"], tid, bloquear=True)
        segundo = asyncio.create_task(_vence() if gana == "confirmar" else _confirma())
        await asyncio.sleep(0.3)
        assert not segundo.done()
        if gana == "confirmar":
            await confirmar(session, order, actor=None)
        else:
            await cerrar_y_reponer(session, order, "expirado", "Venció sin pago ni confirmación")
    assert await segundo == ("sin_cambio" if gana == "confirmar" else "order_expired")
    assert await _stock(tid, p["variante"]) == (10 if gana == "confirmar" else 12)


@pytest.mark.parametrize(("metodo", "pide_confirmar"), [(ENTREGA, True), (LINEA, False)])
async def test_el_aviso_dice_que_viene_de_la_tienda(metodo: str, pide_confirmar: bool) -> None:
    from pack_commerce.skills import _avisar_pedido_nuevo
    from pack_commerce.vivos import pedido_vivo

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    p = await _de_tienda(tid, metodo=metodo)
    async with tenant_scope(tid), get_session() as session:
        await _avisar_pedido_nuevo(session, await pedido_vivo(session, p["order_id"], tid))
    async with tenant_scope(tid), get_session() as session:
        titulo, cuerpo = (
            await session.execute(
                text("select title, body from notifications where dedupe_key = :k"), {"k": f"pedido_nuevo:{p['order_id']}"}
            )
        ).one()
    assert titulo == "Pedido nuevo en tu tienda"
    assert "asistente" not in cuerpo and ("Confírmalo" in cuerpo) is pide_confirmar
