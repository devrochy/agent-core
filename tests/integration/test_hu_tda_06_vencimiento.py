"""HU-TDA-06, segunda entrega: un pedido de la tienda vence y devuelve su stock (ADR-0235 §7 y §8), contra la BD real.

- El stock vuelve exactamente una vez, aunque dos corridas o una cancelación lleguen a la vez.
- Un pago en línea se pregunta antes de vencer. Sin respuesta clara no se vence.
- Lo que decide una persona no lo deshace el cron.
- Guardar un producto no pisa las unidades que se movieron mientras se editaba.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from _api_helpers import api_headers
from sqlalchemy import text
from test_hu_tda_06_pagos import (  # noqa: F401
    _avisos,
    _fila,
    _llega,
    _packs_registrados,
    _resolver,
    _sql,
)
from test_pack_commerce_eventos_de_pedido import _catalogo, _eventos, _negocio, _pedido

pytestmark = [
    pytest.mark.aislamiento,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

LINEA, ENTREGA = "pago_en_linea", "efectivo_contraentrega"


async def _de_tienda(
    tid: uuid.UUID, *, metodo: str = LINEA, hace: timedelta = timedelta(minutes=5), stock: int = 10,
    descontado: int | None = 2, variante: uuid.UUID | None = None, **campos: Any,
) -> dict[str, Any]:
    """Pedido de tienda de 2 unidades ya descontadas, vencido `hace` un rato. `stock` es lo que queda en el inventario."""
    variante = variante or await _catalogo(tid, stock=stock)
    p = await _pedido(tid, variante, metodo=metodo)
    valores = {"origin": "tienda", "expires_at": datetime.now(UTC) - hace, **campos}
    await _sql(
        tid, f"update pack_commerce_orders set {', '.join(f'{c} = :{c}' for c in valores)} where id = :i",
        i=p["order_id"], **valores,
    )
    await _sql(
        tid, "update pack_commerce_order_items set stock_descontado = :d where order_id = :i", d=descontado, i=p["order_id"]
    )
    return {**p, "variante": variante, "numero": (await _fila(tid, p["order_id"])).public_order_number}


async def _stock(tid: uuid.UUID, variante: uuid.UUID) -> int:
    [f] = await _sql(tid, "select stock_quantity from pack_commerce_inventory where variant_id = :v", v=variante)
    return f[0]


async def _renglon(tid: uuid.UUID, order_id: uuid.UUID) -> tuple[Any, Any]:
    [f] = await _sql(
        tid, "select stock_descontado, stock_repuesto from pack_commerce_order_items where order_id = :i", i=order_id
    )
    return tuple(f)


@pytest.fixture()
def pasarela(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Responde lo mismo por cada referencia y anota lo que le preguntaron. `antes` corre mientras se consulta."""
    from pack_commerce import vencimiento

    from core.payments import ResultadoDePago

    p = SimpleNamespace(dice=ResultadoDePago("sin_pago"), por_referencia={}, preguntas=[], antes=None)

    async def _comprobar(referencias: list[str]) -> dict[str, ResultadoDePago]:
        p.preguntas.append(referencias)
        if p.antes is not None:
            await p.antes()
        if isinstance(p.dice, Exception):
            raise p.dice
        return {r: p.por_referencia.get(r, p.dice) for r in referencias}

    monkeypatch.setattr(vencimiento, "comprobar", _comprobar)
    return p


async def _vencer(monkeypatch: pytest.MonkeyPatch, *tids: uuid.UUID) -> dict[str, int]:
    from pack_commerce import vencimiento

    async def _solo() -> list[uuid.UUID]:
        return list(tids)

    monkeypatch.setattr(vencimiento, "_negocios", _solo)
    return await vencimiento.vencer_pedidos()


# ------------------------------------------------------------------ vencer
async def test_contraentrega_sin_confirmar_vence_sin_preguntar_y_devuelve_el_stock(pasarela, monkeypatch) -> None:
    tid = await _negocio()
    p = await _de_tienda(tid, metodo=ENTREGA)
    assert await _vencer(monkeypatch, tid) == {"vencido": 1}
    assert await _vencer(monkeypatch, tid) == {}
    f = await _fila(tid, p["order_id"])
    assert (f.status, f.payment_status) == ("expirado", "pendiente")
    assert await _stock(tid, p["variante"]) == 12
    assert await _renglon(tid, p["order_id"]) == (0, 2)
    assert pasarela.preguntas == []


@pytest.mark.parametrize(
    "campos",
    [
        {"origin": "agente"},
        {"origin": "mostrador"},
        {"confirmed_at": datetime(2026, 1, 1, tzinfo=UTC)},
        {"expires_at": datetime(2100, 1, 1, tzinfo=UTC)},
        {"payment_status": "pagado"},
        {"status": "despachado"},
        # Una persona lo está mirando: no es falta de respuesta de la pasarela.
        {"payment_status": "en_revision"},
    ],
)
async def test_lo_que_no_vence(campos: dict[str, Any], pasarela, monkeypatch) -> None:
    tid = await _negocio()
    p = await _de_tienda(tid, **campos)
    antes = await _fila(tid, p["order_id"])
    assert await _vencer(monkeypatch, tid) == {}
    assert (await _fila(tid, p["order_id"])).status == antes.status
    assert await _stock(tid, p["variante"]) == 10
    assert pasarela.preguntas == []


async def test_dos_corridas_a_la_vez_devuelven_el_stock_una_sola_vez(pasarela, monkeypatch) -> None:
    tid = await _negocio()
    variante = await _catalogo(tid, stock=0)
    pedidos = [await _de_tienda(tid, variante=variante, metodo=ENTREGA if n % 2 else LINEA) for n in range(6)]
    resultados = await asyncio.gather(*(_vencer(monkeypatch, tid) for _ in range(3)))
    assert sum(r.get("vencido", 0) for r in resultados) == 6 and not any(r.get("fallos") for r in resultados)
    assert await _stock(tid, variante) == 12
    assert {(await _fila(tid, p["order_id"])).status for p in pedidos} == {"expirado"}


async def test_un_negocio_no_vence_ni_frena_a_otro(pasarela, monkeypatch) -> None:
    from pack_commerce import vencimiento

    a, b = await _negocio(), await _negocio()
    pa, pb = await _de_tienda(a, metodo=ENTREGA), await _de_tienda(b, metodo=ENTREGA)
    assert await _vencer(monkeypatch, a) == {"vencido": 1}
    assert (await _fila(b, pb["order_id"])).status == "abierto"

    original = vencimiento._candidatos

    async def _falla(tenant_id: uuid.UUID, ahora: datetime) -> Any:
        if tenant_id == a:
            raise RuntimeError("negocio roto")
        return await original(tenant_id, ahora)

    monkeypatch.setattr(vencimiento, "_candidatos", _falla)
    assert await _vencer(monkeypatch, a, b) == {"negocios_fallidos": 1, "vencido": 1}
    assert (await _fila(a, pa["order_id"])).status == "expirado"


async def test_la_lista_de_negocios_y_la_edad_salen_sin_negocio_activo(pasarela) -> None:
    """`app_runtime` con la RLS forzada: sin la función, las dos dirían siempre que no hay nada vencido."""
    from pack_commerce import vencimiento

    from core.db.session import get_session

    con, sin = await _negocio(), await _negocio()
    p = await _de_tienda(con, hace=timedelta(hours=3))
    await _de_tienda(sin, expires_at=datetime(2100, 1, 1, tzinfo=UTC))
    negocios = await vencimiento._negocios()
    assert con in negocios and sin not in negocios
    assert await vencimiento.atraso_s() >= 3 * 3600 - 5
    async with get_session() as session:
        fila = (await session.execute(text("select * from pack_commerce_reservas_vencidas() limit 1"))).one()
        assert set(fila._fields) == {"tenant_id", "vencida_desde", "retenida_desde"}
        assert (await session.execute(text("select count(*) from pack_commerce_orders"))).scalar() == 0
    await _sql(con, "update pack_commerce_orders set expires_at = null, created_at = now() - interval '2 days' where id = :i", i=p["order_id"])
    assert con in await vencimiento._negocios()  # sin plazo no se esconde


async def test_la_bandera_apagada_no_vence(monkeypatch) -> None:
    from pack_commerce import jobs, vencimiento

    from core.config import get_settings

    corridas: list[int] = []

    async def _corre() -> dict[str, int]:
        corridas.append(1)
        return {}

    monkeypatch.setattr(vencimiento, "vencer_pedidos", _corre)
    tarea = getattr(jobs.vencer_pedidos_de_tienda, "__wrapped__", jobs.vencer_pedidos_de_tienda)
    for encendida, esperadas in ((False, 0), (True, 1)):
        monkeypatch.setattr(get_settings(), "tienda_vencimiento_enabled", encendida)
        await tarea()
        assert len(corridas) == esperadas


# ------------------------------------------------------------------ lo que dice la pasarela
async def test_pago_en_linea_sin_pago_vence_tras_preguntar_por_todas_las_versiones(pasarela, monkeypatch) -> None:
    tid = await _negocio()
    p = await _de_tienda(tid, payment_link_version=2)
    assert await _vencer(monkeypatch, tid) == {"vencido": 1}
    assert pasarela.preguntas == [[p["numero"], f"{p['numero']}-r1", f"{p['numero']}-r2"]]
    assert await _stock(tid, p["variante"]) == 12


async def test_un_pago_encontrado_al_vencer_se_aplica_y_no_devuelve_stock(pasarela, monkeypatch) -> None:
    from core.payments import ResultadoDePago

    tid = await _negocio()
    p = await _de_tienda(tid, payment_link_version=1)
    pasarela.por_referencia[p["numero"]] = ResultadoDePago("aprobado", 70_000, "lnk-1")  # pagó el link anterior
    assert await _vencer(monkeypatch, tid) == {"pagado": 1}
    f = await _fila(tid, p["order_id"])
    assert (f.status, f.payment_status, f.pago_aplicado, f.expires_at) == ("abierto", "pagado", "lnk-1", None)
    await _llega(tid, p["numero"], pago="lnk-1")  # el evento que venía atrasado
    assert len(await _eventos(tid, "order.paid", p["order_id"])) == 1
    assert await _avisos(tid, p["order_id"]) == 0
    assert await _stock(tid, p["variante"]) == 10


@pytest.mark.parametrize("estado", ["en_proceso", "desconocido", "falla"])
async def test_sin_respuesta_clara_espera_un_dia_y_despues_pide_revision(estado: str, pasarela, monkeypatch) -> None:
    from core.payments import ResultadoDePago

    tid = await _negocio()
    pasarela.dice = RuntimeError("caída") if estado == "falla" else ResultadoDePago(estado)  # type: ignore[arg-type]
    reciente, viejo = await _de_tienda(tid), await _de_tienda(tid, hace=timedelta(hours=25))
    assert await _vencer(monkeypatch, tid) == {"esperando": 1, "a_revision": 1}
    assert (await _fila(tid, reciente["order_id"])).payment_status == "pendiente"
    f = await _fila(tid, viejo["order_id"])
    assert (f.status, f.payment_status, f.pago_consulta) == ("abierto", "en_revision", "sin_respuesta")
    assert await _stock(tid, viejo["variante"]) == 10
    await _vencer(monkeypatch, tid)
    assert await _avisos(tid, viejo["order_id"]) == 1

    pasarela.dice = ResultadoDePago("sin_pago")  # la pasarela volvió: se resuelven solos
    assert await _vencer(monkeypatch, tid) == {"vencido": 2}
    assert (await _fila(tid, viejo["order_id"])).payment_status == "rechazado"
    assert await _stock(tid, viejo["variante"]) == 12


async def test_lo_que_esta_en_revision_se_pregunta_aparte_y_se_sigue_midiendo(pasarela, monkeypatch) -> None:
    from pack_commerce import vencimiento

    from core.payments import ResultadoDePago

    tid = await _negocio()
    pasarela.dice = ResultadoDePago("desconocido")
    en_revision = {"payment_status": "en_revision", "pago_consulta": "sin_respuesta"}
    nuevo, viejo = await _de_tienda(tid), await _de_tienda(tid, hace=timedelta(days=5), **en_revision)
    abandonado = await _de_tienda(tid, hace=timedelta(days=9), **en_revision)
    assert await _vencer(monkeypatch, tid) == {"esperando": 3}
    assert pasarela.preguntas == [[nuevo["numero"]], [abandonado["numero"], viejo["numero"]]]
    assert await vencimiento.retenida_s() >= 9 * 86400 - 5  # su stock sigue apartado, y se ve


async def test_una_cuenta_caida_avisa_una_vez_por_negocio(pasarela, monkeypatch) -> None:
    from core.payments import ResultadoDePago

    tid = await _negocio()
    pasarela.dice = ResultadoDePago("desconocido")
    for _ in range(3):
        await _de_tienda(tid, hace=timedelta(hours=25))
    assert await _vencer(monkeypatch, tid) == {"a_revision": 3}
    [f] = await _sql(tid, "select count(*) from notifications where event_key = 'commerce.pago_por_revisar'")
    assert f[0] == 1


async def test_un_pago_por_otro_monto_no_vence_y_queda_para_una_persona(pasarela, monkeypatch) -> None:
    from core.payments import ResultadoDePago

    tid = await _negocio()
    p = await _de_tienda(tid)
    pasarela.dice = ResultadoDePago("monto_distinto", 5_000, "lnk-9")
    assert await _vencer(monkeypatch, tid) == {"a_revision": 1}
    assert await _vencer(monkeypatch, tid) == {}
    f = await _fila(tid, p["order_id"])
    assert (f.status, f.payment_status, f.pago_consulta) == ("abierto", "en_revision", None)
    assert await _stock(tid, p["variante"]) == 10


async def test_lo_que_cambia_mientras_se_pregunta_manda(pasarela, monkeypatch) -> None:
    """La pasarela dijo «sin pago», pero el pago (o la confirmación) entró antes de bloquear el pedido."""
    tid = await _negocio()
    p = await _de_tienda(tid)

    async def _paga() -> None:
        await _llega(tid, p["numero"], pago="lnk")

    pasarela.antes = _paga
    assert await _vencer(monkeypatch, tid) == {"sin_cambio": 1}
    f = await _fila(tid, p["order_id"])
    assert (f.status, f.payment_status) == ("abierto", "pagado")
    assert await _stock(tid, p["variante"]) == 10


async def test_vencer_cancelar_y_pagar_a_la_vez_mueven_el_stock_una_sola_vez(app_client, pasarela, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    for _ in range(4):
        p = await _de_tienda(tid)
        await asyncio.gather(
            _vencer(monkeypatch, tid), _estado(app_client, h, p["order_id"], "cancelado"), _llega(tid, p["numero"])
        )
        f = await _fila(tid, p["order_id"])
        cerrado = f.status in ("cancelado", "expirado")
        assert await _stock(tid, p["variante"]) == (12 if cerrado else 10), (f.status, f.payment_status)
        assert await _renglon(tid, p["order_id"]) == ((0, 2) if cerrado else (2, None))
        assert f.payment_status in ("pagado", "en_revision")  # el pago nunca se pierde


# ------------------------------------------------------------------ lo que decide una persona
async def test_no_llego_decidido_mientras_se_consulta_no_se_deshace(pasarela, monkeypatch) -> None:
    from core.payments import ResultadoDePago

    tid = await _negocio()
    p = await _de_tienda(tid, hace=timedelta(hours=30), payment_status="en_revision", pago_consulta="sin_respuesta")
    pasarela.dice = ResultadoDePago("desconocido")

    async def _decide() -> None:
        await _sql(
            tid, "update pack_commerce_orders set payment_status = 'rechazado', pago_consulta = 'no_llego' where id = :i",
            i=p["order_id"],
        )

    pasarela.antes = _decide
    assert await _vencer(monkeypatch, tid) == {"vencido": 1}
    assert await _stock(tid, p["variante"]) == 12


async def test_no_llego_vence_sin_volver_a_preguntar(app_client, pasarela, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    p = await _de_tienda(tid, payment_status="en_revision", pago_consulta="sin_respuesta")
    assert (await _resolver(app_client, h, p["order_id"], "no_llego", nota="Revisé la cuenta")).status_code == 200
    await _llega(tid, p["numero"], aprobado=False)  # un rechazo automático tardío no reabre la pregunta
    pasarela.preguntas.clear()
    assert await _vencer(monkeypatch, tid) == {"vencido": 1}
    assert pasarela.preguntas == []


@pytest.mark.parametrize("estado", ["aprobado", "monto_distinto"])
async def test_no_llego_responde_409_si_la_pasarela_tiene_el_pago(estado: str, app_client, pasarela) -> None:  # type: ignore[no-untyped-def]
    from core.payments import ResultadoDePago

    tid = await _negocio()
    h = await api_headers(app_client, tid)
    p = await _de_tienda(tid, payment_status="en_revision")
    pasarela.dice = ResultadoDePago(estado, 70_000, "lnk")  # type: ignore[arg-type]
    r = await _resolver(app_client, h, p["order_id"], "no_llego", nota="No lo veo")
    assert r.status_code == 409 and r.json()["error"]["code"] == "payment_found"
    assert (await _fila(tid, p["order_id"])).payment_status == "en_revision"


async def _estado(client: Any, h: dict[str, str], order_id: uuid.UUID, estado: str) -> Any:
    return await client.post(f"/api/v1/pack/commerce/orders/{order_id}/status", headers=h, json={"status": estado})


async def test_cancelar_reabrir_y_cancelar_devuelve_bien_las_dos_veces(app_client) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    p = await _de_tienda(tid, payment_status="rechazado", pago_consulta="no_llego")
    for estado, stock, renglon in (
        ("cancelado", 12, (0, 2)), ("cancelado", 12, (0, 2)), ("abierto", 10, (2, None)), ("cancelado", 12, (0, 2)),
    ):
        assert (await _estado(app_client, h, p["order_id"], estado)).status_code == 204
        assert (await _stock(tid, p["variante"]), await _renglon(tid, p["order_id"])) == (stock, renglon)
        if estado == "abierto":
            f = await _fila(tid, p["order_id"])
            assert timedelta(minutes=74) < f.expires_at - datetime.now(UTC) <= timedelta(minutes=75)
            assert (f.payment_status, f.pago_consulta) == ("pendiente", None)  # el próximo pago sí se pregunta


async def test_reabrir_es_todo_o_nada(app_client) -> None:  # type: ignore[no-untyped-def]
    """Dos renglones y stock para uno: no se toma ninguno."""
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    p = await _de_tienda(tid)
    otra = await _catalogo(tid, stock=0)
    await _sql(
        tid,
        "insert into pack_commerce_order_items (id, tenant_id, order_id, variant_id, quantity, unit_price, stock_descontado) "
        "values (gen_random_uuid(), :t, :o, :v, 3, 1, 3)", t=tid, o=p["order_id"], v=otra,
    )
    assert (await _estado(app_client, h, p["order_id"], "cancelado")).status_code == 204
    await _sql(tid, "update pack_commerce_inventory set stock_quantity = 1 where variant_id = :v", v=otra)
    r = await _estado(app_client, h, p["order_id"], "abierto")
    assert r.status_code == 409 and r.json()["error"]["code"] == "out_of_stock"
    assert (await _stock(tid, p["variante"]), await _stock(tid, otra)) == (12, 1)
    assert (await _fila(tid, p["order_id"])).status == "cancelado"
    # Un pago que llega después tampoco lo abre: lo mira una persona.
    await _sql(tid, "update pack_commerce_orders set status = 'expirado' where id = :i", i=p["order_id"])
    await _llega(tid, p["numero"])
    f = await _fila(tid, p["order_id"])
    assert (f.status, f.payment_status) == ("expirado", "en_revision")
    assert (await _stock(tid, p["variante"]), await _stock(tid, otra)) == (12, 1)


async def test_un_pago_tardio_reabre_el_vencido_y_vuelve_a_tomar_el_stock(pasarela, monkeypatch) -> None:
    tid = await _negocio()
    p = await _de_tienda(tid)
    await _vencer(monkeypatch, tid)
    await _llega(tid, p["numero"])
    f = await _fila(tid, p["order_id"])
    assert (f.status, f.payment_status, f.expires_at) == ("abierto", "pagado", None)
    assert await _stock(tid, p["variante"]) == 10


@pytest.mark.parametrize(
    ("de", "a", "campos", "codigo"),
    [
        ("abierto", "despachado", {}, "not_confirmed"),
        ("abierto", "entregado", {}, "not_confirmed"),
        ("abierto", "expirado", {}, "invalid_transition"),
        ("entregado", "abierto", {}, "invalid_transition"),
        ("cancelado", "expirado", {}, "invalid_transition"),
        ("abierto", "despachado", {"payment_status": "pagado"}, None),
        ("abierto", "despachado", {"confirmed_at": datetime(2026, 1, 1, tzinfo=UTC)}, None),
    ],
)
async def test_saltos_de_un_pedido_de_tienda(de: str, a: str, campos: dict[str, Any], codigo: str | None, app_client) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    p = await _de_tienda(tid, status=de, **campos)
    r = await _estado(app_client, h, p["order_id"], a)
    if codigo is None:
        assert r.status_code == 204
    else:
        assert r.status_code == 409 and r.json()["error"]["code"] == codigo
    assert (await _fila(tid, p["order_id"])).status == (de if codigo else a)


async def test_los_demas_origenes_conservan_sus_saltos_y_ya_mueven_stock(app_client) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    p = await _de_tienda(tid, origin="agente")
    # Desde HU-MOS-03: cerrar repone y salir de cerrado vuelve a tomar.
    for estado, queda in (("cancelado", 12), ("abierto", 10), ("expirado", 12), ("entregado", 10)):
        assert (await _estado(app_client, h, p["order_id"], estado)).status_code == 204
        assert await _stock(tid, p["variante"]) == queda
    assert await _renglon(tid, p["order_id"]) == (2, None)


async def test_cancelar_uno_pagado_y_un_renglon_sin_dato_avisan(app_client) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    p = await _de_tienda(tid, payment_status="pagado", descontado=None)
    assert (await _estado(app_client, h, p["order_id"], "cancelado")).status_code == 204
    assert (await _fila(tid, p["order_id"])).payment_status == "pagado"
    assert await _avisos(tid, p["order_id"]) == 2
    assert await _stock(tid, p["variante"]) == 10


async def test_dos_capturas_no_son_otro_pago_pero_otro_link_si() -> None:
    from pack_commerce.pagos_pedido import aplicar_pago
    from pack_commerce.vivos import pedido_vivo

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    p = await _de_tienda(tid)
    for pago, avisos in (("comprobante:a", 0), ("comprobante:b", 0), ("lnk-2", 1), ("lnk-2", 1)):
        async with tenant_scope(tid), get_session() as session:
            order = await pedido_vivo(session, p["order_id"], tid, bloquear=True)
            await aplicar_pago(session, order, "aprobado", monto=70_000, pago=pago)
        assert await _avisos(tid, p["order_id"]) == avisos


# ------------------------------------------------------------------ guardar un producto
async def test_guardar_producto_no_pisa_lo_que_se_movio(app_client) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    v = await _catalogo(tid, stock=10)
    [f] = await _sql(tid, "select product_id from pack_commerce_product_variants where id = :v", v=v)

    async def _guardar(nombre: str, **k: int) -> Any:
        cuerpo = {"product_id": str(f[0]), "name": nombre, "price": 40_000, **k}
        return await app_client.post("/api/v1/pack/commerce/products", headers=h, json=cuerpo)

    async def _nombre() -> str:
        [n] = await _sql(tid, "select name from pack_commerce_products where id = :i", i=f[0])
        return n[0]

    await _sql(tid, "update pack_commerce_inventory set stock_quantity = 7 where variant_id = :v", v=v)  # se vendieron 3
    assert (await _guardar("Solo el nombre", stock=10, stock_visto=10)).status_code == 204
    assert (await _stock(tid, v), await _nombre()) == (7, "Solo el nombre")

    r = await _guardar("Con stock viejo", stock=20, stock_visto=10)
    assert r.status_code == 409 and r.json()["error"]["code"] == "stock_changed"
    assert r.json()["error"]["details"] == {"stock": 7}
    assert (await _stock(tid, v), await _nombre()) == (7, "Solo el nombre")  # todo o nada

    assert (await _guardar("Bien", stock=20, stock_visto=7)).status_code == 204
    assert await _stock(tid, v) == 20
    assert (await _guardar("APK anterior", stock=5)).status_code == 204
    assert await _stock(tid, v) == 5
    await _sql(tid, "delete from pack_commerce_inventory where variant_id = :v", v=v)
    assert (await _guardar("Sin fila", stock=4, stock_visto=0)).status_code == 204
    assert await _stock(tid, v) == 4
