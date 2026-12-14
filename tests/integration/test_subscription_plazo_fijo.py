"""HU-INMO-08 · suscripciones de plazo fijo con identidad por referencia (ADR-0160), contra la BD real.

Gherkin de la HU: dos contratos conviven (identidad por referencia), inicio y día de pago, sin autogestión
(fail-closed), valor programado sin prorrateo. Más lo que el dictamen del arquitecto pidió blindar: el fin del
plazo, la mora que no pausa un contrato, el aislamiento entre negocios y que las inscripciones a planes no vean
los contratos.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from _api_helpers import uniq
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.aislamiento,
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

DUENIO = "pack_inmobiliario"
HOY = datetime.now(UTC)


async def _negocio() -> uuid.UUID:
    from _habilidades import onboard_tenant

    slug = uniq("plazo")
    tid, _ = await onboard_tenant(
        name=f"Plazo {slug}", slug=slug, admin_email="admin@local", packs=["pack_subscriptions"], sembrar_ejemplos=False
    )
    return tid


async def _cliente(tid: uuid.UUID) -> uuid.UUID:
    from core.db.models import Customer
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        async with get_session() as session:
            c = Customer(
                tenant_id=tid, channel="whatsapp", external_id=f"whatsapp:{uniq('c')}", name="Arrendatario",
                contact_phone=f"+57300{uuid.uuid4().int % 10_000_000:07d}",
            )
            session.add(c)
            await session.flush()
            return c.id


async def _contrato(tid: uuid.UUID, cliente: uuid.UUID, ref: str, **kw):
    from pack_subscriptions.capability import SubscriptionCapabilityImpl

    from core.shared.tenant import tenant_scope

    datos = {
        "customer_id": cliente, "referencia": ref, "concepto": "Arriendo apto 301", "valor": "1500000",
        "inicio": (HOY + timedelta(days=1)).date(), "dia_pago": 5,
        "fin": (HOY + timedelta(days=400)).date(), "pack_duenio": DUENIO, **kw,
    }
    async with tenant_scope(tid):
        return await SubscriptionCapabilityImpl().crear_contrato(**datos)


async def _sub(tid: uuid.UUID, sub_id: str):
    from pack_subscriptions.models import Subscription

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        async with get_session() as s:
            return await s.get(Subscription, uuid.UUID(sub_id))


async def _cargos(tid: uuid.UUID, sub_id: str):
    from pack_subscriptions.models import SubscriptionCharge

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        async with get_session() as s:
            return list(
                (await s.execute(select(SubscriptionCharge).where(SubscriptionCharge.subscription_id == uuid.UUID(sub_id))))
                .scalars()
                .all()
            )


async def _cap(tid: uuid.UUID, nombre: str, *args, **kw):
    from pack_subscriptions.capability import SubscriptionCapabilityImpl

    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        return await getattr(SubscriptionCapabilityImpl(), nombre)(*args, **kw)


@pytest.mark.asyncio
async def test_dos_contratos_conviven_y_la_misma_referencia_es_idempotente() -> None:
    tid = await _negocio()
    cliente = await _cliente(tid)
    a = await _contrato(tid, cliente, "inmobiliario:contrato:A")
    b = await _contrato(tid, cliente, "inmobiliario:contrato:B")
    otra_vez = await _contrato(tid, cliente, "inmobiliario:contrato:A")
    assert a["subscription_id"] != b["subscription_id"]
    assert otra_vez["subscription_id"] == a["subscription_id"] and otra_vez["contrato"] == "repetido"
    assert a["plazo_fijo"] and not a["autogestion"] and a["plan_id"] is None
    assert a["numero_publico"].startswith("SUB-")
    # La primera no cambió al crear la segunda.
    assert (await _sub(tid, a["subscription_id"])).estado == "activa"


@pytest.mark.asyncio
async def test_misma_referencia_con_otros_datos_se_rechaza() -> None:
    from core.subscriptions import SubscriptionError

    tid = await _negocio()
    cliente = await _cliente(tid)
    await _contrato(tid, cliente, "inmobiliario:contrato:X")
    with pytest.raises(SubscriptionError) as exc:
        await _contrato(tid, cliente, "inmobiliario:contrato:X", valor="1600000")
    assert exc.value.code == "contrato_distinto"


@pytest.mark.asyncio
async def test_creaciones_simultaneas_de_la_misma_referencia_dejan_un_contrato() -> None:
    tid = await _negocio()
    cliente = await _cliente(tid)
    vistas = await asyncio.gather(*[_contrato(tid, cliente, "inmobiliario:contrato:Z") for _ in range(4)])
    assert len({v["subscription_id"] for v in vistas}) == 1


@pytest.mark.asyncio
async def test_inicio_y_dia_de_pago_el_primer_cargo_vence_el_dia_de_pago_y_no_se_da_por_pagado() -> None:
    from pack_subscriptions.contratos import primer_cobro

    assert primer_cobro(datetime(2027, 11, 1, 12, tzinfo=UTC), 5) == datetime(2027, 11, 5, 12, tzinfo=UTC)
    assert primer_cobro(datetime(2027, 11, 8, 12, tzinfo=UTC), 5) == datetime(2027, 12, 5, 12, tzinfo=UTC)
    assert primer_cobro(datetime(2027, 1, 20, 12, tzinfo=UTC), 31) == datetime(2027, 1, 31, 12, tzinfo=UTC)
    assert primer_cobro(datetime(2027, 2, 1, 12, tzinfo=UTC), 31) == datetime(2027, 2, 28, 12, tzinfo=UTC)

    tid = await _negocio()
    cliente = await _cliente(tid)
    futuro = (HOY + timedelta(days=60)).date().replace(day=1)
    v = await _contrato(tid, cliente, "inmobiliario:contrato:F", inicio=futuro, fin=None)
    assert datetime.fromisoformat(v["proximo_cargo"]).day == 5
    assert await _cargos(tid, v["subscription_id"]) == []  # nada se da por pagado ni se cobra de antemano


@pytest.mark.asyncio
async def test_cobrar_periodo_inicial_crea_el_cargo_pendiente() -> None:
    tid = await _negocio()
    cliente = await _cliente(tid)
    v = await _contrato(tid, cliente, "inmobiliario:contrato:C", cobrar_periodo_inicial=True)
    cargos = await _cargos(tid, v["subscription_id"])
    assert len(cargos) == 1 and cargos[0].estado == "pendiente" and cargos[0].monto == Decimal("1500000")


@pytest.mark.asyncio
async def test_sin_autogestion_el_proveedor_rechaza_y_solo_el_duenio_o_el_panel_gestionan() -> None:
    from core.subscriptions import SubscriptionError

    tid = await _negocio()
    cliente = await _cliente(tid)
    v = await _contrato(tid, cliente, "inmobiliario:contrato:G")
    sid = uuid.UUID(v["subscription_id"])
    for accion in ("pause", "cancel"):
        with pytest.raises(SubscriptionError) as exc:
            await _cap(tid, accion, sid, actor="asistente")
        assert exc.value.code == "sin_autogestion" and exc.value.escalate
    with pytest.raises(SubscriptionError) as exc:
        await _cap(tid, "change_plan", sid, plan_id=str(uuid.uuid4()), plan={"precio": 1}, actor="asistente")
    assert exc.value.code == "sin_autogestion"
    with pytest.raises(SubscriptionError) as exc:  # un pack que no es el dueño tampoco
        await _cap(tid, "cancel", sid, solicitante="pack_otro")
    assert exc.value.code == "sin_autogestion"
    assert (await _sub(tid, v["subscription_id"])).estado == "activa"
    # Un contrato no se pausa ni con permiso; el panel y el dueño lo cancelan.
    with pytest.raises(SubscriptionError) as exc:
        await _cap(tid, "pause", sid, actor="admin:a@b.co")
    assert exc.value.code == "contrato_no_se_pausa"
    vista = await _cap(tid, "cancel", sid, solicitante=DUENIO)
    assert vista["estado"] == "cancelada"


@pytest.mark.asyncio
async def test_valor_programado_lo_usan_los_cargos_siguientes_sin_prorrateo() -> None:
    from pack_subscriptions.jobs import generar_cargo_de

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope
    from core.subscriptions import SubscriptionError

    tid = await _negocio()
    cliente = await _cliente(tid)
    v = await _contrato(tid, cliente, "inmobiliario:contrato:V", inicio=HOY.date(), fin=None, dia_pago=HOY.day)
    sid = uuid.UUID(v["subscription_id"])
    with pytest.raises(SubscriptionError):  # solo el dueño o el panel
        await _cap(tid, "programar_valor", sid, valor="1650000", desde=HOY.date(), solicitante="otro")
    await _cap(tid, "programar_valor", sid, valor="1650000", desde=HOY.date(), solicitante=DUENIO)
    async with tenant_scope(tid):
        async with get_session() as session:
            sub = await session.get(__import__("pack_subscriptions.models", fromlist=["Subscription"]).Subscription, sid)
            cargo = await generar_cargo_de(session, tid, sub, HOY + timedelta(days=1), cap=None, config=await _config())
            assert cargo is not None and cargo.monto == Decimal("1650000")
            assert sub.valor_periodo == Decimal("1650000") and sub.cambio_programado is None


async def _config():
    from pack_subscriptions.capability import _config as cfg

    return await cfg()


@pytest.mark.asyncio
async def test_no_se_genera_cargo_despues_del_fin_y_el_contrato_termina() -> None:
    from pack_subscriptions.contratos import finalizar_vencidos
    from pack_subscriptions.jobs import generar_cargo_de

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    cliente = await _cliente(tid)
    fin = HOY.date() + timedelta(days=40)
    v = await _contrato(tid, cliente, "inmobiliario:contrato:E", inicio=HOY.date(), fin=fin, dia_pago=HOY.day)
    async with tenant_scope(tid):
        async with get_session() as session:
            sub = await session.get(type(await _sub(tid, v["subscription_id"])), uuid.UUID(v["subscription_id"]))
            sub.proximo_cargo = datetime.combine(fin, datetime.min.time(), UTC).replace(hour=12) - timedelta(days=5)
            await generar_cargo_de(session, tid, sub, HOY, cap=None, config=await _config())
            assert sub.proximo_cargo is None  # el siguiente caería después del fin
            # Con un cargo pendiente sigue viva; pagado el cargo y pasado el fin, termina.
            ahora = datetime.combine(fin, datetime.min.time(), UTC) + timedelta(days=2)
            assert await finalizar_vencidos(session, tid, ahora) == 0
            for c in await _cargos_de(session, sub):
                c.estado = "pagado"
            await session.flush()
            assert await finalizar_vencidos(session, tid, ahora) == 1
            assert sub.estado == "cancelada" and sub.motivo_cancelacion == "fin_de_plazo"


async def _cargos_de(session, sub):
    from pack_subscriptions.models import SubscriptionCharge

    return list(
        (await session.execute(select(SubscriptionCharge).where(SubscriptionCharge.subscription_id == sub.id)))
        .scalars()
        .all()
    )


@pytest.mark.asyncio
async def test_un_contrato_en_mora_no_se_pausa_y_sigue_acumulando_cargos() -> None:
    from pack_subscriptions.jobs import _generar_cargos

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    cliente = await _cliente(tid)
    v = await _contrato(tid, cliente, "inmobiliario:contrato:M", inicio=HOY.date(), fin=None, dia_pago=HOY.day)
    async with tenant_scope(tid):
        async with get_session() as session:
            sub = await session.get(type(await _sub(tid, v["subscription_id"])), uuid.UUID(v["subscription_id"]))
            sub.estado = "vencida"
            sub.proximo_cargo = HOY - timedelta(days=1)
    await _generar_cargos(HOY)
    assert len(await _cargos(tid, v["subscription_id"])) == 1


@pytest.mark.asyncio
async def test_la_inscripcion_a_un_plan_no_ve_los_contratos() -> None:
    from pack_subscriptions import planes
    from pack_subscriptions.capability import SubscriptionCapabilityImpl

    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    cliente = await _cliente(tid)
    await _contrato(tid, cliente, "inmobiliario:contrato:P")
    async with tenant_scope(tid):
        await planes.crear(planes.DatosDePlan(codigo="PRO", nombre="Pro", precio=Decimal("0"), periodicidad="mensual"))
        vista = await SubscriptionCapabilityImpl().inscribir(
            customer_id=cliente, plan_code="PRO", datos_alta={}, origen="panel"
        )
    assert vista["inscripcion"] == "nueva"  # ni ya_tiene_suscripcion ni cambio de plan sobre el contrato


@pytest.mark.asyncio
async def test_cliente_de_otro_negocio_y_aislamiento_de_la_referencia() -> None:
    from core.subscriptions import SubscriptionError

    a, b = await _negocio(), await _negocio()
    ajeno = await _cliente(b)
    with pytest.raises(SubscriptionError) as exc:
        await _contrato(a, ajeno, "inmobiliario:contrato:Q")
    assert exc.value.code == "cliente_no_encontrado"
    # La misma referencia en dos negocios es válida: la identidad incluye el negocio.
    va = await _contrato(a, await _cliente(a), "inmobiliario:contrato:Q")
    vb = await _contrato(b, ajeno, "inmobiliario:contrato:Q")
    assert va["subscription_id"] != vb["subscription_id"]
    # RLS: el negocio A no ve la suscripción de B.
    assert await _sub(a, vb["subscription_id"]) is None


@pytest.mark.asyncio
async def test_bd_exige_plan_salvo_plazo_fijo_y_referencia_unica() -> None:
    from pack_subscriptions.inscripcion import _siguiente_numero
    from pack_subscriptions.models import Subscription

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    cliente = await _cliente(tid)
    with pytest.raises(IntegrityError):
        async with tenant_scope(tid):
            async with get_session() as s:
                s.add(Subscription(tenant_id=tid, customer_id=cliente, numero_publico=await _siguiente_numero(s, "SUB"),
                                   concepto="x", estado="activa", valor_periodo=Decimal("1")))
                await s.flush()


@pytest.mark.asyncio
async def test_bd_rechaza_dos_contratos_con_la_misma_referencia() -> None:
    from pack_subscriptions.inscripcion import _siguiente_numero
    from pack_subscriptions.models import Subscription

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    cliente = await _cliente(tid)
    with pytest.raises(IntegrityError):
        async with tenant_scope(tid):
            async with get_session() as s:
                for _ in range(2):
                    s.add(Subscription(
                        tenant_id=tid, customer_id=cliente, numero_publico=await _siguiente_numero(s, "SUB"),
                        concepto="x", estado="activa", valor_periodo=Decimal("1"), plazo_fijo=True,
                        referencia_externa="inmobiliario:contrato:DUP", autogestion=False, pack_duenio=DUENIO,
                    ))
                await s.flush()
