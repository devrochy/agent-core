"""Geocodificación de direcciones de clientes (HU-CRM-08, ADR-0154)."""

from core.geocoding.service import (
    MAX_CANDIDATOS,
    CandidatoGeocodificacion,
    GeocodingError,
    ResultadoGeocodificacion,
    ResultadoGeocodificacionInversa,
    consumir_cuota,
    disponible,
    geocodificar,
    geocodificar_candidatos,
    geocodificar_inverso,
    huella_de_consulta,
    proveedor_vigente,
    vigencia_licencia,
)

__all__ = [
    "MAX_CANDIDATOS",
    "CandidatoGeocodificacion",
    "GeocodingError",
    "ResultadoGeocodificacion",
    "ResultadoGeocodificacionInversa",
    "consumir_cuota",
    "disponible",
    "geocodificar",
    "geocodificar_candidatos",
    "geocodificar_inverso",
    "huella_de_consulta",
    "proveedor_vigente",
    "vigencia_licencia",
]
