"""HU-INMO-05: correo opcional por tipo de cita y `referencia` en la cita (ADR-0158)."""

from __future__ import annotations

import os
import uuid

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
FECHA = "2027-03-16"


async def _tenant() -> uuid.UUID:
    from _api_helpers import ADMIN_EMAIL
    from _habilidades import onboard_tenant

    from core.plugin_manager import plugin_manager
    from core.shared.tenant import tenant_scope

    slug = uniq("cal-correo")
    tenant_id, _ = await onboard_tenant(
        name=f"Correo opcional {slug}",
        slug=slug,
        business_description="Agenda interna de prueba.",
        persona={"tone": "cercano"},
        packs=["pack_calendar"],
        admin_email=ADMIN_EMAIL,
    )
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


async def _tipo(tenant_id: uuid.UUID, *, correo_obligatorio: bool) -> uuid.UUID:
    from pack_calendar.models import AppointmentType

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tenant_id), get_session() as session:
        tipo = AppointmentType(
            tenant_id=tenant_id,
            name="Visita" if not correo_obligatorio else "Asesoría",
            duration_minutes=60,
            correo_obligatorio=correo_obligatorio,
        )
        session.add(tipo)
        await session.flush()
        return tipo.id


def _contexto() -> object:
    from core.mcp.types import ToolContext

    return ToolContext(
        conversation_id=uuid.uuid4(),
        customer_id=uuid.uuid4(),
        idempotency_key=str(uuid.uuid4()),
        channel="test",
    )


async def test_tipo_con_correo_opcional_agenda_sin_correo() -> None:
    from pack_calendar.skills import CalendarSkill

    from core.shared.tenant import tenant_scope

    tenant_id = await _tenant()
    opcional = await _tipo(tenant_id, correo_obligatorio=False)
    skill = CalendarSkill()
    async with tenant_scope(tenant_id):
        res = await skill.create_event(
            {"appointment_type_id": str(opcional), "start_datetime": f"{FECHA}T10:00:00"}, _contexto()
        )
    assert res["status"] == "created"
    assert res["email_sent"] is False
    assert res["email_reason"] == "sin_correo"


async def test_tipo_con_correo_obligatorio_sigue_pidiendolo() -> None:
    from pack_calendar.skills import CalendarSkill

    from core.shared.tenant import tenant_scope

    tenant_id = await _tenant()
    obligatorio = await _tipo(tenant_id, correo_obligatorio=True)
    skill = CalendarSkill()
    async with tenant_scope(tenant_id):
        res = await skill.create_event(
            {"appointment_type_id": str(obligatorio), "start_datetime": f"{FECHA}T11:00:00"}, _contexto()
        )
    assert res["status"] == "needs_data"
    assert res["missing"] == ["attendee_email"]


async def test_la_cita_guarda_su_referencia() -> None:
    from datetime import UTC, datetime, timedelta

    from pack_calendar.models import Appointment
    from sqlalchemy import select

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tenant_id = await _tenant()
    inicio = datetime(2027, 3, 17, 15, tzinfo=UTC)
    async with tenant_scope(tenant_id):
        async with get_session() as session:
            session.add(
                Appointment(
                    tenant_id=tenant_id,
                    title="Visita",
                    start_at=inicio,
                    end_at=inicio + timedelta(hours=1),
                    referencia="pack_inmobiliario:visita:abc",
                )
            )
        async with get_session() as session:
            cita = (await session.execute(select(Appointment))).scalar_one()
    assert cita.referencia == "pack_inmobiliario:visita:abc"
