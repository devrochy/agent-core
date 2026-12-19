"""Forma de datos de prueba del pack inmobiliario (HU-QA-10): esquema y respaldo, sin base ni LLM."""

from __future__ import annotations

import pytest
from pack_inmobiliario.config import TIPOS_INMUEBLE
from pack_inmobiliario.datos_de_prueba import _RESPALDO, InmueblesDePrueba, formas
from pydantic import ValidationError


def _inmueble(**cambios):
    base = {
        "operacion": "arriendo", "tipo": "casa", "precio": 2_000_000, "barrio": "Norte",
        "titulo": "Casa en arriendo en el Norte", "area_construida_m2": 90,
    }
    return {**base, **cambios}


def _lote(*inmuebles):
    return {"inmuebles": list(inmuebles)}


def test_la_forma_gana_sobre_la_agenda_y_el_respaldo_valida() -> None:
    (forma,) = formas()
    assert (forma.modo, forma.habilidad, forma.prioridad) == ("inmuebles", "pack_inmobiliario", 5)
    respaldo = forma.esquema.model_validate(dict(forma.respaldo))
    assert {i.operacion for i in respaldo.inmuebles} == {"venta", "arriendo"}
    assert all(i.tipo in TIPOS_INMUEBLE for i in respaldo.inmuebles)
    assert len(_RESPALDO["inmuebles"]) == len(respaldo.inmuebles)


def test_el_precio_tiene_que_ser_de_la_operacion() -> None:
    venta = _inmueble(operacion="venta", precio=300_000_000)
    ok = _lote(_inmueble(), _inmueble(), venta, venta)
    assert len(InmueblesDePrueba.model_validate(ok).inmuebles) == 4
    with pytest.raises(ValidationError):  # un canon de 300 millones no es un arriendo
        InmueblesDePrueba.model_validate(_lote(_inmueble(precio=300_000_000), _inmueble(), venta, venta))
    with pytest.raises(ValidationError):  # una venta de 2 millones tampoco
        InmueblesDePrueba.model_validate(_lote(_inmueble(), _inmueble(), _inmueble(operacion="venta"), venta))


def test_rechaza_tipo_fuera_del_vocabulario_pocos_y_una_sola_operacion() -> None:
    venta = _inmueble(operacion="venta", precio=300_000_000)
    with pytest.raises(ValidationError):
        InmueblesDePrueba.model_validate(_lote(_inmueble(tipo="castillo"), _inmueble(), venta, venta))
    with pytest.raises(ValidationError):
        InmueblesDePrueba.model_validate(_lote(_inmueble(), venta))
    with pytest.raises(ValidationError):
        InmueblesDePrueba.model_validate(_lote(*[_inmueble()] * 4))
