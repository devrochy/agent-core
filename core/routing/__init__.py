"""Ruteo como servicio de plataforma (HU-INMO-35, ADR-0163)."""

from core.routing.service import (
    MAX_DESTINOS,
    MODOS,
    PASO_MINUTOS,
    RoutingError,
    disponible,
    modos_disponibles,
    proveedor_vigente,
    redondear_minutos,
    tiempo_de_viaje,
)

__all__ = [
    "MAX_DESTINOS",
    "MODOS",
    "PASO_MINUTOS",
    "RoutingError",
    "disponible",
    "modos_disponibles",
    "proveedor_vigente",
    "redondear_minutos",
    "tiempo_de_viaje",
]
