"""API del panel para ajustar la tienda hablando (HU-TDA-17): `/api/v1/pack/commerce/tienda/ajustes`.

Pedir gasta créditos; aplicar, descartar y deshacer (`…/tienda/generaciones/{id}/volver`), no.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Response
from pydantic import AfterValidator, BaseModel, Field

from core.api.errors import ApiError
from core.api.plan_limits import plan_limit_error
from core.billing.enforcement import QuotaExceeded

from . import ajustar as svc
from .ajustes import MAX_PEDIDO, Motivo, TiendaDiferencia
from .api import (
    _422_DIRECCION,
    TiendaOut,
    _404,
    _409,
    _auditar,
    _Editor,
    _Entrada,
    _errores,
    _exigir_disponible,
    _Lector,
    _tenant,
    _tienda_out,
)
from .configuracion import _INVISIBLES, _limpio
from .generaciones import TOPE_AJUSTES

router = APIRouter(prefix="/api/v1/pack/commerce/tienda/ajustes", tags=["pack · comercio"])


def _legible(valor: str) -> str:
    if _INVISIBLES.search(valor.replace("\r\n", "\n")):
        raise ValueError("Tiene caracteres invisibles que no se admiten.")
    return valor


class TiendaAjusteEstimadoOut(BaseModel):
    creditos: int = Field(description="Lo que cuesta cerca de un ajuste. Se devuelve en `confirmo_creditos`.")
    disponibles: int | None = Field(description="Créditos que quedan en el ciclo. Vacío: el plan no tiene tope.")
    alcanza: bool
    restantes_hoy: int = Field(description=f"Cuántos se pueden pedir hoy. El tope es {TOPE_AJUSTES} al día.")


class TiendaAjusteMotivoOut(BaseModel):
    codigo: Motivo
    mensaje: str = Field(description="Qué parte no se hizo y dónde se cambia.")


class TiendaAjusteOut(BaseModel):
    id: uuid.UUID
    situacion: svc.Situacion = Field(
        description="`pendiente`: se puede aplicar o descartar · `sin_cambios`: nada de lo pedido cambia la tienda · `no_aplica`: "
        "el borrador cambió justo esa parte · `reemplazado`: se pidió otro después · `aplicado` · `descartado` · `deshecho` · "
        "`en_marcha` · `fallido`."
    )
    error_code: str | None = Field(description="Los mismos de `…/tienda/generaciones`.")
    created_at: datetime
    creditos: float | None = Field(description="Lo que costó de verdad.")
    pedido: str
    diferencia: list[TiendaDiferencia]
    no_se_puede: list[TiendaAjusteMotivoOut]
    rechazados: list[str] = Field(
        description="Textos que la IA escribió afirmando algo sin comprobar, como `portada.titulo`: se quedó el que había."
    )
    huella: str | None = Field(description="Se devuelve al aplicar. Solo en `pendiente`.")


class TiendaAjustesOut(BaseModel):
    estimado: TiendaAjusteEstimadoOut
    ultimo: TiendaAjusteOut | None


class TiendaAjustarIn(_Entrada):
    pedido: Annotated[str, _limpio(1, MAX_PEDIDO), AfterValidator(_legible)] = Field(description="Qué cambiar, con sus palabras.")
    clave: uuid.UUID = Field(description="Una por intento. Repetirla devuelve el mismo ajuste, sin cobrar otra vez.")
    confirmo_creditos: int = Field(ge=0, description="El `estimado.creditos` que se mostró. Si cambió, 409 `estimado_cambio`.")


class TiendaAplicarAjusteIn(_Entrada):
    huella: str = Field(min_length=1, max_length=64, description="La de la diferencia que se vio.")
    lock_version: int = Field(ge=1)


def _out(a: svc.AjusteVisto) -> TiendaAjusteOut:
    g = a.generacion
    return TiendaAjusteOut(
        id=g.id,
        situacion=a.situacion,
        error_code=g.error_code,
        created_at=g.created_at,
        creditos=float(g.credits) if g.credits is not None else None,
        pedido=g.input["pedido"],
        diferencia=a.diferencia,
        no_se_puede=[TiendaAjusteMotivoOut(codigo=c, mensaje=m) for c, m in svc.mensajes(a.motivos)],
        rechazados=a.rechazados,
        huella=a.huella,
    )


_ERRORES_PEDIR: dict[int | str, dict[str, Any]] = {
    200: {"model": TiendaAjusteOut, "description": "Se repitió la clave: es el mismo y no se cobra otra vez."},
    404: _404,
    409: {
        "description": _409["description"]
        + " De la IA: `sin_tienda` · `estimado_cambio` (`error.details.estimado`) · `plan_limit_creditos` · `generacion_en_curso`."
    },
    422: {"description": "`validation_error`: el pedido está vacío o es muy largo.", "content": _422_DIRECCION["content"]},
    429: {"description": "`generaciones_al_tope`: ya se usaron los de hoy."},
}
_409_APLICAR: dict[str, Any] = {
    "description": _409["description"]
    + " Del ajuste: `ajuste_cambio`: hay que ver la diferencia otra vez · `ajuste_no_aplica`: hay que pedirlo de nuevo."
}


@router.get("", response_model=TiendaAjustesOut)
async def ver_ajustes(principal: _Lector) -> TiendaAjustesOut:
    """Costo, saldo, cuántos quedan hoy y en qué va el último."""
    estimado, ultimo = await svc.resumen(_tenant(principal))
    return TiendaAjustesOut(
        estimado=TiendaAjusteEstimadoOut.model_validate(estimado, from_attributes=True), ultimo=_out(ultimo) if ultimo else None
    )


@router.post("", status_code=202, response_model=TiendaAjusteOut, responses=_ERRORES_PEDIR)
async def pedir_ajuste(payload: TiendaAjustarIn, principal: _Editor, response: Response) -> TiendaAjusteOut:
    """Pide un cambio a la IA. No toca el borrador: hay que ver la diferencia y aplicarla."""
    tenant_id = _tenant(principal)
    await _exigir_disponible(tenant_id)
    async with _errores():
        try:
            visto, nuevo = await svc.pedir(
                tenant_id,
                payload.pedido,
                clave=payload.clave,
                confirmo_creditos=payload.confirmo_creditos,
                autor=principal.admin.id,
            )
        except QuotaExceeded as exc:
            raise plan_limit_error(exc) from exc
    if not nuevo:
        response.status_code = 200
    return _out(visto)


@router.get("/{ajuste_id}", response_model=TiendaAjusteOut, responses={404: _404})
async def ver_ajuste(ajuste_id: uuid.UUID, principal: _Lector) -> TiendaAjusteOut:
    visto = await svc.ver(_tenant(principal), ajuste_id)
    if visto is None:
        raise ApiError.not_found("Ese ajuste no existe.")
    return _out(visto)


@router.post("/{ajuste_id}/aplicar", response_model=TiendaOut, responses={404: _404, 409: _409_APLICAR})
async def aplicar_ajuste(ajuste_id: uuid.UUID, payload: TiendaAplicarAjusteIn, principal: _Editor) -> TiendaOut:
    """Pone en el borrador la diferencia que se vio. Lo publicado no cambia."""
    tenant_id = _tenant(principal)
    await _exigir_disponible(tenant_id)
    async with _errores():
        estado = await svc.aplicar(
            tenant_id, ajuste_id, huella=payload.huella, lock_version=payload.lock_version, autor=principal.admin.id
        )
    await _auditar(principal, "tienda.ajuste_aplicado", estado, generacion_id=str(ajuste_id))
    return await _tienda_out(tenant_id, estado)


@router.post("/{ajuste_id}/descartar", response_model=TiendaAjusteOut, responses={404: _404, 409: _409})
async def descartar_ajuste(ajuste_id: uuid.UUID, principal: _Editor) -> TiendaAjusteOut:
    """Cierra un ajuste pendiente sin tocar la tienda."""
    async with _errores():
        return _out(await svc.descartar(_tenant(principal), ajuste_id))
