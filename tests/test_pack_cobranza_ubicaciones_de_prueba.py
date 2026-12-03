"""Ubicaciones ficticias de los datos de prueba de cobranza (HU-COB-02, SPEC-56)."""
from __future__ import annotations

from pack_cobranza.ubicaciones_de_prueba import (
    CADA_N_SIN_UBICAR,
    ZONAS,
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
