"""API del panel para crear la tienda con IA (HU-TDA-14): `/api/v1/pack/commerce/tienda/generaciones`.

Pedirla gasta créditos, así que exige repetir el estimado que se mostró y una clave de idempotencia. El trabajo lo hace el
worker: el panel consulta hasta que quede `lista` o `fallida`.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Response
from pydantic import BaseModel, Field, ValidationError

from core.api.errors import ApiError
from core.api.plan_limits import plan_limit_error
from core.billing.enforcement import QuotaExceeded
from pack_commerce.models import StorefrontGeneration

from . import generaciones as svc
from .api import (
    _422_DIRECCION,
    TiendaOut,
    _404,
    _409,
    _422,
    _auditar,
    _Editor,
    _Entrada,
    _errores,
    _exigir_disponible,
    _Lector,
    _tenant,
    _tienda_out,
)
from .composicion import RespuestasTienda
from .configuracion import ConfigTienda

router = APIRouter(prefix="/api/v1/pack/commerce/tienda/generaciones", tags=["pack · comercio"])


class TiendaEstimadoOut(BaseModel):
    creditos: int = Field(description="Lo que cuesta cerca de una generación. Se devuelve en `confirmo_creditos`.")
    disponibles: int | None = Field(description="Créditos que quedan en el ciclo. Vacío: el plan no tiene tope.")
    alcanza: bool
    restantes_hoy: int = Field(description=f"Cuántas se pueden pedir hoy. El tope es {svc.TOPE_DIA} al día.")


class TiendaPropuestaOut(BaseModel):
    version_id: uuid.UUID = Field(description="Sirve para la vista previa y para elegirla. No se puede publicar.")
    nombre: str
    reemplazos: list[str] = Field(
        description="Textos de la IA que afirmaban algo sin comprobar y se cambiaron por los de la plantilla, como `portada.titulo`."
    )
    textos: dict[str, str] = Field(
        description="Lo que escribió la IA, con los mismos nombres de campo. El panel lo marca hasta que el dueño lo cambie."
    )
    config: ConfigTienda


class TiendaGeneracionOut(BaseModel):
    id: uuid.UUID
    status: Literal["en_cola", "corriendo", "lista", "fallida"]
    error_code: str | None = Field(
        description="`proveedor` (la IA no respondió; no se cobró) · `formato` · `sin_creditos` · `sin_derecho` · `cola` · "
        "`vencida` · `interno`."
    )
    created_at: datetime
    finished_at: datetime | None
    creditos: float | None = Field(description="Lo que costó de verdad.")
    respuestas: RespuestasTienda | None
    propuestas: list[TiendaPropuestaOut]
    elegida: uuid.UUID | None = Field(description="El `version_id` de la propuesta que está en el borrador.")


class TiendaDeshacerOut(BaseModel):
    id: uuid.UUID
    kind: Literal["crear", "ajustar"]


class TiendaGeneracionesOut(BaseModel):
    estimado: TiendaEstimadoOut
    ultima: TiendaGeneracionOut | None
    en_uso: TiendaGeneracionOut | None = Field(
        description="La que dio el aspecto del borrador y no se ha publicado, aunque tenga ajustes encima. Puede ser la misma `ultima`."
    )
    deshacer: TiendaDeshacerOut | None = Field(description="Lo último que se aplicó: lo único que admite `volver`.")
    textos: dict[str, str] = Field(description="Los que escribió la IA en el borrador, de la propuesta y de los ajustes.")
    que_vende: str = Field(description="Para prellenar la primera pregunta: la descripción del negocio.")
    colores: list[str] = Field(description="Los del logo actual, el principal primero. Vacío sin logo.")


class TiendaGenerarIn(_Entrada):
    respuestas: RespuestasTienda
    clave: uuid.UUID = Field(description="Una por intento. Repetirla devuelve la misma generación, sin cobrar otra vez.")
    confirmo_creditos: int = Field(ge=0, description="El `estimado.creditos` que se mostró. Si cambió, 409 `estimado_cambio`.")


class TiendaElegirIn(_Entrada):
    version_id: uuid.UUID
    lock_version: int = Field(ge=1)


class TiendaVolverIn(_Entrada):
    lock_version: int = Field(ge=1)


async def _out(tenant_id: uuid.UUID, g: StorefrontGeneration) -> TiendaGeneracionOut:
    try:
        respuestas = RespuestasTienda.model_validate(g.input)
    except ValidationError:  # guardada con otras preguntas: no impide verla
        respuestas = None
    return TiendaGeneracionOut(
        id=g.id,
        status=g.status,  # type: ignore[arg-type]
        error_code=g.error_code,
        created_at=g.created_at,
        finished_at=g.finished_at,
        creditos=float(g.credits) if g.credits is not None else None,
        respuestas=respuestas,
        propuestas=[
            TiendaPropuestaOut(
                version_id=p.version_id,
                nombre=p.parte.nombre,
                reemplazos=p.parte.reemplazos,
                textos=p.parte.textos,
                config=p.config,
            )
            for p in await svc.propuestas(tenant_id, g)
        ],
        elegida=svc.elegida(g),
    )


_ERRORES_CREAR: dict[int | str, dict[str, Any]] = {
    200: {
        "model": TiendaGeneracionOut,
        "description": "Ya había una en marcha o se repitió la clave: es la misma y no se cobra otra vez.",
    },
    404: _404,
    409: {
        "description": _409["description"]
        + " De la IA: `sin_tienda` · `estimado_cambio` (`error.details.estimado`) · `plan_limit_creditos` · `generacion_en_curso`."
    },
    422: {
        "description": "`validation_error`: qué respuesta corregir · `logo_inexistente`: hay que subirlo otra vez.",
        "content": _422_DIRECCION["content"],
    },
    429: {"description": "`generaciones_al_tope`: ya se usaron las de hoy."},
}
_409_ELEGIR: dict[str, Any] = {
    "description": _409["description"] + " · `ajustes_encima`: primero hay que deshacer los ajustes hechos sobre ella."
}
_422_ELEGIR: dict[str, Any] = {
    "description": _422["description"] + " · `logo_inexistente`: el logo ya no está; hay que subirlo otra vez."
}


@router.get("", response_model=TiendaGeneracionesOut)
async def ver_generaciones(principal: _Lector) -> TiendaGeneracionesOut:
    """Costo, saldo, cuántas quedan hoy y en qué va la última. Con una en marcha se consulta por su id."""
    tenant_id = _tenant(principal)
    r = await svc.resumen(tenant_id)
    ultima = await _out(tenant_id, r.ultima) if r.ultima else None
    en_uso = None
    if r.elegida is not None:
        en_uso = ultima if r.ultima is not None and r.elegida.id == r.ultima.id else await _out(tenant_id, r.elegida)
    return TiendaGeneracionesOut(
        estimado=TiendaEstimadoOut.model_validate(r.estimado, from_attributes=True),
        ultima=ultima,
        en_uso=en_uso,
        deshacer=TiendaDeshacerOut.model_validate(r.deshacer, from_attributes=True) if r.deshacer else None,
        textos=r.textos,
        que_vende=r.que_vende,
        colores=r.colores,
    )


@router.post("", status_code=202, response_model=TiendaGeneracionOut, responses=_ERRORES_CREAR)
async def generar_tienda(payload: TiendaGenerarIn, principal: _Editor, response: Response) -> TiendaGeneracionOut:
    """Pide dos propuestas a la IA. No cambia el borrador ni lo publicado."""
    tenant_id = _tenant(principal)
    await _exigir_disponible(tenant_id)
    async with _errores():
        try:
            g, nueva = await svc.crear(
                tenant_id,
                payload.respuestas,
                clave=payload.clave,
                confirmo_creditos=payload.confirmo_creditos,
                autor=principal.admin.id,
            )
        except QuotaExceeded as exc:
            raise plan_limit_error(exc) from exc
    if nueva:
        await svc.encolar(tenant_id, g.id)
        g = await svc.ver(tenant_id, g.id) or g
    else:
        response.status_code = 200
    return await _out(tenant_id, g)


@router.get("/{generacion_id}", response_model=TiendaGeneracionOut, responses={404: _404})
async def ver_generacion(generacion_id: uuid.UUID, principal: _Lector) -> TiendaGeneracionOut:
    tenant_id = _tenant(principal)
    g = await svc.ver(tenant_id, generacion_id)
    if g is None:
        raise ApiError.not_found("Esa propuesta no existe.")
    return await _out(tenant_id, g)


@router.post("/{generacion_id}/elegir", response_model=TiendaOut, responses={404: _404, 409: _409_ELEGIR, 422: _422_ELEGIR})
async def elegir_propuesta(generacion_id: uuid.UUID, payload: TiendaElegirIn, principal: _Editor) -> TiendaOut:
    """Pone una propuesta en el borrador. Conserva lo que es del dueño; lo publicado no cambia."""
    tenant_id = _tenant(principal)
    await _exigir_disponible(tenant_id)
    async with _errores():
        estado = await svc.elegir(
            tenant_id, generacion_id, payload.version_id, lock_version=payload.lock_version, autor=principal.admin.id
        )
    await _auditar(
        principal, "tienda.propuesta_elegida", estado, generacion_id=str(generacion_id), version_id=str(payload.version_id)
    )
    return await _tienda_out(tenant_id, estado)


@router.post("/{generacion_id}/volver", response_model=TiendaOut, responses={404: _404, 409: _409})
async def volver_a_lo_anterior(generacion_id: uuid.UUID, payload: TiendaVolverIn, principal: _Editor) -> TiendaOut:
    """Deja el borrador como estaba antes de elegir la propuesta o de aplicar el ajuste. Solo lo último."""
    tenant_id = _tenant(principal)
    async with _errores():
        estado = await svc.volver(tenant_id, generacion_id, lock_version=payload.lock_version)
    await _auditar(principal, "tienda.propuesta_deshecha", estado, generacion_id=str(generacion_id))
    return await _tienda_out(tenant_id, estado)
