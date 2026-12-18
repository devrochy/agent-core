"""Direcciones y coordenadas ficticias para los datos de prueba de cobranza (HU-COB-02, SPEC-56).

Los clientes de prueba tenían nombre y préstamo pero ninguna ubicación, así que la ruta del día
salía vacía. Aquí se les asigna, **de forma determinista y sin llamar al proveedor de mapas**,
una dirección y unas coordenadas dentro de las zonas de **la ciudad del negocio**: los clientes
vecinos en la lista quedan en la misma zona, para que la ruta tenga trayectos reales. Uno de cada
`CADA_N_SIN_UBICAR` queda con dirección pero `sin_ubicar`, para probar el caso límite de la lista
de pendientes.

El negocio no tiene un campo «ciudad»: se busca el nombre de una ciudad conocida
(`ZONAS_POR_CIUDAD`) en la descripción del negocio y, si no aparece, en el nombre y la
descripción de la cartera. Sin ciudad conocida, Bogotá. Los centros de las zonas se tomaron una
vez de OpenStreetMap (Nominatim) y quedan fijos aquí.

Lo asigna el servidor y no el modelo: el LLM solo inventa personas y préstamos. No toca a un
cliente que ya trae dirección o coordenadas, así que no pisa nada y es idempotente.
"""

from __future__ import annotations

import copy
import hashlib
import re
import unicodedata
from collections.abc import Iterable
from typing import Any

PROVEEDOR = "dato_de_prueba"
CADA_N_SIN_UBICAR = 8

# (zona, latitud, longitud del centro, calles de la zona)
Zona = tuple[str, float, float, tuple[str, ...]]

ZONAS_POR_CIUDAD: dict[str, tuple[Zona, ...]] = {
    "Bogotá": (
        ("Chapinero", 4.6486, -74.0628, ("Cra 7", "Cra 13", "Calle 63", "Calle 57")),
        ("Teusaquillo", 4.6410, -74.0850, ("Av. Caracas", "Calle 45", "Cra 24", "Calle 39")),
        ("Usaquén", 4.7110, -74.0300, ("Cra 7", "Calle 116", "Cra 15", "Calle 127")),
    ),
    "Medellín": (
        ("El Poblado", 6.20062, -75.56368, ("Cra 43A", "Calle 10", "Cra 35", "Calle 7")),
        ("Laureles", 6.24200, -75.59583, ("Circular 1", "Cra 76", "Calle 33", "Cra 70")),
        ("Belén", 6.22588, -75.60049, ("Calle 30", "Cra 80", "Cra 76", "Calle 28")),
    ),
    "Cali": (
        ("San Fernando", 3.43649, -76.54433, ("Calle 5", "Cra 34", "Calle 3", "Cra 27")),
        ("Granada", 3.45926, -76.53358, ("Av. 6N", "Calle 15N", "Av. 8N", "Calle 10N")),
        ("El Ingenio", 3.38256, -76.53111, ("Cra 85", "Calle 13", "Cra 83", "Calle 16")),
    ),
    "Manizales": (
        ("La Cumbre", 5.06786, -75.47317, ("Cra 23", "Calle 65", "Cra 24")),
        ("Minitas", 5.06338, -75.47564, ("Calle 60", "Cra 22", "Cra 21")),
        ("Alta Suiza", 5.05110, -75.48151, ("Calle 69", "Cra 30", "Cra 28")),
        ("Palermo", 5.05144, -75.48864, ("Cra 23", "Calle 59", "Cra 25")),
        ("La Sultana", 5.06108, -75.47277, ("Calle 66", "Cra 20", "Calle 67")),
    ),
    "Pereira": (
        ("Centro", 4.81317, -75.69976, ("Cra 7", "Calle 19", "Cra 8", "Calle 17")),
        ("Pinares de San Martín", 4.80366, -75.68784, ("Calle 14", "Cra 15", "Calle 12")),
        ("Cuba", 4.80538, -75.73924, ("Cra 27", "Calle 70", "Calle 72")),
    ),
}

# Ciudad cuando el negocio no nombra ninguna conocida (y nombres que ya importan los tests).
CIUDAD = "Bogotá"
ZONAS = ZONAS_POR_CIUDAD[CIUDAD]
_RADIO_GRADOS = 0.0035  # ≈ 400 m alrededor del centro de la zona


def _normalizar(texto: str) -> str:
    """Minúsculas y sin tildes: «Medellín» y «MEDELLIN» se leen igual."""
    sin_tildes = unicodedata.normalize("NFKD", texto)
    return "".join(c for c in sin_tildes if not unicodedata.combining(c)).casefold()


_PATRON_CIUDAD = re.compile(r"\b(" + "|".join(_normalizar(c) for c in ZONAS_POR_CIUDAD) + r")\b")
_CIUDAD_POR_CLAVE = {_normalizar(c): c for c in ZONAS_POR_CIUDAD}


def ciudad_de(*textos: str | None) -> str | None:
    """La ciudad conocida que nombra el primer texto que nombre alguna; en él, la primera mención.

    Palabra completa: «Cali» no se confunde con «calidad» ni «Caldas». `None` si ningún texto
    nombra una ciudad de `ZONAS_POR_CIUDAD`.
    """
    for texto in textos:
        if not texto:
            continue
        encontrado = _PATRON_CIUDAD.search(_normalizar(texto))
        if encontrado:
            return _CIUDAD_POR_CLAVE[encontrado.group(1)]
    return None


def _desplazamiento(clave: str, eje: str) -> float:
    """Número estable en [-1, 1] derivado de la clave: la misma entrada da siempre el mismo punto."""
    h = hashlib.sha256(f"{clave}|{eje}".encode()).digest()
    return int.from_bytes(h[:4], "big") / 0xFFFFFFFF * 2 - 1


def ubicacion_de_prueba(clave: str, indice: int, total: int, ciudad: str = CIUDAD) -> dict[str, Any]:
    """Campos de ubicación para el cliente número `indice` (desde 0) de `total` de su cartera.

    Una ciudad sin zonas conocidas cae en `CIUDAD`: la dirección y las coordenadas siempre coinciden.
    """
    if ciudad not in ZONAS_POR_CIUDAD:
        ciudad = CIUDAD
    zonas = ZONAS_POR_CIUDAD[ciudad]
    zona, lat, lng, calles = zonas[min(indice * len(zonas) // max(total, 1), len(zonas) - 1)]
    numero = 1 + int(abs(_desplazamiento(clave, "n")) * 98)
    calle = calles[int(abs(_desplazamiento(clave, "c")) * len(calles)) % len(calles)]
    direccion = f"{calle} #{numero}-{10 + numero % 80}, {zona}, {ciudad}"
    if indice % CADA_N_SIN_UBICAR == CADA_N_SIN_UBICAR - 1:
        return {
            "direccion_negocio": f"Lote {numero}, vía a la vereda El Alto, sin nomenclatura, {ciudad}",
            "geo_estado": "sin_ubicar",
        }
    return {
        "direccion_negocio": direccion,
        "lat": round(lat + _desplazamiento(clave, "lat") * _RADIO_GRADOS, 6),
        "lng": round(lng + _desplazamiento(clave, "lng") * _RADIO_GRADOS, 6),
        "geo_proveedor": PROVEEDOR,
    }


def _textos_de_carteras(carteras: Iterable[dict[str, Any]]) -> list[str | None]:
    return [t for c in carteras for t in (c.get("nombre"), c.get("descripcion"))]


def con_ubicaciones(data: dict[str, Any], ciudad: str | None = None) -> dict[str, Any]:
    """Copia de la siembra con ubicación en cada cliente que no trae dirección ni coordenadas.

    `ciudad`: la del negocio, si ya se sabe (`ciudad_de(descripción)`). Sin ella se busca en el nombre
    y la descripción de las carteras y, si tampoco aparece, se usa `CIUDAD`.
    """
    salida = copy.deepcopy(data)
    carteras = salida.get("carteras", [])
    ciudad = ciudad or ciudad_de(*_textos_de_carteras(carteras)) or CIUDAD
    for cartera in carteras:
        clientes = cartera.get("clientes", [])
        for i, cliente in enumerate(clientes):
            if cliente.get("direccion_negocio") or cliente.get("lat") is not None:
                continue
            clave = str(cliente.get("numero_documento") or f"{cartera.get('nombre')}|{cliente.get('nombre')}|{i}")
            cliente.update(ubicacion_de_prueba(clave, i, len(clientes), ciudad))
    return salida
