"""ADR-0221 · HU-FAC-04 (entrega) · el cron `pack_invoicing.entregar` contra la BD real (rol `app_runtime`, RLS).

- El cliente recibe un enlace firmado por la conversación de la venta, con el nombre correcto del documento.
- Entregado dos veces o tras un cron que murió: un solo mensaje. Un mensaje fallido en el canal vuelve a la cola.
- Ventana vencida, conversación cerrada o inexistente: `fallida` con código y aviso, sin tocar la emisión.
- Pausas: no cuentan como intento. Dos negocios: cada uno entrega solo lo suyo.
"""

from __future__ import annotations

import os
import uuid
from typing import Any

import pytest
from _api_helpers import capturar_avisos, uniq
from sqlalchemy import select, text

pytestmark = [
    pytest.mark.aislamiento,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

FISCALES: dict[str, Any] = {
    "tax_id_type": "nit",
    "tax_id": "900123456-7",
    "legal_name": "Tienda Aurora SAS",
    "tax_regime": "responsable_de_iva",
    "address": "Calle 10 # 5-20, Bogotá",
    "billing_email": "facturas@aurora.example.test",
}


@pytest.fixture(scope="module", autouse=True)
async def _packs_registrados() -> None:
    from core.plugin_manager import plugin_manager

    plugin_manager.scan()
    await plugin_manager.sync_registry()


async def _negocio() -> uuid.UUID:
    from _habilidades import onboard_tenant

    slug = uniq("fac04")
    tid, _ = await onboard_tenant(
        name=f"F {slug}", slug=slug, packs=[], sembrar_ejemplos=False, plan="premium"
    )
    return tid


async def _config(tid: uuid.UUID, **cambios: Any) -> None:
    from pack_invoicing import emisor

    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        await emisor.guardar({**FISCALES, "enabled": True, "mode": "automatico", **cambios})


async def _conversacion(
    tid: uuid.UUID, *, canal: str = "test", estado: str = "open"
) -> tuple[uuid.UUID, uuid.UUID]:
    from core.db.models import Conversation, Customer
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    attrs = {
        "name": "Ana",
        "email": "ana@correo.example.test",
        "tipo_documento": "cc",
        "id_document": "1020304050",
    }
    async with tenant_scope(tid), get_session() as session:
        cliente = Customer(
            tenant_id=tid,
            channel=canal,
            external_id=f"{canal}:{uuid.uuid4().hex[:10]}",
            attributes=attrs,
        )
        session.add(cliente)
        await session.flush()
        conv = Conversation(tenant_id=tid, customer_id=cliente.id, channel=canal, status=estado)
        session.add(conv)
        await session.flush()
        return cliente.id, conv.id


async def _emitida(tid: uuid.UUID, cliente: uuid.UUID, conversacion: uuid.UUID | None) -> Any:
    """Una factura ya emitida (comprobante interno) con su PDF, lista para entregar."""
    from pack_invoicing import emision
    from pack_invoicing.handler import al_pedido_pagado
    from pack_invoicing.models import Factura

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    payload = {
        "snapshot": "order/1",
        "order_id": str(uuid.uuid4()),
        "customer_id": str(cliente),
        "conversation_id": str(conversacion) if conversacion else None,
        "channel": "whatsapp",
        "payment_method": "pago_en_linea",
        "currency": "COP",
        "subtotal": "1000.00",
        "discount": "0.00",
        "total": "1000.00",
        "lines": [
            {
                "variant_id": str(uuid.uuid4()),
                "description": "Camiseta",
                "quantity": 1,
                "unit_price": "1000.00",
                "line_total": "1000.00",
            }
        ],
    }
    async with tenant_scope(tid):
        await al_pedido_pagado(**payload)
    await emision.procesar_negocio(tid)
    async with tenant_scope(tid), get_session() as session:
        fila = (
            await session.execute(
                select(Factura).where(Factura.order_id == uuid.UUID(payload["order_id"]))
            )
        ).scalar_one()
    assert fila.status == "emitida" and fila.pdf_key
    return fila


async def _fila(tid: uuid.UUID, invoice_id: uuid.UUID) -> Any:
    from pack_invoicing.models import Factura

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid), get_session() as session:
        return (await session.execute(select(Factura).where(Factura.id == invoice_id))).scalar_one()


async def _mensajes(tid: uuid.UUID, conv: uuid.UUID) -> list[Any]:
    from core.db.models import Message
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid), get_session() as session:
        return list(
            (
                await session.execute(
                    select(Message)
                    .where(Message.conversation_id == conv)
                    .order_by(Message.created_at)
                )
            )
            .scalars()
            .all()
        )


async def _sql(tid: uuid.UUID, sentencia: str, **params: Any) -> None:
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid), get_session() as session:
        await session.execute(text(sentencia), params)


async def _entregar(tid: uuid.UUID) -> int:
    from pack_invoicing import entrega

    return await entrega.procesar_negocio(tid)


async def _listo(tid: uuid.UUID, **kw: Any) -> tuple[Any, uuid.UUID]:
    await _config(tid)
    cliente, conv = await _conversacion(tid, **kw)
    return await _emitida(tid, cliente, conv), conv


# ───────────────────────────── lo que recibe el cliente ─────────────────────────────


async def test_el_cliente_recibe_un_enlace_firmado_y_se_llama_comprobante() -> None:
    tid = await _negocio()
    fila, conv = await _listo(tid)
    assert await _entregar(tid) == 1
    despues = await _fila(tid, fila.id)
    assert (
        despues.delivery_state == "entregada"
        and despues.delivered_at
        and despues.delivery_error is None
    )
    (mensaje,) = [m for m in await _mensajes(tid, conv) if m.direction == "outbound"]
    assert "/api/v1/files/" in mensaje.content and "comprobante" in mensaje.content
    assert "electrónica" not in mensaje.content.lower()
    assert str(fila.number) in mensaje.content


async def test_el_texto_del_dueno_no_se_formatea_y_siempre_lleva_el_enlace() -> None:
    from pack_invoicing.entrega import armar_mensaje

    tid = await _negocio()
    fila, _ = await _listo(tid)
    hostil = "Gracias {0.__class__} {documento} {numero} {x"
    texto = armar_mensaje(hostil, fila, "https://x.test/f")
    assert (
        "{0.__class__}" in texto and "comprobante" in texto
    )  # lo que no es un marcador se queda como texto
    assert texto.rstrip().endswith("https://x.test/f")  # sin `{enlace}` el enlace se añade al final
    assert "{enlace}" not in armar_mensaje("Tu {documento}: {enlace}", fila, "https://x.test/f")


async def test_un_mensaje_propio_del_negocio_se_usa() -> None:
    tid = await _negocio()
    await _config(tid, delivery_message="Hola, aquí va tu {documento}: {enlace}")
    cliente, conv = await _conversacion(tid)
    await _emitida(tid, cliente, conv)
    await _entregar(tid)
    (mensaje,) = [m for m in await _mensajes(tid, conv) if m.direction == "outbound"]
    assert mensaje.content.startswith("Hola, aquí va tu comprobante: ")


async def test_entregado_dos_veces_o_tras_un_cron_caido_es_un_solo_mensaje() -> None:
    tid = await _negocio()
    fila, conv = await _listo(tid)
    await _entregar(tid)
    assert await _entregar(tid) == 0
    # El cron murió tras encolar y antes de anotarlo: la fila vuelve a `pendiente`, pero ya hay un mensaje no fallido.
    await _sql(
        tid, "update pack_invoicing_invoices set delivery_state = 'pendiente', delivered_at = null"
    )
    await _entregar(tid)
    salientes = [m for m in await _mensajes(tid, conv) if m.direction == "outbound"]
    assert len(salientes) == 1
    assert (await _fila(tid, fila.id)).delivery_state == "entregada"


# ───────────────────────────── fallos ─────────────────────────────


async def test_la_ventana_vencida_es_fallida_con_aviso_y_la_emision_no_se_toca(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from core.shared.exceptions import OutboundWindowExpiredError

    avisos = capturar_avisos(monkeypatch, lambda _t, spec: spec.event_key)
    tid = await _negocio()
    fila, _ = await _listo(tid)

    async def _vencida(*_a: Any, **_k: Any) -> bool:
        raise OutboundWindowExpiredError("ventana de 24 h vencida")

    monkeypatch.setattr("core.gateway.sender.send_to_conversation", _vencida)
    await _entregar(tid)
    despues = await _fila(tid, fila.id)
    assert despues.delivery_state == "fallida" and despues.delivery_error == "ventana_vencida"
    assert despues.status == "emitida" and despues.number == fila.number
    assert avisos == ["invoicing.entrega_fallida"]
    assert await _entregar(tid) == 0  # `fallida` no se reintenta sola


async def test_conversacion_cerrada_sin_conversacion_o_de_otro_negocio_es_fallida(
    monkeypatch,
) -> None:  # type: ignore[no-untyped-def]
    capturar_avisos(monkeypatch)
    tid = await _negocio()
    await _config(tid)
    cliente, cerrada = await _conversacion(tid, estado="closed")
    f1 = await _emitida(tid, cliente, cerrada)
    f2 = await _emitida(tid, cliente, None)
    otro = await _negocio()
    _, ajena = await _conversacion(otro)
    f3 = await _emitida(tid, cliente, ajena)  # una conversación que no es de este negocio
    await _entregar(tid)
    errores = {f.id: (await _fila(tid, f.id)).delivery_error for f in (f1, f2, f3)}
    assert errores == {
        f1.id: "conversacion_cerrada",
        f2.id: "sin_conversacion",
        f3.id: "conversacion_inexistente",
    }
    assert [
        m for m in await _mensajes(otro, ajena) if m.direction == "outbound"
    ] == []  # nada llegó al otro negocio


async def test_la_pausa_del_negocio_espera_sin_gastar_intentos_ni_dejar_mensajes_fallidos() -> None:
    tid = await _negocio()
    fila, conv = await _listo(tid)
    await _sql(tid, "update app_settings set bot_paused = true")
    await _entregar(tid)  # el cron ni mira un negocio en pausa; la pasada directa tampoco manda
    antes = await _fila(tid, fila.id)
    assert antes.delivery_state in ("pendiente", "reintentar") and antes.delivery_attempts == 0
    assert [
        m for m in await _mensajes(tid, conv) if m.direction == "outbound" and m.status == "failed"
    ] == []
    await _sql(tid, "update app_settings set bot_paused = false")
    await _sql(
        tid, "update pack_invoicing_invoices set delivery_next_at = now() - interval '1 second'"
    )
    await _entregar(tid)
    assert (await _fila(tid, fila.id)).delivery_state == "entregada"


async def test_un_envio_que_no_se_encola_reintenta_con_espera_y_al_tope_es_fallida(
    monkeypatch,
) -> None:  # type: ignore[no-untyped-def]
    from pack_invoicing import entrega

    avisos = capturar_avisos(monkeypatch, lambda _t, spec: spec.event_key)
    tid = await _negocio()
    fila, _ = await _listo(tid)

    async def _no_sale(*_a: Any, **_k: Any) -> bool:
        return False

    monkeypatch.setattr("core.gateway.sender.send_to_conversation", _no_sale)
    for intento in range(1, entrega.MAX_ENTREGAS):
        await _entregar(tid)
        despues = await _fila(tid, fila.id)
        assert despues.delivery_state == "reintentar" and despues.delivery_attempts == intento
        assert despues.delivery_next_at > despues.updated_at
        await _sql(
            tid, "update pack_invoicing_invoices set delivery_next_at = now() - interval '1 second'"
        )
    await _entregar(tid)
    final = await _fila(tid, fila.id)
    assert final.delivery_state == "fallida" and final.delivery_attempts == entrega.MAX_ENTREGAS
    assert final.delivery_error == "envio_no_encolado" and avisos == ["invoicing.entrega_fallida"]


async def test_una_burbuja_que_fallo_en_el_canal_vuelve_a_la_cola_y_no_se_dice_entregada() -> None:
    tid = await _negocio()
    fila, conv = await _listo(tid)
    await _entregar(tid)
    await _sql(
        tid,
        "update messages set status = 'failed' where client_message_id like 'invoicing:entrega:%'",
    )
    from pack_invoicing import entrega

    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        assert await entrega.reconciliar() == 1
    despues = await _fila(tid, fila.id)
    assert (
        despues.delivery_state == "reintentar"
        and despues.delivery_error == "envio_fallido"
        and despues.delivered_at is None
    )
    await _sql(
        tid, "update pack_invoicing_invoices set delivery_next_at = now() - interval '1 second'"
    )
    await _entregar(tid)
    despues = await _fila(tid, fila.id)
    assert despues.delivery_state == "entregada" and despues.delivery_attempts == 2
    ids = {m.client_message_id for m in await _mensajes(tid, conv) if m.direction == "outbound"}
    assert (
        len(ids) == 2
    )  # el segundo intento tiene otro id: no choca con el índice único del `failed`


async def test_una_factura_con_siete_dias_sin_entregarse_caduca() -> None:
    tid = await _negocio()
    fila, _ = await _listo(tid)
    await _sql(tid, "update pack_invoicing_invoices set issued_at = now() - interval '8 days'")
    await _entregar(tid)
    assert (await _fila(tid, fila.id)).delivery_error == "caducada"


# ───────────────────────────── aislamiento y catálogo ─────────────────────────────


async def test_dos_negocios_entregan_cada_uno_lo_suyo() -> None:
    a, b = await _negocio(), await _negocio()
    fa, _ = await _listo(a)
    fb, cb = await _listo(b)
    await _entregar(a)
    assert (await _fila(a, fa.id)).delivery_state == "entregada"
    assert (await _fila(b, fb.id)).delivery_state == "pendiente"  # el cron de A no tocó la de B
    assert [m for m in await _mensajes(b, cb) if m.direction == "outbound"] == []


async def test_el_cron_escribe_a_clientes_y_queda_detras_del_interruptor_global() -> None:
    from core.tasks.cron_catalog import get_meta

    meta = get_meta("pack_invoicing.entregar")
    assert (
        meta is not None
        and meta.writes_to_customers
        and meta.sensitive
        and meta.ambito == "negocio"
    )
    assert meta.configurable and meta.pack == "pack_invoicing"
    emitir = get_meta("pack_invoicing.emitir")
    assert (
        emitir is not None and not emitir.writes_to_customers
    )  # la emisión sigue aunque se frenen los envíos


async def test_el_cron_recorre_los_negocios_y_no_se_cae_por_uno(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from pack_invoicing import entrega

    tid = await _negocio()
    fila, _ = await _listo(tid)
    original = entrega.procesar_negocio

    async def _con_uno_roto(tenant_id: uuid.UUID) -> int:
        if tenant_id != tid:
            raise RuntimeError("negocio ajeno roto")
        return await original(tenant_id)

    monkeypatch.setattr(entrega, "procesar_negocio", _con_uno_roto)
    await entrega.procesar_todos()
    assert (await _fila(tid, fila.id)).delivery_state == "entregada"


async def test_la_conversacion_de_otro_cliente_del_mismo_negocio_no_recibe_el_documento() -> None:
    tid = await _negocio()
    await _config(tid)
    cliente, _ = await _conversacion(tid)
    _, conv_ajena = await _conversacion(tid)  # otro cliente del MISMO negocio
    fila = await _emitida(tid, cliente, conv_ajena)
    await _entregar(tid)
    assert (await _fila(tid, fila.id)).delivery_error == "conversacion_inexistente"
    assert [m for m in await _mensajes(tid, conv_ajena) if m.direction == "outbound"] == []


async def test_los_saltos_de_linea_del_dueno_se_conservan_y_un_marcador_en_el_numero_no_se_expande() -> (
    None
):
    from pack_invoicing.entrega import armar_mensaje

    tid = await _negocio()
    fila, _ = await _listo(tid)
    fila.provider_number = "A{enlace}B"
    texto = armar_mensaje("Hola\nTu {documento} {numero}\n{enlace}", fila, "https://x.test/f")
    assert texto.splitlines()[0] == "Hola" and texto.splitlines()[-1] == "https://x.test/f"
    assert "A{enlace}B" in texto  # el valor sustituido no se vuelve a sustituir


async def test_un_cron_que_murio_tras_encolar_no_entra_en_bucle_con_la_reconciliacion() -> None:
    from pack_invoicing import entrega

    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    fila, _ = await _listo(tid)
    await _entregar(tid)
    # Un intento anterior quedó `failed`; el vigente está encolado y la fila volvió a `pendiente`.
    await _sql(
        tid,
        "update messages set client_message_id = replace(client_message_id, ':1:', ':2:') where client_message_id like 'invoicing:entrega:%'",
    )
    await _sql(
        tid,
        "update pack_invoicing_invoices set delivery_state = 'pendiente', delivered_at = null, delivery_attempts = 1",
    )
    await _entregar(tid)
    async with tenant_scope(tid):
        assert await entrega.reconciliar() == 0
    assert (await _fila(tid, fila.id)).delivery_state == "entregada"


async def test_un_negocio_suspendido_no_recibe_entregas() -> None:
    from pack_invoicing import entrega

    tid = await _negocio()
    fila, _ = await _listo(tid)
    await _sql(tid, "select 1")
    from sqlalchemy import text as _t

    from core.db.session import get_session

    async with get_session() as session:
        await session.execute(
            _t("update tenants set status = 'suspended' where id = :t"), {"t": tid}
        )
    try:
        await entrega.procesar_todos()
        assert (await _fila(tid, fila.id)).delivery_state == "pendiente"
    finally:
        async with get_session() as session:
            await session.execute(
                _t("update tenants set status = 'active' where id = :t"), {"t": tid}
            )
