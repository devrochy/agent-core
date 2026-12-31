"""Valores que exportan los gauges de `core/composicion/sondas.py` y el registro con que un pack suma el suyo."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable
from typing import Any

from opentelemetry import metrics
from opentelemetry.metrics import Observation

_valores: dict[str, Any] = {
    "dlq": None,
    "inbound": None,
    "latido": None,
    "deps": {},
    "crons": {},
    "feedback": {},
    "referidos": None,
    "referidos_activo": None,
}
_de_packs: dict[str, Callable[[], Awaitable[float]]] = {}
_meter = metrics.get_meter("agent-core")


def _uno(clave: str) -> Iterable[Observation]:
    valor = _valores.get(clave)
    return [] if valor is None else [Observation(valor)]


def registrar(metrica: str, medicion: Callable[[], Awaitable[float]], *, unidad: str, descripcion: str) -> None:
    """Suma el gauge de un pack. Repetirlo (recarga del pack) solo cambia la medición."""
    nuevo = metrica not in _de_packs
    _de_packs[metrica] = medicion
    if nuevo:
        _meter.create_observable_gauge(metrica, [lambda _o: _uno(metrica)], unit=unidad, description=descripcion)
