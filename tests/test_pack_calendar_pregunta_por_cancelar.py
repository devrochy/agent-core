"""La pregunta del agente por cancelar una cita (adenda 2027-01-01 de ADR-0050): qué mensajes cuentan."""

from __future__ import annotations

import pytest
from pack_calendar.skills import PREGUNTA_POR_CANCELAR, CalendarSkill


@pytest.mark.parametrize(
    "texto",
    [
        # La que escribió el agente en la prueba con IA real del 2027-01-01.
        "¿Confirmas que cancelo tu cita de baño y peluquería del viernes 8 de enero a las 3:00 p. m.?",
        "¿Me confirmas una vez más que cancelo tu cita de baño y peluquería del viernes 8 de enero a las 3:00 p. m.?",
        "Tienes una cita el viernes 8 de enero a las 3:00 p. m. ¿Confirmas que la cancelo?",
        "Encontré tu cita del martes.\n\n¿Querés que la cancele? 🙂",
        "¿Cancelo tu cita del martes?",
        "¿Confirmás la cancelación de tu cita del martes?",
        "¿Confirmas que quieres cancelar tus 2 citas?",
    ],
)
def test_reconoce_la_pregunta(texto: str) -> None:
    assert PREGUNTA_POR_CANCELAR.search(texto)


@pytest.mark.parametrize(
    "texto",
    [
        "¿Cuál cita quieres que cancele?",
        "¿Confirmas que cancelo la cita del martes o la del jueves?",
        "¿Quieres cancelar tu cita o reagendarla?",
        "¿Confirmas que movemos tu cita de baño y peluquería a ese horario?",
        "Tu cita quedó cancelada. ¿Necesitas algo más?",
        "✅ Tu cita del martes quedó cancelada.",
        "¿Confirmas que cancelo tu visita del martes?",
        "Tienes una cita el martes. ¿Confirmas que cancelo tu pedido?",
        "¿Confirmas que cancelo tu suscripción?",
        "¿Lo cancelo?",
        "¿Confirmas que cancelo tu cita? Después te ayudo con otra.",
        "¿Es la cita del martes? ¿Confirmas que la cancelo?",
        "",
    ],
)
def test_ante_la_duda_no_la_reconoce(texto: str) -> None:
    assert not PREGUNTA_POR_CANCELAR.search(texto)


def test_solo_la_declara_cancelar() -> None:
    con = {t.name: t for t in CalendarSkill().get_tools() if t.pregunta_propia is not None}
    assert set(con) == {"cancel_calendar_event"} and con["cancel_calendar_event"].sensible


def test_un_texto_largo_no_la_traba() -> None:
    import time

    inicio = time.perf_counter()
    PREGUNTA_POR_CANCELAR.search("cita " * 4000 + "¿" + "confirmas que " * 2000)
    assert time.perf_counter() - inicio < 1
