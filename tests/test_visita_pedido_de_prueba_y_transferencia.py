"""Fallos vistos al conversar con IA real en test (2026-12-22): visita bloqueada, pedido de prueba que no se confirma,
link tras elegir transferencia y barrio que no se puede ubicar."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from pack_calendar.module import GoogleCalendarModule
from pack_commerce.procedimientos import resumen_de_cotizacion
from pack_inmobiliario import skills_visitas, ubicacion, visitas
from pack_inmobiliario.config import InmobiliarioConfig

from core.kernel.procedures import ejecucion
from core.mcp.types import ToolContext
from core.scheduling import RESPALDA_AGENDA
from core.subscriptions import sandbox as subs

HORARIOS = "Para el miércoles tengo disponibilidad a las 9:00 a. m. y a las 3:00 p. m. ¿Cuál prefieres?"


class _Caja:
    def __init__(self) -> None:
        self.datos: dict[tuple[str, str], dict[str, Any]] = {}

    async def leer(self, espacio: str, clave: str) -> dict[str, Any] | None:
        return self.datos.get((espacio, clave))

    async def guardar(self, espacio: str, clave: str, valor: dict[str, Any]) -> None:
        self.datos[(espacio, clave)] = valor

    async def buscar(self, espacio: str, campo: str, valor: str) -> dict[str, Any] | None:
        return next((v for (e, _), v in self.datos.items() if e == espacio and v.get(campo) == valor), None)


def _ctx(caja: _Caja) -> ToolContext:
    return ToolContext(
        conversation_id=uuid.uuid4(), customer_id=uuid.uuid4(), idempotency_key="k", channel="test", sandbox=caja  # type: ignore[arg-type]
    )


async def _control(texto: str, *resultados: dict[str, Any]) -> bool:
    return (await GoogleCalendarModule()._completion_guardrail(texto, [{**r, "_current_turn": True} for r in resultados])).passed


# ---------------------------------------------------------------- visita
async def test_los_horarios_de_una_visita_no_los_bloquea_agenda(monkeypatch: pytest.MonkeyPatch) -> None:
    async def config() -> InmobiliarioConfig:
        return InmobiliarioConfig()

    async def zona() -> Any:
        from zoneinfo import ZoneInfo

        return ZoneInfo("America/Bogota")

    monkeypatch.setattr(skills_visitas, "config_del_negocio", config)
    monkeypatch.setattr(visitas, "zona_del_negocio", zona)
    ofrecidos = await skills_visitas.simular_disponibilidad({"indice": 1}, _ctx(_Caja()))
    assert [h["n"] for h in ofrecidos["horarios"]] == [1, 2, 3]
    resultado = {**ofrecidos, "_tool_name": "inmo_disponibilidad_visita", "_ok": True}
    assert await _control(HORARIOS, resultado)
    # Haber visto los horarios no respalda que la visita quedó agendada, y sin consultar nada tampoco se afirman.
    assert not await _control("Tu cita quedó agendada para el miércoles.", resultado)
    assert not await _control(HORARIOS)


async def test_la_visita_agendada_respalda_la_cita() -> None:
    hecha = {"estado": "agendada", RESPALDA_AGENDA: ["agendada"], "_tool_name": "inmo_agendar_visita", "_ok": True}
    assert await _control("Tu cita quedó agendada para el miércoles.", hecha)
    assert not await _control("Tu cita quedó cancelada.", hecha)
    rechazada = visitas._rechazo("sin_agenda", "El asesor no tiene agenda.")
    assert await _control("No pude agendar la cita.", {**rechazada, "_tool_name": "inmo_agendar_visita", "_ok": False})
    assert not await _control("No pude agendar la cita.")
    assert not await _control("No pude agendar la cita.", {"estado": "ok", RESPALDA_AGENDA: ["disponibilidad"], "_ok": True})


@pytest.mark.parametrize(
    ("tool", "texto"),
    [
        ("inmo_agendar_visita", "Tu visita quedó agendada para el miércoles."),
        ("inmo_reprogramar_visita", "Tu visita quedó reprogramada para el jueves."),
        ("inmo_cancelar_visita", "Tu visita quedó cancelada."),
    ],
)
async def test_el_cierre_simulado_de_una_visita_pasa_el_control(tool: str, texto: str) -> None:
    simular = next(t for t in skills_visitas.VisitasSkill().get_tools() if t.name == tool).simular
    assert simular is not None
    resultado = {**await simular({}, _ctx(_Caja())), "_tool_name": tool, "_ok": True}
    assert await _control(texto, resultado)
    assert not await _control(texto)


def test_sin_poder_ubicar_el_lugar_se_busca_igual() -> None:
    for mensaje in (ubicacion.SIN_GEOCODIFICADOR, ubicacion.NO_ENCONTRADO):
        assert "`inmo_buscar` sin `usar_ubicacion_confirmada`" in mensaje


# ---------------------------------------------------------------- pedido en la prueba del panel
async def test_el_resumen_sale_de_la_cotizacion_simulada() -> None:
    caja, quote_id = _Caja(), str(uuid.uuid4())
    fila = {"product_name": "Correa", "attributes": {"talla": "M"}, "quantity": 2, "unit_price": 65000.0, "line_total": 130000.0}
    quote = {"quote_id": quote_id, "status": "draft", "items": [fila], "discount": 0.0, "total": 130000.0}
    await caja.guardar("quotes", quote_id, quote)
    datos = await resumen_de_cotizacion({"quote_id": quote_id}, _ctx(caja))
    assert datos is not None
    assert (datos[0].nombre, datos[0].valor) == ("Correa", 2)
    assert datos[-1].valor == 130000.0 and datos[-1].es_monto
    await caja.guardar("quotes", quote_id, {**quote, "status": "convertida"})
    assert await resumen_de_cotizacion({"quote_id": quote_id}, _ctx(caja)) is None
    assert await resumen_de_cotizacion({"quote_id": str(uuid.uuid4())}, _ctx(caja)) is None


async def test_el_motor_da_el_sandbox_al_resumen_solo_en_la_prueba(monkeypatch: pytest.MonkeyPatch) -> None:
    vistos: list[Any] = []

    async def resumen(_args: dict[str, Any], ctx: ToolContext) -> None:
        vistos.append(ctx.sandbox)

    monkeypatch.setattr("core.mcp.sandbox.get_current_tenant_id", uuid.uuid4)
    motor = ejecucion.ContextoMotor(
        tenant_id=uuid.uuid4(), conversation_id=uuid.uuid4(), customer_id=uuid.uuid4(), channel="test",
        procedimientos={}, herramientas_base=[], candidatas=[],
    )
    monkeypatch.setattr(motor, "_resumen_registrado", lambda _accion: resumen)
    await motor._lineas_del_pack("confirmar_cotizacion", {})
    motor.en_prueba = True
    await motor._lineas_del_pack("confirmar_cotizacion", {})
    assert vistos[0] is None and vistos[1].conversation_id == motor.conversation_id


# ---------------------------------------------------------------- transferencia
async def test_con_transferencia_no_hay_link_en_la_prueba() -> None:
    ctx = _ctx(_Caja())
    inscrita = await subs.simular_inscribir({"plan_code": "P", "payment_method": "transferencia"}, ctx)
    assert inscrita["link"] is None and "no hay link" in inscrita["mensaje"]
    link = await subs.simular_link_pago({}, ctx)
    assert link["link"] is None and "_safe_append" not in link


async def test_con_pago_en_linea_el_link_sigue_saliendo() -> None:
    ctx = _ctx(_Caja())
    await subs.simular_inscribir({"plan_code": "P", "payment_method": "pago_en_linea"}, ctx)
    assert (await subs.simular_link_pago({}, ctx))["link"]
