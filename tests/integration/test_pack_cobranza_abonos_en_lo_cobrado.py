"""Un abono sin cuota cuenta como cobrado en todas las cuentas, igual que en el cierre diario.

Antes el cierre sumaba pagos y abonos, pero la liquidación (y su comisión), el reporte y los resúmenes
solo sumaban pagos. Requiere el stack local.
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from test_pack_cobranza_permisos_gestor import Escenario
from test_pack_cobranza_reversion_dinero import ADMIN, _con_prestamo

pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.aislamiento,
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

PAGO, ABONO = 20000, 15000
TOTAL = PAGO + ABONO


async def _con_pago_y_abono(app_client, slug: str):
    """Un pago y un abono vivos, otro abono borrado (no cuenta) y una comisión del 10 %."""
    from pack_cobranza.models import Abono, CarteraConfig
    from sqlalchemy import select

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    esc, h, prestamo = await _con_prestamo(app_client, slug)
    url = f"{ADMIN}/loans/{prestamo['id']}"
    r = await app_client.post(f"{url}/credits", json={"valor": 7000}, headers=h)
    assert r.status_code == 204, r.text
    async with tenant_scope(esc.tid), get_session() as session:
        borrado = (await session.execute(select(Abono.id).where(Abono.tenant_id == esc.tid))).scalar_one()
        cfg = (
            await session.execute(
                select(CarteraConfig).where(
                    CarteraConfig.tenant_id == esc.tid, CarteraConfig.cartera_id == esc.cartera_id
                )
            )
        ).scalar_one_or_none()
        if cfg is None:
            cfg = CarteraConfig(tenant_id=esc.tid, cartera_id=esc.cartera_id)
            session.add(cfg)
        cfg.comision_porcentaje = Decimal(10)
    assert (await app_client.delete(f"{ADMIN}/credits/{borrado}", headers=h)).status_code == 204
    r = await app_client.post(
        f"{url}/payments", json={"valor": PAGO, "cuota_id": prestamo["cuotas"][0]["id"]}, headers=h
    )
    assert r.status_code == 204, r.text
    r = await app_client.post(f"{url}/credits", json={"valor": ABONO}, headers=h)
    assert r.status_code == 204, r.text
    return esc, h


async def _cobrado_del_cierre(app_client, esc: Escenario, h) -> float:
    from pack_cobranza.models import ReporteDiario
    from sqlalchemy import select

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    r = await app_client.post(f"{ADMIN}/portfolios/{esc.cartera_id}/cash/closing", headers=h)
    assert r.status_code == 204, r.text
    async with tenant_scope(esc.tid), get_session() as session:
        fila = select(ReporteDiario.cobrado).where(
            ReporteDiario.tenant_id == esc.tid, ReporteDiario.cartera_id == esc.cartera_id
        )
        return float((await session.execute(fila)).scalar_one())


async def test_la_liquidacion_y_su_comision_cuentan_el_abono_igual_que_el_cierre(app_client) -> None:
    esc, h = await _con_pago_y_abono(app_client, "abo-liq")
    r = await app_client.post(
        f"{ADMIN}/portfolios/{esc.cartera_id}/liquidations", json={"periodo": "diario"}, headers=h
    )
    assert r.status_code == 201, r.text
    assert r.json()["cobrado"] == TOTAL == await _cobrado_del_cierre(app_client, esc, h)
    assert r.json()["comision"] == TOTAL * 0.10


async def test_la_liquidacion_del_panel_clasico_cuenta_el_abono(app_client) -> None:
    from pack_cobranza.admin import _generar_liquidacion
    from pack_cobranza.models import Liquidacion
    from sqlalchemy import select

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    esc, _ = await _con_pago_y_abono(app_client, "abo-clasico")
    async with tenant_scope(esc.tid):
        await _generar_liquidacion(esc.cartera_id, "diario")
        async with get_session() as session:
            liq = (await session.execute(select(Liquidacion).where(Liquidacion.tenant_id == esc.tid))).scalar_one()
    assert liq.total_cobrado == TOTAL
    assert liq.comision_valor == TOTAL // 10


async def test_el_reporte_y_el_resumen_del_negocio_cuentan_el_abono(app_client) -> None:
    from pack_cobranza.resumen import kpis

    from core.admin.resumen_registry import PeriodoResumen
    from core.shared.tenant import tenant_scope

    esc, h = await _con_pago_y_abono(app_client, "abo-rep")
    r = await app_client.get(f"{ADMIN}/reports", headers=h)
    assert r.status_code == 200, r.text
    assert sum(f["cobrado"] for f in r.json()["filas"]) == TOTAL

    r = await app_client.get(f"{ADMIN}/summary", headers=h)
    assert r.status_code == 200, r.text
    assert next(k["value"] for k in r.json()["kpis"] if k["label"] == "Cobrado (7 días)") == "35.000"
    r = await app_client.get(f"{ADMIN}/portfolios/{esc.cartera_id}", headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["cobrado_30d"] == TOTAL

    hasta = datetime.now(UTC) + timedelta(minutes=1)
    async with tenant_scope(esc.tid):
        desde = hasta - timedelta(days=7)
        periodo = PeriodoResumen(desde=desde, hasta=hasta, previo_desde=desde - timedelta(days=7), previo_hasta=desde)
        filas = await kpis(esc.tid, periodo)
    recaudo = next(k for k in filas if k.id == "recaudo")
    assert recaudo.valor == TOTAL
    assert recaudo.previo == 0  # el período anterior no toma los abonos de este


async def test_lo_cobrado_respeta_fechas_cartera_y_negocio(app_client) -> None:
    from pack_cobranza.recaudo import total_cobrado

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    esc, _ = await _con_pago_y_abono(app_client, "abo-filtros")
    ajeno, _ = await _con_pago_y_abono(app_client, "abo-ajeno")
    manana = datetime.now(UTC) + timedelta(days=1)
    async with tenant_scope(esc.tid), get_session() as session:
        assert await total_cobrado(session, esc.tid) == TOTAL
        assert await total_cobrado(session, esc.tid, desde=manana) == 0
        assert await total_cobrado(session, esc.tid, hasta=manana - timedelta(days=2)) == 0
        assert await total_cobrado(session, esc.tid, clientes=[esc.cliente_id]) == TOTAL
        assert await total_cobrado(session, esc.tid, clientes=[]) == 0
        assert await total_cobrado(session, esc.tid, prestamos=[uuid.uuid4()]) == 0
        assert await total_cobrado(session, esc.tid, clientes=[ajeno.cliente_id]) == 0


async def test_el_abono_anunciado_por_el_chat_cuenta_solo_cuando_entra_el_dinero(app_client) -> None:
    """El asistente anota lo que el cliente dice que va a abonar: eso todavía no es dinero recibido."""
    from pack_cobranza.models import Abono
    from pack_cobranza.recaudo import total_cobrado

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    esc, h, prestamo = await _con_prestamo(app_client, "abo-chat")
    async with tenant_scope(esc.tid), get_session() as session:
        for quien, valor in (("ia", ABONO), (None, 1000)):  # sin autor: fila antigua, sí cuenta
            session.add(
                Abono(
                    tenant_id=esc.tid,
                    prestamo_id=uuid.UUID(prestamo["id"]),
                    cliente_id=esc.cliente_id,
                    valor=valor,
                    registrado_por=quien,
                )
            )
    async with tenant_scope(esc.tid), get_session() as session:
        assert await total_cobrado(session, esc.tid) == 1000
    assert await _cobrado_del_cierre(app_client, esc, h) == 1000

    # Llega el dinero y una persona lo registra: cuenta una sola vez.
    r = await app_client.post(f"{ADMIN}/loans/{prestamo['id']}/credits", json={"valor": ABONO}, headers=h)
    assert r.status_code == 204, r.text
    async with tenant_scope(esc.tid), get_session() as session:
        assert await total_cobrado(session, esc.tid) == 1000 + ABONO
