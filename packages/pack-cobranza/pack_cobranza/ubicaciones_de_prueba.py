"""Direcciones y coordenadas ficticias para los datos de prueba de cobranza (HU-COB-02, SPEC-56).

Los clientes de prueba tenían nombre y préstamo pero ninguna ubicación, así que la ruta del día
salía vacía. Aquí se les asigna, **de forma determinista y sin llamar al proveedor de mapas**,
una dirección y unas coordenadas dentro de tres zonas de una misma ciudad (Bogotá): los clientes
vecinos en la lista quedan en la misma zona, para que la ruta tenga trayectos reales. Uno de cada
`CADA_N_SIN_UBICAR` queda con dirección pero `sin_ubicar`, para probar el caso límite de la lista
de pendientes.

Lo asigna el servidor y no el modelo: el LLM solo inventa personas y préstamos. No toca a un
cliente que ya trae dirección o coordenadas, así que no pisa nada y es idempotente.
"""

from __future__ import annotations

import copy
import hashlib
from typing import Any

CIUDAD = "Bogotá"
PROVEEDOR = "dato_de_prueba"
CADA_N_SIN_UBICAR = 8

# (zona, latitud, longitud del centro, calles de la zona)
ZONAS: tuple[tuple[str, float, float, tuple[str, ...]], ...] = (
    ("Chapinero", 4.6486, -74.0628, ("Cra 7", "Cra 13", "Calle 63", "Calle 57")),
    ("Teusaquillo", 4.6410, -74.0850, ("Av. Caracas", "Calle 45", "Cra 24", "Calle 39")),
    ("Usaquén", 4.7110, -74.0300, ("Cra 7", "Calle 116", "Cra 15", "Calle 127")),
)
_RADIO_GRADOS = 0.0035  # ≈ 400 m alrededor del centro de la zona


def _desplazamiento(clave: str, eje: str) -> float:
    """Número estable en [-1, 1] derivado de la clave: la misma entrada da siempre el mismo punto."""
    h = hashlib.sha256(f"{clave}|{eje}".encode()).digest()
    return int.from_bytes(h[:4], "big") / 0xFFFFFFFF * 2 - 1


def ubicacion_de_prueba(clave: str, indice: int, total: int) -> dict[str, Any]:
    """Campos de ubicación para el cliente número `indice` (desde 0) de `total` de su cartera."""
    zona, lat, lng, calles = ZONAS[min(indice * len(ZONAS) // max(total, 1), len(ZONAS) - 1)]
    numero = 1 + int(abs(_desplazamiento(clave, "n")) * 98)
    calle = calles[int(abs(_desplazamiento(clave, "c")) * len(calles)) % len(calles)]
    direccion = f"{calle} #{numero}-{10 + numero % 80}, {zona}, {CIUDAD}"
    if indice % CADA_N_SIN_UBICAR == CADA_N_SIN_UBICAR - 1:
        return {
            "direccion_negocio": f"Lote {numero}, vía a la vereda El Alto, sin nomenclatura, {CIUDAD}",
            "geo_estado": "sin_ubicar",
        }
    return {
        "direccion_negocio": direccion,
        "lat": round(lat + _desplazamiento(clave, "lat") * _RADIO_GRADOS, 6),
        "lng": round(lng + _desplazamiento(clave, "lng") * _RADIO_GRADOS, 6),
        "geo_proveedor": PROVEEDOR,
    }


def con_ubicaciones(data: dict[str, Any]) -> dict[str, Any]:
    """Copia de la siembra con ubicación en cada cliente que no trae dirección ni coordenadas."""
    salida = copy.deepcopy(data)
    for cartera in salida.get("carteras", []):
        clientes = cartera.get("clientes", [])
        for i, cliente in enumerate(clientes):
            if cliente.get("direccion_negocio") or cliente.get("lat") is not None:
                continue
            clave = str(cliente.get("numero_documento") or f"{cartera.get('nombre')}|{cliente.get('nombre')}|{i}")
            cliente.update(ubicacion_de_prueba(clave, i, len(clientes)))
    return salida
