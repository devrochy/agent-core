"""SPEC-48, HU-COM-24 · acción `comprobar_comprobante` contra la BD real (la visión, simulada).

- Coincidencia fuerte → pedido `pagado`, evidencia guardada y `order.paid` en el outbox.
- Parcial → `en_revision`; monto menor → `rechazado` (nunca pagado).
- Sin imagen (o una anterior al pedido) → `sin_comprobante`, sin cambios.
- Reintento con el mismo archivo → mismo resultado, sin otra llamada a la visión.
- El mismo archivo en otro pedido → `duplicado`, en revisión.
- Sin cuota o sin visión → se guarda, queda en revisión y escala. La misma referencia en otro pedido → en revisión.
- Si solo falta dinero, cuánto falta va en `_safe_append`; la segunda parte la mira una persona.
- Otro cliente u otro negocio → `pedido_no_encontrado`.
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from _api_helpers import uniq
from sqlalchemy import select, text

pytestmark = [
    pytest.mark.aislamiento,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

CUENTA = {"entity": "Bancolombia", "accountType": "Ahorros", "accountNumber": "123-456789-01", "holderName": "Tienda"}
# Un JPEG mínimo válido para el perfil de almacenamiento (los bytes cambian por caso: otro sha256).
_JPEG = bytes.fromhex("ffd8ffe000104a46494600010100000100010000ffdb004300") + b"\x08" * 64 + bytes.fromhex("ffd9")


@pytest.fixture(scope="module", autouse=True)
async def _packs_registrados() -> None:
    from core.plugin_manager import plugin_manager

    plugin_manager.scan()
    await plugin_manager.sync_registry()


@pytest.fixture
def vision(monkeypatch):  # type: ignore[no-untyped-def]
    """Lo que «lee» la visión en cada caso y cuántas veces se llamó."""
    from pack_commerce import comprobantes as cp

    estado: dict[str, Any] = {"leido": {}, "llamadas": 0, "error": None}

    async def _leer(_tid, _contenido, _mime, *, resultado_ledger, moneda="COP"):  # type: ignore[no-untyped-def]
        estado["llamadas"] += 1
        if estado["error"]:
            raise cp.ComprobanteNoLeido(estado["error"])
        return cp.ComprobanteTransferencia.model_validate(estado["leido"])

    monkeypatch.setattr(cp, "leer_comprobante", _leer)
    return estado


async def _negocio_con_agente() -> tuple[uuid.UUID, uuid.UUID]:
    from _habilidades import onboard_tenant

    from core.agents.instalaciones_agente import instalar_en_agente
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    slug = uniq("transf")
    tid, _ = await onboard_tenant(name=f"T {slug}", slug=slug, packs=["pack_commerce"], sembrar_ejemplos=False, plan="premium")
    aid = uuid.uuid4()
    async with tenant_scope(tid):
        async with get_session() as session:
            await session.execute(
                text("insert into agents (id, tenant_id, key, kind, name) values (:a, :t, :k, 'specialist', 'Ventas')"),
                {"a": aid, "t": tid, "k": f"ventas_{uuid.uuid4().hex[:8]}"},
            )
        await instalar_en_agente(tid, aid, "pack_commerce")
        # La cuenta es un tipo de transferencia del negocio (ADR-0220), no config del agente.
        from core.payments import tipos_servicio

        await tipos_servicio.crear("transferencia", CUENTA["entity"], CUENTA)
    return tid, aid


async def _pedido(tid: uuid.UUID, *, total: int = 85_000, con_imagen: bool = True, imagen: bytes | None = None,
                  imagen_antes: bool = False) -> dict[str, Any]:
    from pack_commerce.models import Order

    from core import almacenamiento
    from core.db.models import Conversation, Customer, Message
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope, tenant_slug

    async with tenant_scope(tid):
        slug = await tenant_slug(tid)
        async with get_session() as session:
            cliente = Customer(tenant_id=tid, channel="whatsapp", external_id=f"whatsapp:{uuid.uuid4().hex[:10]}")
            session.add(cliente)
            await session.flush()
            conv = Conversation(tenant_id=tid, customer_id=cliente.id)
            session.add(conv)
            await session.flush()
            seq = (await session.execute(text("select coalesce(max(order_seq), 0) + 1 from pack_commerce_orders"))).scalar()
            creado = datetime.now(UTC) - timedelta(minutes=10)
            order = Order(
                tenant_id=tid, conversation_id=conv.id, customer_id=cliente.id, total=total,
                payment_method="transferencia", payment_status="pendiente", idempotency_key=uuid.uuid4().hex,
                order_seq=seq, public_order_number=f"OC-{seq:04d}", created_at=creado,
            )
            session.add(order)
            await session.flush()
            if con_imagen:
                ref = almacenamiento.guardar("media", imagen or (_JPEG + uuid.uuid4().bytes), mimetype="image/jpeg", tenant_slug=slug)
                session.add(Message(
                    tenant_id=tid, conversation_id=conv.id, direction="inbound", sender_type="customer",
                    content="[imagen]", media_type="image/jpeg", media_url=ref.key,
                    created_at=creado - timedelta(minutes=5) if imagen_antes else datetime.now(UTC),
                ))
            return {"order_id": order.id, "customer_id": cliente.id, "conversation_id": conv.id}


async def _comprobar(tid: uuid.UUID, aid: uuid.UUID, p: dict[str, Any], **otro: Any) -> dict[str, Any]:
    from pack_commerce.skills import OrderSkill

    from core.mcp.types import ToolContext
    from core.shared.tenant import tenant_scope

    ctx = ToolContext(
        conversation_id=otro.get("conversation_id", p["conversation_id"]),
        customer_id=otro.get("customer_id", p["customer_id"]),
        idempotency_key=uuid.uuid4().hex, channel="whatsapp", agent_id=aid,
    )
    async with tenant_scope(tid):
        return await OrderSkill().comprobar_comprobante({"order_id": str(p["order_id"])}, ctx)


async def _estado(tid: uuid.UUID, order_id: uuid.UUID) -> tuple[str, int, int]:
    from pack_commerce.models import Order, PaymentProof

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid), get_session() as session:
        order = await session.get(Order, order_id)
        pruebas = (await session.execute(select(PaymentProof).where(PaymentProof.order_id == order_id))).scalars().all()
        eventos = (
            await session.execute(
                text("select count(*) from domain_events where dedupe_key = :k"), {"k": f"order.paid:{order_id}"}
            )
        ).scalar()
    return order.payment_status, len(pruebas), int(eventos or 0)


FUERTE = {"monto": 85000, "fecha": datetime.now(UTC).strftime("%Y-%m-%d"), "estado": "exitoso",
          "cuenta_destino": "****8901", "banco": "Bancolombia", "confianza": 0.95}


async def test_coincidencia_fuerte_paga_guarda_evidencia_y_es_idempotente(vision) -> None:  # type: ignore[no-untyped-def]
    tid, aid = await _negocio_con_agente()
    p = await _pedido(tid)
    vision["leido"] = FUERTE
    r = await _comprobar(tid, aid, p)
    assert r["resultado"] == "pagado" and r["pago_confirmado"] == "confirmado" and r["total"] == 85000
    assert "8901" not in str(r) and "Bancolombia" not in str(r)  # nada de lo que leyó la visión
    assert await _estado(tid, p["order_id"]) == ("pagado", 1, 1)
    # Reintento: no hay otra llamada a la visión ni otra evidencia.
    r2 = await _comprobar(tid, aid, p)
    assert r2["resultado"] == "pagado" and r2.get("repetido") is True
    assert vision["llamadas"] == 1 and (await _estado(tid, p["order_id"]))[1] == 1


async def test_la_hora_del_comprobante_es_la_del_negocio(vision) -> None:  # type: ignore[no-untyped-def]
    """El banco imprime la hora local, sin zona. Un pago hecho minutos después del pedido (en hora de
    Bogotá) coincide; comparado contra el pedido en UTC parecía cinco horas anterior (ciclo en test,
    2026-11-17)."""
    from zoneinfo import ZoneInfo

    tid, aid = await _negocio_con_agente()
    p = await _pedido(tid)
    local = (datetime.now(UTC) - timedelta(minutes=2)).astimezone(ZoneInfo("America/Bogota"))
    vision["leido"] = {**FUERTE, "fecha": local.strftime("%Y-%m-%dT%H:%M")}
    r = await _comprobar(tid, aid, p)
    assert r["resultado"] == "pagado", r
    # Una hora local anterior al pedido sigue yendo a revisión.
    p2 = await _pedido(tid)
    antes = (datetime.now(UTC) - timedelta(hours=1)).astimezone(ZoneInfo("America/Bogota"))
    vision["leido"] = {**FUERTE, "fecha": antes.strftime("%Y-%m-%dT%H:%M")}
    r2 = await _comprobar(tid, aid, p2)
    assert r2["resultado"] == "en_revision", r2


async def test_un_segundo_comprobante_se_revisa_y_la_misma_foto_no(vision) -> None:  # type: ignore[no-untyped-def]
    """Tras un comprobante en revisión, la pista pide revisar la foto nueva; una foto nueva se evalúa de
    nuevo (y puede pagar) y la misma foto devuelve el resultado ya guardado (ciclo en test, 2026-11-17)."""
    from core import almacenamiento
    from core.db.models import Message
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope, tenant_slug

    tid, aid = await _negocio_con_agente()
    p = await _pedido(tid)
    vision["leido"] = {**FUERTE, "monto": 50000}
    r = await _comprobar(tid, aid, p)
    assert r["resultado"] == "rechazado"
    assert "vuelve a llamar comprobar_comprobante" in r["hint"]
    # El cliente manda otra foto: se lee de nuevo y ahora coincide.
    async with tenant_scope(tid):
        ref = almacenamiento.guardar("media", _JPEG + uuid.uuid4().bytes, mimetype="image/jpeg", tenant_slug=await tenant_slug(tid))
        async with get_session() as session:
            session.add(Message(
                tenant_id=tid, conversation_id=p["conversation_id"], direction="inbound", sender_type="customer",
                content="[imagen]", media_type="image/jpeg", media_url=ref.key, created_at=datetime.now(UTC),
            ))
    vision["leido"] = FUERTE
    r2 = await _comprobar(tid, aid, p)
    assert r2["resultado"] == "pagado" and vision["llamadas"] == 2
    assert await _estado(tid, p["order_id"]) == ("pagado", 2, 1)


async def test_parcial_y_monto_menor(vision) -> None:  # type: ignore[no-untyped-def]
    tid, aid = await _negocio_con_agente()
    p = await _pedido(tid)
    vision["leido"] = {**FUERTE, "cuenta_destino": None, "banco": None}
    assert (await _comprobar(tid, aid, p))["resultado"] == "en_revision"
    assert (await _estado(tid, p["order_id"]))[:2] == ("en_revision", 1)

    q = await _pedido(tid)
    vision["leido"] = {**FUERTE, "monto": 80000}
    assert (await _comprobar(tid, aid, q))["resultado"] == "rechazado"
    assert (await _estado(tid, q["order_id"]))[0] == "rechazado"


async def test_sin_imagen_o_imagen_anterior_al_pedido(vision) -> None:  # type: ignore[no-untyped-def]
    tid, aid = await _negocio_con_agente()
    p = await _pedido(tid, con_imagen=False)
    assert (await _comprobar(tid, aid, p))["error"] == "sin_comprobante"
    q = await _pedido(tid, imagen_antes=True)
    assert (await _comprobar(tid, aid, q))["error"] == "sin_comprobante"
    assert vision["llamadas"] == 0
    assert (await _estado(tid, q["order_id"]))[:2] == ("pendiente", 0)


async def test_el_mismo_comprobante_en_otro_pedido_va_a_revision(vision) -> None:  # type: ignore[no-untyped-def]
    tid, aid = await _negocio_con_agente()
    imagen = _JPEG + b"mismo-archivo"
    p = await _pedido(tid, imagen=imagen)
    vision["leido"] = FUERTE
    assert (await _comprobar(tid, aid, p))["resultado"] == "pagado"
    q = await _pedido(tid, imagen=imagen)
    assert (await _comprobar(tid, aid, q))["resultado"] == "en_revision"


async def _prueba(tid: uuid.UUID, order_id: uuid.UUID) -> Any:
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid), get_session() as session:
        return (
            await session.execute(
                text(
                    "select status, match, extracted from pack_commerce_payment_proofs where order_id = :i "
                    "order by created_at desc limit 1"
                ),
                {"i": order_id},
            )
        ).one()


async def _otra_foto(tid: uuid.UUID, p: dict[str, Any]) -> None:
    from core import almacenamiento
    from core.db.models import Message
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope, tenant_slug

    async with tenant_scope(tid):
        ref = almacenamiento.guardar("media", _JPEG + uuid.uuid4().bytes, mimetype="image/jpeg", tenant_slug=await tenant_slug(tid))
        async with get_session() as session:
            session.add(Message(
                tenant_id=tid, conversation_id=p["conversation_id"], direction="inbound", sender_type="customer",
                content="[imagen]", media_type="image/jpeg", media_url=ref.key, created_at=datetime.now(UTC),
            ))


@pytest.mark.parametrize("motivo", ["sin_cuota", "vision_no_disponible", "vision_no_respondio"])
async def test_un_comprobante_que_no_se_pudo_leer_se_guarda_y_lo_mira_una_persona(vision, motivo) -> None:  # type: ignore[no-untyped-def]
    """Adenda 2026-12-29 de ADR-0203: el cliente ya pagó, así que su foto no se pierde."""
    tid, aid = await _negocio_con_agente()
    p = await _pedido(tid)
    vision["error"] = motivo
    r = await _comprobar(tid, aid, p)
    assert r["resultado"] == "en_revision" and r["escalate"] is True and "error" not in r and r["detail"]
    assert (await _estado(tid, p["order_id"]))[:2] == ("en_revision", 1)
    assert (await _prueba(tid, p["order_id"])).match["motivos"] == [motivo]
    # La misma foto otra vez: el mismo resultado, sin otra evidencia. Vuelve a pedir a una persona solo si el turno se
    # cortó antes de avisarle.
    vision["error"] = None
    r2 = await _comprobar(tid, aid, p)
    assert r2["resultado"] == "en_revision" and r2["repetido"] is True and r2["escalate"] is True
    from core.orchestrator.escalation import escalate
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        await escalate(p["conversation_id"], reason="plugin:comprobar_comprobante", summary=r2["detail"])
    assert "escalate" not in await _comprobar(tid, aid, p)
    assert vision["llamadas"] == 1


async def test_una_foto_ilegible_no_escala(vision) -> None:  # type: ignore[no-untyped-def]
    tid, aid = await _negocio_con_agente()
    p = await _pedido(tid)
    vision["error"] = "ilegible"
    r = await _comprobar(tid, aid, p)
    assert r["resultado"] == "en_revision" and "escalate" not in r


async def test_la_misma_transferencia_en_otra_captura_no_paga_otro_pedido(vision) -> None:  # type: ignore[no-untyped-def]
    tid, aid = await _negocio_con_agente()
    vision["leido"] = {**FUERTE, "referencia": "M-1234 5678"}
    p = await _pedido(tid)
    assert (await _comprobar(tid, aid, p))["resultado"] == "pagado"
    q = await _pedido(tid)  # otra foto: otro sha256
    vision["leido"] = {**FUERTE, "referencia": "m12345678"}
    r = await _comprobar(tid, aid, q)
    assert r["resultado"] == "en_revision" and "pago_confirmado" not in r
    assert await _estado(tid, q["order_id"]) == ("en_revision", 1, 0)
    match = (await _prueba(tid, q["order_id"])).match  # quien lo revisa ve que ya se usó
    assert match["motivos"] == ["duplicado"] and match["coincidencias"]["no_duplicado"] is False
    # En otro negocio esa referencia no dice nada, y una muy corta no identifica una transferencia.
    tid2, aid2 = await _negocio_con_agente()
    assert (await _comprobar(tid2, aid2, await _pedido(tid2)))["resultado"] == "pagado"
    vision["leido"] = {**FUERTE, "referencia": "123"}
    assert (await _comprobar(tid, aid, await _pedido(tid)))["resultado"] == "pagado"
    assert (await _comprobar(tid, aid, await _pedido(tid)))["resultado"] == "pagado"


async def test_dos_pedidos_a_la_vez_con_la_misma_transferencia_pagan_uno_solo(vision) -> None:  # type: ignore[no-untyped-def]
    import asyncio

    tid, aid = await _negocio_con_agente()
    vision["leido"] = {**FUERTE, "referencia": "REF900100"}
    pedidos = [await _pedido(tid) for _ in range(3)]
    salidas = await asyncio.gather(*(_comprobar(tid, aid, p) for p in pedidos))
    assert sorted(r["resultado"] for r in salidas) == ["en_revision", "en_revision", "pagado"]


async def test_si_solo_falta_dinero_el_servidor_dice_cuanto(vision) -> None:  # type: ignore[no-untyped-def]
    tid, aid = await _negocio_con_agente()
    p = await _pedido(tid)
    vision["leido"] = {**FUERTE, "monto": 50000, "referencia": "PARTE0001"}
    r = await _comprobar(tid, aid, p)
    assert r["resultado"] == "rechazado"
    bloque = r.pop("_safe_append")
    assert "$50.000" in bloque and "$85.000" in bloque and "faltan $35.000" in bloque
    assert "50" not in str(r["detalle"]) + str(r["hint"]) and "35" not in str(r["detalle"]) + str(r["hint"])
    # La misma foto lo repite; otra captura de la misma transferencia tampoco es otra parte.
    assert (await _comprobar(tid, aid, p))["_safe_append"] == bloque
    await _otra_foto(tid, p)
    assert (await _comprobar(tid, aid, p))["resultado"] == "rechazado"
    # La segunda parte no se suma sola: la confirma una persona.
    await _otra_foto(tid, p)
    vision["leido"] = {**FUERTE, "monto": 35000, "referencia": "PARTE0002"}
    r2 = await _comprobar(tid, aid, p)
    assert r2["resultado"] == "en_revision" and "_safe_append" not in r2
    assert (await _estado(tid, p["order_id"]))[0] == "en_revision"
    assert "pago_en_partes" in (await _prueba(tid, p["order_id"])).match["motivos"]


@pytest.mark.parametrize("cierre", ["cancelado", "expirado"])
async def test_no_se_pide_mas_dinero_para_un_pedido_cerrado(vision, cierre) -> None:  # type: ignore[no-untyped-def]
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async def cerrar(p: dict[str, Any]) -> None:
        async with tenant_scope(tid), get_session() as session:
            await session.execute(text("update pack_commerce_orders set status = :e where id = :i"), {"e": cierre, "i": p["order_id"]})

    tid, aid = await _negocio_con_agente()
    p = await _pedido(tid)
    await cerrar(p)
    vision["leido"] = {**FUERTE, "monto": 50000}
    r = await _comprobar(tid, aid, p)
    assert r["resultado"] == "en_revision" and "_safe_append" not in r
    assert (await _prueba(tid, p["order_id"])).match["motivos"] == ["monto_menor", "pedido_no_abierto"]
    # Se cerró después de decirle cuánto faltaba: la misma foto ya no lo repite.
    q = await _pedido(tid)
    assert "_safe_append" in await _comprobar(tid, aid, q)
    await cerrar(q)
    assert "_safe_append" not in await _comprobar(tid, aid, q)


async def test_no_se_pide_mas_dinero_si_ya_hay_un_pago_en_revision(vision) -> None:  # type: ignore[no-untyped-def]
    tid, aid = await _negocio_con_agente()
    p = await _pedido(tid)
    vision["error"] = "sin_cuota"
    await _comprobar(tid, aid, p)
    await _otra_foto(tid, p)
    vision["error"], vision["leido"] = None, {**FUERTE, "monto": 50000}
    r = await _comprobar(tid, aid, p)
    assert r["resultado"] == "en_revision" and "_safe_append" not in r


async def _rechaza_una_persona(tid: uuid.UUID, order_id: uuid.UUID) -> None:
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid), get_session() as session:
        await session.execute(
            text("update pack_commerce_payment_proofs set status = 'rechazado', reviewed_at = now() where order_id = :i"),
            {"i": order_id},
        )
        await session.execute(text("update pack_commerce_orders set payment_status = 'rechazado' where id = :i"), {"i": order_id})


async def test_otra_captura_no_revierte_lo_que_decidio_una_persona(vision) -> None:  # type: ignore[no-untyped-def]
    tid, aid = await _negocio_con_agente()
    p = await _pedido(tid)
    vision["error"] = "sin_cuota"
    await _comprobar(tid, aid, p)
    await _rechaza_una_persona(tid, p["order_id"])
    await _otra_foto(tid, p)
    vision["error"], vision["leido"] = None, {**FUERTE, "referencia": "CAPTURA01"}
    assert (await _comprobar(tid, aid, p))["resultado"] == "en_revision"
    assert (await _prueba(tid, p["order_id"])).match["motivos"] == ["otro_comprobante_en_duda"]
    # Rechazada una transferencia con su referencia a la vista, otra distinta sí paga.
    q = await _pedido(tid)
    vision["leido"] = {**FUERTE, "monto": 50000, "referencia": "RECHAZA01"}
    await _comprobar(tid, aid, q)
    await _rechaza_una_persona(tid, q["order_id"])
    await _otra_foto(tid, q)
    vision["leido"] = {**FUERTE, "referencia": "COMPLETA1"}
    assert (await _comprobar(tid, aid, q))["resultado"] == "pagado"


async def test_recortar_la_referencia_de_una_transferencia_ya_usada_no_paga(vision) -> None:  # type: ignore[no-untyped-def]
    tid, aid = await _negocio_con_agente()
    vision["leido"] = {**FUERTE, "referencia": "USADA0001"}
    assert (await _comprobar(tid, aid, await _pedido(tid)))["resultado"] == "pagado"
    q = await _pedido(tid)
    assert (await _comprobar(tid, aid, q))["resultado"] == "en_revision"
    await _otra_foto(tid, q)
    vision["leido"] = FUERTE  # la misma, sin referencia a la vista
    assert (await _comprobar(tid, aid, q))["resultado"] == "en_revision"


async def test_la_misma_foto_a_la_vez_en_dos_pedidos_paga_uno_solo(vision) -> None:  # type: ignore[no-untyped-def]
    import asyncio

    tid, aid = await _negocio_con_agente()
    imagen = _JPEG + uuid.uuid4().bytes
    vision["leido"] = FUERTE  # sin referencia: solo la foto los une
    pedidos = [await _pedido(tid, imagen=imagen) for _ in range(3)]
    salidas = await asyncio.gather(*(_comprobar(tid, aid, p) for p in pedidos))
    assert sorted(r["resultado"] for r in salidas) == ["en_revision", "en_revision", "pagado"]


async def test_un_comprobante_sin_leer_dice_si_ya_se_uso(vision) -> None:  # type: ignore[no-untyped-def]
    tid, aid = await _negocio_con_agente()
    imagen = _JPEG + uuid.uuid4().bytes
    vision["leido"] = FUERTE
    assert (await _comprobar(tid, aid, await _pedido(tid, imagen=imagen)))["resultado"] == "pagado"
    q = await _pedido(tid, imagen=imagen)
    vision["error"] = "sin_cuota"
    await _comprobar(tid, aid, q)
    assert (await _prueba(tid, q["order_id"])).match["motivos"] == ["sin_cuota", "duplicado"]


async def test_con_la_segunda_parte_en_revision_la_primera_foto_no_vuelve_a_pedir_dinero(vision) -> None:  # type: ignore[no-untyped-def]
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid, aid = await _negocio_con_agente()
    p = await _pedido(tid)
    vision["leido"] = {**FUERTE, "monto": 50000}
    assert "_safe_append" in await _comprobar(tid, aid, p)
    async with tenant_scope(tid), get_session() as session:
        await session.execute(text("update pack_commerce_orders set payment_status = 'en_revision' where id = :i"), {"i": p["order_id"]})
    assert "_safe_append" not in await _comprobar(tid, aid, p)
    # Y una segunda parte con otro motivo encima (sin fecha a la vista) también la mira una persona.
    q = await _pedido(tid)
    await _comprobar(tid, aid, q)
    await _otra_foto(tid, q)
    vision["leido"] = {**FUERTE, "monto": 35000, "fecha": None}
    assert (await _comprobar(tid, aid, q))["resultado"] == "en_revision"


async def test_si_ademas_la_cuenta_no_es_la_del_negocio_no_se_dice_cuanto_falta(vision) -> None:  # type: ignore[no-untyped-def]
    tid, aid = await _negocio_con_agente()
    p = await _pedido(tid)
    vision["leido"] = {**FUERTE, "monto": 50000, "cuenta_destino": "****1111"}
    r = await _comprobar(tid, aid, p)
    assert r["resultado"] == "rechazado" and "_safe_append" not in r


async def test_otro_cliente_u_otro_negocio_no_comprueban(vision) -> None:  # type: ignore[no-untyped-def]
    tid, aid = await _negocio_con_agente()
    p = await _pedido(tid)
    vision["leido"] = FUERTE
    assert (await _comprobar(tid, aid, p, customer_id=uuid.uuid4()))["error"] == "pedido_no_encontrado"
    tid2, aid2 = await _negocio_con_agente()
    assert (await _comprobar(tid2, aid2, p))["error"] == "pedido_no_encontrado"
    assert vision["llamadas"] == 0
    assert (await _estado(tid, p["order_id"]))[:2] == ("pendiente", 0)


async def test_aislamiento_del_comprobante(vision) -> None:  # type: ignore[no-untyped-def]
    """Auditor multitenant: (a) el mismo archivo en un pedido de OTRO negocio no es duplicado;
    (b) una imagen de otra conversación del mismo cliente no se usa; (c) una `media_url` que apunta a
    la carpeta de otro negocio no se abre."""
    from core.db.models import Conversation, Message
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    imagen = _JPEG + b"compartida-entre-negocios"
    vision["leido"] = FUERTE
    tid, aid = await _negocio_con_agente()
    p = await _pedido(tid, imagen=imagen)
    assert (await _comprobar(tid, aid, p))["resultado"] == "pagado"
    tid2, aid2 = await _negocio_con_agente()
    q = await _pedido(tid2, imagen=imagen)
    assert (await _comprobar(tid2, aid2, q))["resultado"] == "pagado"  # (a) no es duplicado

    # (b) La foto llega por otra conversación del mismo cliente: no cuenta.
    r = await _pedido(tid, con_imagen=False)
    async with tenant_scope(tid), get_session() as session:
        otra = Conversation(tenant_id=tid, customer_id=r["customer_id"])
        session.add(otra)
        await session.flush()
        session.add(Message(
            tenant_id=tid, conversation_id=otra.id, direction="inbound", sender_type="customer",
            content="[imagen]", media_type="image/jpeg", media_url="x/media/otra.jpg", created_at=datetime.now(UTC),
        ))
    assert (await _comprobar(tid, aid, r))["error"] == "sin_comprobante"

    # (c) Una key limpia de la carpeta de otro negocio no se abre.
    from core import almacenamiento
    from core.shared.tenant import tenant_slug

    s = await _pedido(tid, con_imagen=False)
    async with tenant_scope(tid2):
        slug2 = await tenant_slug(tid2)
    ajena = almacenamiento.guardar("media", _JPEG + b"ajena", mimetype="image/jpeg", tenant_slug=slug2)
    async with tenant_scope(tid), get_session() as session:
        session.add(Message(
            tenant_id=tid, conversation_id=s["conversation_id"], direction="inbound", sender_type="customer",
            content="[imagen]", media_type="image/jpeg", media_url=ajena.key, created_at=datetime.now(UTC),
        ))
    llamadas = vision["llamadas"]
    assert (await _comprobar(tid, aid, s))["error"] == "sin_comprobante"
    assert vision["llamadas"] == llamadas


async def test_un_comprobante_que_coincide_en_un_pedido_cancelado_espera_a_una_persona(vision) -> None:  # type: ignore[no-untyped-def]
    """HU-TDA-06: el pedido ya no está abierto, así que nadie lo da por pagado solo."""
    from sqlalchemy import text

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid, aid = await _negocio_con_agente()
    p = await _pedido(tid)
    async with tenant_scope(tid), get_session() as session:
        await session.execute(text("update pack_commerce_orders set status = 'cancelado' where id = :i"), {"i": p["order_id"]})
    vision["leido"] = FUERTE
    r = await _comprobar(tid, aid, p)
    assert r["resultado"] == "en_revision" and "pago_confirmado" not in r
    assert await _estado(tid, p["order_id"]) == ("en_revision", 1, 0)
    async with tenant_scope(tid), get_session() as session:
        fila = (
            await session.execute(
                text("select status, match from pack_commerce_payment_proofs where order_id = :i"), {"i": p["order_id"]}
            )
        ).one()
    assert fila.status == "en_revision" and "pedido_no_abierto" in fila.match["motivos"]


async def test_la_misma_foto_no_confirma_un_pago_que_ya_se_devolvio(vision) -> None:  # type: ignore[no-untyped-def]
    """HU-TDA-06: manda el pedido, no lo que dijo la foto en su momento."""
    from sqlalchemy import text

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid, aid = await _negocio_con_agente()
    p = await _pedido(tid)
    vision["leido"] = FUERTE
    assert (await _comprobar(tid, aid, p))["resultado"] == "pagado"
    for pago, espera in (("devuelto", ("error", "pago_devuelto")), ("rechazado", ("resultado", "rechazado"))):
        async with tenant_scope(tid), get_session() as session:
            await session.execute(
                text("update pack_commerce_orders set payment_status = :e where id = :i"), {"e": pago, "i": p["order_id"]}
            )
        r = await _comprobar(tid, aid, p)
        assert r[espera[0]] == espera[1] and "pago_confirmado" not in r


async def test_si_el_total_cambia_mientras_se_lee_la_foto_no_se_da_por_pagado(vision, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from pack_commerce import comprobantes
    from sqlalchemy import text

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid, aid = await _negocio_con_agente()
    p = await _pedido(tid)
    vision["leido"] = FUERTE
    original = comprobantes.leer_comprobante

    async def leer(*a, **k):  # type: ignore[no-untyped-def]
        async with tenant_scope(tid), get_session() as session:
            await session.execute(text("update pack_commerce_orders set total = total + 1000 where id = :i"), {"i": p["order_id"]})
        return await original(*a, **k)

    monkeypatch.setattr(comprobantes, "leer_comprobante", leer)
    r = await _comprobar(tid, aid, p)
    assert r["resultado"] == "en_revision" and "pago_confirmado" not in r
    assert (await _estado(tid, p["order_id"]))[0] == "en_revision"
