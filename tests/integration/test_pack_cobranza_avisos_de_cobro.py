"""Avisos internos del ciclo de cobro: antes, el día y en mora (HU-COB-10).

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


async def _config(esc, **campos):
    from pack_cobranza.models import CarteraConfig
    from sqlalchemy import select

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(esc.tid):
        async with get_session() as session:
            cfg = (await session.execute(select(CarteraConfig).where(CarteraConfig.cartera_id == esc.cartera_id))).scalar_one_or_none()
            if cfg is None:
                cfg = CarteraConfig(tenant_id=esc.tid, cartera_id=esc.cartera_id)
                session.add(cfg)
            cfg.dias_anticipacion_notificacion = 0
            cfg.aviso_dia_cobro = False
            cfg.umbral_mora_notificacion = 0
            for k, v in campos.items():
                setattr(cfg, k, v)


async def _cliente(esc, nombre: str, cuotas: list[tuple[int, str]]):
    """Cliente con préstamo vigente y una cuota de 10.000 por cada (offset de días, estatus)."""
    from pack_cobranza.models import Cliente, Cuota, Prestamo

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(esc.tid):
        async with get_session() as session:
            c = Cliente(tenant_id=esc.tid, cartera_id=esc.cartera_id, nombre=nombre)
            session.add(c)
            await session.flush()
            p = Prestamo(tenant_id=esc.tid, cliente_id=c.id, cartera_id=esc.cartera_id, valor=Decimal(100000), saldo=Decimal(100000), num_cuotas=len(cuotas), dias_entre_cuotas=1, fecha_otorgado=date.today() - timedelta(days=20))
            session.add(p)
            await session.flush()
            for n, (off, estatus) in enumerate(cuotas, start=1):
                session.add(Cuota(tenant_id=esc.tid, prestamo_id=p.id, numero_cuota=n, valor_esperado=Decimal(10000), fecha_vencimiento=date.today() + timedelta(days=off), estatus=estatus))


async def _avisos(esc):
    from pack_cobranza.avisos import avisos_de_cartera
    from pack_cobranza.models import Cartera, CarteraConfig
    from sqlalchemy import select

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(esc.tid):
        async with get_session() as session:
            cartera = await session.get(Cartera, esc.cartera_id)
            cfg = (await session.execute(select(CarteraConfig).where(CarteraConfig.cartera_id == esc.cartera_id))).scalar_one_or_none()
            return {a.tipo: a for a in await avisos_de_cartera(session, esc.tid, cartera, cfg, date.today())}


async def _sin_cuotas_del_escenario(esc) -> None:
    """El escenario trae un préstamo con cuotas propias: se apartan para contar solo las de la prueba."""
    from datetime import UTC, datetime

    from pack_cobranza.models import Cuota
    from sqlalchemy import update

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(esc.tid):
        async with get_session() as session:
            await session.execute(update(Cuota).where(Cuota.prestamo_id == esc.prestamo_id).values(deleted_at=datetime.now(UTC)))


async def _con_ciclo(app_client, slug: str):
    esc = await _escenario(app_client, slug)
    await _fijar_permisos(esc, set(TODOS))
    await _sin_cuotas_del_escenario(esc)
    await _cliente(esc, "Vence en 2", [(2, "pendiente"), (2, "pendiente")])
    await _cliente(esc, "Vence hoy", [(0, "pendiente")])
    await _cliente(esc, "En mora", [(-3, "atrasada"), (-2, "atrasada"), (5, "pendiente")])
    await _cliente(esc, "Una mora", [(-1, "atrasada")])
    return esc


async def test_sin_configuracion_no_hay_avisos(app_client) -> None:
    esc = await _con_ciclo(app_client, "avi-nada")
    await _config(esc)
    assert await _avisos(esc) == {}


async def test_recordatorio_dia_de_cobro_y_mora_cuentan_lo_que_toca(app_client) -> None:
    esc = await _con_ciclo(app_client, "avi-todo")
    await _config(esc, dias_anticipacion_notificacion=2, aviso_dia_cobro=True, umbral_mora_notificacion=2)
    avisos = await _avisos(esc)

    r = avisos["recordatorio"]
    assert (r.cuotas, r.clientes, r.valor) == (2, 1, Decimal(20000))
    d = avisos["dia_de_cobro"]
    assert (d.cuotas, d.clientes, d.valor) == (1, 1, Decimal(10000))
    m = avisos["mora"]  # solo el cliente con 2 cuotas atrasadas llega al umbral; el de 1 no
    assert (m.cuotas, m.clientes, m.valor) == (2, 1, Decimal(20000))
    assert len({a.clave for a in avisos.values()}) == 3


async def test_cada_aviso_se_activa_por_separado(app_client) -> None:
    esc = await _con_ciclo(app_client, "avi-uno")
    await _config(esc, aviso_dia_cobro=True)
    assert set(await _avisos(esc)) == {"dia_de_cobro"}
    await _config(esc, umbral_mora_notificacion=1)
    assert set(await _avisos(esc)) == {"mora"}
    assert (await _avisos(esc))["mora"].clientes == 2  # con umbral 1 entran los dos morosos


async def test_el_cron_notifica_una_sola_vez_por_dia(app_client) -> None:
    from pack_cobranza.jobs import avisos_de_cobro
    from sqlalchemy import select

    from core.db.models import Notification
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    esc = await _con_ciclo(app_client, "avi-cron")
    await _config(esc, aviso_dia_cobro=True, umbral_mora_notificacion=2)

    await avisos_de_cobro()
    await avisos_de_cobro()  # idempotente: el dedupe del centro de notificaciones lo frena

    async with tenant_scope(esc.tid):
        async with get_session() as session:
            filas = (
                await session.execute(
                    select(Notification).where(Notification.tenant_id == esc.tid, Notification.event_key.like("cobranza.aviso_%"))
                )
            ).scalars().all()
    assert sorted(n.event_key for n in filas) == ["cobranza.aviso_dia_de_cobro", "cobranza.aviso_mora"]
    assert all("Vence" not in (n.body or "") and "Una mora" not in (n.body or "") for n in filas)  # sin nombres de clientes
