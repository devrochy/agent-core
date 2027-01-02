"""HU-TDA-07 · ADR-0235 §4 a §6 · Carrito y checkout público de la tienda, contra la BD real."""

from __future__ import annotations

import asyncio
import os
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from _api_helpers import api_headers
from sqlalchemy import text
from test_hu_tda_02_catalogo_publico import (  # noqa: F401
    URL,
    _entorno,
    _negocio,
    _packs_registrados,
    _producto,
    _sql,
)

pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.aislamiento,
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

AVISO = "Usamos tus datos solo para entregar tu pedido."
PANEL = "/api/v1/pack/commerce"


@pytest.fixture(autouse=True)
def turnstile(monkeypatch) -> Any:
    """Acepta cada token una sola vez, como Cloudflare, salvo «malo». Anota con qué host y acción se verificó."""
    from core.config import get_settings
    from core.security import turnstile as t

    visto = SimpleNamespace(usados=[], llamadas=[])

    async def _verificar(token, secret, ip, *, hostnames=None, action=None) -> bool:
        visto.llamadas.append((hostnames, action))
        await asyncio.sleep(0.05)
        if token == "malo" or token in visto.usados:
            return False
        visto.usados.append(token)
        return True

    monkeypatch.setattr(t, "verificar", _verificar)
    monkeypatch.setattr(get_settings(), "tienda_turnstile_site_key", "site-key")
    monkeypatch.setattr(get_settings(), "tienda_turnstile_secret", "secreto")
    monkeypatch.setattr(get_settings(), "tienda_vencimiento_enabled", True)
    return visto


async def _tienda(*, stock: int = 10, precio: int = 20_000, **config: Any) -> SimpleNamespace:
    tid, slug = await _negocio(config={"politicas": {"datos_personales": AVISO}, **config})
    pid, [variante] = await _producto(tid, "Camisa", [{"precio": precio, "stock": stock, "atributos": {"talla": "M"}}])
    return SimpleNamespace(tid=tid, slug=slug, producto=pid, variante=variante)


async def _cotizar(app_client, t, *renglones: tuple[str, int]) -> dict:
    cuerpo = {"renglones": [{"variante_id": v, "cantidad": c} for v, c in renglones or [(t.variante, 1)]]}
    r = await app_client.post(f"{URL}/{t.slug}/cotizar", json=cuerpo)
    assert r.status_code == 200, r.text
    return r.json()


async def _cuerpo(app_client, t, *renglones: tuple[str, int], **cambios: Any) -> dict:
    renglones = renglones or ((t.variante, 1),)
    compra = (await app_client.get(f"{URL}/resolver", params={"host": t.slug})).json()["compra"]
    return {
        "renglones": [{"variante_id": v, "cantidad": c} for v, c in renglones],
        "cotizacion": (await _cotizar(app_client, t, *renglones))["cotizacion"],
        "comprador": {"nombre": "Ana Ruiz", "telefono": "300 111 2233", "direccion": "Calle 1 # 2-3", "ciudad": "Manizales"},
        "entrega": "domicilio",
        "metodo_pago": "efectivo_contraentrega",
        "acepta_datos": True,
        "aviso_version": compra["aviso_version"],
        "turnstile_token": uuid.uuid4().hex,
        **cambios,
    }


async def _pedir(app_client, t, cuerpo: dict, clave: str | None = None):
    return await app_client.post(
        f"{URL}/{t.slug}/pedidos", json=cuerpo, headers={"Idempotency-Key": clave or uuid.uuid4().hex}
    )


async def _comprado(app_client, t, *renglones: tuple[str, int], **cambios: Any) -> SimpleNamespace:
    r = await _pedir(app_client, t, await _cuerpo(app_client, t, *renglones, **cambios))
    assert r.status_code == 201, r.text
    [o] = await _sql(t.tid, "select * from pack_commerce_orders where public_order_number = :n", n=r.json()["numero"])
    return SimpleNamespace(fila=o, cuerpo=r.json())


async def _cuenta(t) -> tuple[int, int, int]:
    [f] = await _sql(
        t.tid,
        "select (select count(*) from customers where channel = 'web'), (select count(*) from pack_commerce_orders), "
        "(select coalesce(sum(stock_quantity), 0) from pack_commerce_inventory)",
    )
    return tuple(int(x) for x in f)


def _codigo(r) -> tuple[int, str]:
    return r.status_code, r.json()["error"]["code"]


# ------------------------------------------------------------------ comprar
async def test_compra_crea_pedido_comprador_autorizacion_y_aviso(app_client, turnstile) -> None:
    from pack_commerce.tienda import checkout, direccion

    from core.datos_cliente.aviso import version_de

    t = await _tienda()
    p = await _comprado(app_client, t, (t.variante, 2))
    o = p.fila
    assert (o.origin, o.status, o.payment_status, o.payment_method) == ("tienda", "abierto", "pendiente", "efectivo_contraentrega")
    assert (float(o.total), o.buyer_phone, o.delivery_city) == (40_000, "+573001112233", "Manizales")
    assert o.conversation_id is None and o.expires_at is not None and o.buyer_customer_id == o.customer_id
    assert set(p.cuerpo) == {"numero", "estado", "moneda", "total", "entrega", "metodo_pago", "vence_en", "token"}
    # En la base solo está la huella del token.
    assert o.public_token_hash == checkout.huella_del_token(p.cuerpo["token"]) and len(p.cuerpo["token"]) == 64
    [c] = await _sql(t.tid, "select * from customers where id = :c", c=o.customer_id)
    assert (c.channel, c.contact_phone, c.provisional, c.cuenta_en_cuota) == ("web", None, True, False)
    assert c.attributes["phone"] == "+573001112233"
    [k] = await _sql(t.tid, "select * from customer_consents where customer_id = :c", c=o.customer_id)
    assert (k.proposito, k.estado, k.origen, k.version_aviso) == ("tratamiento_datos", "otorgado", "tienda", version_de(AVISO))
    [i] = await _sql(t.tid, "select * from pack_commerce_order_items where order_id = :o", o=o.id)
    assert (i.quantity, i.stock_descontado, float(i.unit_price), i.description) == (2, 2, 20_000, "Camisa (talla: M)")
    assert await _cuenta(t) == (1, 1, 8)
    [a] = await _sql(t.tid, "select title, body from notifications where dedupe_key = :d", d=f"pedido_nuevo:{o.id}")
    assert a.title == "Pedido nuevo en tu tienda" and "Confírmalo" in a.body
    assert turnstile.llamadas == [([direccion.url_de(t.slug)], "pedido")]


async def test_con_un_enlace_de_vista_previa_no_se_compra(app_client) -> None:
    """HU-TDA-11: el mismo cuerpo que compra en la tienda publicada no crea nada con el token de una vista previa."""
    from pack_commerce.tienda import vista_previa

    t = await _tienda()
    [v] = await _sql(t.tid, "select id, storefront_id from pack_commerce_storefront_versions")
    token = vista_previa.enlace(vista_previa.Permiso(t.tid, v.storefront_id, v.id))[0].rpartition("/")[2]
    cuerpo = await _cuerpo(app_client, t)
    cabeceras = {"Idempotency-Key": uuid.uuid4().hex, "X-Vista-Previa": token}
    r = await app_client.post(f"{URL}/vista-previa/pedidos", json=cuerpo, headers=cabeceras)
    assert r.status_code == 404, r.text
    assert await _cuenta(t) == (0, 0, 10)
    assert (await _pedir(app_client, t, cuerpo)).status_code == 201


@pytest.mark.parametrize("campo", ["precio", "total", "descuento"])
@pytest.mark.parametrize("donde", ["cuerpo", "renglon"])
async def test_un_cuerpo_con_dinero_se_rechaza(app_client, campo, donde) -> None:
    t = await _tienda()
    cuerpo = await _cuerpo(app_client, t)
    (cuerpo if donde == "cuerpo" else cuerpo["renglones"][0])[campo] = 1
    assert _codigo(await _pedir(app_client, t, cuerpo)) == (422, "validation_error")
    assert await _cuenta(t) == (0, 0, 10)


async def test_si_cambia_el_precio_se_ve_y_se_acepta_antes(app_client) -> None:
    t = await _tienda()
    cuerpo = await _cuerpo(app_client, t)
    await _sql(t.tid, "update pack_commerce_product_variants set price = 25000")
    r = await _pedir(app_client, t, cuerpo)
    assert _codigo(r) == (409, "cambio_el_precio")
    nueva = r.json()["error"]["details"]["cotizacion"]
    assert nueva["total"] == "25000.00" and await _cuenta(t) == (0, 0, 10)
    r = await _pedir(app_client, t, {**cuerpo, "cotizacion": nueva["cotizacion"], "turnstile_token": "otro"})
    assert r.status_code == 201 and r.json()["total"] == "25000.00"


async def test_ultima_unidad_la_obtiene_uno_y_el_otro_ve_que_se_agoto(app_client) -> None:
    t = await _tienda(stock=1)
    _, [sobra] = await _producto(t.tid, "Gorra", [{"stock": 5}])
    cuerpos = [await _cuerpo(app_client, t, (t.variante, 1), (sobra, 1)) for _ in range(2)]
    rs = await asyncio.gather(*[_pedir(app_client, t, c) for c in cuerpos])
    assert sorted(r.status_code for r in rs) == [201, 409]
    [perdio] = [r for r in rs if r.status_code == 409]
    assert _codigo(perdio)[1] == "renglones_no_disponibles"
    renglones = perdio.json()["error"]["details"]["cotizacion"]["renglones"]
    assert {r["variante_id"]: r["estado"] for r in renglones} == {t.variante: "sin_unidades", sobra: "ok"}
    assert "disponible" not in str(perdio.json()["error"]["details"]).replace("no_disponible", "")
    assert await _cuenta(t) == (1, 1, 4)


async def test_se_informan_todos_los_agotados_aunque_otra_venta_gane_la_carrera(app_client) -> None:
    """El stock se acaba entre leer el precio y descontar: el mostrador vende con la fila bloqueada."""
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    t = await _tienda(stock=1)
    _, [otra] = await _producto(t.tid, "Gorra", [{"stock": 1}])
    cuerpo = await _cuerpo(app_client, t, (t.variante, 1), (otra, 1))
    async with tenant_scope(t.tid), get_session() as s:
        await s.execute(text("update pack_commerce_inventory set stock_quantity = 0"))
        espera = asyncio.create_task(_pedir(app_client, t, cuerpo))
        await asyncio.sleep(0.6)
        assert not espera.done()
    r = await espera
    assert _codigo(r) == (409, "renglones_no_disponibles")
    assert {x["estado"] for x in r.json()["error"]["details"]["cotizacion"]["renglones"]} == {"sin_unidades"}
    assert await _cuenta(t) == (0, 0, 0)


async def test_doble_clic_deja_un_solo_pedido(app_client) -> None:
    t = await _tienda()
    cuerpo, clave = await _cuerpo(app_client, t), uuid.uuid4().hex
    rs = await asyncio.gather(*[_pedir(app_client, t, cuerpo, clave) for _ in range(4)])
    assert [r.status_code for r in rs].count(201) == 1
    assert all(r.status_code in (200, 201) or _codigo(r) == (409, "en_curso") for r in rs)
    # El reintento trae el mismo token de Turnstile, ya gastado, y aun así recibe su pedido con el mismo token público.
    r = await _pedir(app_client, t, cuerpo, clave)
    [creado] = [x for x in rs if x.status_code == 201]
    assert r.status_code == 200 and r.json() == creado.json()
    assert await _cuenta(t) == (1, 1, 9)
    otro = {**cuerpo, "comprador": {**cuerpo["comprador"], "nombre": "Otra persona"}}
    assert _codigo(await _pedir(app_client, t, otro, clave)) == (409, "idempotency_key_en_uso")


@pytest.mark.parametrize(
    ("cambios", "esperado"),
    [
        ({"acepta_datos": False}, (422, "validation_error")),
        ({"turnstile_token": ""}, (422, "validation_error")),
        ({"turnstile_token": "malo"}, (403, "turnstile_failed")),
        ({"aviso_version": "viejo"}, (409, "aviso_cambio")),
        ({"metodo_pago": "transferencia"}, (409, "metodo_no_disponible")),
        ({"comprador": {"nombre": "Ana", "telefono": "3001112233"}}, (422, "faltan_datos")),
        ({"comprador": {"nombre": "Ana", "telefono": "3001112233", "correo": "peña@gmail.com"}}, (422, "validation_error")),
        ({"comprador": {"nombre": "Ana", "telefono": "12"}, "entrega": "recoger_en_tienda"}, (422, "validation_error")),
    ],
)
async def test_sin_un_requisito_no_se_crea_nada(app_client, cambios, esperado) -> None:
    t = await _tienda()
    assert _codigo(await _pedir(app_client, t, await _cuerpo(app_client, t, **cambios))) == esperado
    assert await _cuenta(t) == (0, 0, 10)


@pytest.mark.parametrize(
    "retiro",
    ["update pack_commerce_products set deleted_at = now()", "update pack_commerce_product_variants set active = false"],
)
async def test_un_producto_retirado_se_rechaza(app_client, retiro) -> None:
    t = await _tienda()
    cuerpo = await _cuerpo(app_client, t)
    await _sql(t.tid, retiro)
    r = await _pedir(app_client, t, cuerpo)
    assert _codigo(r) == (409, "renglones_no_disponibles")
    [x] = r.json()["error"]["details"]["cotizacion"]["renglones"]
    assert (x["estado"], x["nombre"]) == ("no_disponible", None)
    assert await _cuenta(t) == (0, 0, 10)


async def test_recoger_no_pide_ni_guarda_direccion(app_client) -> None:
    t = await _tienda()
    p = await _comprado(app_client, t, entrega="recoger_en_tienda")
    assert (p.fila.delivery_address, p.fila.delivery_city) == (None, None)


# ------------------------------------------------------------------ abuso
async def test_tope_de_pedidos_sin_confirmar_por_tienda(app_client, monkeypatch) -> None:
    from pack_commerce.tienda import publica

    from core.plugin_manager import plugin_manager
    from core.shared.tenant import tenant_scope

    t = await _tienda()
    async with tenant_scope(t.tid):
        await plugin_manager.save_config("pack_commerce", {"tienda_max_sin_confirmar": 2})
    monkeypatch.setattr(publica, "client_ip", lambda _r: f"ip-{uuid.uuid4().hex}")  # cada pedido desde otra IP
    cuerpos = [await _cuerpo(app_client, t) for _ in range(4)]
    rs = await asyncio.gather(*[_pedir(app_client, t, c) for c in cuerpos])
    assert sorted(r.status_code for r in rs) == [201, 201, 429, 429]
    assert await _cuenta(t) == (2, 2, 8)
    assert len(await _sql(t.tid, "select 1 from notifications where dedupe_key like 'tienda_llena:%'")) == 1
    # Vencidos pero sin cerrar siguen apartando stock: ocupan el tope.
    await _sql(t.tid, "update pack_commerce_orders set expires_at = now() - interval '1 hour'")
    assert (await _pedir(app_client, t, await _cuerpo(app_client, t))).status_code == 429
    await _sql(t.tid, "update pack_commerce_orders set confirmed_at = now()")  # confirmados, ya no ocupan el tope
    assert (await _pedir(app_client, t, await _cuerpo(app_client, t))).status_code == 201


@pytest.mark.parametrize(("mismo", "caben"), [("telefono", 3), ("ip", 5)])
async def test_una_persona_no_acapara_los_pedidos_de_la_tienda(app_client, monkeypatch, mismo, caben) -> None:
    from pack_commerce.tienda import publica

    t = await _tienda()
    if mismo == "telefono":
        monkeypatch.setattr(publica, "client_ip", lambda _r: f"ip-{uuid.uuid4().hex}")
    estados = []
    for i in range(caben + 1):
        cuerpo = await _cuerpo(app_client, t)
        if mismo == "ip":
            cuerpo["comprador"]["telefono"] = f"300111220{i}"
        estados.append(await _pedir(app_client, t, cuerpo))
    assert [r.status_code for r in estados[:-1]] == [201] * caben
    assert _codigo(estados[-1]) == (429, "pedidos_sin_confirmar")
    assert await _cuenta(t) == (caben, caben, 10 - caben)
    [o] = await _sql(t.tid, "select custom from pack_commerce_orders limit 1")
    assert len(o.custom["origen"]) == 32


async def test_un_pedido_no_aparta_todo_el_inventario(app_client) -> None:
    from core.plugin_manager import plugin_manager
    from core.shared.tenant import tenant_scope

    t = await _tienda(stock=999)
    assert (await _pedir(app_client, t, await _cuerpo(app_client, t, (t.variante, 50)))).status_code == 201
    # El negocio lo cambia, y la tienda lo sabe antes de pedir.
    async with tenant_scope(t.tid):
        await plugin_manager.save_config("pack_commerce", {"tienda_max_unidades": 120})
    assert (await app_client.get(f"{URL}/resolver", params={"host": t.slug})).json()["compra"]["max_unidades"] == 120
    assert (await _pedir(app_client, t, await _cuerpo(app_client, t, (t.variante, 120)))).status_code == 201
    async with tenant_scope(t.tid):
        await plugin_manager.save_config("pack_commerce", {})
    cuerpo = await _cuerpo(app_client, t)
    cuerpo["renglones"][0]["cantidad"] = 51
    assert _codigo(await _pedir(app_client, t, cuerpo)) == (422, "demasiadas_unidades")
    r = await app_client.post(f"{URL}/{t.slug}/cotizar", json={"renglones": cuerpo["renglones"]})
    assert _codigo(r) == (422, "demasiadas_unidades")


async def test_un_cuerpo_enorme_se_corta(app_client) -> None:
    t = await _tienda()
    r = await app_client.post(f"{URL}/{t.slug}/cotizar", content=b" " * 70_000, headers={"content-type": "application/json"})
    assert _codigo(r) == (413, "cuerpo_muy_grande")


async def test_cupo_por_ip_y_sin_redis_no_se_crea(app_client, monkeypatch) -> None:
    from pack_commerce.tienda import publica

    t = await _tienda()
    cuerpo = await _cuerpo(app_client, t, turnstile_token="malo")
    monkeypatch.setattr(publica, "_PEDIDOS", 2)
    assert [(await _pedir(app_client, t, cuerpo)).status_code for _ in range(3)] == [403, 403, 429]

    async def _sin_redis(*_a, fail_closed=False, **_k) -> bool:
        return fail_closed

    monkeypatch.setattr(publica.rate_limit, "hit", _sin_redis)
    assert (await _pedir(app_client, t, await _cuerpo(app_client, t))).status_code == 429
    assert await _cuenta(t) == (0, 0, 10)


# ------------------------------------------------------------------ solo vitrina
async def _publicar_sin_aviso(t) -> None:
    from pack_commerce.tienda import servicio
    from pack_commerce.tienda.configuracion import PoliticasTienda, leer

    from core.shared.tenant import tenant_scope

    async with tenant_scope(t.tid):
        e = await servicio.estado(t.tid)
        config = leer(e.publicada.config, 1).model_copy(update={"politicas": PoliticasTienda()})
        e = await servicio.guardar_borrador(t.tid, config, lock_version=e.tienda.lock_version, autor=None)
        await servicio.publicar(t.tid, e.borrador.id, lock_version=e.tienda.lock_version, autor=None)


@pytest.mark.parametrize("motivo", ["mora", "free", "sin_turnstile", "sin_vencimiento", "sin_aviso", "sin_contraentrega"])
async def test_solo_vitrina_se_ve_el_catalogo_y_no_se_compra(app_client, monkeypatch, motivo) -> None:
    from core.billing import enforcement, features_del_plan
    from core.config import get_settings

    t = await _tienda()
    cuerpo = await _cuerpo(app_client, t)

    async def _no(*_a, **_k) -> bool:
        return False

    if motivo == "mora":
        monkeypatch.setattr(enforcement, "is_tenant_operational", _no)
    elif motivo == "free":
        monkeypatch.setattr(features_del_plan, "tienda_del_negocio", _no)
    elif motivo == "sin_turnstile":
        monkeypatch.setattr(get_settings(), "tienda_turnstile_secret", "")
    elif motivo == "sin_vencimiento":
        monkeypatch.setattr(get_settings(), "tienda_vencimiento_enabled", False)
    elif motivo == "sin_aviso":
        await _publicar_sin_aviso(t)
    else:
        await _sql(t.tid, "update payment_types set enabled = false where kind = 'contra_entrega'")
    r = await app_client.get(f"{URL}/resolver", params={"host": t.slug})
    assert r.status_code == 200 and r.json()["compra"] is None
    assert (await app_client.get(f"{URL}/{t.slug}/catalogo")).status_code == 200
    assert _codigo(await _pedir(app_client, t, cuerpo)) == (409, "compra_no_disponible")
    r = await app_client.post(f"{URL}/{t.slug}/cotizar", json={"renglones": cuerpo["renglones"]})
    assert _codigo(r) == (409, "compra_no_disponible")
    assert await _cuenta(t) == (0, 0, 10)


# ------------------------------------------------------------------ aislamiento
async def test_nada_cruza_entre_dos_tiendas(app_client) -> None:
    a, b = await _tienda(), await _tienda()
    ajena = await _cotizar(app_client, b, (a.variante, 1))
    assert [r["estado"] for r in ajena["renglones"]] == ["no_disponible"] and "Camisa" not in str(ajena)
    cuerpo = await _cuerpo(app_client, a)
    assert _codigo(await _pedir(app_client, b, cuerpo)) == (409, "renglones_no_disponibles")
    clave = uuid.uuid4().hex
    assert (await _pedir(app_client, a, {**cuerpo, "turnstile_token": "nuevo"}, clave)).status_code == 201
    # La misma clave en otra tienda es otro pedido: no devuelve el ajeno.
    r = await _pedir(app_client, b, await _cuerpo(app_client, b), clave)
    assert r.status_code == 201 and await _cuenta(a) == (1, 1, 9) and await _cuenta(b) == (1, 1, 9)
    [o] = await _sql(a.tid, "select id from pack_commerce_orders")
    assert (await app_client.get(f"{PANEL}/orders/{o.id}", headers=await _panel(app_client, b))).status_code == 404


# ------------------------------------------------------------------ cuota y visibilidad
async def _panel(app_client, t) -> dict:
    return await api_headers(app_client, t.tid)


async def _clientes(t) -> int:
    from core.billing.metrics import count_metric

    return await count_metric(t.tid, "clientes", period_start=None)


async def _confirmar(app_client, t, order_id) -> None:
    r = await app_client.post(f"{PANEL}/orders/{order_id}/confirm", json={}, headers=await _panel(app_client, t))
    assert r.status_code == 200, r.text


async def test_repetir_el_envio_de_uno_ya_confirmado_no_dice_que_vence(app_client) -> None:
    t = await _tienda()
    cuerpo, clave = await _cuerpo(app_client, t), str(uuid.uuid4())
    primero = await _pedir(app_client, t, cuerpo, clave)
    assert primero.status_code == 201 and primero.json()["vence_en"]
    [o] = await _sql(t.tid, "select id from pack_commerce_orders")
    await _confirmar(app_client, t, o.id)
    otra_vez = await _pedir(app_client, t, cuerpo, clave)
    assert otra_vez.json() == {**primero.json(), "vence_en": None}


async def test_cuenta_una_sola_vez_al_confirmar(app_client) -> None:
    t = await _tienda()
    primero, segundo = await _comprado(app_client, t), await _comprado(app_client, t)
    assert await _clientes(t) == 0
    # Dos pedidos del mismo teléfono, confirmados a la vez: cuenta uno.
    await asyncio.gather(_confirmar(app_client, t, primero.fila.id), _confirmar(app_client, t, segundo.fila.id))
    assert await _clientes(t) == 1
    filas = await _sql(t.tid, "select provisional, cuenta_en_cuota from customers where channel = 'web'")
    assert sorted((f.provisional, f.cuenta_en_cuota) for f in filas) == [(False, False), (False, True)]


@pytest.mark.parametrize(
    ("canal", "externo", "telefono", "cuentan"),
    [
        ("whatsapp", "whatsapp:+573001112233", None, 1),
        ("manual", "3001112233", None, 1),
        ("webchat", "webchat:x", "300 111 2233", 1),
        ("whatsapp", "whatsapp:573001112233@lid", None, 2),  # un @lid no es un teléfono
        ("whatsapp", "whatsapp:+573009998877", None, 2),
    ],
)
async def test_telefono_que_ya_cuenta_no_suma_ni_une_clientes(app_client, canal, externo, telefono, cuentan) -> None:
    t = await _tienda()
    await _sql(
        t.tid,
        "insert into customers (id, tenant_id, channel, external_id, contact_phone, name, attributes, bot_paused, created_at) "
        "values (gen_random_uuid(), :t, :c, :e, :p, 'Persona Real', '{}', false, now())",
        c=canal, e=externo, p=telefono,
    )
    p = await _comprado(app_client, t)
    assert "Persona Real" not in str(p.cuerpo)
    await _confirmar(app_client, t, p.fila.id)
    assert await _clientes(t) == cuentan
    assert len(await _sql(t.tid, "select 1 from customers where deleted_at is null")) == 2


async def test_pagar_tambien_cuenta(app_client) -> None:
    from pack_commerce.pagos_pedido import resolver_pago
    from pack_commerce.vivos import pedido_vivo

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    t = await _tienda()
    p = await _comprado(app_client, t)
    async with tenant_scope(t.tid), get_session() as s:
        await resolver_pago(s, await pedido_vivo(s, p.fila.id, t.tid, bloquear=True), "marcar_pagado", nota="x")
    assert await _clientes(t) == 1


async def _se_ve(app_client, t, customer_id) -> dict[str, bool]:
    from pack_commerce.module import _leads_list

    from core.shared.tenant import tenant_scope

    h = await _panel(app_client, t)
    lista = await app_client.get("/api/v1/admin/leads", headers=h)
    ficha = await app_client.get(f"/api/v1/admin/leads/{customer_id}", headers=h)
    busqueda = await app_client.get("/api/v1/search", params={"q": "Ana Ruiz"}, headers=h)
    sync = await app_client.get("/api/v1/sync/clientes", headers=h)
    assert sync.status_code == 200, sync.text
    assert lista.status_code == 200 and busqueda.status_code == 200, (lista.text, busqueda.text)
    async with tenant_scope(t.tid):
        ssr = await _leads_list()
        kpis = await _kpis(t.tid)
    return {
        "lista": str(customer_id) in lista.text,
        "ficha": ficha.status_code == 200,
        "busqueda": str(customer_id) in busqueda.text,
        "ssr": str(customer_id) in str(ssr),
        "app": str(customer_id) in sync.text,
        "clientes_nuevos": kpis["clientes_nuevos"] == 1,
        "por_despachar": kpis["por_despachar"] == 1,
    }


async def _kpis(tid) -> dict[str, float]:
    from pack_commerce import resumen

    from core.metricas.resumen_agentes import periodo

    return {k.id: float(k.valor or 0) for k in await resumen.kpis(tid, periodo())}


async def test_el_comprador_no_aparece_hasta_que_se_confirma(app_client) -> None:
    t = await _tienda()
    p = await _comprado(app_client, t)
    cid = p.fila.customer_id
    assert not any((await _se_ve(app_client, t, cid)).values())
    h = await _panel(app_client, t)
    [en_lista] = (await app_client.get(f"{PANEL}/orders", headers=h)).json()
    assert en_lista["awaiting_confirmation"] and "3001112233" not in str(en_lista) and "buyer_phone" not in en_lista
    detalle = (await app_client.get(f"{PANEL}/orders/{p.fila.id}", headers=h)).json()
    assert (detalle["buyer_phone"], detalle["customer_visible"]) == ("+573001112233", False)
    await _confirmar(app_client, t, p.fila.id)
    assert all((await _se_ve(app_client, t, cid)).values())
    assert (await app_client.get(f"{PANEL}/orders/{p.fila.id}", headers=h)).json()["customer_visible"]


async def test_sale_en_la_app_aunque_ya_hubiera_sincronizado(app_client) -> None:
    from datetime import UTC, datetime

    t = await _tienda()
    p = await _comprado(app_client, t)
    cursor, h = datetime.now(UTC).isoformat(), await _panel(app_client, t)
    await _confirmar(app_client, t, p.fila.id)
    r = await app_client.get("/api/v1/sync/clientes", params={"cursor": cursor}, headers=h)
    assert str(p.fila.customer_id) in r.text
    assert r.text.count("tienda:") == 1 and p.fila.customer_id and "tienda:" + "0" * 32 not in r.text


async def test_muchas_compras_a_la_vez_no_agotan_las_conexiones(app_client, monkeypatch) -> None:
    from pack_commerce.tienda import publica

    t = await _tienda(stock=99)
    monkeypatch.setattr(publica, "client_ip", lambda _r: f"ip-{uuid.uuid4().hex}")
    base = await _cuerpo(app_client, t)
    cuerpos = [
        {**base, "turnstile_token": uuid.uuid4().hex, "comprador": {**base["comprador"], "telefono": f"30011122{i:02}"}}
        for i in range(25)
    ]
    rs = await asyncio.wait_for(asyncio.gather(*[_pedir(app_client, t, c) for c in cuerpos]), 25)
    creados = [r.status_code for r in rs].count(201)
    assert creados >= 10 and all(r.status_code == 201 or _codigo(r) == (409, "en_curso") for r in rs)
    assert await _cuenta(t) == (creados, creados, 99 - creados)


async def test_revocar_los_datos_los_encuentra(app_client) -> None:
    from core.db.session import get_session
    from core.memory import facts
    from core.shared.tenant import tenant_scope

    t = await _tienda()
    p = await _comprado(app_client, t)
    async with tenant_scope(t.tid), get_session() as s:
        assert "phone" in await facts.retirar_hechos(s, tenant_id=t.tid, customer_id=p.fila.customer_id)


async def test_comprar_no_autoriza_promociones(app_client) -> None:
    from core.db.session import get_session
    from core.marketing import tiene_consentimiento
    from core.shared.tenant import tenant_scope

    t = await _tienda()
    p = await _comprado(app_client, t)
    async with tenant_scope(t.tid), get_session() as s:
        assert not await tiene_consentimiento(s, t.tid, p.fila.customer_id)


# ------------------------------------------------------------------ evento, factura y supresión
async def test_la_factura_pide_sus_datos_en_el_checkout_y_sale_a_nombre_del_comprador(app_client) -> None:
    from pack_commerce.foto_pedido import construir_foto
    from pack_commerce.vivos import pedido_vivo
    from test_pack_invoicing_factura import _config, _evento, _una

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    t = await _tienda()
    await _config(t.tid, mode="automatico", provider="proveedor_x", credenciales={"api_key": "clave-ficticia-0001"}, allow_final_consumer=False)
    assert _codigo(await _pedir(app_client, t, await _cuerpo(app_client, t))) == (422, "faltan_datos")
    comprador = {
        "nombre": "Ana Ruiz", "telefono": "3001112233", "direccion": "Calle 1", "ciudad": "Manizales",
        "correo": "ana@example.com", "tipo_documento": "cc", "documento": "1053800000",
    }
    p = await _comprado(app_client, t, comprador=comprador)
    async with tenant_scope(t.tid), get_session() as s:
        foto = await construir_foto(s, await pedido_vivo(s, p.fila.id, t.tid))
    await _evento(t.tid, "order.delivered", foto)
    f = await _una(t.tid)
    assert f.status == "emitiendo", f.status
    assert "1053800000" in str(f.customer_data) and "Ana Ruiz" in str(f.customer_data)


async def test_con_consumidor_final_no_se_piden_y_la_factura_no_espera(app_client) -> None:
    from pack_commerce.foto_pedido import construir_foto
    from pack_commerce.vivos import pedido_vivo
    from test_pack_invoicing_factura import _config, _evento, _una

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    t = await _tienda()
    await _config(t.tid, mode="automatico", provider="proveedor_x", credenciales={"api_key": "clave-ficticia-0001"}, allow_final_consumer=True)
    p = await _comprado(app_client, t)
    async with tenant_scope(t.tid), get_session() as s:
        foto = await construir_foto(s, await pedido_vivo(s, p.fila.id, t.tid))
    await _evento(t.tid, "order.delivered", foto)
    f = await _una(t.tid)
    assert f.status == "emitiendo" and f.customer_data["tax_regime"] == "consumidor_final"


async def test_el_evento_dice_tienda_y_no_lleva_datos_personales(app_client) -> None:
    from pack_commerce.foto_pedido import construir_foto
    from pack_commerce.vivos import pedido_vivo

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    t = await _tienda()
    p = await _comprado(app_client, t)
    async with tenant_scope(t.tid), get_session() as s:
        foto = await construir_foto(s, await pedido_vivo(s, p.fila.id, t.tid))
    assert (foto["snapshot"], foto["channel"], foto["conversation_id"]) == ("order/1", "tienda", "")
    assert foto["fiscal_customer_id"] == str(p.fila.customer_id)
    assert not [d for d in ("Ana", "3001112233", "Calle 1") if d in str(foto)]


async def test_se_olvida_a_quien_nunca_se_confirmo(app_client) -> None:
    from datetime import UTC, datetime, timedelta

    from pack_commerce.suprimir import olvidar_provisionales

    from core.shared.tenant import tenant_scope

    t = await _tienda()
    vencido, abierto, cliente = [await _comprado(app_client, t) for _ in range(3)]
    await _confirmar(app_client, t, cliente.fila.id)
    await _sql(t.tid, "update pack_commerce_orders set status = 'expirado' where id = :o", o=vencido.fila.id)
    ahora = datetime.now(UTC)
    async with tenant_scope(t.tid):
        assert await olvidar_provisionales(t.tid, ahora=ahora + timedelta(days=14)) == 0
        assert await olvidar_provisionales(t.tid, ahora=ahora + timedelta(days=16)) == 1
        assert await olvidar_provisionales(t.tid, ahora=ahora + timedelta(days=16)) == 0
    filas = {f.id: f for f in await _sql(t.tid, "select * from customers where channel = 'web'")}
    ido = filas[vencido.fila.customer_id]
    assert (ido.name, ido.attributes) == (None, {}) and ido.deleted_at is not None
    assert all(filas[p.fila.customer_id].name == "Ana Ruiz" for p in (abierto, cliente))
    [o] = await _sql(t.tid, "select * from pack_commerce_orders where id = :o", o=vencido.fila.id)
    h = await _panel(app_client, t)
    lista = await app_client.get(f"{PANEL}/orders", headers=h)
    assert lista.status_code == 200 and str(o.id) in lista.text, lista.text
    detalle = await app_client.get(f"{PANEL}/orders/{o.id}", headers=h)
    assert detalle.status_code == 200 and detalle.json()["buyer_phone"] is None, detalle.text
    # Sin datos no hay a quién entregarle: no se ofrece reabrirlo ni se puede.
    assert detalle.json()["can_reopen_and_confirm"] is False
    r = await app_client.post(f"{PANEL}/orders/{o.id}/confirm", json={"reabrir": True}, headers=h)
    assert _codigo(r) == (409, "buyer_data_deleted")
    assert o.buyer_phone is None and not {"origen", "huella"} & set(o.custom) and float(o.total) == 20_000


async def test_un_error_al_guardar_no_lleva_datos_del_comprador_a_sentry(app_client, monkeypatch) -> None:
    """Un fallo real dentro de la compra, con las variables de cada función propia pasadas por el filtro."""
    import sys

    from pack_commerce import skills
    from pack_commerce.tienda import checkout, comprador, publica

    from core.observability.sentry_setup import _event_scrubber

    t = await _tienda()
    cuerpo, marcos = await _cuerpo(app_client, t), []
    propios = {m.__file__ for m in (checkout, comprador, publica)}

    async def _falla(*_a, **_k):
        marco = sys._getframe(1)
        while marco:
            if marco.f_code.co_filename in propios:
                # Como Sentry: un `dict` se recorre y lo demás va como texto.
                marcos.append({k: v if isinstance(v, dict) else repr(v) for k, v in marco.f_locals.items()})
            marco = marco.f_back
        raise RuntimeError("x")

    for donde, nombre in ((skills, "_avisar_pedido_nuevo"), (comprador.facts, "escribir_hechos")):
        with monkeypatch.context() as m:
            m.setattr(donde, nombre, _falla)
            with pytest.raises(RuntimeError):
                await _pedir(app_client, t, {**cuerpo, "turnstile_token": uuid.uuid4().hex})
    assert len(marcos) >= 6
    evento = {"exception": {"values": [{"stacktrace": {"frames": [{"vars": m} for m in marcos]}}]}}
    _event_scrubber().scrub_event(evento)
    assert not [d for d in ("Ana Ruiz", "3001112233", "Calle 1", "Manizales") if d in str(evento)]


async def test_suprimir_conserva_lo_que_esta_en_curso(app_client) -> None:
    from pack_commerce.suprimir import suprimir_titular

    from core.shared.tenant import tenant_scope

    t = await _tienda()
    p = await _comprado(app_client, t)
    async with tenant_scope(t.tid):
        r = await suprimir_titular(t.tid, p.fila.customer_id)
    assert (dict(r.tablas), list(r.conservado)) == ({}, ["pack_commerce_orders"])
    await _sql(t.tid, "update pack_commerce_orders set status = 'cancelado'")
    async with tenant_scope(t.tid):
        r = await suprimir_titular(t.tid, p.fila.customer_id)
    assert (dict(r.tablas), dict(r.conservado)) == ({"pack_commerce_orders": 1}, {})
    [o] = await _sql(t.tid, "select * from pack_commerce_orders")
    assert {o.buyer_phone, o.buyer_email, o.public_token_hash, o.delivery_full_name, o.delivery_address, o.delivery_city} == {None}
    assert float(o.total) == 20_000
