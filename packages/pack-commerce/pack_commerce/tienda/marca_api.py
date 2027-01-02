"""API del panel para leer el manual de marca (HU-TDA-16): `/api/v1/pack/commerce/tienda/marca`.

Recibe las páginas, nunca el PDF. Pedir gasta créditos; consultar y confirmar, no.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, File, Form, Query, Response, UploadFile
from pydantic import BaseModel, Field

from core.api.errors import ApiError
from core.api.plan_limits import plan_limit_error
from core.billing.enforcement import QuotaExceeded
from pack_commerce.models import StorefrontGeneration

from . import leer_marca as svc
from .api import _404, _409, _422, _Editor, _errores, _exigir_disponible, _Lector, _tenant
from .generaciones import TOPE_LECTURAS, encolar
from .marca import MAX_HOJAS, LecturaIn, MarcaConfirmada, MarcaLeida, Modo

router = APIRouter(prefix="/api/v1/pack/commerce/tienda/marca", tags=["pack · comercio"])

_MAX_DATOS = 1_000_000  # veinte páginas de 5.000 caracteres, también si cada uno va escapado


class TiendaMarcaEstimadoOut(BaseModel):
    creditos_texto: int = Field(description="Lo que cuesta cerca de leer un manual con texto.")
    creditos_hojas: list[int] = Field(
        description="Lo que cuesta cerca de leer uno escaneado con 1, 2… hojas de cuatro páginas. Vacío: ahora no se puede."
    )
    disponibles: int | None = Field(description="Créditos que quedan en el ciclo. Vacío: el plan no tiene tope.")
    restantes_hoy: int = Field(description=f"Cuántos se pueden leer hoy. El tope es {TOPE_LECTURAS} al día.")


class TiendaMarcaLecturaOut(BaseModel):
    id: uuid.UUID
    status: Literal["en_cola", "corriendo", "lista", "fallida"]
    error_code: str | None = Field(description="Los mismos de `…/tienda/generaciones`.")
    created_at: datetime
    creditos: float | None = Field(description="Lo que costó de verdad.")
    modo: Modo
    paginas: list[int] = Field(description="Las que se leyeron.")
    encontrada: MarcaLeida | None
    confirmada: MarcaConfirmada | None
    confirmada_at: datetime | None = Field(description="Cuándo la confirmó el dueño.")


class TiendaMarcaOut(BaseModel):
    estimado: TiendaMarcaEstimadoOut
    ultima: TiendaMarcaLecturaOut | None
    confirmada: TiendaMarcaLecturaOut | None = Field(description="La última que confirmó el dueño: con ella se llena la marca.")
    ya_leida: TiendaMarcaLecturaOut | None = Field(description="La de la `huella` que se consulta: se usa sin leerla ni cobrarla.")


def _out(g: StorefrontGeneration) -> TiendaMarcaLecturaOut:
    return TiendaMarcaLecturaOut(
        id=g.id,
        status=g.status,  # type: ignore[arg-type]
        error_code=g.error_code,
        created_at=g.created_at,
        creditos=float(g.credits) if g.credits is not None else None,
        modo=g.input["modo"],
        paginas=g.input["paginas"],
        encontrada=svc.encontrada(g),
        confirmada=svc.confirmada(g),
        confirmada_at=(g.result or {}).get("confirmada_at"),
    )


_ERRORES_PEDIR: dict[int | str, dict[str, Any]] = {
    200: {"model": TiendaMarcaLecturaOut, "description": "Ese manual ya se leyó o se repitió la clave: no se cobra otra vez."},
    404: _404,
    409: {
        "description": _409["description"]
        + " De la IA: `sin_tienda` · `estimado_cambio` (`error.details.estimado`) · `plan_limit_creditos` · `generacion_en_curso` · "
        "`imagenes_no_disponibles`."
    },
    422: {"description": "`validation_error` · `lectura_invalida`: las páginas no cuadran · `hoja_invalida`: una no es una imagen."},
    429: {"description": "`generaciones_al_tope`: ya se usaron las de hoy."},
}


@router.get("", response_model=TiendaMarcaOut)
async def ver_marca(
    principal: _Lector, huella: Annotated[str | None, Query(pattern=r"^[0-9a-f]{64}$")] = None
) -> TiendaMarcaOut:
    """Costo, saldo, cuántas lecturas quedan hoy y lo que ya se leyó. Con `huella`, si ese archivo ya se leyó."""
    tenant_id = _tenant(principal)
    r = await svc.resumen(tenant_id)
    ya = await svc.por_huella(tenant_id, huella) if huella else None
    return TiendaMarcaOut(
        estimado=TiendaMarcaEstimadoOut.model_validate(r.estimado, from_attributes=True),
        ultima=_out(r.ultima) if r.ultima else None,
        confirmada=_out(r.confirmada) if r.confirmada else None,
        ya_leida=_out(ya) if ya else None,
    )


@router.post("", status_code=202, response_model=TiendaMarcaLecturaOut, responses=_ERRORES_PEDIR)
async def leer_manual(
    principal: _Editor,
    response: Response,
    datos: Annotated[str, Form(max_length=_MAX_DATOS, description="JSON: `{huella, modo, paginas: [{numero, texto}]}`.")],
    clave: Annotated[uuid.UUID, Form(description="Una por intento. Repetirla devuelve la misma lectura.")],
    confirmo_creditos: Annotated[int, Form(ge=0, description="El estimado que se mostró. Si cambió, 409 `estimado_cambio`.")],
    hojas: Annotated[list[UploadFile] | None, File(description="Solo en `imagen`: JPEG de hasta 2 MB, cuatro páginas cada una.")] = None,
) -> TiendaMarcaLecturaOut:
    """Pide leer un manual. No cambia la tienda: la marca se revisa y se confirma."""
    tenant_id = _tenant(principal)
    await _exigir_disponible(tenant_id)
    try:
        # El texto de un PDF puede traer medio carácter: JSON lo admite y UTF-8 no.
        lectura = LecturaIn.model_validate_json(json.dumps(json.loads(datos), ensure_ascii=False).encode("utf-8", "replace"))
    except (ValueError, RecursionError) as exc:
        raise ApiError(422, "lectura_invalida", "Las páginas no llegaron completas. Prueba otra vez con el manual.") from exc
    archivos = hojas or []
    if len(archivos) > MAX_HOJAS:
        raise ApiError(422, "lectura_invalida", "Las páginas no llegaron completas. Prueba otra vez con el manual.")
    contenidos = [await a.read(svc.MAX_BYTES + 1) for a in archivos]
    async with _errores():
        try:
            g, nueva = await svc.pedir(
                tenant_id, lectura, contenidos, clave=clave, confirmo_creditos=confirmo_creditos, autor=principal.admin.id
            )
        except QuotaExceeded as exc:
            raise plan_limit_error(exc) from exc
    if nueva:
        await encolar(tenant_id, g.id)
        g = await svc.ver(tenant_id, g.id) or g
    else:
        response.status_code = 200
    return _out(g)


@router.get("/{lectura_id}", response_model=TiendaMarcaLecturaOut, responses={404: _404})
async def ver_lectura(lectura_id: uuid.UUID, principal: _Lector) -> TiendaMarcaLecturaOut:
    g = await svc.ver(_tenant(principal), lectura_id)
    if g is None:
        raise ApiError.not_found("Esa lectura no existe.")
    return _out(g)


@router.put("/{lectura_id}/confirmada", response_model=TiendaMarcaLecturaOut, responses={404: _404, 409: _409, 422: _422})
async def confirmar_marca(lectura_id: uuid.UUID, payload: MarcaConfirmada, principal: _Editor) -> TiendaMarcaLecturaOut:
    """Guarda la marca como la dejó el dueño. No cambia la tienda."""
    async with _errores():
        return _out(await svc.confirmar(_tenant(principal), lectura_id, payload))
