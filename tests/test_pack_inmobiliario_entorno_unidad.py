"""Entorno y desplazamiento (HU-INMO-35): piezas puras, sin base de datos ni Redis."""

from __future__ import annotations

import uuid

import pytest
from pack_inmobiliario import desplazamiento, entorno
from pack_inmobiliario.config import InmobiliarioConfig


def test_la_celda_gruesa_es_estable_y_su_centro_no_es_el_punto() -> None:
    celda = desplazamiento.celda_gruesa(5.0689, -75.5174)
    assert celda == desplazamiento.celda_gruesa(5.0691, -75.5171)  # puntos vecinos, misma celda
    assert desplazamiento.centro_de_celda(celda) != (5.0689, -75.5174)
    lat, lng = desplazamiento.centro_de_celda(celda)
    assert abs(lat - 5.0689) <= desplazamiento.CELDA_GRADOS and abs(lng + 75.5174) <= desplazamiento.CELDA_GRADOS


def test_los_indices_se_traducen_sin_repetidos_y_los_invalidos_se_reportan() -> None:
    a, b = uuid.uuid4(), uuid.uuid4()
    assert desplazamiento.elegir_por_indice([2, 1, 2, "1"], [a, b]) == ([b, a], [])
    assert desplazamiento.elegir_por_indice([0, 3, "x", -1], [a, b]) == ([], [0, 3, -1])


@pytest.mark.parametrize(
    ("metros", "texto"), [(320, "300 m"), (49, "100 m"), (1_640, "1,6 km"), (950, "1,0 km"), (1_000, "1,0 km")]
)
def test_las_distancias_se_muestran_redondeadas_a_100_m(metros: int, texto: str) -> None:
    assert entorno.formatear_distancia(metros) == texto


def test_el_bloque_de_desplazamiento_lleva_el_aviso_y_los_textos_son_de_la_configuracion() -> None:
    inmueble = desplazamiento.InmuebleBasico(uuid.uuid4(), "Apto", None, (1, 1))
    config = InmobiliarioConfig(texto_sin_trafico="Sin tráfico, ojo.")
    destino = desplazamiento.Destino("Calle 100", (2, 2))
    bloque = entorno.bloque_desplazamiento([(1, inmueble)], {inmueble.id: 25}, destino, "pie", config)
    assert "a pie hasta Calle 100" in bloque and "25 min" in bloque and bloque.endswith("Sin tráfico, ojo.")
    sin_ruta = entorno.bloque_desplazamiento([(1, inmueble)], {inmueble.id: None}, destino, "carro", config)
    assert "sin ruta calculada" in sin_ruta and "min" not in sin_ruta.replace("sin ruta", "")
