"""«Tu cita quedó agendada» exige la acción de Agenda en el turno, sea quien sea el agente que lo diga (ADR-0119)."""

from __future__ import annotations

import pytest
from pack_calendar.afirmaciones import afirmaciones

from core.orchestrator.verificador import Evidencia, verificar


@pytest.mark.parametrize(
    ("texto", "tool"),
    [
        ("¡Listo! Tu cita quedó agendada para el martes a las 10:00.", "create_calendar_event"),
        ("Ya agendé tu cita con la doctora.", "create_calendar_event"),
        ("Tu cita del martes quedó reprogramada para el jueves.", "update_calendar_event"),
        ("Tu cita quedó cancelada.", "cancel_calendar_event"),
    ],
)
async def test_una_cita_se_afirma_solo_con_su_accion_del_turno(texto: str, tool: str) -> None:
    assert verificar(texto, Evidencia.desde([]), await afirmaciones()).passed is False
    fallida = {"status": "rejected", "error": "horario_ocupado", "_ok": False, "_tool_name": tool}
    assert verificar(texto, Evidencia.desde([fallida]), await afirmaciones()).passed is False
    assert verificar(texto, Evidencia.desde([{"status": "created", "_tool_name": tool}]), await afirmaciones()).passed is True


@pytest.mark.parametrize(
    "texto",
    [
        "Tu cita está agendada para el sábado a las 10:00.",  # recuerda una que ya existía
        "Tu visita quedó agendada para el martes.",  # de Inmobiliaria, que declara las suyas
        "Tu cita quedó agendada para la visita al apartamento.",
        "Tu suscripción quedó cancelada.",
        "¿Quieres que agende tu cita para el sábado?",
        "Tu cita no quedó agendada: ese horario se ocupó.",
    ],
)
async def test_lo_que_no_afirma_una_cita_nueva_pasa(texto: str) -> None:
    assert verificar(texto, Evidencia.desde([]), await afirmaciones()).passed is True
