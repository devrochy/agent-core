"""Crons de cobranza: `marcar_mora` y `cierre_diario` sobre préstamos reales (HU-COB-06).

Requiere el stack local.
"""

from __future__ import annotations

import os
from datetime import date, timedelta
from decimal import Decimal

import pytest
from test_pack_cobranza_permisos_gestor import TODOS, _escenario, _fijar_permisos

pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.aislamiento,
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]


async def _cliente_con_prestamo(esc, nombre: str, vencimientos: list[int], estatus: str = "vigente"):
    """Cliente con un préstamo y una cuota por cada offset de días (negativo = vencida)."""
    from pack_cobranza.models import Cliente, Cuota, Prestamo

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(esc.tid):
        async with get_session() as session:
            c = Cliente(tenant_id=esc.tid, cartera_id=esc.cartera_id, nombre=nombre)
            session.add(c)
            await session.flush()
            p = Prestamo(
                tenant_id=esc.tid, cliente_id=c.id, cartera_id=esc.cartera_id, valor=Decimal(100000),
                saldo=Decimal(100000), num_cuotas=len(vencimientos), dias_entre_cuotas=1,
                fecha_otorgado=date.today() - timedelta(days=10), estatus=estatus,
            )
            session.add(p)
            await session.flush()
            ids = []
            for n, off in enumerate(vencimientos, start=1):
                q = Cuota(
                    tenant_id=esc.tid, prestamo_id=p.id, numero_cuota=n, valor_esperado=Decimal(10000),
                    fecha_vencimiento=date.today() + timedelta(days=off), estatus="pendiente",
                )
                session.add(q)
                await session.flush()
                ids.append(q.id)
            return c.id, ids


async def _estado(esc, cliente_id, cuota_ids):
    from pack_cobranza.models import Cliente, Cuota

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(esc.tid):
        async with get_session() as session:
            cli = await session.get(Cliente, cliente_id)
            return cli.color_riesgo, [(await session.get(Cuota, i)).estatus for i in cuota_ids]


async def test_marcar_mora_marca_vencidas_y_pinta_el_riesgo(app_client) -> None:
    from pack_cobranza.jobs import marcar_mora

    esc = await _escenario(app_client, "job-mora")
    await _fijar_permisos(esc, set(TODOS))
    moroso, c_moroso = await _cliente_con_prestamo(esc, "Moroso", [-3, 5])
    al_dia, c_dia = await _cliente_con_prestamo(esc, "Al día", [2, 9])
    cerrado, c_cerr = await _cliente_con_prestamo(esc, "Sin préstamo vigente", [-4], estatus="pagado")

    await marcar_mora()
    await marcar_mora()  # idempotente

    color, estados = await _estado(esc, moroso, c_moroso)
    assert color == "rojo" and estados == ["atrasada", "pendiente"]
    color, estados = await _estado(esc, al_dia, c_dia)
    assert color == "azul" and estados == ["pendiente", "pendiente"]
    color, _ = await _estado(esc, cerrado, c_cerr)
    assert color == "blanco"  # sin préstamo vigente no hay riesgo, aunque tenga cuotas viejas


async def test_cierre_diario_congela_el_dia_y_no_duplica(app_client) -> None:
    from pack_cobranza.jobs import cierre_diario
    from pack_cobranza.models import CarteraEstadisticasSnapshot, ReporteDiario
    from sqlalchemy import func, select

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    esc = await _escenario(app_client, "job-cierre")
    await _fijar_permisos(esc, set(TODOS))
    await _cliente_con_prestamo(esc, "Para cierre", [-1, 3])

    await cierre_diario()
    await cierre_diario()

    async with tenant_scope(esc.tid):
        async with get_session() as session:
            reportes = (
                await session.execute(
                    select(func.count()).select_from(ReporteDiario).where(ReporteDiario.cartera_id == esc.cartera_id)
                )
            ).scalar_one()
            snaps = (
                await session.execute(
                    select(CarteraEstadisticasSnapshot).where(CarteraEstadisticasSnapshot.cartera_id == esc.cartera_id)
                )
            ).scalars().all()
    assert reportes == 1 and len(snaps) == 1
    datos = snaps[0].datos
    assert datos["clientes"] >= 2 and datos["prestamos_vigentes"] >= 2
    assert datos["saldo"] >= 20000
