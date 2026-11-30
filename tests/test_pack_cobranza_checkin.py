"""Check-in del gestor: distancia y zona calculadas en el servidor (HU-COB-03)."""
from __future__ import annotations

import pytest
from pack_cobranza import checkin

CLIENTE = (4.7110, -74.0721)


def _pos(lat: float, lng: float, **extra) -> dict:
    return {"ubicacion": {"lat": lat, "lng": lng, **extra}}


def test_en_zona_junto_al_cliente():
    ci = checkin.evaluar(_pos(4.7111, -74.0721), *CLIENTE, 150)
    assert ci.zona_estado == checkin.EN_ZONA
    assert ci.distancia_m is not None and ci.distancia_m < 20


def test_fuera_de_zona_marca_y_conserva_posicion():
    ci = checkin.evaluar(_pos(4.7210, -74.0721, precisionM=12, capturadoEn="2026-11-29T10:00:00Z"), *CLIENTE, 150)
    assert ci.zona_estado == checkin.FUERA_DE_ZONA
    assert 1000 < (ci.distancia_m or 0) < 1200
    cols = ci.columnas()
    assert cols["gestor_lat"] == 4.7210 and cols["precision_m"] == 12 and cols["capturado_en"].tzinfo is not None


def test_el_radio_de_la_cartera_manda():
    pos = _pos(4.7125, -74.0721)  # ~155 m
    assert checkin.evaluar(pos, *CLIENTE, 150).zona_estado == checkin.FUERA_DE_ZONA
    assert checkin.evaluar(pos, *CLIENTE, 300).zona_estado == checkin.EN_ZONA


def test_sin_posicion_no_se_puede_juzgar():
    for data in ({}, {"ubicacion": None}, {"ubicacion": {"lat": "x", "lng": 1}}, _pos(95, 0), _pos(0, 181), {"ubicacion": {"lat": True, "lng": 1}}):
        ci = checkin.evaluar(data, *CLIENTE, 150)
        assert ci.zona_estado == checkin.SIN_POSICION and ci.distancia_m is None and ci.columnas()["gestor_lat"] is None


def test_cliente_sin_ubicacion_es_sin_referencia():
    ci = checkin.evaluar(_pos(4.7, -74.0), None, None, 150)
    assert ci.zona_estado == checkin.SIN_REFERENCIA and ci.distancia_m is None
    assert ci.columnas()["gestor_lat"] == 4.7  # la posición se guarda igual


def test_no_confia_en_zona_ni_distancia_del_cliente():
    data = _pos(4.7210, -74.0721) | {"zonaEstado": "en_zona", "distanciaM": 1}
    assert checkin.evaluar(data, *CLIENTE, 150).zona_estado == checkin.FUERA_DE_ZONA


@pytest.mark.parametrize("valor,esperado", [(None, 150), ("x", 150), (0, 150), (-5, 150), (5, 20), (300, 300), (10**6, 5000)])
def test_radio_valido(valor, esperado):
    assert checkin.radio_valido(valor) == esperado


def test_precision_absurda_se_descarta():
    pos = checkin.leer_posicion(_pos(4.7, -74.0, precisionM=-3))
    assert pos is not None and pos.precision_m is None
