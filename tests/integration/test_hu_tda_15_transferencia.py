"""HU-TDA-15 · ADR-0235, adenda 2026-12-29 · Transferencia con el agente por WhatsApp, contra la BD real y sin red."""

from __future__ import annotations

import asyncio
import re
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from _tipos_de_pago import registrar_transferencia
from release_de_prueba import montar_release_en
from test_enrutamiento_especialistas import (  # noqa: F401
    _especialista,
    _proceso,
    _publicar_release,
    _turno,
)
from test_hu_tda_02_catalogo_publico import URL, _entorno, _packs_registrados, _sql  # noqa: F401
from test_hu_tda_07_checkout import (  # noqa: F401
    _codigo,
    _comprado,
    _cuerpo,
    _pedir,
    _tienda,
    pytestmark,
    turnstile,
)
from test_hu_tda_08_pago_y_estado import _ver
from test_pack_commerce_comprobar_comprobante import _JPEG, vision  # noqa: F401

PROC = "pack_commerce.comprobar_transferencia"
ACCIONES = {"consultar_estado_pedido", "comprobar_comprobante", "vincular_pedido_de_tienda"}
TRANSFIERE = {"metodo_pago": "transferencia"}
TELEFONO = "whatsapp:+573001112233"  # el de la compra de `_cuerpo`
LEIDO = {"monto": 20_000, "estado": "exitoso", "cuenta_destino": "****2233", "banco": "Nequi", "confianza": 0.95}
AHORA = lambda: datetime.now(UTC)  # noqa: E731


async def _atendida(procs: list[str] | None = None, **k: Any) -> SimpleNamespace:
    """Una tienda con un WhatsApp conectado, cuyo agente recibe transferencias."""
    from core.agents.instalaciones_agente import instalar_en_agente
    from core.payments import tipos_servicio
    from core.shared.tenant import tenant_scope

    t = await _tienda(**k)
    async with tenant_scope(t.tid):
        tipo = await registrar_transferencia()
        [config] = [x.config for x in await tipos_servicio.listar() if x.id == tipo]
        await tipos_servicio.actualizar(tipo, config={**config, "ocr_enabled": True})
    t.cid = await montar_release_en(t.tid, "qr")
    t.numero = f"57310{uuid.uuid4().int % 10**7:07d}"
    await _sql(
        t.tid,
        "insert into waweb_sessions (id, tenant_id, connection_id, phone, status) values (:i, :t, :c, :n, 'connected')",
        i=uuid.uuid4(), c=t.cid, n=t.numero,
    )
    t.agente = await _especialista(t.tid, t.cid, "ventas_wa", PROC, ACCIONES, defecto=True)
    if procs:
        await _con_procedimientos(t, procs)
    async with tenant_scope(t.tid):
        await instalar_en_agente(t.tid, t.agente, "pack_commerce")
    await _publicar_release(t.tid, t.cid)
    await _limpiar_cache(t)
    return t


async def _con_procedimientos(t, procs: list[str]) -> None:
    from core.agents import versiones
    from core.kernel.procedures import catalogo_de_acciones, de_pack
    from core.plugin_manager import plugin_manager
    from core.shared.tenant import tenant_scope

    catalogo = catalogo_de_acciones(plugin_manager.list_modules())
    async with tenant_scope(t.tid):
        [[contenido]] = await _sql(
            t.tid, "select content from agent_versions where agent_id = :a order by version desc limit 1", a=t.agente
        )
        version = {p.id: p.version for p in de_pack.cargar("pack_commerce")}
        nuevo = {**contenido, "procedures": [{"id": p, "version": f"^{version[p].split('.')[0]}.0"} for p in procs]}
        await versiones.publicar(t.tid, t.agente, catalogo=catalogo, contenido=nuevo)


async def _limpiar_cache(t) -> None:
    from core.memory.working import get_redis

    await get_redis().delete(f"tienda:transferencia:{t.tid}")


async def _enlace(app_client, t, token: str):
    return await app_client.post(f"{URL}/{t.slug}/pedidos/codigo", headers={"X-Pedido-Token": token})


async def _mensaje_del_enlace(app_client, t, p) -> str:
    r = await _enlace(app_client, t, p.cuerpo["token"])
    assert r.status_code == 200, r.text
    return parse_qs(urlparse(r.json()["url"]).query)["text"][0]


async def _chat(t, telefono: str = TELEFONO) -> SimpleNamespace:
    [existe] = [*await _sql(t.tid, "select id from customers where channel = 'whatsapp' and external_id = :e", e=telefono), None][:1]
    cliente, conv = existe[0] if existe else uuid.uuid4(), uuid.uuid4()
    if not existe:
        await _sql(
            t.tid, "insert into customers (id, tenant_id, channel, external_id) values (:i, :t, 'whatsapp', :e)", i=cliente, e=telefono
        )
    await _sql(
        t.tid,
        "insert into conversations (id, tenant_id, customer_id, channel, connection_id) values (:i, :t, :k, 'whatsapp', :c)",
        i=conv, k=cliente, c=t.cid,
    )
    return SimpleNamespace(conv=conv, cliente=cliente)


async def _escribe(t, chat, texto: str, *, foto: bytes | None = None, cuando: datetime | None = None) -> None:
    from core import almacenamiento

    clave = almacenamiento.guardar("media", foto, mimetype="image/jpeg", tenant_slug=t.slug).key if foto else None
    await _sql(
        t.tid,
        "insert into messages (id, tenant_id, conversation_id, direction, sender_type, content, media_type, media_url, created_at) "
        "values (:i, :t, :c, 'inbound', 'customer', :x, :mt, :mu, :w)",
        i=uuid.uuid4(), c=chat.conv, x=texto, mt="image/jpeg" if foto else None, mu=clave, w=cuando or AHORA(),
    )


async def _tool(t, chat, nombre: str, canal: str = "whatsapp", **args: Any) -> dict[str, Any]:
    from pack_commerce.skills import OrderSkill

    from core.mcp.types import ToolContext
    from core.shared.tenant import tenant_scope

    ctx = ToolContext(
        conversation_id=chat.conv, customer_id=chat.cliente, idempotency_key=uuid.uuid4().hex, channel=canal, agent_id=t.agente
    )
    async with tenant_scope(t.tid):
        return await getattr(OrderSkill(), nombre)(args, ctx)


async def _vincula(t, chat, texto: str) -> dict[str, Any]:
    await _escribe(t, chat, texto)
    return await _tool(t, chat, "vincular_pedido_de_tienda")


async def _vinculado(app_client, t, telefono: str = TELEFONO, **k: Any) -> SimpleNamespace:
    p = await _comprado(app_client, t, **TRANSFIERE, **k)
    chat = await _chat(t, telefono)
    r = await _vincula(t, chat, await _mensaje_del_enlace(app_client, t, p))
    assert "error" not in r, r
    return SimpleNamespace(id=p.fila.id, token=p.cuerpo["token"], chat=chat, comprador=p.fila.buyer_customer_id, r=r)


async def _pedido(t, order_id) -> Any:
    [o] = await _sql(t.tid, "select * from pack_commerce_orders where id = :i", i=order_id)
    return o


async def _manda_foto(t, v, foto: bytes | None = None) -> dict[str, Any]:
    await _escribe(t, v.chat, "[imagen]", foto=foto or _JPEG + uuid.uuid4().bytes)
    return await _tool(t, v.chat, "comprobar_comprobante", order_id=str(v.id))


async def _resolver_pago(t, order_id, accion: str) -> None:
    from pack_commerce.pagos_pedido import resolver_pago
    from pack_commerce.vivos import pedido_vivo

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(t.tid), get_session() as s:
        await resolver_pago(s, await pedido_vivo(s, order_id, t.tid, bloquear=True), accion, nota="x", actor=uuid.uuid4())


def _leido(monto: int = 20_000) -> dict[str, Any]:
    return {**LEIDO, "monto": monto, "fecha": AHORA().strftime("%Y-%m-%d"), "referencia": uuid.uuid4().hex[:12]}


def _minutos(o) -> float:
    return (o.expires_at - AHORA()).total_seconds() / 60


# ------------------------------------------------------------------ ofrecer y pedir el enlace
async def test_se_compra_y_el_enlace_solo_sale_por_su_ruta(app_client) -> None:
    from pack_commerce.tienda.transferencia import codigo_de, huella_del_codigo

    t = await _atendida()
    compra = (await app_client.get(f"{URL}/resolver", params={"host": t.slug})).json()
    assert "transferencia" in compra["compra"]["metodos_pago"] and t.numero not in str(compra)
    p = await _comprado(app_client, t, **TRANSFIERE)
    assert 59 < _minutos(p.fila) <= 60 and p.fila.link_code_hash is None
    v = (await _ver(app_client, t, p.cuerpo["token"])).json()
    assert v["situacion"] == "por_transferir" and v["transferencia"] == {"puede_escribir": True, "vinculado": False}
    codigo = codigo_de(p.fila.id)
    assert t.numero not in str(v) and codigo not in str(v) + str(p.cuerpo)

    r = await _enlace(app_client, t, p.cuerpo["token"])
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    assert r.json()["url"].startswith(f"https://wa.me/{t.numero}?text=") and codigo in r.json()["url"]
    assert (await _enlace(app_client, t, p.cuerpo["token"])).json() == r.json()
    o = await _pedido(t, p.fila.id)
    assert o.link_code_hash == huella_del_codigo(codigo) and codigo not in str(o)
    [aviso] = await _sql(t.tid, "select body from notifications where dedupe_key = :d", d=f"pedido_nuevo:{o.id}")
    assert "no lo despaches" in aviso.body
    ajeno = await _comprado(app_client, await _tienda())
    for token in ("0" * 64, ajeno.cuerpo["token"]):
        assert _codigo(await _enlace(app_client, t, token)) == (404, "pedido_no_encontrado")


@pytest.mark.parametrize(
    "corte",
    [
        "update app_settings set bot_paused = true",
        "update channel_connections set active = false where type_id = 'whatsapp_waweb'",
        "update channel_connections set acceso = 'restringido' where type_id = 'whatsapp_waweb'",
        "update waweb_sessions set status = 'disconnected'",
        "update agents set paused_at = now() where key = 'ventas_wa'",
        "update payment_types set enabled = false where kind = 'transferencia'",
        "update app_settings set escalation_config = '{\"keywords\": [\"transferencia\"]}'",
        "update app_settings set escalation_config = jsonb_build_object('business_hours', jsonb_build_object('tz', 'America/Bogota', "
        "'ranges', jsonb_build_array(jsonb_build_object('day', (extract(isodow from now() at time zone 'America/Bogota')::int + 2) % 7, "
        "'from', '00:00', 'to', '00:01'))))",
    ],
)
async def test_si_nadie_va_a_contestar_no_se_ofrece(app_client, corte) -> None:
    t = await _atendida()
    p = await _comprado(app_client, t, **TRANSFIERE)
    cuerpo = await _cuerpo(app_client, t, **TRANSFIERE)
    assert await _sql(t.tid, corte) >= 1
    # Lo que decide algo no usa la caché; lo que solo se mira, puede tardar un minuto.
    assert _codigo(await _enlace(app_client, t, p.cuerpo["token"])) == (409, "whatsapp_no_disponible")
    assert _codigo(await _pedir(app_client, t, cuerpo)) == (409, "metodo_no_disponible")
    await _limpiar_cache(t)
    compra = (await app_client.get(f"{URL}/resolver", params={"host": t.slug})).json()["compra"]
    assert "transferencia" not in compra["metodos_pago"]
    assert (await _ver(app_client, t, p.cuerpo["token"])).json()["transferencia"] == {"puede_escribir": False, "vinculado": False}


async def test_un_horario_informativo_no_apaga_la_transferencia_y_sin_la_accion_si() -> None:
    from pack_commerce.tienda.transferencia import quienes_atienden

    from core.kernel.whatsapp_atiende import whatsapp_que_atiende
    from core.shared.tenant import tenant_scope

    t = await _atendida()
    otro = await _tienda()
    cerrado = '{"business_hours_mode": "informativo", "business_hours": {"tz": "America/Bogota", "ranges": []}}'
    await _sql(t.tid, "update app_settings set escalation_config = cast(:c as jsonb)", c=cerrado)
    async with tenant_scope(t.tid):
        [conexion] = await quienes_atienden(t.tid)
        assert conexion.numero == t.numero and conexion.agentes == (t.agente,)
        assert await whatsapp_que_atiende(t.tid, accion="crear_pedido", mensaje="hola") == []
        with pytest.raises(PermissionError):
            await whatsapp_que_atiende(otro.tid, accion="crear_pedido", mensaje="hola")
    async with tenant_scope(otro.tid):
        assert await quienes_atienden(otro.tid) == []


async def test_para_decidir_si_el_chat_toma_pedidos_un_fallo_no_es_un_no(monkeypatch) -> None:
    """Lo usa el chat de la tienda (HU-TDA-12): con un «no» falso volvería a tomar pedidos al lado del carrito."""
    from pack_commerce.tienda.transferencia import disponible

    from core.kernel import whatsapp_atiende
    from core.shared.tenant import tenant_scope

    t = await _atendida()

    async def _falla(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("sin base")

    async with tenant_scope(t.tid):
        with monkeypatch.context() as m:
            m.setattr(whatsapp_atiende, "_agentes", _falla)
            with pytest.raises(RuntimeError):
                await disponible(t.tid, fresca=False, estricto=True)
            assert not await disponible(t.tid, fresca=False)  # la vitrina no la ofrece, y guarda ese «no» un minuto
        assert not await disponible(t.tid, fresca=False)
        assert await disponible(t.tid, fresca=False, estricto=True)


async def test_se_mira_al_agente_que_va_a_recibir_el_mensaje_no_al_de_por_defecto() -> None:
    from pack_commerce.tienda.transferencia import quienes_atienden

    from core.shared.tenant import tenant_scope

    t = await _atendida()
    general = await _especialista(t.tid, t.cid, "general_wa", "pack_commerce.tomar_pedido", {"consultar_inventario"}, defecto=True)
    await _publicar_release(t.tid, t.cid)
    async with tenant_scope(t.tid):
        [conexion] = await quienes_atienden(t.tid)
        assert conexion.agentes == (t.agente,) and general != t.agente
        # En pausa, el turno le toca al de por defecto, que no sabe vincular.
        await _sql(t.tid, "update agents set paused_at = now() where id = :a", a=t.agente)
        assert await quienes_atienden(t.tid) == []


async def test_un_pedido_vinculado_no_salta_a_otro_numero(app_client) -> None:
    t = await _atendida()
    v = await _vinculado(app_client, t)
    # Escribió por el otro número del negocio, que hoy no atiende.
    otra = await montar_release_en(t.tid, "whatsapp")
    await _sql(t.tid, "update conversations set connection_id = :o where id = :c", o=otra, c=v.chat.conv)
    await _limpiar_cache(t)
    nuevo = await _comprado(app_client, t, **TRANSFIERE)
    assert t.numero in (await _enlace(app_client, t, nuevo.cuerpo["token"])).json()["url"]
    assert _codigo(await _enlace(app_client, t, v.token)) == (409, "whatsapp_no_disponible")
    assert (await _ver(app_client, t, v.token)).json()["transferencia"] == {"puede_escribir": False, "vinculado": True}


# ------------------------------------------------------------------ vincular
async def test_vincular_une_el_pedido_sin_mostrar_datos_del_comprador(app_client) -> None:
    t = await _atendida()
    v = await _vinculado(app_client, t)
    o = await _pedido(t, v.id)
    assert (o.customer_id, o.conversation_id, o.buyer_customer_id) == (v.chat.cliente, v.chat.conv, v.comprador)
    assert 59 < _minutos(o) <= 60  # le quedaba más de media hora: no se suma
    assert (v.r["entrega"], v.r["ciudad"], v.r["total"]) == ("domicilio", "Manizales", 20_000)
    assert "order_id" not in v.r and "3001112233" in v.r["_safe_append"]  # la cuenta de Nequi, por el sistema
    visible = str({k: x for k, x in v.r.items() if k != "_safe_append"})
    assert not re.search(r"Ana|Calle|3001112233|PAGO-", visible)
    consulta = await _tool(t, v.chat, "consultar_estado_pedido", public_order_number=v.r["public_order_number"])
    assert consulta["found"] and consulta["order_id"] == str(v.id)
    pagina = (await _ver(app_client, t, v.token)).json()
    assert pagina["transferencia"] == {"puede_escribir": True, "vinculado": True}


async def test_el_plazo_al_vincular_es_al_menos_media_hora_y_una_sola_vez(app_client) -> None:
    t = await _atendida()
    p = await _comprado(app_client, t, **TRANSFIERE)
    texto, chat = await _mensaje_del_enlace(app_client, t, p), await _chat(t)
    await _sql(t.tid, "update pack_commerce_orders set expires_at = now() + interval '2 minutes'")
    assert "error" not in await _vincula(t, chat, texto)
    assert 29 < _minutos(await _pedido(t, p.fila.id)) <= 30
    await _sql(t.tid, "update pack_commerce_orders set expires_at = now() + interval '2 minutes'")
    r = await _vincula(t, chat, texto)
    assert r["repetido"] and "_safe_append" in r and _minutos(await _pedido(t, p.fila.id)) < 3
    # Con otro mensaje después, las cuentas ya se mandaron.
    await _escribe(t, chat, "ya voy")
    r = await _tool(t, chat, "vincular_pedido_de_tienda")
    assert r["repetido"] and "_safe_append" not in r and "El sistema manda las cuentas" not in r["hint"]
    assert "consultar_estado_pedido" in r["hint"]  # es lo que fija el pedido de la tarea


async def test_un_codigo_que_no_sirve_no_dice_por_que_y_solo_los_fallos_gastan_cupo(app_client) -> None:
    t, otro = await _atendida(), await _atendida()
    p = await _comprado(app_client, t, **TRANSFIERE)
    texto = await _mensaje_del_enlace(app_client, t, p)
    ajeno = await _mensaje_del_enlace(app_client, otro, await _comprado(app_client, otro, **TRANSFIERE))
    primero, segundo = await _chat(t), await _chat(t, "whatsapp:+573009998877")
    for _ in range(8):
        assert "error" not in await _vincula(t, primero, texto)
    usado = await _vincula(t, segundo, texto)
    assert usado["error"] == "codigo_no_sirve"
    await _sql(t.tid, "update pack_commerce_orders set expires_at = now() - interval '1 minute'")  # ni vencido se delata
    for x in (texto, ajeno, "PAGO-AAAA-BBBB-CCCC-DDDD"):
        assert await _vincula(t, segundo, x) == usado
    assert (await _vincula(t, primero, texto))["error"] == "pedido_no_disponible"
    assert (await _vincula(t, segundo, texto)) == usado
    assert (await _vincula(t, segundo, texto))["error"] == "demasiados_intentos"
    assert (await _vincula(t, primero, texto))["error"] == "pedido_no_disponible"
    assert (await _tool(t, primero, "vincular_pedido_de_tienda", canal="web"))["error"] == "solo_por_whatsapp"


async def test_una_conversacion_tiene_un_solo_pedido_por_pagar(app_client) -> None:
    t = await _atendida()
    pedidos = [await _comprado(app_client, t, **TRANSFIERE) for _ in range(2)]
    textos = [await _mensaje_del_enlace(app_client, t, p) for p in pedidos]
    chat = await _chat(t)
    a = await _vincula(t, chat, textos[0])
    assert (await _vincula(t, chat, textos[1]))["error"] == "otro_pedido_por_pagar"
    await _sql(t.tid, "update pack_commerce_orders set status = 'expirado' where id = :i", i=pedidos[0].fila.id)
    b = await _vincula(t, chat, textos[1])
    assert b["public_order_number"] != a["public_order_number"]

    from pack_commerce.estados_pedido import EstadoNoPermitido, cambiar_estado
    from pack_commerce.vivos import pedido_vivo

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(t.tid), get_session() as s:
        with pytest.raises(EstadoNoPermitido) as exc:
            await cambiar_estado(s, await pedido_vivo(s, pedidos[0].fila.id, t.tid, bloquear=True), "abierto")
        assert exc.value.code == "conversation_busy"


async def test_reabrir_mientras_su_chat_une_otro_pedido_responde_que_esta_ocupado(app_client, monkeypatch) -> None:
    from pack_commerce import estados_pedido
    from pack_commerce.vivos import pedido_vivo

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    t = await _atendida()
    a = await _vinculado(app_client, t)
    await _sql(t.tid, "update pack_commerce_orders set status = 'expirado'")
    b = await _comprado(app_client, t, **TRANSFIERE)
    assert "error" not in await _vincula(t, a.chat, await _mensaje_del_enlace(app_client, t, b))

    async def _no_lo_vio(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(estados_pedido, "otro_vinculado", _no_lo_vio)
    with pytest.raises(estados_pedido.EstadoNoPermitido) as exc:
        async with tenant_scope(t.tid), get_session() as s:
            await estados_pedido.cambiar_estado(s, await pedido_vivo(s, a.id, t.tid, bloquear=True), "abierto")
    assert exc.value.code == "conversation_busy" and (await _pedido(t, a.id)).status == "expirado"


async def test_el_pedido_anterior_vencido_no_estorba_aunque_el_cron_no_haya_pasado(app_client) -> None:
    t = await _atendida(stock=2)
    a = await _vinculado(app_client, t)
    b = await _comprado(app_client, t, **TRANSFIERE)
    texto = await _mensaje_del_enlace(app_client, t, b)
    await _sql(t.tid, "update pack_commerce_orders set expires_at = now() - interval '1 minute' where id = :i", i=a.id)
    assert "error" not in await _vincula(t, a.chat, texto)
    assert (await _pedido(t, a.id)).status == "expirado" and (await _pedido(t, b.fila.id)).linked_at
    [[stock]] = await _sql(t.tid, "select stock_quantity from pack_commerce_inventory")
    assert stock == 1


async def test_dos_chats_a_la_vez_con_el_mismo_codigo_solo_uno_lo_une(app_client) -> None:
    t = await _atendida()
    p = await _comprado(app_client, t, **TRANSFIERE)
    texto = await _mensaje_del_enlace(app_client, t, p)
    chats = [await _chat(t), await _chat(t, "whatsapp:+573009998877")]
    for c in chats:
        await _escribe(t, c, texto)
    rs = await asyncio.gather(*[_tool(t, c, "vincular_pedido_de_tienda") for c in chats])
    assert sorted(r.get("error", "") for r in rs) == ["", "codigo_no_sirve"]


# ------------------------------------------------------------------ comprobantes y plazos
async def test_la_foto_paga_avisa_y_la_anterior_al_vinculo_no_vale(app_client, vision) -> None:  # noqa: F811
    t = await _atendida()
    p = await _comprado(app_client, t, **TRANSFIERE)
    texto, chat = await _mensaje_del_enlace(app_client, t, p), await _chat(t)
    await _escribe(t, chat, "[imagen]", foto=_JPEG + uuid.uuid4().bytes)
    await _vincula(t, chat, texto)
    v = SimpleNamespace(id=p.fila.id, chat=chat)
    vision["leido"] = _leido()
    assert (await _tool(t, chat, "comprobar_comprobante", order_id=str(v.id)))["error"] == "sin_comprobante"
    r = await _manda_foto(t, v)
    assert r["resultado"] == "pagado", r
    o = await _pedido(t, v.id)
    assert (o.payment_status, o.expires_at) == ("pagado", None)
    [aviso] = await _sql(t.tid, "select body from notifications where dedupe_key = :d", d=f"pedido_pagado:{v.id}")
    assert "Verifica en tu banco" in aviso.body
    # Quien compró ya es cliente, y no suma: ya suma quien escribió.
    [c] = await _sql(t.tid, "select provisional, cuenta_en_cuota from customers where id = :i", i=o.buyer_customer_id)
    assert (c.provisional, c.cuenta_en_cuota) == (False, False)
    assert (await _ver(app_client, t, p.cuerpo["token"])).json()["situacion"] == "pagado"


async def test_mientras_se_lee_no_vence_y_hasta_cinco_fotos(app_client, vision, monkeypatch) -> None:  # noqa: F811
    from pack_commerce import comprobantes as cp

    t = await _atendida()
    v = await _vinculado(app_client, t)
    durante: list[float] = []
    leer = cp.leer_comprobante

    async def _mirando(*a: Any, **k: Any) -> Any:
        durante.append(_minutos(await _pedido(t, v.id)))  # desde otra sesión: ya está confirmado
        return await leer(*a, **k)

    monkeypatch.setattr(cp, "leer_comprobante", _mirando)
    for _ in range(5):
        await _sql(t.tid, "update pack_commerce_orders set expires_at = now() + interval '1 minute', payment_status = 'pendiente'")
        vision["leido"] = {**_leido(), "estado": "rechazado"}
        await _manda_foto(t, v)
    assert len(durante) == 5 and all(9 < m <= 10 for m in durante)
    await _sql(t.tid, "update pack_commerce_orders set expires_at = now() + interval '1 minute', payment_status = 'pendiente'")
    r = await _manda_foto(t, v)
    assert len(durante) == 5 and r["resultado"] == "en_revision" and r["escalate"]
    assert _minutos(await _pedido(t, v.id)) < 1
    [n] = await _sql(t.tid, "select count(*) from pack_commerce_payment_proofs where order_id = :i", i=v.id)
    assert n[0] == 6


async def test_24_horas_para_corregir_una_sola_vez(app_client, vision) -> None:  # noqa: F811
    t = await _atendida()
    v = await _vinculado(app_client, t)
    vision["leido"] = {**_leido(), "estado": "rechazado"}  # cualquier foto rechazada no da plazo
    await _manda_foto(t, v)
    o = await _pedido(t, v.id)
    assert o.transfer_rejected_at is None and _minutos(o) <= 60
    await _sql(t.tid, "delete from pack_commerce_payment_proofs")
    await _sql(t.tid, "update pack_commerce_orders set payment_status = 'pendiente'")
    vision["leido"] = _leido(15_000)
    r = await _manda_foto(t, v)
    assert r["resultado"] == "rechazado" and "faltan $5.000" in r["_safe_append"]
    o = await _pedido(t, v.id)
    assert o.transfer_rejected_at is not None and 23.9 * 60 < _minutos(o) <= 24 * 60
    assert (await _ver(app_client, t, v.token)).json()["situacion"] == "comprobante_rechazado"
    # Una persona rechaza después: no hay otras 24 horas.
    await _sql(t.tid, "update pack_commerce_orders set expires_at = now() + interval '5 minutes', payment_status = 'en_revision'")
    await _resolver_pago(t, v.id, "rechazar")
    assert _minutos(await _pedido(t, v.id)) <= 5


async def test_una_persona_da_el_plazo_y_no_llego_lo_quita(app_client, vision) -> None:  # noqa: F811
    from pack_commerce.vencimiento import vencer_pedidos

    t = await _atendida()
    v = await _vinculado(app_client, t)
    vision["error"] = "vision_no_disponible"
    assert (await _manda_foto(t, v))["resultado"] == "en_revision"
    await _sql(t.tid, "update pack_commerce_orders set expires_at = now() - interval '1 hour'")
    await vencer_pedidos()
    assert (await _pedido(t, v.id)).status == "abierto"  # en revisión no vence
    r = await _tool(t, v.chat, "vincular_pedido_de_tienda")
    assert r["error"] == "pago_en_revision" and "no transfiera otra vez" in r["hint"]
    await _resolver_pago(t, v.id, "rechazar")
    assert _minutos(await _pedido(t, v.id)) > 23.9 * 60
    await _sql(t.tid, "update pack_commerce_orders set payment_status = 'en_revision'")
    await _resolver_pago(t, v.id, "no_llego")
    o = await _pedido(t, v.id)
    assert (o.status, o.pago_consulta) == ("expirado", "no_llego")  # sin esperar el cron: otra foto no lo retiene
    [[stock]] = await _sql(t.tid, "select stock_quantity from pack_commerce_inventory")
    assert stock == 10
    await _manda_foto(t, v)
    assert (await _pedido(t, v.id)).status == "expirado"
    assert _codigo(await _enlace(app_client, t, v.token)) == (409, "no_se_puede_transferir")
    await vencer_pedidos()
    assert (await _pedido(t, v.id)).status == "expirado"


async def test_un_comprobante_en_duda_avisa_al_negocio(app_client, vision) -> None:  # noqa: F811
    t = await _atendida()
    v = await _vinculado(app_client, t)
    vision["leido"] = {**_leido(), "monto": 25_000}
    assert (await _manda_foto(t, v))["resultado"] == "en_revision"
    [f] = await _sql(t.tid, "select count(*) from notifications where dedupe_key like 'pago_por_revisar:comprobante_por_revisar:%'")
    assert f[0] == 1


# ------------------------------------------------------------------ factura y supresión
@pytest.mark.parametrize(("telefono", "al_chat"), [(TELEFONO, True), ("whatsapp:+573009998877", False), ("whatsapp:573001112233@lid", False)])
async def test_la_factura_va_al_chat_solo_si_es_el_mismo_numero(app_client, vision, telefono, al_chat) -> None:  # noqa: F811
    t = await _atendida()
    v = await _vinculado(app_client, t, telefono)
    vision["leido"] = _leido()
    await _manda_foto(t, v)
    [e] = await _sql(t.tid, "select payload from domain_events where topic = 'order.paid'")
    assert (e.payload["channel"], e.payload["fiscal_customer_id"]) == ("tienda", str(v.comprador))
    assert e.payload["conversation_id"] == (str(v.chat.conv) if al_chat else "")
    assert e.payload["customer_id"] == str(v.chat.cliente if al_chat else v.comprador)


async def _suprimir(t, cliente) -> Any:
    from pack_commerce.suprimir import suprimir_titular

    from core.shared.tenant import tenant_scope

    async with tenant_scope(t.tid):
        return await suprimir_titular(t.tid, cliente)


async def test_suprimir_a_quien_pago_no_borra_al_comprador(app_client, vision) -> None:  # noqa: F811
    t = await _atendida()
    v = await _vinculado(app_client, t)
    vision["leido"] = _leido()
    foto = _JPEG + uuid.uuid4().bytes
    await _manda_foto(t, v, foto)
    assert (await _manda_foto(t, v, foto))["repetido"]  # el segundo envío guarda otro archivo
    await _sql(t.tid, "update messages set media_transcription = 'Comprobante de Ana Ruiz' where media_url is not null")
    assert (await _suprimir(t, v.chat.cliente)).conservado and (await _pedido(t, v.id)).linked_at  # en curso: se conserva
    await _sql(t.tid, "update pack_commerce_orders set status = 'entregado'")
    [antes] = await _sql(t.tid, "select image_key, image_sha256, extracted from pack_commerce_payment_proofs")
    r = await _suprimir(t, v.chat.cliente)
    assert r.tablas == {"pack_commerce_orders": 1, "pack_commerce_payment_proofs": 1}
    assert "También compró" in r.conservado["pack_commerce_orders"]  # el mismo número: es una persona en dos fichas
    o = await _pedido(t, v.id)
    assert (o.customer_id, o.conversation_id, o.linked_at, o.link_code_hash) == (v.comprador, None, None, None)
    assert (o.buyer_phone, o.delivery_full_name) == ("+573001112233", "Ana Ruiz") and o.public_token_hash
    await _sin_foto(t, antes)
    assert (await _suprimir(t, v.chat.cliente)).tablas == {}


async def _sin_foto(t, antes) -> None:
    from core import almacenamiento

    [c] = await _sql(t.tid, "select * from pack_commerce_payment_proofs")
    assert (c.image_key, c.conversation_id, c.message_id, c.image_sha256) == ("", None, None, antes.image_sha256)
    assert set(c.extracted) <= {"referencia", "monto", "moneda", "fecha"} and c.deleted_at is None
    assert (c.extracted["referencia"], c.extracted["monto"]) == (antes.extracted["referencia"], antes.extracted["monto"])
    assert almacenamiento.abrir(antes.image_key) is None
    assert await _sql(t.tid, "select id from messages where media_url is not null or media_transcription is not null") == []


async def test_suprimir_al_comprador_borra_sus_comprobantes_y_la_foto_no_paga_otro(app_client, vision) -> None:  # noqa: F811
    t = await _atendida()
    v = await _vinculado(app_client, t)
    vision["leido"] = _leido()
    foto = _JPEG + uuid.uuid4().bytes
    await _manda_foto(t, v, foto)
    await _sql(t.tid, "update pack_commerce_orders set status = 'entregado'")
    [antes] = await _sql(t.tid, "select image_key, image_sha256, extracted from pack_commerce_payment_proofs")
    await _suprimir(t, v.comprador)
    o = await _pedido(t, v.id)
    assert (o.buyer_phone, o.delivery_full_name, o.link_code_hash, o.public_token_hash) == (None, None, None, None)
    await _sin_foto(t, antes)
    otro = await _vinculado(app_client, t, "whatsapp:+573009998877")
    assert (await _manda_foto(t, otro, foto))["resultado"] == "en_revision"


async def test_suprimir_con_un_pago_por_revisar_lo_conserva_todo(app_client, vision) -> None:  # noqa: F811
    t = await _atendida()
    v = await _vinculado(app_client, t)
    await _sql(t.tid, "update pack_commerce_orders set status = 'cancelado'")
    vision["leido"] = _leido()
    assert (await _manda_foto(t, v))["resultado"] == "en_revision"
    for quien in (v.chat.cliente, v.comprador):
        r = await _suprimir(t, quien)
        assert r.tablas == {} and "pago por revisar" in r.conservado["pack_commerce_orders"]
    o = await _pedido(t, v.id)
    assert o.buyer_phone and o.linked_at
    # Coincide pero el pedido está cerrado: un solo aviso, y no dice que sigue apartado.
    filas = await _sql(t.tid, "select body from notifications where dedupe_key like 'pago_por_revisar:%'")
    assert len(filas) == 1 and "apartados" not in filas[0].body


async def test_la_misma_foto_en_otro_pedido_en_curso_no_se_borra(app_client, vision) -> None:  # noqa: F811
    from core import almacenamiento

    t = await _atendida()
    a = await _vinculado(app_client, t)
    vision["leido"] = _leido()
    foto = _JPEG + uuid.uuid4().bytes
    await _manda_foto(t, a, foto)
    await _sql(t.tid, "update pack_commerce_orders set status = 'entregado'")
    p = await _comprado(app_client, t, **TRANSFIERE)
    assert "error" not in await _vincula(t, a.chat, await _mensaje_del_enlace(app_client, t, p))
    b = SimpleNamespace(id=p.fila.id, chat=a.chat)
    assert (await _manda_foto(t, b, foto))["resultado"] == "en_revision"
    await _suprimir(t, a.chat.cliente)
    [c] = await _sql(t.tid, "select image_key from pack_commerce_payment_proofs where order_id = :i", i=b.id)
    assert c.image_key and almacenamiento.abrir(c.image_key) is not None
    assert await _sql(t.tid, "select id from messages where media_url = :k", k=c.image_key)
    [c] = await _sql(t.tid, "select image_key from pack_commerce_payment_proofs where order_id = :i", i=a.id)
    assert c.image_key == ""


async def test_si_un_archivo_no_se_borra_se_puede_repetir(app_client, vision, monkeypatch) -> None:  # noqa: F811
    from core import almacenamiento

    t = await _atendida()
    v = await _vinculado(app_client, t)
    vision["leido"] = _leido()
    await _manda_foto(t, v)
    await _sql(t.tid, "update pack_commerce_orders set status = 'entregado'")
    [antes] = await _sql(t.tid, "select image_key, image_sha256, extracted from pack_commerce_payment_proofs")

    def _no_deja(*_a: Any, **_k: Any) -> None:
        raise PermissionError("disco")

    with monkeypatch.context() as m:
        m.setattr(almacenamiento, "borrar", _no_deja)
        with pytest.raises(RuntimeError):
            await _suprimir(t, v.chat.cliente)
    assert (await _pedido(t, v.id)).linked_at
    await _suprimir(t, v.chat.cliente)
    await _sin_foto(t, antes)


async def test_un_borrado_a_medias_se_completa_al_repetirlo(app_client, vision, monkeypatch) -> None:  # noqa: F811
    """Se borra una copia y falla la siguiente: el original es el último, y con él la repetición encuentra lo que falta."""
    from core import almacenamiento

    t = await _atendida()
    v = await _vinculado(app_client, t)
    vision["leido"] = _leido()
    foto = _JPEG + uuid.uuid4().bytes
    for _ in range(3):
        await _manda_foto(t, v, foto)
    await _sql(t.tid, "update messages set media_transcription = 'Comprobante de Ana Ruiz' where media_url is not null")
    await _sql(t.tid, "update pack_commerce_orders set status = 'entregado', payment_status_reason = 'Pagó Ana Ruiz'")
    [antes] = await _sql(t.tid, "select image_key, image_sha256, extracted from pack_commerce_payment_proofs")
    claves = [f.media_url for f in await _sql(t.tid, "select media_url from messages where media_url is not null")]
    assert len(set(claves)) == 3
    borrar, hechos = almacenamiento.borrar, []

    def _solo_uno(clave: str, **k: Any) -> None:
        if hechos:
            raise PermissionError("disco")
        hechos.append(clave)
        borrar(clave, **k)

    with monkeypatch.context() as m:
        m.setattr(almacenamiento, "borrar", _solo_uno)
        with pytest.raises(RuntimeError):
            await _suprimir(t, v.chat.cliente)
    assert hechos != [antes.image_key] and almacenamiento.abrir(antes.image_key) is not None
    assert await _sql(t.tid, "select id from messages where media_transcription is not null") == []
    await _suprimir(t, v.chat.cliente)
    await _sin_foto(t, antes)
    assert [c for c in claves if almacenamiento.abrir(c) is not None] == []
    assert (await _pedido(t, v.id)).payment_status_reason is None


async def test_suprimir_mientras_se_lee_la_foto_no_deja_comprobante(app_client, vision, monkeypatch) -> None:  # noqa: F811
    from pack_commerce import comprobar_transferencia as ct

    t = await _atendida()
    v = await _vinculado(app_client, t)
    await _sql(t.tid, "update pack_commerce_orders set status = 'entregado'")
    vision["leido"] = _leido()
    leer = ct._leer_archivo

    async def _y_suprimen(clave: str) -> Any:
        contenido = await leer(clave)
        await _suprimir(t, v.chat.cliente)
        return contenido

    monkeypatch.setattr(ct, "_leer_archivo", _y_suprimen)
    assert (await _manda_foto(t, v))["error"] == "pedido_no_encontrado"
    assert await _sql(t.tid, "select id from pack_commerce_payment_proofs") == []


async def test_reabrir_por_el_panel_viejo_no_pierde_unidades(app_client, monkeypatch) -> None:
    """Esa ruta atrapa el error dentro de la sesión: sin deshacer, confirmaría el stock que ya había apartado."""
    from pack_commerce import module

    t = await _atendida()
    v = await _vinculado(app_client, t)
    await _sql(t.tid, "update pack_commerce_orders set status = 'cancelado'")

    async def _choca(session: Any, order: Any, *_a: Any, **_k: Any) -> None:
        order.payment_status_reason = "a medias"
        await session.flush()
        raise module.EstadoNoPermitido("conversation_busy", "ocupada")

    async def _admin(_r: Any) -> Any:
        return SimpleNamespace(id=None)

    monkeypatch.setattr(module, "cambiar_estado", _choca)
    monkeypatch.setattr(module, "_require_admin", _admin)
    from core.shared.tenant import tenant_scope

    async with tenant_scope(t.tid):
        r = await module.order_update_status(None, v.id, status="abierto")  # type: ignore[arg-type]
    assert "flash_type=danger" in r.headers["location"]
    assert (await _pedido(t, v.id)).payment_status_reason is None


async def test_un_comprobante_incompleto_que_alguien_rechazo_no_avisa_al_vencer(app_client, vision) -> None:  # noqa: F811
    from pack_commerce.vencimiento import vencer_pedidos

    t = await _atendida()
    v = await _vinculado(app_client, t)
    vision["leido"] = _leido(15_000)
    await _manda_foto(t, v)
    await _sql(t.tid, "update pack_commerce_payment_proofs set reviewed_at = now()")
    await _sql(t.tid, "update pack_commerce_orders set expires_at = now() - interval '1 minute'")
    await vencer_pedidos()
    assert (await _pedido(t, v.id)).status == "expirado"
    assert await _sql(t.tid, "select id from notifications where dedupe_key like '%transferencia_incompleta:%'") == []


async def test_un_pago_tardio_no_reabre_un_pedido_sin_datos_del_comprador(app_client, vision) -> None:  # noqa: F811
    from pack_commerce.pagos_pedido import PagoNoPermitido

    t = await _atendida()
    v = await _vinculado(app_client, t)
    await _sql(t.tid, "update pack_commerce_orders set status = 'expirado'")
    await _suprimir(t, v.comprador)
    vision["leido"] = _leido()
    assert (await _manda_foto(t, v))["resultado"] == "en_revision"
    o = await _pedido(t, v.id)
    assert (o.status, o.payment_status) == ("expirado", "en_revision")
    with pytest.raises(PagoNoPermitido) as exc:
        await _resolver_pago(t, v.id, "aceptar_pago")
    assert exc.value.code == "buyer_data_deleted"


async def test_una_transferencia_incompleta_que_vence_avisa_y_conserva_el_monto(app_client, vision) -> None:  # noqa: F811
    from pack_commerce.vencimiento import vencer_pedidos

    t = await _atendida()
    v = await _vinculado(app_client, t)
    vision["leido"] = _leido(15_000)
    assert (await _manda_foto(t, v))["resultado"] == "rechazado"
    await _sql(t.tid, "update pack_commerce_orders set expires_at = now() - interval '1 minute'")
    await vencer_pedidos()
    [aviso] = await _sql(t.tid, "select body from notifications where dedupe_key like 'pago_por_revisar:transferencia_incompleta:%'")
    assert "devuelve el dinero" in aviso.body
    [antes] = await _sql(t.tid, "select image_key, image_sha256, extracted from pack_commerce_payment_proofs")
    await _suprimir(t, v.comprador)
    await _sin_foto(t, antes)


# ------------------------------------------------------------------ el motor
async def test_con_el_motor_el_mensaje_escrito_vincula_y_cambia_de_pedido(app_client, monkeypatch) -> None:
    t = await _atendida()
    a = await _comprado(app_client, t, **TRANSFIERE)
    b = await _comprado(app_client, t, **TRANSFIERE)
    ta, tb = [await _mensaje_del_enlace(app_client, t, p) for p in (a, b)]
    chat = await _chat(t)

    async def _hilo(p, texto: str) -> Any:
        await _escribe(t, chat, texto)
        pasos = [
            ("iniciar_procedimiento", {"procedure_id": PROC}),
            ("vincular_pedido_de_tienda", {}),
            ("consultar_estado_pedido", {"public_order_number": p.cuerpo["numero"]}),
            "¿Es tu pedido? Transfiere y mándame la foto.",
        ]
        if p is b:
            pasos = pasos[1:]
        return await _turno(t.tid, chat.conv, monkeypatch, pasos, texto=texto)

    async def _tarea() -> Any:
        [f] = await _sql(
            t.tid,
            "select stage, slots::text as datos from conversation_tasks where conversation_id = :c and status = 'active'",
            c=chat.conv,
        )
        return f

    g = await _hilo(a, ta)
    assert "vincular_pedido_de_tienda" in str(g.tools), g.resultados
    f = await _tarea()
    assert f.stage == "pedir_comprobante" and str(a.fila.id) in f.datos, g.resultados
    await _sql(t.tid, "update pack_commerce_orders set status = 'cancelado' where id = :i", i=a.fila.id)
    g = await _hilo(b, tb)
    f = await _tarea()
    assert str(b.fila.id) in f.datos and str(a.fila.id) not in f.datos and f.stage == "pedir_comprobante", g.resultados


async def test_el_codigo_que_llega_en_medio_de_otro_pedido_tambien_vincula(app_client, monkeypatch) -> None:
    """Quien ya conversaba tiene otra tarea en foco, y el motor solo ofrece las acciones de su etapa. El agente puede cerrarla,
    abrir la del pago y vincular en el mismo turno. Que el modelo lo haga lo comprueba un journey."""
    pedir = "pack_commerce.tomar_pedido"
    t = await _atendida(procs=[PROC, pedir])
    p = await _comprado(app_client, t, **TRANSFIERE)
    texto, chat = await _mensaje_del_enlace(app_client, t, p), await _chat(t)
    await _escribe(t, chat, "quiero pedir algo")
    await _turno(t.tid, chat.conv, monkeypatch, [("iniciar_procedimiento", {"procedure_id": pedir}), "¿Qué deseas?"], texto="quiero pedir")
    [foco] = await _sql(t.tid, "select procedure_id from conversation_tasks where conversation_id = :c and status = 'active'", c=chat.conv)
    assert foco.procedure_id == pedir
    await _escribe(t, chat, texto)
    pasos = [("cancelar_tarea", {}), ("iniciar_procedimiento", {"procedure_id": PROC}), ("vincular_pedido_de_tienda", {}), "Listo."]
    g = await _turno(t.tid, chat.conv, monkeypatch, pasos, texto=texto)
    assert "vincular_pedido_de_tienda" not in g.tools[0]
    assert (await _pedido(t, p.fila.id)).linked_at, g.resultados


async def test_el_mensaje_escrito_arranca_comprobar_transferencia() -> None:
    from pack_commerce.tienda.transferencia import codigo_de, mensaje_de

    from core.kernel.disparadores import Indice, exponentes_de
    from core.kernel.procedures import de_pack

    indice = Indice(exponentes_de({p.id: p for p in de_pack.cargar("pack_commerce")}))
    primero, segundo = indice.puntuar(mensaje_de(codigo_de(uuid.uuid4())))[:2]
    assert PROC in str(primero) and PROC not in str(segundo), (primero, segundo)
