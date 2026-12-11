"""Crons del pack inmobiliario (HU-INMO-13, design.md «Crons»).

- `recalcular_cercanias`: nocturno (02:30 hora de Colombia). Inmuebles publicados con ubicación nueva o cambiada.
- `refrescar_pois`: diario (03:00 hora de Colombia) pero solo atiende las ciudades vencidas (más de 30 días): así es
  «mensual por ciudad» sin depender de una fecha fija y cabe en el límite de tiempo de Celery (retoma al día siguiente).
  Baja OpenStreetMap una vez por ciudad y escribe por negocio.

Cada uno recorre los negocios activos y un negocio que falla no corta a los demás (ver `cercanias.py`).
"""

from __future__ import annotations

from core.shared.logger import get_logger
from core.tasks.decorators import register_cron
from pack_inmobiliario import cercanias

PACK_ID = "pack_inmobiliario"
log = get_logger(__name__)


@register_cron(PACK_ID, "30 7 * * *")
async def recalcular_cercanias() -> None:
    inmuebles = await cercanias.recalcular_todos()
    if inmuebles:
        log.info("inmobiliario_recalcular_cercanias_completado", inmuebles=inmuebles)


@register_cron(PACK_ID, "0 8 * * *")
async def refrescar_pois() -> None:
    puntos = await cercanias.refrescar_todos()
    if puntos:
        log.info("inmobiliario_refrescar_pois_completado", puntos=puntos)
