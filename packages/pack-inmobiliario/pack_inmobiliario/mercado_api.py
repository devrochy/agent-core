"""API de Mercado e inventario para el panel (ADR-0077, HU-INMO-41).

`GET /api/v1/pack/inmobiliario/mercado` (precio por zona, operación y tipo con su tendencia mensual) y
`GET /api/v1/pack/inmobiliario/mercado/estancados`. Solo lectura. Permiso: sub-sección `pack_inmobiliario:mercado` (ADR-0063).
El negocio sale SIEMPRE del principal; quien no es propietario (el asesor) ve solo cifras de SUS inmuebles.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel

from core.api.deps import Principal, require
from core.api.errors import ApiError
from pack_inmobiliario import mercado
from pack_inmobiliario.admin_api import _tenant, _visible_para
from pack_inmobiliario.config import config_del_negocio
from pack_inmobiliario.mercado import MercadoError

SECCION = "pack_inmobiliario:mercado"
router = APIRouter(prefix="/api/v1/pack/inmobiliario/mercado", tags=["pack · inmobiliario"])


class InmoPuntoMesOut(BaseModel):
    mes: str
    n_publicados: int
    mediana_publicado_m2: float | None
    n_cierres: int
    mediana_cierre_m2: float | None


class InmoGrupoMercadoOut(BaseModel):
    zona: str
    operacion: Literal["venta", "arriendo"]
    tipo: str
    n_inmuebles: int
    mediana_m2: float | None
    dias_mercado_mediana: float | None
    n_cierres: int
    mediana_cierre_m2: float | None
    dias_hasta_cierre_mediana: float | None
    variacion_mensual_pct: float | None
    tendencia: list[InmoPuntoMesOut]


class InmoMercadoOut(BaseModel):
    definicion: str
    solo_mis_inmuebles: bool
    meses: list[str]
    grupos: list[InmoGrupoMercadoOut]


class InmoRangoCmaOut(BaseModel):
    bajo: Decimal | None
    medio: Decimal | None
    alto: Decimal | None
    calculado_at: datetime


class InmoEstancadoOut(BaseModel):
    inmueble_id: uuid.UUID
    codigo: str
    titulo: str | None
    zona: str
    tipo: str
    operacion: Literal["venta", "arriendo"]
    precio: Decimal
    precio_m2: float | None
    dias_publicado: int
    asesor_admin_id: uuid.UUID | None
    cma: InmoRangoCmaOut | None
    posicion_cma: Literal["por_debajo", "dentro", "por_encima"] | None


class InmoEstancadosOut(BaseModel):
    dias_estancado: int
    definicion: str
    solo_mis_inmuebles: bool
    inmuebles: list[InmoEstancadoOut]


DEFINICION = (
    "Mediana de precio por m² de los inmuebles publicados o reservados de tu inventario, número de inmuebles y mediana de días "
    "en el mercado, por zona, operación y tipo. La tendencia es el precio publicado al cierre de cada mes (con el historial de "
    "cambios de precio) y el precio por m² de los cierres de ese mes. Describe tu inventario, no el mercado de la ciudad."
)
DEFINICION_ESTANCADOS = (
    "Inmuebles publicados hace más de {dias} días sin ninguna visita (las canceladas no cuentan), con su precio frente al rango del "
    "último precio sugerido por comparables de esa operación, si existe."
)


def _error(exc: MercadoError) -> ApiError:
    return ApiError(422, exc.codigo, str(exc))


@router.get("", response_model=InmoMercadoOut)
async def ver_mercado(
    principal: Annotated[Principal, Depends(require(SECCION))],
    operacion: str | None = None,
    tipo: str | None = Query(default=None, max_length=60),
    zona: str | None = Query(default=None, max_length=120),
    meses: int = Query(default=6, ge=1, le=mercado.MESES_MAX),
) -> InmoMercadoOut:
    _tenant(principal)
    asesor = _visible_para(principal)
    try:
        m = await mercado.mercado(
            meses=meses, operacion=operacion, tipo=tipo, zona=zona, asesor_admin_id=asesor
        )
    except MercadoError as exc:
        raise _error(exc) from exc
    return InmoMercadoOut(
        definicion=DEFINICION,
        solo_mis_inmuebles=asesor is not None,
        meses=m.meses,
        grupos=[
            InmoGrupoMercadoOut(
                **{k: v for k, v in g.__dict__.items() if k != "tendencia"},
                tendencia=[InmoPuntoMesOut(**p.__dict__) for p in g.tendencia],
            )  # type: ignore[arg-type]
            for g in m.grupos
        ],
    )


@router.get("/estancados", response_model=InmoEstancadosOut)
async def ver_estancados(
    principal: Annotated[Principal, Depends(require(SECCION))],
    dias: int | None = Query(
        default=None,
        ge=1,
        le=730,
        description="Por defecto, `mercado_dias_estancado` del negocio (60)",
    ),
    operacion: str | None = None,
    tipo: str | None = Query(default=None, max_length=60),
    zona: str | None = Query(default=None, max_length=120),
) -> InmoEstancadosOut:
    _tenant(principal)
    asesor = _visible_para(principal)
    if dias is None:
        dias = (await config_del_negocio()).mercado_dias_estancado
    try:
        filas = await mercado.estancados(
            dias=dias, operacion=operacion, tipo=tipo, zona=zona, asesor_admin_id=asesor
        )
    except MercadoError as exc:
        raise _error(exc) from exc
    return InmoEstancadosOut(
        dias_estancado=dias,
        definicion=DEFINICION_ESTANCADOS.format(dias=dias),
        solo_mis_inmuebles=asesor is not None,
        inmuebles=[
            InmoEstancadoOut(
                **{k: v for k, v in f.__dict__.items() if k != "cma"},
                cma=InmoRangoCmaOut(**f.cma.__dict__) if f.cma else None,
            )  # type: ignore[arg-type]
            for f in filas
        ],
    )
