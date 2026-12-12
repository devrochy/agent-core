"""Ruteo como servicio de plataforma: minutos de viaje entre un origen y varios destinos (HU-INMO-35, ADR-0163).

Habla con un contenedor OSRM propio (extracto de Colombia de OpenStreetMap). Un pack no puede llamar un servicio interno
(`ScopedHttp` bloquea IP privadas, loopback y CGNAT), así que lo llama a través de esta API sin HTTP propio.

- **No guarda nada.** La caché es del pack (Redis, por negocio); aquí no hay estado ni tablas.
- **Los logs no llevan coordenadas**: solo modo, conteos y duración.
- **Sin tráfico en tiempo real ni transporte público**: son tiempos de la red vial sin congestión; quien los muestre lo dice.
- **Cada modo es un perfil aparte**: un modo sin servidor configurado no está disponible y NUNCA se deriva del tiempo de
  otro (bici y a pie no se calculan a partir del carro).
- Si OSRM no responde, `RoutingError`: quien llama dice que no está disponible; nunca se inventa un tiempo.
"""

from __future__ import annotations

import math
import time
from collections.abc import Sequence
from typing import Literal

import httpx

from core.routing.config import get_routing_settings
from core.shared.logger import get_logger

log = get_logger(__name__)

Modo = Literal["carro", "bici", "pie"]
MODOS: tuple[Modo, ...] = ("carro", "bici", "pie")
PASO_MINUTOS = 5
MAX_DESTINOS = 25
_PERFIL_OSRM: dict[str, str] = {"carro": "driving", "bici": "cycling", "pie": "foot"}
# Velocidades y rodeo del `fake`: solo para pruebas y el seed de ejemplo (nunca en producción).
_KMH_FAKE: dict[str, float] = {"carro": 25.0, "bici": 12.0, "pie": 4.8}
_RODEO_FAKE = 1.3
_RADIO_TIERRA_M = 6_371_000.0

Punto = tuple[float, float]  # (lat, lng)


class RoutingError(Exception):
    """El ruteo no está disponible o falló. `code` es estable; el mensaje no lleva coordenadas."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def redondear_minutos(segundos: float) -> int:
    """Minutos redondeados al múltiplo de 5 más cercano (HU-INMO-35). Nunca 0: «menos de 5 minutos» se muestra como 5."""
    minutos = max(0.0, float(segundos)) / 60.0
    return max(PASO_MINUTOS, math.floor(minutos / PASO_MINUTOS + 0.5) * PASO_MINUTOS)


def _proveedor() -> str:
    """El proveedor efectivo: `fake` no existe en producción."""
    from core.config import get_settings

    provider = get_routing_settings().provider
    if provider == "fake" and get_settings().app_env == "production":
        log.warning("routing_fake_en_produccion_ignorado")
        return "none"
    return provider


def _url_del_modo(modo: str) -> str:
    settings = get_routing_settings()
    return {
        "carro": settings.base_url,
        "bici": settings.base_url_bici,
        "pie": settings.base_url_pie,
    }.get(modo, "").strip()


def disponible(modo: str = "carro") -> bool:
    """¿Se puede calcular el tiempo en ese modo? Sin consultar la red."""
    if modo not in MODOS:
        return False
    proveedor = _proveedor()
    if proveedor == "fake":
        return True
    return proveedor == "osrm" and bool(_url_del_modo(modo))


def modos_disponibles() -> list[str]:
    return [m for m in MODOS if disponible(m)]


def proveedor_vigente() -> str:
    """Nombre del proveedor efectivo, sin exponer su configuración."""
    return _proveedor()


def _valido(punto: Punto) -> bool:
    lat, lng = punto
    return (
        math.isfinite(lat)
        and math.isfinite(lng)
        and -90.0 <= lat <= 90.0
        and -180.0 <= lng <= 180.0
    )


def _haversine_m(a: Punto, b: Punto) -> float:
    lat1, lng1, lat2, lng2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = (
        math.sin((lat2 - lat1) / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin((lng2 - lng1) / 2) ** 2
    )
    return 2 * _RADIO_TIERRA_M * math.asin(math.sqrt(h))


def _tiempo_fake(origen: Punto, destino: Punto, modo: str) -> int:
    metros = _haversine_m(origen, destino) * _RODEO_FAKE
    return redondear_minutos(metros / (_KMH_FAKE[modo] * 1000.0 / 3600.0))


async def tiempo_de_viaje(
    origen: Punto, destinos: Sequence[Punto], modo: str = "carro"
) -> list[int | None]:
    """Minutos (múltiplos de 5) del origen a cada destino, en el mismo orden; `None` si no hay ruta a ese destino.

    Lanza `RoutingError` si el ruteo no está disponible para el modo, las coordenadas no son válidas o OSRM falla."""
    if modo not in MODOS:
        raise RoutingError("routing_modo_invalido", "Modo de desplazamiento no soportado.")
    if not destinos:
        return []
    if len(destinos) > MAX_DESTINOS:
        raise RoutingError("routing_demasiados_destinos", "Demasiados destinos en una consulta.")
    if not _valido(origen) or not all(_valido(d) for d in destinos):
        raise RoutingError("routing_coordenadas_invalidas", "Coordenadas fuera de rango.")
    if not disponible(modo):
        raise RoutingError(
            "routing_no_disponible", "El cálculo de tiempos no está disponible para ese modo."
        )

    if _proveedor() == "fake":
        return [_tiempo_fake(origen, d, modo) for d in destinos]

    settings = get_routing_settings()
    puntos = [origen, *destinos]
    coordenadas = ";".join(f"{lng:.6f},{lat:.6f}" for lat, lng in puntos)  # OSRM usa lng,lat
    url = f"{_url_del_modo(modo).rstrip('/')}/table/v1/{_PERFIL_OSRM[modo]}/{coordenadas}"
    params = {
        "sources": "0",
        "destinations": ";".join(str(i) for i in range(1, len(puntos))),
        "annotations": "duration",
    }
    inicio = time.monotonic()
    try:
        async with httpx.AsyncClient(timeout=settings.timeout_seconds) as client:
            respuesta = await client.get(url, params=params)
    except httpx.HTTPError as exc:
        log.warning("routing_error_red", modo=modo, error=type(exc).__name__)
        raise RoutingError("routing_no_disponible", "El servicio de rutas no respondió.") from exc
    duracion_ms = int((time.monotonic() - inicio) * 1000)
    if respuesta.status_code != 200:
        log.warning(
            "routing_http_error", modo=modo, status=respuesta.status_code, duracion_ms=duracion_ms
        )
        raise RoutingError("routing_no_disponible", "El servicio de rutas respondió con error.")
    try:
        cuerpo = respuesta.json()
        segundos = cuerpo["durations"][0]
        if cuerpo.get("code") != "Ok" or len(segundos) != len(destinos):
            raise ValueError("forma inesperada")
        tiempos = [None if s is None else redondear_minutos(float(s)) for s in segundos]
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        log.warning("routing_respuesta_invalida", modo=modo, duracion_ms=duracion_ms)
        raise RoutingError(
            "routing_no_disponible", "El servicio de rutas respondió algo inesperado."
        ) from exc
    log.info("routing_ok", modo=modo, destinos=len(destinos), duracion_ms=duracion_ms)
    return tiempos
