"""Check-in del gestor: dónde estaba al registrar una visita o un pago (HU-COB-03, SPEC-56).

La app manda su posición (`ubicacion`); el servidor calcula la distancia al cliente y decide la
zona. Nunca se confía en una distancia o una zona que venga del cliente. Fuera de zona no bloquea
el cobro: se registra y se marca para que el propietario lo vea (D-84).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from math import asin, cos, radians, sin, sqrt
from typing import Any

RADIO_ZONA_M_DEFECTO = 150
RADIO_ZONA_M_MIN = 20
RADIO_ZONA_M_MAX = 5000
_PRECISION_M_MAX = 100_000.0

EN_ZONA = "en_zona"
FUERA_DE_ZONA = "fuera_de_zona"
SIN_POSICION = "sin_posicion"
SIN_REFERENCIA = "sin_referencia"


@dataclass(frozen=True)
class Posicion:
    lat: float
    lng: float
    precision_m: float | None = None
    capturado_en: datetime | None = None


@dataclass(frozen=True)
class CheckIn:
    zona_estado: str
    distancia_m: float | None = None
    posicion: Posicion | None = None

    def columnas(self) -> dict[str, Any]:
        """Valores para las columnas de `Visita` / `Pago`."""
        p = self.posicion
        return {
            "gestor_lat": p.lat if p else None,
            "gestor_lng": p.lng if p else None,
            "precision_m": p.precision_m if p else None,
            "capturado_en": p.capturado_en if p else None,
            "distancia_m": self.distancia_m,
            "zona_estado": self.zona_estado,
        }


def distancia_m(a: tuple[float, float], b: tuple[float, float]) -> float:
    """Distancia en metros entre dos puntos (haversine)."""
    dlat, dlng = radians(b[0] - a[0]), radians(b[1] - a[1])
    h = sin(dlat / 2) ** 2 + cos(radians(a[0])) * cos(radians(b[0])) * sin(dlng / 2) ** 2
    return 2 * 6_371_000.0 * asin(sqrt(h))


def radio_valido(valor: Any) -> int:
    """Radio de zona de una cartera: el defecto si falta o no es válido; acotado si es extremo."""
    try:
        n = int(valor)
    except (TypeError, ValueError):
        return RADIO_ZONA_M_DEFECTO
    if n <= 0:
        return RADIO_ZONA_M_DEFECTO
    return max(RADIO_ZONA_M_MIN, min(RADIO_ZONA_M_MAX, n))


def _numero(v: Any) -> float | None:
    if v is None or isinstance(v, bool):
        return None
    try:
        n = float(v)
    except (TypeError, ValueError):
        return None
    return n if n == n and abs(n) != float("inf") else None


def _fecha(v: Any) -> datetime | None:
    if not v:
        return None
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=UTC)


def leer_posicion(data: dict[str, Any]) -> Posicion | None:
    """Lee `ubicacion` ({lat, lng, precisionM, capturadoEn}) del cuerpo. `None` si falta o es inválida."""
    u = data.get("ubicacion")
    if not isinstance(u, dict):
        return None
    lat, lng = _numero(u.get("lat")), _numero(u.get("lng"))
    if lat is None or lng is None or not (-90 <= lat <= 90) or not (-180 <= lng <= 180):
        return None
    precision = _numero(u.get("precisionM"))
    if precision is not None and not (0 <= precision <= _PRECISION_M_MAX):
        precision = None
    return Posicion(lat, lng, precision, _fecha(u.get("capturadoEn")))


def evaluar(data: dict[str, Any], cliente_lat: float | None, cliente_lng: float | None, radio_m: Any) -> CheckIn:
    """Distancia gestor→cliente y zona. Sin posición o sin ubicación del cliente no se puede juzgar."""
    pos = leer_posicion(data)
    if pos is None:
        return CheckIn(SIN_POSICION)
    if cliente_lat is None or cliente_lng is None:
        return CheckIn(SIN_REFERENCIA, None, pos)
    d = round(distancia_m((pos.lat, pos.lng), (cliente_lat, cliente_lng)), 1)
    return CheckIn(EN_ZONA if d <= radio_valido(radio_m) else FUERA_DE_ZONA, d, pos)
