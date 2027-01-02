"""El agente recibe la descripción del tipo de cita que escribió el negocio (el panel dice que la usa)."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

from pack_calendar.skills import _tipo_json


def _tipo(description: Any) -> Any:
    return SimpleNamespace(id=uuid.uuid4(), name="Valoración", duration_minutes=30, description=description)


def test_la_descripcion_llega_en_una_linea() -> None:
    assert _tipo_json(_tipo("Revisión inicial.\n\n  Trae tus exámenes. "))["description"] == "Revisión inicial. Trae tus exámenes."


def test_sin_descripcion_el_resultado_no_cambia() -> None:
    for vacia in (None, "", "  \n"):
        assert set(_tipo_json(_tipo(vacia))) == {"appointment_type_id", "name", "duration_minutes"}


def test_una_descripcion_larga_va_recortada() -> None:
    texto = _tipo_json(_tipo("palabra " * 200))["description"]
    assert len(texto) <= 300 and texto.endswith("…")
