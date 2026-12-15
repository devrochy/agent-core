"""#412 · citas pasadas que quedan en `scheduled`: aviso, cierre a los 3 días y listado con las ya marcadas.

El job avisa una sola vez por cita (a las `AVISO_HORAS`), cierra en `sin_marcar` las que llevan `CIERRE_DIAS` sin marcar
y no toca las futuras ni las ya marcadas. El listado del asistente sigue mostrando una cita marcada en las últimas 24 h.
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.aislamiento,
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]


async def _negocio() -> uuid.UUID:
    from test_calendar_interno import _configurar, _tenant_calendario

    tid = await _tenant_calendario()
    await _configurar(tid)
    return tid


async def _cita(
    tid: uuid.UUID, *, fin: datetime, status: str = "scheduled", cliente: uuid.UUID | None = None,
    asignado: uuid.UUID | None = None, titulo: str = "Corte",
) -> uuid.UUID:
    from pack_calendar.models import Appointment

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        async with get_session() as session:
            cita = Appointment(
                tenant_id=tid, customer_id=cliente, title=titulo, status=status, asignado_admin_id=asignado,
                start_at=fin - timedelta(hours=1), end_at=fin, created_at=fin - timedelta(days=5),
            )
            session.add(cita)
            await session.flush()
            return cita.id


async def _estado(tid: uuid.UUID, cita_id: uuid.UUID) -> str:
    from pack_calendar.models import Appointment

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        async with get_session() as session:
            return (await session.execute(select(Appointment.status).where(Appointment.id == cita_id))).scalar_one()


async def _avisos(tid: uuid.UUID) -> list:
    from core.db.models import Notification
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        async with get_session() as session:
            return list(
                (
                    await session.execute(
                        select(Notification).where(
                            Notification.tenant_id == tid, Notification.event_key == "calendar.cita_sin_marcar"
                        )
                    )
                ).scalars().all()
            )


async def test_el_job_avisa_una_vez_cierra_a_los_3_dias_y_no_toca_lo_demas(monkeypatch) -> None:
    from pack_calendar import jobs

    tid = await _negocio()
    otro = await _negocio()
    ahora = datetime.now(UTC)
    asignado = uuid.uuid4()

    reciente = await _cita(tid, fin=ahora - timedelta(hours=jobs.AVISO_HORAS + 1), asignado=asignado)
    muy_reciente = await _cita(tid, fin=ahora - timedelta(hours=1))  # aún dentro del margen: ni aviso ni cierre
    vieja = await _cita(tid, fin=ahora - timedelta(days=jobs.CIERRE_DIAS, hours=1))
    futura = await _cita(tid, fin=ahora + timedelta(days=1))
    marcada = await _cita(tid, fin=ahora - timedelta(days=5), status="asistio")
    ajena = await _cita(otro, fin=ahora - timedelta(days=5))

    async def _solo_este():
        return [tid]

    monkeypatch.setattr(jobs, "_tenant_ids", _solo_este)
    primera = await jobs._citas_sin_marcar(ahora)
    assert primera == {"avisos": 1, "cerradas": 1}

    assert await _estado(tid, reciente) == "scheduled", "avisada pero abierta: el equipo aún puede marcarla"
    assert await _estado(tid, muy_reciente) == "scheduled"
    assert await _estado(tid, vieja) == "sin_marcar", "a los 3 días se cierra en un estado neutro"
    assert await _estado(tid, futura) == "scheduled"
    assert await _estado(tid, marcada) == "asistio", "lo ya marcado no se toca"
    assert await _estado(otro, ajena) == "scheduled", "el job de un negocio no toca otro"

    (aviso,) = await _avisos(tid)
    assert aviso.data["appointment_id"] == str(reciente)
    assert aviso.audience_admin_id == asignado, "va a la persona asignada"
    assert not await _avisos(otro)

    # Idempotente: la segunda pasada no repite el aviso ni cierra de nuevo.
    segunda = await jobs._citas_sin_marcar(ahora + timedelta(minutes=5))
    assert segunda == {"avisos": 0, "cerradas": 0}
    assert len(await _avisos(tid)) == 1

    # Pasados los 3 días, la avisada también se cierra.
    tercera = await jobs._citas_sin_marcar(ahora + timedelta(days=jobs.CIERRE_DIAS))
    assert tercera["cerradas"] == 2
    assert await _estado(tid, reciente) == "sin_marcar"


async def test_el_listado_conserva_la_cita_marcada_de_las_ultimas_24_h(monkeypatch) -> None:
    from pack_calendar.skills import CalendarSkill
    from test_calendar_interno import _contexto

    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    ahora = datetime.now(UTC)
    ctx = _contexto()
    cliente = ctx.customer_id

    from core.db.models import Customer
    from core.db.session import get_session

    async with tenant_scope(tid):
        async with get_session() as session:
            session.add(Customer(id=cliente, tenant_id=tid, channel="test", external_id=f"test:{uuid.uuid4()}", name="Ana"))
    asistio = await _cita(tid, fin=ahora - timedelta(hours=3), status="asistio", cliente=cliente, titulo="Ya vino")
    por_marcar = await _cita(tid, fin=ahora - timedelta(hours=2), cliente=cliente, titulo="Sin marcar")
    cancelada = await _cita(tid, fin=ahora - timedelta(hours=2), status="cancelled", cliente=cliente, titulo="Cancelada")
    antigua = await _cita(tid, fin=ahora - timedelta(days=2), status="no_asistio", cliente=cliente, titulo="Antigua")

    skill = CalendarSkill()
    async with tenant_scope(tid):
        listado = await skill.list_appointments({}, ctx)

    por_titulo = {c["title"]: c for c in listado["appointments"]}
    assert set(por_titulo) == {"Ya vino", "Sin marcar"}, "la cancelada y la de hace 2 días no aparecen"
    assert por_titulo["Ya vino"]["estado"] == "asistio" and por_titulo["Ya vino"]["ya_paso"] is True
    assert por_titulo["Sin marcar"]["estado"] == "por_marcar"
    assert "index" not in por_titulo["Ya vino"], "una cita pasada no se numera: no se puede cancelar"
    assert listado["total"] == 2 and listado["proximas"] == 0

    # Cancelar o reagendar sigue mirando solo `scheduled`: una cita marcada no es candidata.
    async with tenant_scope(tid):
        candidatas = await skill._client_appointments({}, ctx)
    assert {c.id for c in candidatas} == {por_marcar}
    assert asistio not in {c.id for c in candidatas} and cancelada not in {c.id for c in candidatas}
    assert antigua not in {c.id for c in candidatas}
