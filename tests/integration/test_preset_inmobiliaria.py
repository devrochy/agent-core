"""HU-INMO-25 · alta con el preset `inmobiliaria` contra la BD real.

Gherkin «Preset»: dado un negocio nuevo, cuando se crea con `--preset inmobiliaria --plan <plan>`, quedan activos los
cuatro packs con su configuración y sus pasos de activación (lo que el negocio debe cargar a mano queda pendiente)."""

from __future__ import annotations

import os

import pytest
from _api_helpers import uniq
from sqlalchemy import select

pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]


async def _alta(plan: str):
    from _habilidades import onboard_tenant

    slug = uniq("inmo")
    tid, pasos = await onboard_tenant(name=f"Inmobiliaria {slug}", slug=slug, preset="inmobiliaria", plan=plan)
    return tid, pasos


@pytest.mark.parametrize("plan", ["free", "premium"])
async def test_el_preset_deja_la_configuracion_de_los_packs_y_los_pendientes(plan: str) -> None:
    from pack_calendar.models import AppointmentType

    from core.db.models import AppSettings, Tenant
    from core.db.session import get_session
    from core.plugin_manager import plugin_manager
    from core.shared.tenant import tenant_scope
    from core.subscriptions import proveedor_configurado

    tid, _ = await _alta(plan)
    async with tenant_scope(tid):
        agenda = await plugin_manager.load_config("pack_calendar")
        suscripciones = await plugin_manager.load_config("pack_subscriptions")
        inmuebles = await plugin_manager.load_config("pack_inmobiliario")
        async with get_session() as session:
            tenant = await session.get(Tenant, tid)
            ajustes = (await session.execute(select(AppSettings).where(AppSettings.tenant_id == tid))).scalar_one()
            tipos = list((await session.execute(select(AppointmentType.name, AppointmentType.duration_minutes).where(AppointmentType.tenant_id == tid))).all())
    preset = tenant.settings["preset"]
    assert preset["id"] == "inmobiliaria"
    # Pagos pide las llaves de Wompi del negocio: queda como paso pendiente, no como error de alta.
    assert [p["pack"] for p in preset["pendientes"]] == ["pack_payments"]
    assert preset["pendientes"][0]["paso"] == "configurar_pack_payments"
    assert agenda.source == "interno" and agenda.recordatorios_horas == [24, 2]
    assert suscripciones.varias_por_cliente is True and suscripciones.dias_gracia == 5
    assert inmuebles.moneda == "COP" and inmuebles.revelar_direccion == "tras_agendar"
    assert await proveedor_configurado(tid) == "pack_subscriptions"
    assert ("Visita a inmueble", 45) in [(n, d) for n, d in tipos]
    assert ajustes.currency == "COP" and ajustes.timezone == "America/Bogota"


async def test_aplicar_el_preset_dos_veces_no_duplica_ni_pisa() -> None:
    from pack_calendar.models import AppointmentType

    from core.db.session import get_session
    from core.presets.apply import apply_preset
    from core.shared.tenant import tenant_scope

    tid, _ = await _alta("premium")
    await apply_preset(tid, "inmobiliaria")
    async with tenant_scope(tid), get_session() as session:
        tipos = (await session.execute(select(AppointmentType.name).where(AppointmentType.tenant_id == tid, AppointmentType.name == "Visita a inmueble"))).scalars().all()
    assert len(tipos) == 1
