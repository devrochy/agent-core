"""HU-PERS-09 · la regla pura: qué agentes son «personal». Sin base de datos."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from core.agents.personal import es_personal


@pytest.mark.parametrize(
    ("key", "plantilla", "esperado"),
    [
        ("asistente", "personal", True),  # el tipo viene de su plantilla de origen
        ("personal", None, True),  # o de su key, si no tiene plantilla
        ("ventas", None, False),
        ("asistente", "ventas", False),
        ("personal", "ventas", False),  # la plantilla manda sobre la key (mismo criterio que el catálogo)
        ("otro", None, False),
    ],
)
def test_es_personal_usa_la_plantilla_y_si_no_la_key(key: str, plantilla: str | None, esperado: bool) -> None:
    assert es_personal(SimpleNamespace(key=key, source_template=plantilla)) is esperado
