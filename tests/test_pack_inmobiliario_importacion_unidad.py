"""Lectura y validación del CSV de inmuebles (HU-INMO-11), sin base de datos."""

from __future__ import annotations

import pytest
from pack_inmobiliario import importacion
from pack_inmobiliario.inventario import InventarioError


def _csv(*lineas: str, sep: str = ",") -> bytes:
    return "\n".join(lineas).replace(",", sep).encode("utf-8-sig")


def test_lee_cabeceras_con_tildes_sinonimos_y_separador_punto_y_coma() -> None:
    # La coma decimal de las coordenadas sobrevive al separador `;`: se interpreta al validar la fila.
    contenido = "Código;Operación;Tipo;Canon;Barrio;Latitud;Longitud\nA-1;alquiler;Casa;1.500.000;Cable;5,05;-75,49".encode("utf-8-sig")
    filas, ignoradas = importacion.leer_filas(contenido)
    assert ignoradas == []
    (numero, fila), = filas
    assert numero == 2 and fila["canon_mensual"] == "1.500.000" and fila["barrio_texto"] == "Cable"
    validada = importacion.FilaInmueble.model_validate(fila)
    assert validada.operacion == "arriendo" and validada.canon_mensual == 1_500_000 and validada.lat == 5.05


def test_faltan_columnas_obligatorias_es_error_del_archivo() -> None:
    with pytest.raises(InventarioError) as exc:
        importacion.leer_filas(_csv("codigo,tipo", "A-1,casa"))
    assert exc.value.codigo == "faltan_columnas" and "operacion" in str(exc.value)


def test_archivo_vacio_o_sin_filas() -> None:
    for contenido in (b"", b"\n\n", _csv("codigo,operacion,tipo")):
        with pytest.raises(InventarioError) as exc:
            importacion.leer_filas(contenido)
        assert exc.value.codigo == "archivo_vacio"


def test_el_tope_de_filas_se_respeta() -> None:
    filas = ["codigo,operacion,tipo", *(f"C-{n},venta,casa" for n in range(600))]
    with pytest.raises(InventarioError) as exc:
        importacion.leer_filas(_csv(*filas))
    assert exc.value.codigo == "demasiadas_filas"


def test_columnas_desconocidas_se_ignoran_con_aviso() -> None:
    filas, ignoradas = importacion.leer_filas(_csv("codigo,operacion,tipo,color_favorito", "A-1,venta,casa,azul"))
    assert ignoradas == ["color_favorito"] and "color_favorito" not in filas[0][1]


def test_la_celda_vacia_no_pisa_y_las_comodidades_se_normalizan() -> None:
    fila = importacion.FilaInmueble.model_validate(
        {"codigo": "A-1", "operacion": "venta", "tipo": "Casa", "precio_venta": "", "caracteristicas": "Ascensor; Zona BBQ|balcon"}
    )
    valores = fila.valores()
    assert "precio_venta" not in valores
    assert valores["tipo"] == "casa" and valores["caracteristicas"] == ["ascensor", "zona_bbq", "balcon"]


@pytest.mark.parametrize(
    ("campo", "valor"), [("operacion", "regalo"), ("canon_mensual", "mucho"), ("habitaciones", "2,5"), ("lat", "norte")]
)
def test_valores_invalidos_dan_error_con_la_columna(campo: str, valor: str) -> None:
    from pydantic import ValidationError

    base = {"codigo": "A-1", "operacion": "arriendo", "tipo": "casa"}
    with pytest.raises(ValidationError) as exc:
        importacion.FilaInmueble.model_validate({**base, campo: valor})
    assert exc.value.errors()[0]["loc"] == (campo,)


def test_la_plantilla_descargable_se_lee_de_vuelta() -> None:
    filas, ignoradas = importacion.leer_filas(importacion.plantilla_csv())
    assert not ignoradas and len(filas) == 1
    assert importacion.FilaInmueble.model_validate(filas[0][1]).codigo == "EJ-0001"
