"""HU-INMO-06: `SchedulingCapability` del core con pack-calendar (ADR-0159)."""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from _api_helpers import uniq

pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

HORAS = '{"mon": "09:00-18:00", "tue": "09:00-18:00", "wed": "09:00-18:00", "thu": "09:00-18:00", "fri": "09:00-18:00", "sat": "09:00-18:00", "sun": "09:00-18:00"}'
BOGOTA = ZoneInfo("America/Bogota")
SOLICITANTE = "pack_inmobiliario"


def _manana(hora: int = 10) -> datetime:
    dia = datetime.now(BOGOTA).date() + timedelta(days=3)
    return datetime(dia.year, dia.month, dia.day, hora, tzinfo=BOGOTA)


@pytest.fixture(autouse=True)
def _registrada():
    from pack_calendar.capability import PackCalendarScheduling

    from core.scheduling import scheduling_registry

    scheduling_registry.register("pack_calendar", PackCalendarScheduling())
    yield
    scheduling_registry.unregister("pack_calendar")


async def _negocio(con_agenda: bool = True) -> uuid.UUID:
    from _api_helpers import ADMIN_EMAIL
    from _habilidades import onboard_tenant

    from core.plugin_manager import plugin_manager
    from core.shared.tenant import tenant_scope

    slug = uniq("agenda-cap")
    tenant_id, _ = await onboard_tenant(
        name=f"Agenda capacidad {slug}",
        slug=slug,
        business_description="Agenda de prueba.",
        persona={"tone": "cercano"},
        packs=["pack_calendar"] if con_agenda else None,
        admin_email=ADMIN_EMAIL,
    )
    if con_agenda:
        async with tenant_scope(tenant_id):
            await plugin_manager.save_config(
                "pack_calendar",
                {
                    "source": "interno",
                    "business_hours": HORAS,
                    "timezone": "America/Bogota",
                    "slot_minutes": 60,
                    "buffer_minutes": 0,
                    "event_duration_minutes": 60,
                },
            )
    return tenant_id


async def _asesor(tenant_id: uuid.UUID, nombre: str) -> uuid.UUID:
    """Agenda con su responsable (HU-CAL-08)."""
    from pack_calendar.models import Calendar

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    admin = uuid.uuid4()
    async with tenant_scope(tenant_id), get_session() as session:
        session.add(Calendar(tenant_id=tenant_id, name=nombre, responsable_admin_id=admin))
    return admin


async def _cliente(tenant_id: uuid.UUID) -> uuid.UUID:
    from core.db.models import Customer
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tenant_id), get_session() as session:
        c = Customer(tenant_id=tenant_id, channel="whatsapp", external_id=f"wa-{uuid.uuid4().hex[:8]}", name="Cli")
        session.add(c)
        await session.flush()
        return c.id


async def _cliente_en_scope(tenant_id: uuid.UUID) -> uuid.UUID:
    return await _cliente(tenant_id)


async def _citas(tenant_id: uuid.UUID) -> list:
    from pack_calendar.models import Appointment
    from sqlalchemy import select

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tenant_id), get_session() as session:
        return list((await session.execute(select(Appointment))).scalars())


async def test_reservar_es_idempotente() -> None:
    from core.scheduling import SchedulingError, scheduling_registry
    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    asesor = await _asesor(tid, "Ana")
    cliente = await _cliente(tid)
    async with tenant_scope(tid):
        agenda = await scheduling_registry.para(solicitante=SOLICITANTE)
        assert agenda is not None
        a = await agenda.reservar(
            customer_id=cliente, admin_id=asesor, inicio=_manana(), duracion=60,
            titulo="Visita", ref_local="visita:1", idempotency_key="k-1",
        )
        b = await agenda.reservar(
            customer_id=cliente, admin_id=asesor, inicio=_manana(), duracion=60,
            titulo="Visita", ref_local="visita:1", idempotency_key="k-1",
        )
    assert a["estado"] == "reservada" and b["estado"] == "reservada"
    assert b.get("repetida") is True and a["reserva_id"] == b["reserva_id"]
    citas = await _citas(tid)
    assert len(citas) == 1 and citas[0].referencia == f"{SOLICITANTE}:visita:1"
    assert citas[0].idempotency_key == f"{SOLICITANTE}:k-1"
    # La misma clave con otro cliente no devuelve la reserva ajena, ni otro pack la alcanza.
    async with tenant_scope(tid):
        otro = await _cliente_en_scope(tid)
        with pytest.raises(SchedulingError) as dato:
            await agenda.reservar(
                customer_id=otro, admin_id=asesor, inicio=_manana(), duracion=60,
                titulo="Visita", ref_local="visita:1", idempotency_key="k-1",
            )
        de_otro_pack = await scheduling_registry.para(solicitante="pack_cobranza")
        assert de_otro_pack is not None
        distinta = await de_otro_pack.reservar(
            customer_id=cliente, admin_id=asesor, inicio=_manana(15), duracion=60,
            titulo="Cobro", ref_local="visita:1", idempotency_key="k-1",
        )
    assert dato.value.code == "datos_invalidos"
    assert distinta["estado"] == "reservada" and not distinta.get("repetida")


async def test_choque_devuelve_alternativas_y_dos_asesores_a_la_misma_hora() -> None:
    from core.scheduling import scheduling_registry
    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    ana, luis = await _asesor(tid, "Ana"), await _asesor(tid, "Luis")
    cliente = await _cliente(tid)
    async with tenant_scope(tid):
        agenda = await scheduling_registry.para(solicitante=SOLICITANTE)
        assert agenda is not None
        ok = await agenda.reservar(
            customer_id=cliente, admin_id=ana, inicio=_manana(), duracion=60,
            titulo="V1", ref_local="v:1", idempotency_key="k-a",
        )
        choque = await agenda.reservar(
            customer_id=cliente, admin_id=ana, inicio=_manana(), duracion=60,
            titulo="V2", ref_local="v:2", idempotency_key="k-b",
        )
        otro = await agenda.reservar(
            customer_id=cliente, admin_id=luis, inicio=_manana(), duracion=60,
            titulo="V3", ref_local="v:3", idempotency_key="k-c",
        )
    assert ok["estado"] == "reservada"
    assert choque["estado"] == "choque"
    assert "10:00" not in choque["alternativas"]["horarios_libres"]
    assert choque["alternativas"]["horarios_libres"]
    assert otro["estado"] == "reservada"
    assert len(await _citas(tid)) == 2


async def test_reagendar_y_cancelar_solo_las_propias() -> None:
    from core.scheduling import SchedulingError, scheduling_registry
    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    ana = await _asesor(tid, "Ana")
    cliente = await _cliente(tid)
    async with tenant_scope(tid):
        agenda = await scheduling_registry.para(solicitante=SOLICITANTE)
        otra = await scheduling_registry.para(solicitante="pack_cobranza")
        assert agenda is not None and otra is not None
        await agenda.reservar(
            customer_id=cliente, admin_id=ana, inicio=_manana(), duracion=60,
            titulo="V", ref_local="v:9", idempotency_key="k-r",
        )
        movida = await agenda.reagendar("v:9", _manana(14))
        with pytest.raises(SchedulingError) as ajena:
            await otra.cancelar("v:9")  # el prefijo `pack_cobranza:` no existe: la cita no es alcanzable
        cancelada = await agenda.cancelar("v:9")
        de_nuevo = await agenda.cancelar("v:9")
    assert movida["estado"] == "reagendada"
    assert ajena.value.code == "reserva_no_encontrada"
    assert cancelada["estado"] == "cancelada" and de_nuevo.get("repetida") is True
    (cita,) = await _citas(tid)
    assert cita.status == "cancelled"
    assert cita.start_at.astimezone(UTC) == _manana(14).astimezone(UTC)


async def test_negocio_sin_agenda_y_resolucion_por_negocio() -> None:
    from core.scheduling import SchedulingError, scheduling_registry
    from core.shared.tenant import tenant_scope

    con, sin = await _negocio(True), await _negocio(False)
    asesor = await _asesor(con, "Ana")
    async with tenant_scope(sin):
        assert await scheduling_registry.para(solicitante=SOLICITANTE) is None
    async with tenant_scope(con):
        agenda = await scheduling_registry.para(solicitante=SOLICITANTE)
        assert agenda is not None
        with pytest.raises(SchedulingError) as sin_agenda:
            await agenda.disponibilidad(uuid.uuid4(), _manana(), _manana() + timedelta(days=1), 60)
        libres = await agenda.disponibilidad(asesor, _manana(9), _manana(12), 60)
    assert sin_agenda.value.code == "sin_agenda_del_asesor"
    assert [h.astimezone(BOGOTA).hour for h in libres] == [9, 10, 11, 12]
