"""HU-TDA-12 · ADR-0235 · en la tienda el asistente arma el carrito y no toma pedidos. Loop y base reales, sin LLM."""

from __future__ import annotations

import os
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from test_hu_tda_02_catalogo_publico import _negocio, _producto, _sql
from test_procedimientos_de_comercio import (  # noqa: F401
    PEDIDO,
    _filas,
    _Guion,
    _tarea,
    journeys,
    negocio,
)

pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.aislamiento,
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

CHAT = "/api/v1/public/web-chat"
LANDING = "https://landing.example"
CERRADAS = {"generar_cotizacion", "aplicar_promocion", "confirmar_cotizacion", "crear_pedido", "agregar_item_pedido"}


@pytest.fixture(autouse=True)
def _entorno(monkeypatch) -> None:
    from core.config import get_settings

    for campo, valor in {
        "tienda_enabled": True, "tienda_turnstile_site_key": "site-key", "tienda_turnstile_secret": "secreto",
        "tienda_vencimiento_enabled": True, "landing_base_url": LANDING,
    }.items():
        monkeypatch.setattr(get_settings(), campo, valor)


@pytest.fixture(scope="module")
async def tienda(negocio) -> Any:  # noqa: F811
    """El negocio de los procedimientos de comercio, con su tienda publicada y el asistente encendido."""
    from pack_commerce.tienda import servicio
    from pack_commerce.tienda.configuracion import ConfigTienda

    from core.config import get_settings
    from core.shared.tenant import tenant_scope

    tid, pagos = negocio
    config = ConfigTienda.model_validate({
        "marca": {"nombre": f"carrito-{uuid.uuid4().hex[:8]}"}, "bloques": [{"tipo": "portada", "titulo": "Hola"}],
        "politicas": {"datos_personales": "Usamos tus datos solo para tu pedido."}, "asistente": {"activo": True},
    })
    antes, get_settings().tienda_enabled = get_settings().tienda_enabled, True
    async with tenant_scope(tid):
        e = await servicio.guardar_borrador(tid, config, lock_version=0, autor=None)
        await servicio.publicar(tid, e.borrador.id, lock_version=e.tienda.lock_version, autor=None)
    get_settings().tienda_enabled = antes
    return SimpleNamespace(tid=tid, pagos=pagos)


async def _visitante(t: Any, *, en_tienda: bool = True) -> Any:
    cliente, conversacion = await journeys.nuevo_cliente(t.tid, "")
    externo = f"web:{'tienda:' if en_tienda else ''}{uuid.uuid4().hex}"
    await _sql(t.tid, "update customers set channel = 'web', external_id = :e where id = :c", e=externo, c=cliente)
    await _sql(t.tid, "update conversations set channel = 'web', state = '{}' where id = :c", c=conversacion)
    return journeys.Contexto(t.tid, cliente, conversacion, t.pagos)


async def _turno(ctx: Any, monkeypatch: Any, mensaje: str, pasos: list[Any]) -> tuple[Any, _Guion, str]:
    """El turno, el modelo guionado y todo lo que leyó, con los parámetros de sus herramientas."""
    sistema: list[str] = []

    class _Lector(_Guion):
        async def generate(self, **kwargs: Any) -> Any:
            sistema.append(f"{kwargs} {[t.parameters for t in kwargs.get('tools') or []]}")
            return await super().generate(**kwargs)

    guion = _Lector(pasos)
    monkeypatch.setattr("core.orchestrator.loop.resolve_provider", lambda *a, **k: guion)
    return await journeys._turno(ctx, mensaje), guion, sistema[0] if sistema else ""


async def _tarjetas(ctx: Any) -> list[Any]:
    return await _filas(
        ctx,
        "select interactive, content from messages where tenant_id = :t and conversation_id = :c "
        "and interactive->>'type' = 'accion_de_pagina'",
        c=ctx.conversation_id,
    )


# ------------------------------------------------------------------ qué se ofrece
async def test_en_la_tienda_propone_y_no_toma_pedidos(tienda, monkeypatch) -> None:
    ctx = await _visitante(tienda)
    _, guion, sistema = await _turno(ctx, monkeypatch, "Quiero dos hamburguesas", [
        ("proponer_carrito", {"items": [{"variant_id": "HAM-1", "quantity": 2}]}),
        ("crear_pedido", {"payment_method": "transferencia", "delivery_method": "recoger_en_tienda"}),
        "Revisa la tarjeta.",
    ])
    ofrecidas = set(guion.tools[0])
    assert "proponer_carrito" in ofrecidas and "consultar_inventario" in ofrecidas
    assert not ofrecidas & CERRADAS and PEDIDO not in sistema
    assert "Ir a pagar" in sistema and "El flujo completo para cerrar un pedido" not in sistema
    assert '"enviado"' in guion.resultados[0] and "no está disponible en esta página" in guion.resultados[1]
    [tarjeta] = await _tarjetas(ctx)
    [variante] = await _filas(ctx, "select id from pack_commerce_product_variants where tenant_id = :t and sku = 'HAM-1'")
    assert tarjeta.interactive["datos"] == {
        "version": 1, "renglones": [{"variante_id": str(variante.id), "cantidad": 2}],
    }
    assert "2 x Hamburguesa: $50,000" in tarjeta.content and "Total: $50,000" in tarjeta.content
    assert not await _filas(ctx, "select 1 from pack_commerce_orders where tenant_id = :t and customer_id = :c", c=ctx.customer_id)


async def test_fuera_de_la_tienda_nada_cambia(tienda, monkeypatch) -> None:
    """El mismo agente y la misma versión, en el chat de siempre: las dos compilaciones no se mezclan."""
    dentro, fuera = await _visitante(tienda), await _visitante(tienda, en_tienda=False)
    await _turno(dentro, monkeypatch, "Hola", ["Hola."])
    _, guion, sistema = await _turno(fuera, monkeypatch, "Quiero dos hamburguesas", [
        ("proponer_carrito", {"items": [{"variant_id": "HAM-1", "quantity": 2}]}), "Dime.",
    ])
    assert "proponer_carrito" not in guion.tools[0]
    assert "El flujo completo para cerrar un pedido" in sistema and PEDIDO in sistema
    assert not await _tarjetas(fuera)
    _, guion, sistema = await _turno(dentro, monkeypatch, "Hola", ["Hola."])
    assert "Ir a pagar" in sistema and "proponer_carrito" in guion.tools[0]


async def test_sin_carrito_el_chat_atiende_como_siempre(tienda, monkeypatch) -> None:
    from core.config import get_settings

    monkeypatch.setattr(get_settings(), "tienda_turnstile_secret", "")  # la tienda queda en solo vitrina
    _, guion, sistema = await _turno(await _visitante(tienda), monkeypatch, "Hola", ["Hola."])
    assert "proponer_carrito" not in guion.tools[0] and "El flujo completo para cerrar un pedido" in sistema


async def test_si_no_se_puede_comprobar_no_se_toman_pedidos(tienda, monkeypatch) -> None:
    from pack_commerce.tienda import checkout

    async def _falla(*_a: Any, estricto: bool = False, **_k: Any) -> None:
        # Sin `estricto`, no saber quién atiende por WhatsApp sale como «no se puede comprar» y reabriría los pedidos.
        if estricto:
            raise RuntimeError("sin base")

    monkeypatch.setattr(checkout, "compra", _falla)
    _, guion, _ = await _turno(await _visitante(tienda), monkeypatch, "Hola", ["Hola."])
    assert not set(guion.tools[0]) & CERRADAS


# ------------------------------------------------------------------ lo que ya estaba abierto
async def _con_tarea(t: Any, monkeypatch: Any) -> Any:
    """Una compra a medias en la tienda, de cuando el chat todavía tomaba pedidos."""
    from pack_commerce.tienda import superficie

    ctx = await _visitante(t)

    async def _sin_reglas() -> None:
        return None

    with monkeypatch.context() as m:
        m.setattr(superficie, "reglas", _sin_reglas)
        await _turno(ctx, m, "Quiero dos hamburguesas", [
            ("iniciar_procedimiento", {"procedure_id": PEDIDO}),
            ("generar_cotizacion", {"items": [{"variant_id": "HAM-1", "quantity": 2}]}),
            "¿Cómo lo recibes?",
        ])
    assert (await _tarea(ctx)).status == "active"
    return ctx


async def test_la_compra_a_medias_se_cancela_y_su_cotizacion_no_se_muestra(tienda, monkeypatch) -> None:
    ctx = await _con_tarea(tienda, monkeypatch)
    _, guion, sistema = await _turno(ctx, monkeypatch, "Sí, confirmo", [("confirmar_cotizacion", {}), "Usa el carrito."])
    tarea = await _tarea(ctx)
    assert tarea.status == "cancelled" and not tarea.pending_confirmation
    assert "no está disponible en esta página" in guion.resultados[0]
    [cotizacion] = await _filas(ctx, "select id from pack_commerce_quotes where tenant_id = :t and customer_id = :c", c=ctx.customer_id)
    assert str(cotizacion.id) not in sistema


async def test_con_el_pedido_creado_la_tarea_sigue_hasta_pagarse(tienda, monkeypatch) -> None:
    ctx = await _con_tarea(tienda, monkeypatch)
    await _sql(
        tienda.tid,
        "update conversation_tasks set slots = jsonb_set(slots, '{order_id}', (slots->'quote_id') || "
        "jsonb_build_object('value', cast(:o as text))) where conversation_id = :c",
        o=str(uuid.uuid4()), c=ctx.conversation_id,
    )
    await _turno(ctx, monkeypatch, "¿Cómo pago?", ["Te ayudo."])
    assert (await _tarea(ctx)).status == "active"


# ------------------------------------------------------------------ la herramienta
async def _proponer(t: Any, ctx: Any, items: Any, clave: str | None = None) -> dict[str, Any]:
    from pack_commerce.skills import OrderSkill

    from core.mcp.types import ToolContext
    from core.shared.tenant import tenant_scope

    contexto = ToolContext(ctx.conversation_id, ctx.customer_id, clave or uuid.uuid4().hex, "web")
    async with tenant_scope(t.tid):
        return await OrderSkill().proponer_carrito({"items": items}, contexto)


async def test_la_misma_llamada_no_manda_dos_tarjetas_y_los_repetidos_se_suman(tienda) -> None:
    ctx = await _visitante(tienda)
    items = [{"variant_id": "HAM-1", "quantity": 1}, {"variant_id": "HAM-1", "quantity": 2}]
    assert (await _proponer(tienda, ctx, items, "k"))["status"] == "enviado"
    assert (await _proponer(tienda, ctx, items, "k"))["status"] == "ya_enviado"
    [tarjeta] = await _tarjetas(ctx)
    assert [r["cantidad"] for r in tarjeta.interactive["datos"]["renglones"]] == [3]
    # Si aquella falló, el cliente no la ve: no se le dice al agente que sí.
    await _sql(tienda.tid, "update messages set status = 'failed' where conversation_id = :c", c=ctx.conversation_id)
    assert (await _proponer(tienda, ctx, items, "k"))["error"] == "no_enviado"


async def test_lo_que_no_se_puede_proponer_dice_por_que_y_no_cuantas_quedan(tienda) -> None:
    ctx = await _visitante(tienda)
    marca = uuid.uuid4().hex[:6]
    _, [_s, _m] = await _producto(tienda.tid, f"Camisa {marca}", [
        {"stock": 3, "atributos": {"talla": "S"}}, {"stock": 3, "atributos": {"talla": "M"}}])
    _, [escaso] = await _producto(tienda.tid, f"Gorra {marca}", [{"stock": 7}])

    r = await _proponer(tienda, ctx, [{"variant_id": f"camisa {marca}", "quantity": 1}])
    assert r["error"] == "falta_elegir" and {o["opcion"]["talla"] for o in r["opciones"]} == {"S", "M"}
    r = await _proponer(tienda, ctx, [{"variant_id": escaso, "quantity": 8}])
    assert r["error"] == "no_disponible" and r["productos"][0]["estado"] == "sin_unidades" and "7" not in str(r).replace(marca, "")
    assert (await _proponer(tienda, ctx, [{"variant_id": "HAM-1", "quantity": 51}]))["error"] == "demasiadas_unidades"
    for malo in (0, -1, True, "2", 1.5):
        assert (await _proponer(tienda, ctx, [{"variant_id": "HAM-1", "quantity": malo}]))["error"] == "item_invalido"
    assert (await _proponer(tienda, ctx, []))["error"] == "sin_productos"
    assert not await _tarjetas(ctx)


async def test_si_solo_se_vende_de_una_forma_basta_con_el_nombre(tienda) -> None:
    """El modelo puso el nombre en vez del id: se le decía que había opciones y las inventaba."""
    ctx = await _visitante(tienda)
    nombre = f"Brownie {uuid.uuid4().hex[:6]}"
    await _producto(tienda.tid, nombre, [{"stock": 5}])
    assert (await _proponer(tienda, ctx, [{"variant_id": nombre.lower(), "quantity": 1}]))["status"] == "enviado"
    assert len(await _tarjetas(ctx)) == 1


async def test_no_propone_el_producto_de_otro_negocio(tienda) -> None:
    ajeno, _ = await _negocio()
    producto, [variante] = await _producto(ajeno, "Ajeno", [{"stock": 5}])
    ctx = await _visitante(tienda)
    for ref in (variante, producto, "Ajeno"):
        assert (await _proponer(tienda, ctx, [{"variant_id": ref, "quantity": 1}]))["error"] == "no_encontrado"


# ------------------------------------------------------------------ de dónde viene la charla
async def _con_chat(app_client: Any) -> SimpleNamespace:
    from core.db.session import get_session
    from core.gateway import chat_web_conexion
    from core.shared.tenant import tenant_scope

    tid, slug = await _negocio(config={"asistente": {"activo": True}})
    async with tenant_scope(tid), get_session() as s:
        config, _, _ = await chat_web_conexion.guardar_widget(s, tid, enabled=True, allowed_origins=[LANDING])
    return SimpleNamespace(tid=tid, slug=slug, url=f"{CHAT}/{config['key']}")


def _cabeceras(pagina: str | None, visitante: str = "") -> dict[str, str]:
    extra = {"x-chat-superficie": pagina} if pagina else {}
    return {"origin": LANDING, "x-visitor-id": visitante, **extra}


async def test_la_charla_de_la_tienda_es_otra(app_client) -> None:
    from core.gateway.webhooks import INBOUND_STREAM
    from core.memory.working import get_redis

    t = await _con_chat(app_client)
    visitante = uuid.uuid4().hex
    vistos = {}
    for pagina in (None, f"tienda:{t.slug}"):
        r = await app_client.post(
            f"{t.url}/messages", json={"visitor_id": visitante, "content": "hola"}, headers=_cabeceras(pagina))
        assert r.status_code == 200, r.text
        vistos[pagina] = r.json()["message_id"]
    entradas = {f["external_message_id"]: f for _, f in await get_redis().xrevrange(INBOUND_STREAM, count=200)}
    assert [entradas[i]["customer_external_id"] for i in vistos.values()] == [f"web:{visitante}", f"web:tienda:{visitante}"]

    # Cada página lee solo lo suyo.
    for externo, texto in ((f"web:{visitante}", "fuera"), (f"web:tienda:{visitante}", "dentro")):
        cliente, conversacion = uuid.uuid4(), uuid.uuid4()
        await _sql(t.tid, "insert into customers (id, tenant_id, channel, external_id) values (:i, :t, 'web', :e)", i=cliente, e=externo)
        await _sql(t.tid, "insert into conversations (id, tenant_id, customer_id, channel) values (:i, :t, :c, 'web')", i=conversacion, c=cliente)
        await _sql(t.tid, "insert into messages (id, tenant_id, conversation_id, direction, sender_type, content) "
                          "values (:i, :t, :c, 'outbound', 'agent', :x)", i=uuid.uuid4(), c=conversacion, x=texto)
    for pagina, texto in ((None, "fuera"), (f"tienda:{t.slug}", "dentro")):
        r = await app_client.get(f"{t.url}/messages", headers=_cabeceras(pagina, visitante))
        assert [m["content"] for m in r.json()["items"]] == [texto]


async def test_config_dice_el_origen_y_una_tienda_ajena_o_inventada_se_rechaza(app_client) -> None:
    t, otra = await _con_chat(app_client), await _con_chat(app_client)
    assert (await app_client.get(f"{t.url}/config")).json()["origen_pagina"] is None
    r = await app_client.get(f"{t.url}/config", headers=_cabeceras(f"tienda:{t.slug}"))
    assert r.json()["origen_pagina"] == f"https://{t.slug}.solvershub.site"
    visitante = uuid.uuid4().hex
    for pagina in (f"tienda:{otra.slug}", "tienda:no-existe", f"otra:{t.slug}", "tienda", "tienda:A B"):
        h = _cabeceras(pagina, visitante)
        for r in (
            await app_client.get(f"{t.url}/config", headers=h),
            await app_client.get(f"{t.url}/messages", headers=h),
            await app_client.post(f"{t.url}/messages", json={"visitor_id": visitante, "content": "hola"}, headers=h),
            await app_client.post(f"{t.url}/tap", json={"visitor_id": visitante, "payload": "plan:uno"}, headers=h),
            await app_client.post(f"{t.url}/audio", content=b"x", headers=h),
            await app_client.get(f"{t.url}/audio/{uuid.uuid4()}", headers=h),
        ):
            assert (r.status_code, r.json()) == (422, {"error": "unknown_page"}), pagina


async def test_renovar_identificadores_conserva_la_tienda() -> None:
    from datetime import UTC, datetime

    from core.gateway.chat_web_visitantes import renovar_visitantes

    tid, _ = await _negocio()
    viejos = {f"web:{uuid.uuid4().hex}", f"web:tienda:{uuid.uuid4().hex}"}
    for externo in viejos:
        await _sql(tid, "insert into customers (id, tenant_id, channel, external_id) values (:i, :t, 'web', :e)", i=uuid.uuid4(), e=externo)
    await renovar_visitantes(antes_de=datetime.now(UTC), dry_run=False, tenant_id=tid)
    nuevos = {f.external_id for f in await _sql(tid, "select external_id from customers where channel = 'web'")}
    assert not nuevos & viejos
    assert sorted(n.startswith("web:tienda:") for n in nuevos) == [False, True]
