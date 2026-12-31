"""HU-TDA-06, primera entrega: una sola función aplica el pago de un pedido (ADR-0235 §7), contra la BD real.

- Webhook, comprobante y revisión manual llegan al mismo sitio, para cualquier origen y sin agente activo.
- Un pago sobre un pedido cancelado queda en revisión, no emite `order.paid` y avisa una sola vez.
- `en_revision` siempre tiene salida: aceptar, devolver o «no llegó». `devuelto` es final.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from _api_helpers import api_headers
from sqlalchemy import text
from test_pack_commerce_eventos_de_pedido import _catalogo, _eventos, _negocio, _pedido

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


async def _con(tid: uuid.UUID, *, estado: str = "abierto", pago: str = "pendiente", origen: str = "agente", **k: Any) -> dict[str, Any]:
    p = await _pedido(tid, await _catalogo(tid), pago=pago, **k)
    await _sql(tid, "update pack_commerce_orders set status = :s, origin = :o where id = :i", s=estado, o=origen, i=p["order_id"])
    fila = await _fila(tid, p["order_id"])
    return {**p, "numero": fila.public_order_number}


async def _sql(tid: uuid.UUID, consulta: str, **datos: Any) -> Any:
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid), get_session() as session:
        r = await session.execute(text(consulta), datos)
        return r.all() if r.returns_rows else None


async def _fila(tid: uuid.UUID, order_id: uuid.UUID) -> Any:
    [f] = await _sql(tid, "select * from pack_commerce_orders where id = :i", i=order_id)
    return f


async def _avisos(tid: uuid.UUID, order_id: uuid.UUID) -> int:
    [f] = await _sql(
        tid,
        "select count(*) from notifications where event_key = 'commerce.pago_por_revisar' and data->>'order_id' = :i",
        i=str(order_id),
    )
    return f[0]


async def _llega(tid: uuid.UUID, numero: str, *, aprobado: bool = True, monto: float = 70_000, pago: str = "lnk") -> None:
    """El evento de la pasarela, como lo entrega el despachador (dentro del negocio)."""
    from pack_commerce.module import CRMModule

    from core.shared.tenant import tenant_scope

    m = CRMModule()
    async with tenant_scope(tid):
        await (m._on_payment_confirmed if aprobado else m._on_payment_rejected)(numero, "wompi", pago, monto)


async def _resolver(client: Any, h: dict[str, str], order_id: uuid.UUID, accion: str, **k: Any) -> Any:
    return await client.post(f"/api/v1/pack/commerce/orders/{order_id}/payment-status", headers=h, json={"accion": accion, **k})


# ------------------------------------------------------------------ lo que llega solo
@pytest.mark.parametrize("estado", ["abierto", "despachado", "entregado"])
async def test_pago_aprobado_paga_y_emite_una_vez(estado: str) -> None:
    tid = await _negocio()
    p = await _con(tid, estado=estado)
    await _llega(tid, p["numero"])
    await _llega(tid, p["numero"])
    f = await _fila(tid, p["order_id"])
    assert (f.payment_status, f.status) == ("pagado", estado)
    assert len(await _eventos(tid, "order.paid", p["order_id"])) == 1
    assert await _avisos(tid, p["order_id"]) == 0


@pytest.mark.parametrize("origen", ["agente", "mostrador"])
async def test_pago_de_un_pedido_cancelado_queda_en_revision_y_avisa_una_vez(origen: str) -> None:
    tid = await _negocio()
    p = await _con(tid, estado="cancelado", origen=origen)
    await _llega(tid, p["numero"])
    await _llega(tid, p["numero"])
    f = await _fila(tid, p["order_id"])
    assert (f.payment_status, f.status) == ("en_revision", "cancelado")
    assert await _eventos(tid, "order.paid", p["order_id"]) == []
    assert await _avisos(tid, p["order_id"]) == 1


async def test_pago_de_un_pedido_vencido_que_no_devolvio_stock_lo_reabre() -> None:
    tid = await _negocio()
    p = await _con(tid, estado="expirado")
    await _llega(tid, p["numero"])
    f = await _fila(tid, p["order_id"])
    assert (f.payment_status, f.status) == ("pagado", "abierto")


async def test_un_rechazo_no_tapa_un_pago_en_revision_ni_uno_pagado() -> None:
    tid = await _negocio()
    for pago, queda in (("pendiente", "rechazado"), ("en_revision", "en_revision"), ("pagado", "pagado"), ("devuelto", "devuelto")):
        p = await _con(tid, pago=pago)
        await _llega(tid, p["numero"], aprobado=False)
        assert (await _fila(tid, p["order_id"])).payment_status == queda


async def test_otro_monto_no_paga_y_avisa_una_vez_por_pago() -> None:
    tid = await _negocio()
    p = await _con(tid)
    for pago in ("lnk-1", "lnk-1", "lnk-2"):  # la reentrega del mismo pago no repite el aviso
        await _llega(tid, p["numero"], monto=1_000, pago=pago)
    assert (await _fila(tid, p["order_id"])).payment_status == "pendiente"  # el agente puede cobrar el total correcto
    assert await _avisos(tid, p["order_id"]) == 2


async def test_otro_monto_en_un_pedido_de_la_tienda_queda_en_revision() -> None:
    from pack_commerce.pagos_pedido import aplicar_pago

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    p = await _con(tid)
    # La base admite `origin = 'tienda'` desde la segunda entrega: aquí basta un pedido en memoria.
    order = SimpleNamespace(**{**(await _fila(tid, p["order_id"]))._mapping, "origin": "tienda"})
    for _ in range(2):
        async with tenant_scope(tid), get_session() as session:
            assert await aplicar_pago(session, order, "aprobado", monto=1_000, pago="lnk") == "en_revision"
    assert await _avisos(tid, p["order_id"]) == 1


async def test_otro_pago_de_un_pedido_ya_pagado_avisa() -> None:
    """Paga el link viejo (por el total anterior) y también el nuevo: el segundo no puede quedar sin rastro."""
    tid = await _negocio()
    p = await _con(tid)
    await _llega(tid, p["numero"], pago="nuevo")
    await _llega(tid, p["numero"], pago="nuevo")
    assert await _avisos(tid, p["order_id"]) == 0
    await _llega(tid, p["numero"], monto=50_000, pago="viejo")
    assert (await _fila(tid, p["order_id"])).payment_status == "pagado"
    assert await _avisos(tid, p["order_id"]) == 1


async def test_el_aviso_de_un_pedido_archivado_no_enlaza_al_pedido() -> None:
    tid = await _negocio()
    p = await _con(tid, estado="cancelado")
    await _sql(tid, "update pack_commerce_orders set deleted_at = now() where id = :i", i=p["order_id"])
    await _llega(tid, p["numero"])
    [n] = await _sql(tid, "select * from notifications where event_key = 'commerce.pago_por_revisar'")
    assert "archivado" in n.body and str(p["order_id"]) not in str(n._mapping.get("target"))


async def test_sin_agente_de_comercio_el_pago_se_aplica(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from core.agents import instalaciones_agente

    async def _ninguno(*_a: Any, **_k: Any) -> set[str]:
        return set()

    tid = await _negocio()
    p = await _con(tid)
    monkeypatch.setattr(instalaciones_agente, "packs_del_negocio", _ninguno)
    await _llega(tid, p["numero"])
    assert (await _fila(tid, p["order_id"])).payment_status == "pagado"


async def test_el_pago_de_un_negocio_no_toca_el_pedido_de_otro() -> None:
    a, b = await _negocio(), await _negocio()
    p, q = await _con(a), await _con(b)
    assert p["numero"] == q["numero"]  # el consecutivo es de cada negocio
    await _llega(a, p["numero"])
    assert (await _fila(b, q["order_id"])).payment_status == "pendiente"


async def test_pago_y_cancelacion_a_la_vez_dejan_un_estado_coherente() -> None:
    from pack_commerce.admin_api import OrderStatusUpdate, update_order_status

    from core.shared.tenant import tenant_scope

    tid = await _negocio()

    async def _cancelar(order_id: uuid.UUID) -> None:
        async with tenant_scope(tid):
            await update_order_status(order_id, OrderStatusUpdate(status="cancelado"), SimpleNamespace(tenant_id=tid, admin=None))

    for _ in range(6):
        p = await _con(tid)
        await asyncio.gather(_llega(tid, p["numero"]), _cancelar(p["order_id"]))
        f = await _fila(tid, p["order_id"])
        emitidos = len(await _eventos(tid, "order.paid", p["order_id"]))
        assert f.status == "cancelado"
        # Ganó el pago (se cobró y después se canceló) o ganó la cancelación (el pago espera a una persona).
        assert (f.payment_status, emitidos) in {("pagado", 1), ("en_revision", 0)}


# ------------------------------------------------------------------ lo que decide una persona
async def test_marcar_pagado_un_pedido_cerrado_da_409(app_client) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    for estado in ("cancelado", "expirado"):
        p = await _con(tid, estado=estado)
        r = await _resolver(app_client, h, p["order_id"], "marcar_pagado")
        assert r.status_code == 409 and r.json()["error"]["code"] == "order_closed"
        assert "reábrelo" in r.json()["error"]["message"]
        assert (await _fila(tid, p["order_id"])).payment_status == "pendiente"


async def test_aceptar_el_pago_reabre_y_emite(app_client) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    p = await _con(tid, estado="cancelado")
    await _llega(tid, p["numero"])
    r = await _resolver(app_client, h, p["order_id"], "aceptar_pago")
    assert r.status_code == 400 and r.json()["error"]["code"] == "missing_reason"
    r = await _resolver(app_client, h, p["order_id"], "aceptar_pago", nota="Sí lo vamos a entregar")
    assert r.status_code == 200 and r.json()["payment_status"] == "pagado", r.text
    f = await _fila(tid, p["order_id"])
    assert f.status == "abierto" and f.payment_status_changed_by is not None
    assert len(await _eventos(tid, "order.paid", p["order_id"])) == 1
    r = await _resolver(app_client, h, p["order_id"], "aceptar_pago", nota="otra vez")
    assert r.status_code == 409 and r.json()["error"]["code"] == "not_in_review"
    [n] = await _sql(tid, "select count(*) from audit_log where action = 'pedido.pago.aceptar_pago'")
    assert n[0] == 1


async def test_registrar_la_devolucion_es_final(app_client) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    p = await _con(tid, pago="en_revision")
    # Sin ese dato, cerrarlo avisaría además que hay que revisar el inventario.
    await _sql(tid, "update pack_commerce_order_items set stock_descontado = 0 where order_id = :i", i=p["order_id"])
    r = await _resolver(app_client, h, p["order_id"], "registrar_devolucion", nota="Devuelto en la pasarela")
    assert r.status_code == 200 and r.json()["payment_status"] == "devuelto"
    assert (await _fila(tid, p["order_id"])).status == "cancelado"
    for accion in ("aceptar_pago", "no_llego", "marcar_pagado", "registrar_devolucion"):
        r = await _resolver(app_client, h, p["order_id"], accion, nota="x")
        assert r.status_code == 409 and r.json()["error"]["code"] == "already_refunded"
    await _llega(tid, p["numero"])
    await _llega(tid, p["numero"])
    assert (await _fila(tid, p["order_id"])).payment_status == "devuelto"
    assert await _avisos(tid, p["order_id"]) == 1
    r = await app_client.post(f"/api/v1/pack/commerce/orders/{p['order_id']}/status", headers=h, json={"status": "abierto"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "already_refunded"
    r = await app_client.get("/api/v1/pack/commerce/orders", headers=h, params={"pago": "devuelto"})
    assert [o["id"] for o in r.json()] == [str(p["order_id"])]


async def test_devolucion_de_un_pagado_solo_si_se_cerro(app_client) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    p, q = await _con(tid, pago="pagado"), await _con(tid, pago="pagado", estado="cancelado")
    r = await _resolver(app_client, h, p["order_id"], "registrar_devolucion", nota="x")
    assert r.status_code == 409 and r.json()["error"]["code"] == "not_refundable"
    r = await _resolver(app_client, h, q["order_id"], "registrar_devolucion", nota="x")
    assert r.status_code == 200 and r.json()["payment_status"] == "devuelto"


async def test_marcar_pagado_un_pago_en_revision_pide_el_motivo(app_client) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    p = await _con(tid, pago="en_revision")
    r = await _resolver(app_client, h, p["order_id"], "marcar_pagado")
    assert r.status_code == 400 and r.json()["error"]["code"] == "missing_reason"
    assert (await _fila(tid, p["order_id"])).payment_status == "en_revision"


@pytest.mark.parametrize(("accion", "queda"), [("aceptar_pago", "pagado"), ("registrar_devolucion", "rechazado"), ("no_llego", "rechazado")])
async def test_decidir_el_pago_cierra_su_comprobante(app_client, accion: str, queda: str) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    p = await _con(tid, pago="en_revision")
    await _sql(
        tid,
        "insert into pack_commerce_payment_proofs (id, tenant_id, order_id, image_key, image_sha256, extracted, match, status, created_at) "
        "values (:p, :t, :o, 'x', repeat('a', 64), '{}', '{}', 'en_revision', now())",
        p=uuid.uuid4(), t=tid, o=p["order_id"],
    )
    r = await _resolver(app_client, h, p["order_id"], accion, nota="Revisado")
    assert r.status_code == 200 and [c["status"] for c in r.json()["items"]] == [queda], r.text


async def test_la_contraentrega_guarda_quien_la_cobro(app_client) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    p = await _con(tid)
    await _sql(tid, "update pack_commerce_orders set payment_method = 'efectivo_contraentrega' where id = :i", i=p["order_id"])
    r = await app_client.post(f"/api/v1/pack/commerce/orders/{p['order_id']}/status", headers=h, json={"status": "entregado"})
    f = await _fila(tid, p["order_id"])
    assert r.status_code == 204 and f.payment_status == "pagado" and f.payment_status_changed_by is not None


async def test_no_llego_deja_reintentar(app_client) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    p = await _con(tid, pago="en_revision")
    r = await _resolver(app_client, h, p["order_id"], "no_llego", nota="No aparece en la cuenta")
    assert r.status_code == 200 and r.json()["payment_status"] == "rechazado"
    await _llega(tid, p["numero"])
    assert (await _fila(tid, p["order_id"])).payment_status == "pagado"


async def test_otro_negocio_no_resuelve_el_pago(app_client) -> None:  # type: ignore[no-untyped-def]
    a, b = await _negocio(), await _negocio()
    p = await _con(a, pago="en_revision")
    r = await _resolver(app_client, await api_headers(app_client, b), p["order_id"], "aceptar_pago", nota="x")
    assert r.status_code == 404
    assert (await _fila(a, p["order_id"])).payment_status == "en_revision"


# ------------------------------------------------------------------ el agente
@pytest.mark.parametrize(("pago", "error"), [("en_revision", "pago_en_revision"), ("devuelto", "pago_devuelto")])
async def test_el_agente_no_cobra_otra_vez(pago: str, error: str) -> None:
    from pack_commerce.skills import OrderSkill

    from core.mcp.types import ToolContext
    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    p = await _con(tid, pago=pago)
    ctx = ToolContext(
        conversation_id=p["conversation_id"], customer_id=p["customer_id"], channel="whatsapp", idempotency_key=uuid.uuid4().hex,
    )
    s, oid = OrderSkill(), {"order_id": str(p["order_id"])}
    async with tenant_scope(tid):
        assert (await s.confirmar_pago_pedido(oid, ctx))["error"] == error
        assert (await s.verificar_pago_pedido(oid, ctx))["error"] == error
        r = await s.agregar_item_pedido({**oid, "items": [{"variant_id": str(uuid.uuid4()), "quantity": 1}]}, ctx)
        assert r["error"] == error
