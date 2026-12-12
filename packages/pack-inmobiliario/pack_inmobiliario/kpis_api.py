"""API de los KPIs de la vertical para el panel (ADR-0077, HU-INMO-26).

Montada en `/api/v1/pack/inmobiliario/kpis`. Solo lectura: `GET ?mes=AAAA-MM` devuelve el tablero del mes con la definición de
cada indicador. Permiso: sub-sección `pack_inmobiliario:kpis` (ADR-0063). El negocio sale SIEMPRE del principal.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from core.api.deps import Principal, require
from core.api.errors import ApiError
from pack_inmobiliario import kpis
from pack_inmobiliario.kpis import KpiError

SECCION = "pack_inmobiliario:kpis"
router = APIRouter(prefix="/api/v1/pack/inmobiliario/kpis", tags=["pack · inmobiliario"])


class InmoKpiOut(BaseModel):
    id: str
    nombre: str
    valor: float | None
    unidad: Literal["pct", "count", "money"]
    definicion: str
    detalle: dict[str, float | int | None]


class InmoPasoEmbudoOut(BaseModel):
    etapa: str
    entraron: int
    conversion_pct: float | None
    mediana_dias: float | None


class InmoEmbudoOut(BaseModel):
    definicion: str
    pasos: list[InmoPasoEmbudoOut]


class InmoKpisTableroOut(BaseModel):
    mes: str
    desde: datetime
    hasta: datetime
    zona: str
    kpis: list[InmoKpiOut]
    embudo: InmoEmbudoOut


@router.get("", response_model=InmoKpisTableroOut)
async def tablero(
    principal: Annotated[Principal, Depends(require(SECCION))],
    mes: str | None = None,
) -> InmoKpisTableroOut:
    """Los indicadores del mes (por defecto el actual en la zona horaria del negocio)."""
    if principal.tenant_id is None:
        raise ApiError.forbidden("Selecciona un negocio.")
    try:
        t = await kpis.tablero(mes)
    except KpiError as exc:
        raise ApiError(422, exc.codigo, str(exc)) from exc
    return InmoKpisTableroOut(
        mes=t.mes,
        desde=t.desde,
        hasta=t.hasta,
        zona=t.zona,
        kpis=[InmoKpiOut(**k.__dict__) for k in t.kpis],  # type: ignore[arg-type]
        embudo=InmoEmbudoOut(
            definicion=kpis.DEFINICIONES["embudo"], pasos=[InmoPasoEmbudoOut(**p.__dict__) for p in t.embudo]  # type: ignore[arg-type]
        ),
    )
