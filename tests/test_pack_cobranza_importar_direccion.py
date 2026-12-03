"""La importación de cobranza lee la dirección del cliente (HU-COB-01, SPEC-56)."""
from __future__ import annotations

from pack_cobranza.importacion import ClienteImportado, _a_seed, plantillas

from core.qa.importar_datos import leer_archivo, validar

CSV = (
    "cartera,numero_documento,nombre,direccion\r\n"
    "Centro,1000000001,Juana,\"Cra 7 #10-20, Chapinero, Bogotá\"\r\n"
    "Centro,1000000002,Mario,\r\n"
).encode()


def test_la_plantilla_trae_la_columna_direccion() -> None:
    columnas = [c.nombre for c in plantillas()[0].columnas]
    assert "direccion" in columnas


def test_el_csv_con_direccion_valida_y_la_semilla_la_lleva() -> None:
    plantilla = plantillas()[0]
    filas = validar(leer_archivo(CSV, plantilla), plantilla)
    assert all(not f.errores for f in filas), [f.errores for f in filas]
    datos = [f.datos for f in filas if isinstance(f.datos, ClienteImportado)]
    assert datos[0].direccion == "Cra 7 #10-20, Chapinero, Bogotá"
    assert datos[1].direccion == ""  # una celda vacía no rompe

    semilla = _a_seed(datos, {}, "COP")
    clientes = semilla["carteras"][0]["clientes"]
    assert clientes[0]["direccion_negocio"] == "Cra 7 #10-20, Chapinero, Bogotá"
    assert clientes[1]["direccion_negocio"] is None


