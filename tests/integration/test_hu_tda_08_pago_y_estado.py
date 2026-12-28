"""HU-TDA-08 · ADR-0235 §6 a §9 · Pago en línea y estado del pedido de la tienda, contra la BD real y sin red."""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from _tipos_de_pago import registrar_pago_en_linea
from test_hu_tda_02_catalogo_publico import URL, _entorno, _packs_registrados, _sql  # noqa: F401
from test_hu_tda_07_checkout import (  # noqa: F401
    _codigo,
    _comprado,
    _cuenta,
    _cuerpo,
    _pedir,
    _tienda,
    pytestmark,
    turnstile,
)

LINEA = {"metodo_pago": "pago_en_linea"}


@pytest.fixture(autouse=True)
def pasarela(monkeypatch) -> Any:
    """Wompi simulado: anota los links y responde las transacciones que le pongan."""
    import pack_payments.payments as capacidad
    import pack_payments.proveedor as fabrica
    from pack_payments.providers.base import PaymentLinkResult

    p = SimpleNamespace(creados=[], hechas={}, falla=None, espera=0.0, provider_name="wompi")

    async def crear(*, reference, amount, currency, expires_in_hours, expires_at=None, return_url=None):
        await asyncio.sleep(p.espera)
        if p.falla:
            raise p.falla
        n = f"lnk-{uuid.uuid4().hex}"
        p.creados.append(SimpleNamespace(link=n, reference=reference, amount=amount, vence=expires_at, regreso=return_url))
        return PaymentLinkResult(provider_reference=n, payment_link_url=f"https://pagos.test/{n}")

    async def transacciones(links, *, desde, hasta):
        if p.falla:
            raise p.falla
        return {k: v for k, v in p.hechas.items() if k in links}

    p.create_payment_link, p.transacciones_de_links = crear, transacciones
    for modulo in (capacidad, fabrica):
        monkeypatch.setattr(modulo, "build_provider", lambda _c: p)
    return p


async def _en_linea(*, precio: int = 200_000, **k: Any) -> SimpleNamespace:
    from core.shared.tenant import tenant_scope

    t = await _tienda(precio=precio, **k)
    async with tenant_scope(t.tid):
        await registrar_pago_en_linea()
    return t


async def _ver(app_client, t, token: str):
    return await app_client.get(f"{URL}/{t.slug}/pedidos/estado", headers={"X-Pedido-Token": token})


async def _pagar(app_client, t, token: str):
    return await app_client.post(f"{URL}/{t.slug}/pedidos/pago", headers={"X-Pedido-Token": token})


async def _evento(t, pasarela, status: str = "aprobado", *, monto: float | None = None, i: int = -1) -> None:
    """El aviso de Wompi por su puerta real, y el despacho del evento a Comercio."""
    from pack_commerce.module import CRMModule
    from pack_payments.module import _apply_webhook_event
    from pack_payments.providers.base import WebhookEvent

    from core.shared.tenant import tenant_scope

    c = pasarela.creados[i]
    monto = c.amount if monto is None else monto
    async with tenant_scope(t.tid):
        await _apply_webhook_event(
            WebhookEvent(reference=c.reference, provider_reference=c.link, status=status, raw={}, amount=monto), {}, "wompi"
        )
        m = CRMModule()
        await (m._on_payment_confirmed if status == "aprobado" else m._on_payment_rejected)(c.reference, "wompi", c.link, monto)


async def _avisos(t, clave: str) -> int:
    [f] = await _sql(t.tid, "select count(*) from notifications where dedupe_key like :c", c=f"{clave}:%")
    return f[0]


async def _eventos_de_pago(t) -> int:
    [f] = await _sql(t.tid, "select count(*) from domain_events where topic = 'order.paid'")
    return f[0]


# ------------------------------------------------------------------ pagar
async def test_se_paga_y_la_pagina_lo_muestra_una_sola_vez(app_client, pasarela) -> None:
    from pack_commerce.tienda import direccion

    t = await _en_linea()
    p = await _comprado(app_client, t, **LINEA)
    token, numero = p.cuerpo["token"], p.cuerpo["numero"]
    assert pasarela.creados == [] and p.fila.payment_status == "pendiente"
    assert (await _cuenta(t))[2] == 9  # aparta desde que nace
    r = await _pagar(app_client, t, token)
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    [link] = pasarela.creados
    assert r.json() == {"url": f"https://pagos.test/{link.link}"}
    assert (link.reference, link.amount) == (numero, 200_000)
    assert (p.fila.expires_at - link.vence).total_seconds() == 15 * 60
    assert link.regreso == f"{direccion.url_de(t.slug)}/pedido/{numero}"

    # Volvió de la pasarela y el aviso todavía no llega: nunca «pagado».
    v = (await _ver(app_client, t, token)).json()
    assert (v["situacion"], v["pagado"], v["puede_pagar"]) == ("por_pagar", False, True)
    for _ in range(2):  # Wompi repite sus avisos
        await _evento(t, pasarela)
    v = (await _ver(app_client, t, token)).json()
    assert (v["situacion"], v["pagado"], v["puede_pagar"], v["vence_en"], v["paga_hasta"]) == ("pagado", True, False, None, None)
    assert await _eventos_de_pago(t) == 1 and await _avisos(t, "pedido_pagado") == 1
    assert _codigo(await _pagar(app_client, t, token)) == (409, "no_se_puede_pagar") and len(pasarela.creados) == 1


async def test_un_rechazo_deja_reintentar_con_el_mismo_link(app_client, pasarela) -> None:
    t = await _en_linea()
    token = (await _comprado(app_client, t, **LINEA)).cuerpo["token"]
    url = (await _pagar(app_client, t, token)).json()["url"]
    await _evento(t, pasarela, "rechazado")
    v = (await _ver(app_client, t, token)).json()
    assert (v["situacion"], v["puede_pagar"]) == ("pago_rechazado", True)
    r = await _pagar(app_client, t, token)
    assert r.status_code == 200, r.text
    assert r.json()["url"] == url and len(pasarela.creados) == 1
    # Vuelve de la pasarela antes que el aviso: no se le dice que su pago nuevo no pasó.
    assert (await _ver(app_client, t, token)).json()["situacion"] == "por_pagar"
    await _evento(t, pasarela)
    assert (await _ver(app_client, t, token)).json()["situacion"] == "pagado"


async def test_un_pago_por_otro_monto_queda_en_revision(app_client, pasarela) -> None:
    t = await _en_linea()
    token = (await _comprado(app_client, t, **LINEA)).cuerpo["token"]
    await _pagar(app_client, t, token)
    await _evento(t, pasarela, monto=150_000)
    v = (await _ver(app_client, t, token)).json()
    assert (v["situacion"], v["pagado"], v["puede_pagar"]) == ("en_revision", False, False)
    assert await _eventos_de_pago(t) == 0


async def test_si_el_aviso_se_perdio_reintentar_no_cobra_otra_vez(app_client, pasarela) -> None:
    from pack_payments.providers.base import TransaccionDeLink

    t = await _en_linea()
    token = (await _comprado(app_client, t, **LINEA)).cuerpo["token"]
    await _pagar(app_client, t, token)
    pasarela.hechas[pasarela.creados[0].link] = [TransaccionDeLink(id="trx", status="aprobado", amount_in_cents=20_000_000)]
    assert _codigo(await _pagar(app_client, t, token)) == (409, "pago_recibido") and len(pasarela.creados) == 1
    v = (await _ver(app_client, t, token)).json()
    assert (v["situacion"], v["pagado"]) == ("pagado", True) and await _avisos(t, "pedido_pagado") == 1
    await _evento(t, pasarela)  # el aviso perdido llega tarde: es el mismo pago
    assert await _avisos(t, "pedido_pagado") == 1 and await _eventos_de_pago(t) == 1
    assert await _avisos(t, "pago_por_revisar") == 0  # no es «otro pago»


async def test_si_se_perdio_el_aviso_de_otro_monto_queda_en_revision(app_client, pasarela) -> None:
    from pack_payments.providers.base import TransaccionDeLink

    t = await _en_linea()
    token = (await _comprado(app_client, t, **LINEA)).cuerpo["token"]
    await _pagar(app_client, t, token)
    pasarela.hechas[pasarela.creados[0].link] = [TransaccionDeLink(id="trx", status="aprobado", amount_in_cents=15_000_000)]
    assert _codigo(await _pagar(app_client, t, token)) == (409, "pago_recibido") and len(pasarela.creados) == 1
    v = (await _ver(app_client, t, token)).json()
    assert (v["situacion"], v["pagado"]) == ("en_revision", False) and await _eventos_de_pago(t) == 0
    assert await _avisos(t, "pago_por_revisar") == 1


async def test_una_pasarela_lenta_no_retiene_el_turno(app_client, pasarela, monkeypatch) -> None:
    from pack_commerce.tienda import pedido_publico

    t = await _en_linea()
    token = (await _comprado(app_client, t, **LINEA)).cuerpo["token"]
    monkeypatch.setattr(pedido_publico, "_TOPE_PASARELA_S", 0.2)
    pasarela.espera = 2
    assert _codigo(await _pagar(app_client, t, token)) == (503, "pasarela_no_disponible")
    pasarela.espera = 0
    assert (await _pagar(app_client, t, token)).status_code == 200


@pytest.mark.parametrize("antes", ["pendiente", "rechazado"])
async def test_con_un_pago_en_proceso_no_se_entrega_otro_link(app_client, pasarela, antes) -> None:
    """PSE tarda: si el banco aprueba los dos, el comprador paga dos veces."""
    from pack_payments.providers.base import TransaccionDeLink

    t = await _en_linea()
    token = (await _comprado(app_client, t, **LINEA)).cuerpo["token"]
    await _pagar(app_client, t, token)
    if antes == "rechazado":
        await _evento(t, pasarela, "rechazado")
    pasarela.hechas[pasarela.creados[0].link] = [TransaccionDeLink(id="trx", status="pendiente", amount_in_cents=20_000_000)]
    assert _codigo(await _pagar(app_client, t, token)) == (409, "pago_en_proceso") and len(pasarela.creados) == 1


async def test_marcado_pagado_a_mano_un_pago_en_linea_posterior_avisa_una_vez(app_client, pasarela) -> None:
    """El link sigue cobrando aunque el dueño ya haya recibido la plata por otro medio."""
    from pack_commerce.pagos_pedido import resolver_pago
    from pack_commerce.vivos import pedido_vivo

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    t = await _en_linea()
    p = await _comprado(app_client, t, **LINEA)
    await _pagar(app_client, t, p.cuerpo["token"])
    async with tenant_scope(t.tid), get_session() as s:
        order = await pedido_vivo(s, p.fila.id, t.tid, bloquear=True)
        await resolver_pago(s, order, "marcar_pagado", nota="Pagó en efectivo", actor=uuid.uuid4())
    assert await _avisos(t, "pedido_pagado") == 0
    for _ in range(2):
        await _evento(t, pasarela)
    assert await _avisos(t, "pago_por_revisar:pago_tras_marcar") == 1 and await _eventos_de_pago(t) == 1


async def test_el_aviso_atrasado_de_un_pago_ya_devuelto_no_alarma(app_client, pasarela) -> None:
    from pack_commerce.estados_pedido import cambiar_estado
    from pack_commerce.pagos_pedido import resolver_pago
    from pack_commerce.vivos import pedido_vivo

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    t = await _en_linea()
    p = await _comprado(app_client, t, **LINEA)
    await _pagar(app_client, t, p.cuerpo["token"])
    await _evento(t, pasarela)
    async with tenant_scope(t.tid), get_session() as s:
        order = await pedido_vivo(s, p.fila.id, t.tid, bloquear=True)
        await cambiar_estado(s, order, "cancelado")
        await resolver_pago(s, order, "registrar_devolucion", nota="Devuelto")
    await _evento(t, pasarela)
    assert await _avisos(t, "pago_por_revisar:pago_tras_devolucion") == 0


async def test_con_la_cuenta_cambiada_no_se_entrega_el_link_de_la_anterior(app_client, pasarela) -> None:
    from pack_payments.cuentas import crear_cuenta

    from core.shared.tenant import tenant_scope

    t = await _en_linea()
    token = (await _comprado(app_client, t, **LINEA)).cuerpo["token"]
    await _pagar(app_client, t, token)
    async with tenant_scope(t.tid):
        otra = await crear_cuenta(nombre="Otra", public_key="pub_test_y", private_key="prv_test_y", events_secret="test_y")
    await _sql(t.tid, "update payment_types set config = jsonb_set(config, '{cuenta_id}', to_jsonb(cast(:c as text))) "
               "where kind = 'pago_en_linea'", c=str(otra.id))
    assert _codigo(await _pagar(app_client, t, token)) == (409, "no_se_puede_pagar") and len(pasarela.creados) == 1


async def test_un_link_que_no_quedo_anotado_se_recupera_despues_del_minuto_45(app_client, pasarela) -> None:
    t = await _en_linea()
    token = (await _comprado(app_client, t, **LINEA)).cuerpo["token"]
    url = (await _pagar(app_client, t, token)).json()["url"]
    # La pasarela lo creó, pero la respuesta no alcanzó a guardarse en el pedido.
    await _sql(t.tid, "update pack_commerce_orders set payment_link_url = null, expires_at = now() + interval '25 minutes'")
    await _sql(t.tid, "update pack_payments_transactions set expires_at = now() + interval '9 minutes'")
    r = await _pagar(app_client, t, token)
    assert r.status_code == 200 and r.json()["url"] == url and len(pasarela.creados) == 1


async def test_dos_clics_en_pagar_dejan_un_solo_link(app_client, pasarela) -> None:
    t = await _en_linea()
    token = (await _comprado(app_client, t, **LINEA)).cuerpo["token"]
    pasarela.espera = 0.3
    rs = await asyncio.gather(*[_pagar(app_client, t, token) for _ in range(3)])
    assert sorted(r.status_code for r in rs) == [200, 409, 409]
    assert {_codigo(r)[1] for r in rs if r.status_code == 409} == {"en_curso"} and len(pasarela.creados) == 1


@pytest.mark.parametrize("fallo", ["rechazo", "red"])
async def test_la_pasarela_caida_no_pierde_el_pedido(app_client, pasarela, fallo) -> None:
    from pack_payments.providers.base import PaymentRequestRejected

    from core.shared.exceptions import PluginError

    t = await _en_linea()
    token = (await _comprado(app_client, t, **LINEA)).cuerpo["token"]
    mensaje = "Wompi: 401 prv_test_x"
    pasarela.falla = PaymentRequestRejected(mensaje) if fallo == "rechazo" else PluginError("pack_payments", mensaje)
    r = await _pagar(app_client, t, token)
    assert _codigo(r) == (503, "pasarela_no_disponible") and "prv_test" not in r.text
    pasarela.falla = None
    assert (await _pagar(app_client, t, token)).status_code == 200
    # Con un link ya entregado y sin poder preguntar si lo pagaron, no se entrega otra vez.
    pasarela.falla = PluginError("pack_payments", mensaje)
    assert _codigo(await _pagar(app_client, t, token)) == (503, "pasarela_no_disponible") and len(pasarela.creados) == 1


async def test_con_el_pago_en_linea_apagado_no_se_entregan_links(app_client, pasarela) -> None:
    t = await _en_linea()
    token = (await _comprado(app_client, t, **LINEA)).cuerpo["token"]
    await _sql(t.tid, "update payment_types set enabled = false where kind = 'pago_en_linea'")
    assert (await _ver(app_client, t, token)).json()["puede_pagar"] is False
    assert _codigo(await _pagar(app_client, t, token)) == (409, "no_se_puede_pagar") and pasarela.creados == []


async def test_pausada_solo_responde_a_quien_ya_compro(app_client, pasarela) -> None:
    t = await _en_linea()
    token = (await _comprado(app_client, t, **LINEA)).cuerpo["token"]
    cuerpo = await _cuerpo(app_client, t, **LINEA)
    await _sql(t.tid, "update pack_commerce_storefronts set status = 'pausada'")
    assert (await _ver(app_client, t, token)).json()["situacion"] == "por_pagar"
    assert (await _pagar(app_client, t, token)).status_code == 200
    assert (await _pedir(app_client, t, cuerpo)).status_code == 404
    nada = await app_client.get(f"{URL}/no-existe-{t.slug}/pedidos/estado", headers={"X-Pedido-Token": token})
    for r in (await _ver(app_client, t, "0" * 64), await _pagar(app_client, t, "0" * 64), await _ver(app_client, t, ""), await _ver(app_client, t, "a" * 300)):
        assert (r.status_code, r.text) == (404, nada.text)
    await _sql(t.tid, "update pack_commerce_storefronts set status = 'retirada', retired_from = 'pausada', ineligible_since = now()")
    assert (await _ver(app_client, t, token)).status_code == 404
    await _sql(t.tid, "update pack_commerce_storefronts set status = 'pausada', retired_from = null")
    # Insistir tampoco la distingue: el mismo 429 que una dirección inexistente.
    codigos = [(await _ver(app_client, t, "0" * 64)).status_code for _ in range(32)]
    assert codigos[0] == 404 and codigos[-1] == 429


async def test_el_mismo_numero_en_dos_negocios_no_cruza_el_pago(app_client, pasarela) -> None:
    a, b = await _en_linea(), await _en_linea()
    pa, pb = [await _comprado(app_client, t, **LINEA) for t in (a, b)]
    assert pa.cuerpo["numero"] == pb.cuerpo["numero"]
    await _pagar(app_client, a, pa.cuerpo["token"])
    await _evento(a, pasarela)
    assert (await _ver(app_client, a, pa.cuerpo["token"])).json()["situacion"] == "pagado"
    assert (await _ver(app_client, b, pb.cuerpo["token"])).json()["situacion"] == "por_pagar"
    assert await _eventos_de_pago(b) == 0 and await _avisos(b, "pedido_pagado") == 0
    assert (await _pagar(app_client, b, pb.cuerpo["token"])).status_code == 200
    assert len({c.link for c in pasarela.creados}) == 2


# ------------------------------------------------------------------ qué se ofrece
async def test_bajo_el_minimo_no_se_paga_en_linea(app_client, pasarela) -> None:
    t = await _en_linea(precio=20_000)
    compra = (await app_client.get(f"{URL}/resolver", params={"host": t.slug})).json()["compra"]
    assert compra["metodos_pago"] == ["efectivo_contraentrega", "pago_en_linea"] and compra["minimo_en_linea"] == "150000.00"
    cuerpo = await _cuerpo(app_client, t, **LINEA)
    assert _codigo(await _pedir(app_client, t, cuerpo)) == (409, "bajo_el_minimo")
    assert await _cuenta(t) == (0, 0, 10)
    assert (await _pedir(app_client, t, {**cuerpo, "metodo_pago": "efectivo_contraentrega", "turnstile_token": "otro"})).status_code == 201


async def test_solo_en_linea_vende_y_no_acepta_contra_entrega(app_client) -> None:
    t = await _en_linea()
    await _sql(t.tid, "update payment_types set enabled = false where kind = 'contra_entrega'")
    compra = (await app_client.get(f"{URL}/resolver", params={"host": t.slug})).json()["compra"]
    assert compra["metodos_pago"] == ["pago_en_linea"]
    cuerpo = await _cuerpo(app_client, t)
    assert _codigo(await _pedir(app_client, t, cuerpo)) == (409, "metodo_no_disponible")
    assert (await _pedir(app_client, t, {**cuerpo, **LINEA})).status_code == 201


async def test_sin_pasarela_no_se_ofrece(app_client) -> None:
    t = await _tienda(precio=200_000)
    compra = (await app_client.get(f"{URL}/resolver", params={"host": t.slug})).json()["compra"]
    assert compra["metodos_pago"] == ["efectivo_contraentrega"] and compra["minimo_en_linea"] is None
    assert _codigo(await _pedir(app_client, t, await _cuerpo(app_client, t, **LINEA))) == (409, "metodo_no_disponible")


# ------------------------------------------------------------------ ver el pedido
async def test_contra_entrega_dice_si_el_negocio_lo_acepto(app_client, pasarela) -> None:
    t = await _tienda()
    p = await _comprado(app_client, t)
    r = await _ver(app_client, t, p.cuerpo["token"])
    v = r.json()
    assert (v["situacion"], v["pagado"], v["puede_pagar"], v["paga_hasta"]) == ("por_confirmar", False, False, None)
    assert v["renglones"] == [{"variante_id": t.variante, "descripcion": "Camisa (talla: M)", "cantidad": 1, "precio": "20000.00"}]
    assert v["vence_en"] and r.headers["cache-control"] == "no-store"
    assert not [d for d in ("Ana", "3001112233", "Calle 1", "Manizales") if d in r.text]
    assert _codigo(await _pagar(app_client, t, p.cuerpo["token"])) == (409, "no_se_puede_pagar") and pasarela.creados == []
    await _sql(t.tid, "update pack_commerce_orders set confirmed_at = now()")
    v = (await _ver(app_client, t, p.cuerpo["token"])).json()
    assert (v["situacion"], v["vence_en"]) == ("confirmado", None)
    await _sql(t.tid, "update pack_commerce_orders set status = 'cancelado'")
    assert (await _ver(app_client, t, p.cuerpo["token"])).json()["situacion"] == "cancelado"


async def test_vencido_no_se_paga_y_trae_con_que_rearmar_el_carrito(app_client, pasarela) -> None:
    t = await _en_linea()
    token = (await _comprado(app_client, t, **LINEA)).cuerpo["token"]
    # Se acabó el tiempo y el cron todavía no pasa.
    await _sql(t.tid, "update pack_commerce_orders set expires_at = now() + interval '14 minutes'")
    v = (await _ver(app_client, t, token)).json()
    assert (v["situacion"], v["puede_pagar"]) == ("por_pagar", False)
    assert _codigo(await _pagar(app_client, t, token)) == (409, "no_se_puede_pagar")
    # Sin link y con menos de 15 minutos para usarlo: la página no promete lo que el botón negaría.
    await _sql(t.tid, "update pack_commerce_orders set expires_at = now() + interval '29 minutes'")
    assert (await _ver(app_client, t, token)).json()["puede_pagar"] is False
    assert _codigo(await _pagar(app_client, t, token)) == (409, "sin_tiempo")
    await _sql(t.tid, "update pack_commerce_orders set status = 'expirado'")
    v = (await _ver(app_client, t, token)).json()
    assert (v["situacion"], v["puede_pagar"], v["paga_hasta"]) == ("vencido", False, None)
    assert [(r["variante_id"], r["cantidad"]) for r in v["renglones"]] == [(t.variante, 1)] and pasarela.creados == []


async def test_solo_abre_con_su_token_y_en_su_tienda(app_client, pasarela) -> None:
    t, otra = await _en_linea(), await _en_linea()
    p = await _comprado(app_client, t, **LINEA)
    token, numero = p.cuerpo["token"], p.cuerpo["numero"]
    vistos = set()
    for tienda, llave in ((otra, token), (t, numero), (t, "0" * 64), (t, str(p.fila.id)), (t, token.upper())):
        for pedir in (_ver, _pagar):
            r = await pedir(app_client, tienda, llave)
            vistos.add((r.status_code, r.text))
    assert len(vistos) == 1 and next(iter(vistos))[0] == 404 and pasarela.creados == []
    assert (await app_client.get(f"{URL}/{t.slug}/pedidos/estado")).status_code == 404
    # Con los datos del comprador suprimidos, el enlace deja de abrir.
    await _sql(t.tid, "update pack_commerce_orders set public_token_hash = null")
    assert (await _ver(app_client, t, token)).status_code == 404
