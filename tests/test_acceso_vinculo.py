"""HU-PERS-03 · piezas puras del alta de contactos: E.164 estricto y forma del código de vínculo."""

from __future__ import annotations

import pytest

from core.gateway import acceso
from core.shared.telefono import e164_estricto


@pytest.mark.parametrize(
    ("entrada", "esperado"),
    [
        ("+57 300 123 4567", "+573001234567"),
        ("+57-300-123-4567", "+573001234567"),
        ("+1 (415) 555-2671", "+14155552671"),
        ("3001234567", None),  # sin «+»: no se adivina el país
        ("573001234567", None),
        ("+0123456789", None),
        ("+57300", None),
        ("+5730012345678901", None),
        ("", None),
        (None, None),
        ("+57abc1234567", None),
    ],
)
def test_e164_estricto_exige_el_mas_y_no_adivina_pais(entrada, esperado) -> None:
    assert e164_estricto(entrada) == esperado


@pytest.mark.parametrize(
    ("texto", "esperado"),
    [
        ("ABCD2345", "ABCD2345"),
        ("abcd2345", "ABCD2345"),
        ("  abcd-2345 ", "ABCD2345"),
        ("/start ABCD2345", "ABCD2345"),
        ("/start@mi_bot abcd2345", "ABCD2345"),
        ("hola", None),
        ("ABCD234", None),  # corto
        ("ABCD23456", None),  # largo
        ("ABCD0O1I", None),  # caracteres ambiguos que el alfabeto no usa
        ("hola ABCD2345 gracias", None),  # una frase no es un código
        ("", None),
    ],
)
def test_el_codigo_se_reconoce_solo_si_el_mensaje_es_el_codigo(texto, esperado) -> None:
    assert acceso.normalizar_codigo(texto) == esperado


def test_el_alfabeto_no_tiene_caracteres_ambiguos() -> None:
    assert not set("01OIL") & set(acceso._ALFABETO)
