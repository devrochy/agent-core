"""API del precio sugerido por comparables para el panel (ADR-0077/0079, HU-INMO-33).

Dos acciones del asesor, `POST /api/v1/pack/inmobiliario/captaciones/{id}/cma` y `.../inmuebles/{id}/cma`: el id se resuelve bajo
RLS (un id de otro negocio es 404) y el negocio sale SIEMPRE del principal. Devuelve el detalle completo —solo del asesor—:
rango, número de comparables, dispersión, confianza y cada comparable con su puntaje y sus ajustes. De un comparable salen su
código, tipo, barrio, área, distancia redondeada a 100 m y precios por m²: nunca su dirección, coordenadas ni propietario.
Es una estimación orientativa: el aviso «no es un avalúo» viaja siempre en la respuesta.
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from core.api.deps import Principal, require
from core.api.errors import ApiError
from pack_inmobiliario import cma, inventario
from pack_inmobiliario.admin_api import SECCION_CAPTACIONES, SECCION_INVENTARIO, _tenant, _visible
from pack_inmobiliario.cercanias import redondear_distancia
from pack_inmobiliario.inventario import InventarioError

router = APIRouter(prefix="/api/v1/pack/inmobiliario", tags=["pack · inmobiliario"])

_ESTADOS_HTTP = {"datos_incompletos": 422, "sujeto_sin_ubicacion": 422, "operacion_invalida": 422}
_RADIO_TOPE_M = 20_000


class CmaIn(BaseModel):
    operacion: Literal["venta", "arriendo"]
    radio_m: int | None = Field(default=None, ge=100, le=_RADIO_TOPE_M, description="Amplía (o reduce) el radio de búsqueda de comparables")


class CmaRangoOut(BaseModel):
    bajo: Decimal
    medio: Decimal
    alto: Decimal


class CmaComparableOut(BaseModel):
    codigo: str
    tipo: str
    barrio: str | None
    area_m2: Decimal
    distancia_m: int | None
    es_cierre: bool
    puntaje: float
    desglose: dict[str, float]
    ajustes_pct: dict[str, float]
    ajuste_total_pct: float
    precio_m2: int
    precio_m2_ajustado: int


class CmaOut(BaseModel):
    cma_id: uuid.UUID | None
    operacion: Literal["venta", "arriendo"]
    suficiente: bool
    n_comparables: int
    rango: CmaRangoOut | None
    dispersion: float | None
    confianza: Literal["alta", "media", "baja"] | None
    comparables: list[CmaComparableOut]
    aviso: str
    mensaje: str | None


def _error(exc: cma.CmaError) -> ApiError:
    return ApiError(_ESTADOS_HTTP.get(exc.codigo, 422), exc.codigo, str(exc))


def _salida(r: cma.ResultadoCma, config: Any) -> CmaOut:
    return CmaOut(
        cma_id=r.cma_id,
        operacion=r.operacion,  # type: ignore[arg-type]
        suficiente=r.suficiente,
        n_comparables=r.n_comparables,
        rango=CmaRangoOut(bajo=r.rango[0], medio=r.rango[1], alto=r.rango[2]) if r.rango else None,
        dispersion=r.dispersion,
        confianza=r.confianza,  # type: ignore[arg-type]
        comparables=[
            CmaComparableOut(
                codigo=e.candidato.codigo,
                tipo=e.candidato.tipo,
                barrio=e.candidato.barrio,
                area_m2=e.candidato.area_m2,
                distancia_m=redondear_distancia(e.candidato.distancia_m),
                es_cierre=e.candidato.es_cierre,
                puntaje=e.puntaje,
                desglose=e.desglose,
                ajustes_pct=e.ajustes,
                ajuste_total_pct=e.ajuste_total_pct,
                precio_m2=round(e.precio_m2),
                precio_m2_ajustado=round(e.precio_m2_ajustado),
            )
            for e in r.comparables
        ],
        aviso=config.texto_cma_aviso,
        mensaje=None if r.suficiente else config.texto_cma_sin_datos_asesor,
    )


async def _config(radio_m: int | None) -> Any:
    config = await inventario._config(None)
    return config.model_copy(update={"cma_radio_max_m": radio_m}) if radio_m else config


@router.post("/captaciones/{captacion_id}/cma", response_model=CmaOut)
async def cma_de_captacion(
    captacion_id: uuid.UUID, cuerpo: CmaIn, principal: Annotated[Principal, Depends(require(SECCION_CAPTACIONES, write=True))],
    _inventario: Annotated[Principal, Depends(require(SECCION_INVENTARIO))],  # el detalle trae precios del inventario
) -> CmaOut:
    _tenant(principal)
    captacion = await _visible(principal, captacion_id)
    config = await _config(cuerpo.radio_m)
    try:
        sujeto = cma.sujeto_de_datos({k: v for k, v in captacion.datos.items() if k in cma.CAMPOS_SUJETO}, inmueble_id=captacion.inmueble_id)
        resultado = await cma.calcular(sujeto, cuerpo.operacion, config, captacion_id=captacion_id)
    except cma.CmaError as exc:
        raise _error(exc) from exc
    return _salida(resultado, config)


@router.post("/inmuebles/{inmueble_id}/cma", response_model=CmaOut)
async def cma_de_inmueble(
    inmueble_id: uuid.UUID, cuerpo: CmaIn, principal: Annotated[Principal, Depends(require(SECCION_INVENTARIO, write=True))]
) -> CmaOut:
    _tenant(principal)
    try:
        i = await inventario.obtener_inmueble(inmueble_id)
    except InventarioError as exc:
        raise ApiError.not_found("El inmueble no existe en este negocio.") from exc
    config = await _config(cuerpo.radio_m)
    datos = {k: getattr(i, k) for k in cma.CAMPOS_SUJETO if k != "operacion"}
    try:
        sujeto = cma.sujeto_de_datos(datos, inmueble_id=inmueble_id, zona_id=i.zona_id)
        resultado = await cma.calcular(sujeto, cuerpo.operacion, config, inmueble_id=inmueble_id)
    except cma.CmaError as exc:
        raise _error(exc) from exc
    return _salida(resultado, config)
