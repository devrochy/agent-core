"""Ubicaciones ficticias de los datos de prueba de cobranza (HU-COB-02, SPEC-56), en la ciudad del negocio."""
from __future__ import annotations

import math

import pytest
from pack_cobranza.ubicaciones_de_prueba import (
    CADA_N_SIN_UBICAR,
    CIUDAD,
    ZONAS,
    ZONAS_POR_CIUDAD,
    ciudad_de,
    con_ubicaciones,
    ubicacion_de_prueba,
)


def _data(n: int) -> dict:
    return {
        "carteras": [
            {
                "nombre": "Cartera Centro",
                "clientes": [{"nombre": f"C{i}", "numero_documento": f"10000{i:05d}"} for i in range(n)],
            }
        ]
    }


def test_es_determinista() -> None:
    assert ubicacion_de_prueba("100001", 2, 10) == ubicacion_de_prueba("100001", 2, 10)
    assert ubicacion_de_prueba("100001", 2, 10) != ubicacion_de_prueba("100002", 2, 10)


def test_todos_con_direccion_y_la_mayoria_con_coordenadas_dentro_de_su_zona() -> None:
    clientes = con_ubicaciones(_data(10))["carteras"][0]["clientes"]
    assert all(c["direccion_negocio"] for c in clientes)
    ubicados = [c for c in clientes if "lat" in c]
    assert len(ubicados) == 10 - 1  # uno de cada 8 queda sin ubicar: el índice 7
    for c in ubicados:
        assert any(abs(c["lat"] - z[1]) < 0.004 and abs(c["lng"] - z[2]) < 0.004 for z in ZONAS)
        assert c["geo_proveedor"] == "dato_de_prueba"


def test_los_vecinos_de_la_lista_comparten_zona() -> None:
    clientes = con_ubicaciones(_data(9))["carteras"][0]["clientes"]
    zona = lambda c: min(range(len(ZONAS)), key=lambda i: abs(c["lat"] - ZONAS[i][1]) + abs(c["lng"] - ZONAS[i][2]))  # noqa: E731
    zonas = [zona(c) for c in clientes if "lat" in c]
    assert zonas == sorted(zonas)  # agrupados: 0,0,0,1,1,1,2,2…
    assert len(set(zonas)) == len(ZONAS)


def test_el_caso_limite_queda_sin_ubicar_y_sin_coordenadas() -> None:
    clientes = con_ubicaciones(_data(10))["carteras"][0]["clientes"]
    limite = clientes[CADA_N_SIN_UBICAR - 1]
    assert limite["geo_estado"] == "sin_ubicar"
    assert "lat" not in limite and limite["direccion_negocio"]


def test_no_pisa_lo_que_ya_trae_y_no_muta_la_entrada() -> None:
    data = _data(3)
    data["carteras"][0]["clientes"][0]["direccion_negocio"] = "Mi calle 1"
    data["carteras"][0]["clientes"][1].update(lat=1.0, lng=2.0)
    original = repr(data)
    salida = con_ubicaciones(data)
    assert repr(data) == original
    c = salida["carteras"][0]["clientes"]
    assert c[0]["direccion_negocio"] == "Mi calle 1" and "lat" not in c[0]
    assert c[1]["lat"] == 1.0 and "direccion_negocio" not in c[1]
    assert "lat" in c[2]
    assert con_ubicaciones(salida) == salida  # idempotente


# --- La ciudad del negocio (2026-12-17): PrestaYa es de Manizales y sus clientes salían en Bogotá. ---

_RADIO = 0.004  # holgura sobre `_RADIO_GRADOS` (≈ 400 m)

# Centro aproximado de cada ciudad, para comprobar que ninguna zona quedó en otra parte.
_CENTROS = {
    "Bogotá": (4.711, -74.072),
    "Medellín": (6.244, -75.581),
    "Cali": (3.452, -76.532),
    "Manizales": (5.069, -75.517),
    "Pereira": (4.813, -75.696),
}


def _km(a: tuple[float, float], b: tuple[float, float]) -> float:
    dlat = (a[0] - b[0]) * 111.0
    dlng = (a[1] - b[1]) * 111.0 * math.cos(math.radians(a[0]))
    return math.hypot(dlat, dlng)


def test_la_descripcion_real_de_prestaya_da_manizales() -> None:
    assert ciudad_de("PrestaYa. Prestamo de dinero en la ciudad de Manizales, Caldas.") == "Manizales"


@pytest.mark.parametrize(
    ("texto", "ciudad"),
    [
        ("Préstamos en MEDELLIN y el área metropolitana", "Medellín"),
        ("Créditos para tenderos de medellín", "Medellín"),
        ("Gota a gota en Bogota D.C.", "Bogotá"),
        ("Cobros en Cali, Valle", "Cali"),
        ("Microcréditos en Pereira, Risaralda", "Pereira"),
        ("Primero Cali, luego Pereira", "Cali"),  # varias: gana la primera mención
    ],
)
def test_reconoce_la_ciudad_sin_importar_tildes_ni_mayusculas(texto: str, ciudad: str) -> None:
    assert ciudad_de(texto) == ciudad


@pytest.mark.parametrize(
    "texto",
    ["Préstamos de calidad en Caldas", "Créditos en la localidad", "Préstamos en Tunja", "", None],
)
def test_sin_ciudad_conocida_no_inventa_una(texto: str | None) -> None:
    assert ciudad_de(texto) is None


def test_gana_el_primer_texto_que_nombra_una_ciudad() -> None:
    assert ciudad_de(None, "Préstamos rápidos", "Cartera Pereira Norte", "Clientes de Cali") == "Pereira"


def test_cada_zona_queda_dentro_de_su_ciudad() -> None:
    assert set(_CENTROS) == set(ZONAS_POR_CIUDAD)
    for ciudad, zonas in ZONAS_POR_CIUDAD.items():
        assert len(zonas) >= 3
        for nombre, lat, lng, calles in zonas:
            assert _km((lat, lng), _CENTROS[ciudad]) < 10, (ciudad, nombre)
            assert calles


def test_manizales_usa_sus_cinco_zonas_y_su_nombre_en_la_direccion() -> None:
    zonas = ZONAS_POR_CIUDAD["Manizales"]
    clientes = con_ubicaciones(_data(10), ciudad="Manizales")["carteras"][0]["clientes"]
    assert all(c["direccion_negocio"].endswith(", Manizales") for c in clientes)
    assert not any("Bogotá" in c["direccion_negocio"] for c in clientes)
    # Las zonas de Manizales están a ~500 m entre sí: se compara con la zona que nombra la dirección.
    nombres = [z[0] for z in zonas]
    indices = []
    for c in clientes:
        i = nombres.index(c["direccion_negocio"].split(", ")[-2]) if "lat" in c else None
        if i is not None:
            assert abs(c["lat"] - zonas[i][1]) < _RADIO and abs(c["lng"] - zonas[i][2]) < _RADIO
            indices.append(i)
    assert indices == sorted(indices) and set(indices) == set(range(len(zonas)))
    limite = clientes[CADA_N_SIN_UBICAR - 1]
    assert limite["geo_estado"] == "sin_ubicar" and limite["direccion_negocio"].endswith(", Manizales")


@pytest.mark.parametrize("ciudad", sorted(ZONAS_POR_CIUDAD))
def test_cada_ciudad_es_determinista_idempotente_y_queda_cerca_de_su_centro(ciudad: str) -> None:
    salida = con_ubicaciones(_data(9), ciudad=ciudad)
    assert salida == con_ubicaciones(_data(9), ciudad=ciudad)
    assert con_ubicaciones(salida, ciudad=ciudad) == salida
    assert con_ubicaciones(salida, ciudad="Cali" if ciudad != "Cali" else "Pereira") == salida  # no re-ubica
    for c in salida["carteras"][0]["clientes"]:
        assert c["direccion_negocio"].endswith(f", {ciudad}")
        if "lat" in c:
            assert _km((c["lat"], c["lng"]), _CENTROS[ciudad]) < 10


def test_sin_ciudad_la_toma_de_la_cartera_y_si_no_hay_cae_en_bogota() -> None:
    data = _data(3)
    data["carteras"][0]["descripcion"] = "Préstamos para comerciantes de Medellín"
    assert con_ubicaciones(data)["carteras"][0]["clientes"][0]["direccion_negocio"].endswith(", Medellín")
    # La ciudad del negocio manda sobre la que nombre la cartera.
    assert con_ubicaciones(data, ciudad="Pereira")["carteras"][0]["clientes"][0]["direccion_negocio"].endswith(
        ", Pereira"
    )
    assert CIUDAD == "Bogotá"
    assert con_ubicaciones(_data(3))["carteras"][0]["clientes"][0]["direccion_negocio"].endswith(", Bogotá")


def test_una_ciudad_sin_zonas_cae_en_bogota_sin_mezclar_direccion_y_coordenadas() -> None:
    ubicacion = ubicacion_de_prueba("100001", 0, 10, ciudad="Tunja")
    assert ubicacion["direccion_negocio"].endswith(", Bogotá")
    assert _km((ubicacion["lat"], ubicacion["lng"]), _CENTROS["Bogotá"]) < 15
