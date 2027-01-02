"""Afirmaciones de cierre de Agenda para el verificador del core (ADR-0119).

«Tu cita quedó agendada, reprogramada o cancelada» solo es verdad si la acción terminó bien en este turno, sea quien sea el
agente que lo diga: en una conexión compartida, el control `calendar_completion_check` solo rige para el agente que tiene
la agenda, y sin esto otro agente podría confirmar una cita que nadie creó.

Siempre nombran la cita. Una oración que habla de la visita a un inmueble es de esa vertical, que declara las suyas.
"""

from __future__ import annotations

import re

from core.mcp.types import Afirmacion

_SIN_VISITA = r"(?![^.!?\n]*\bvisita)"
_HUECO = r"(?:(?!\bvisita)[^.!?\n]){0,60}?"
_QUEDO = r"qued(?:[oó]|a)\s+(?:ya\s+)?"
_LA_CITA = r"(?:tu|la|su|esa)\s+(?:cita|demo)"


def _cita(participio: str, verbo: str) -> re.Pattern[str]:
    """«Tu cita (…) quedó <participio>», «quedó <participio> tu cita» o «<verbo> tu cita», en la misma oración."""
    return re.compile(
        rf"\b{_LA_CITA}\b{_HUECO}\b{_QUEDO}(?:{participio})\w*{_SIN_VISITA}|"
        rf"\b{_QUEDO}(?:{participio})\w*\s+{_LA_CITA}\b{_SIN_VISITA}|"
        rf"\b(?:{verbo})\s+{_LA_CITA}\b{_SIN_VISITA}",
        re.IGNORECASE,
    )


_CITAS = {
    # «Tu cita quedó agendada para el sábado» también es verdad después de moverla.
    "cita_agendada": (
        _cita("agendad|programad", r"agend[eé]|program[eé]"),
        frozenset({"create_calendar_event", "update_calendar_event"}),
    ),
    "cita_reprogramada": (
        _cita("reprogramad|reagendad|movid", r"reprogram[eé]|reagend[eé]|mov[ií]"),
        frozenset({"update_calendar_event"}),
    ),
    "cita_cancelada": (_cita("cancelad|anulad", r"cancel[eé]|anul[eé]"), frozenset({"cancel_calendar_event"})),
}


async def afirmaciones() -> list[Afirmacion]:
    return [Afirmacion(label=label, patron=patron, tools=tools) for label, (patron, tools) in _CITAS.items()]
