"""API de contratos de arriendo para el panel (ADR-0077/0079, HU-INMO-23).

Montada en `/api/v1/pack/inmobiliario/contratos`. Lista con filtros, alta en borrador, edición del borrador, ficha con el
espejo de sus cargos, marcar vigente (crea el cobro del canon) y terminar. Permiso: sub-sección `pack_inmobiliario:contratos`
(ADR-0063); lo que cambia algo exige escritura. El negocio sale SIEMPRE del principal (`get_principal`), nunca del cuerpo.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from core.api.deps import Principal, require
from core.api.errors import ApiError
from core.api.pagination import Page, PageParams, build_page, page_params
from core.shared.audit import record_audit
from pack_inmobiliario import ajustes, contratos
from pack_inmobiliario.ajustes import AjusteError, AjusteVista
from pack_inmobiliario.contratos import ContratoError, ContratoVista
from pack_inmobiliario.models import (
    ESTADOS_AJUSTE,
    ESTADOS_COBRO,
    ESTADOS_CONTRATO,
    )

SECCION = "pack_inmobiliario:contratos"
router = APIRouter(prefix="/api/v1/pack/inmobiliario/contratos", tags=["pack · inmobiliario"])

_ESTADOS_HTTP = {
    "contrato_inexistente": 404,
    "inmueble_inexistente": 404,
    "cliente_inexistente": 404,
    "inmueble_con_contrato_vigente": 409,
    "contrato_no_editable": 409,
    "contrato_no_vigenciable": 409,
    "contrato_no_vigente": 409,
    "cobro_no_disponible": 409,
    "ajuste_inexistente": 404,
    "ajuste_no_propuesto": 409,
    "ajuste_no_aprobado": 409,
    "ajuste_no_abierto": 409,
    "ajuste_no_notificado": 409,
    "ajuste_no_vence": 409,
    "ajuste_recalculado": 409,
    "canon_cambio": 409,
    "aviso_tardio": 409,
    "ipc_no_cargado": 409,
    "sin_canal_de_aviso": 409,
}


def _error(exc: ContratoError | AjusteError) -> ApiError:
    return ApiError(_ESTADOS_HTTP.get(exc.codigo, 422), exc.codigo, str(exc))


class ContratoOut(BaseModel):
    id: uuid.UUID
    inmueble_id: uuid.UUID
    arrendatario_customer_id: uuid.UUID
    canon: Decimal
    moneda: str
    dia_pago: int
    fecha_inicio: date
    fecha_fin: date | None
    estado: Literal["borrador", "vigente", "terminado"]
    estado_cobro: Literal["sin_suscripcion", "al_dia", "pendiente", "en_mora"]
    uso: Literal["vivienda", "comercial"]
    regla_incremento: Literal["ipc", "ipc_mas_puntos", "fijo_pct", "ninguno"]
    puntos_adicionales: Decimal
    en_mora_desde: datetime | None
    suscripcion_id: uuid.UUID | None
    referencia: str | None
    vigente_at: datetime | None
    terminado_at: datetime | None
    created_at: datetime


class CargoOut(BaseModel):
    id: uuid.UUID
    charge_id: uuid.UUID
    periodo: str
    monto: Decimal
    moneda: str
    vencimiento: date | None
    estado: Literal["pendiente", "pagado", "vencido"]
    pagado_at: datetime | None


class ContratoDetalle(ContratoOut):
    cargos: list[CargoOut]


class ContratoIn(BaseModel):
    inmueble_id: uuid.UUID
    arrendatario_customer_id: uuid.UUID
    canon: Decimal = Field(gt=0, max_digits=14, decimal_places=2)
    dia_pago: int = Field(ge=1, le=31)
    fecha_inicio: date
    fecha_fin: date | None = None
    moneda: str = Field(default="COP", min_length=3, max_length=3)
    uso: Literal["vivienda", "comercial"] = "vivienda"
    regla_incremento: Literal["ipc", "ipc_mas_puntos", "fijo_pct", "ninguno"] = "ipc"
    puntos_adicionales: Decimal = Field(default=Decimal(0), ge=0, le=100, max_digits=5, decimal_places=2)


class ContratoEdicion(BaseModel):
    arrendatario_customer_id: uuid.UUID | None = None
    canon: Decimal | None = Field(default=None, gt=0, max_digits=14, decimal_places=2)
    dia_pago: int | None = Field(default=None, ge=1, le=31)
    fecha_inicio: date | None = None
    fecha_fin: date | None = None
    moneda: str | None = Field(default=None, min_length=3, max_length=3)
    uso: Literal["vivienda", "comercial"] | None = None
    regla_incremento: Literal["ipc", "ipc_mas_puntos", "fijo_pct", "ninguno"] | None = None
    puntos_adicionales: Decimal | None = Field(default=None, ge=0, le=100, max_digits=5, decimal_places=2)


class AjusteOut(BaseModel):
    id: uuid.UUID
    contrato_id: uuid.UUID
    canon_anterior: Decimal
    canon_nuevo: Decimal
    ipc_aplicado: Decimal | None
    tope_calculado: Decimal | None
    fecha_efectiva: date
    estado: Literal["propuesto", "aprobado", "notificado", "aplicado", "descartado"]
    aprobado_por: uuid.UUID | None
    aprobado_at: datetime | None
    notificado_at: datetime | None
    aplicado_at: datetime | None
    created_at: datetime


def _ajuste_out(v: AjusteVista) -> AjusteOut:
    return AjusteOut(**v.__dict__)  # type: ignore[arg-type]


def _tenant(principal: Principal) -> uuid.UUID:
    if principal.tenant_id is None:
        raise ApiError.forbidden("Selecciona un negocio.")
    return principal.tenant_id


def _out(v: ContratoVista) -> ContratoOut:
    return ContratoOut(**v.__dict__)  # type: ignore[arg-type]


@router.get("", response_model=Page[ContratoOut])
async def listar(
    principal: Annotated[Principal, Depends(require(SECCION))],
    params: Annotated[PageParams, Depends(page_params)],
    estado: str | None = None,
    estado_cobro: str | None = None,
    inmueble_id: uuid.UUID | None = None,
    arrendatario_customer_id: uuid.UUID | None = None,
) -> Page[ContratoOut]:
    _tenant(principal)
    if estado is not None and estado not in ESTADOS_CONTRATO:
        raise ApiError(422, "estado_invalido", f"Estado inválido: {estado}.")
    if estado_cobro is not None and estado_cobro not in ESTADOS_COBRO:
        raise ApiError(422, "estado_cobro_invalido", f"Estado de cobro inválido: {estado_cobro}.")
    filas, total = await contratos.listar(
        estado=estado,
        estado_cobro=estado_cobro,
        inmueble_id=inmueble_id,
        arrendatario_customer_id=arrendatario_customer_id,
        limite=params.page_size,
        desplazamiento=params.offset,
    )
    return build_page([_out(v) for v in filas], total, params)


@router.get("/ajustes", response_model=Page[AjusteOut])
async def listar_ajustes(
    principal: Annotated[Principal, Depends(require(SECCION))],
    params: Annotated[PageParams, Depends(page_params)],
    estado: str | None = None,
    contrato_id: uuid.UUID | None = None,
) -> Page[AjusteOut]:
    """Los incrementos del canon propuestos, aprobados, notificados y aplicados (el tablero de «por aprobar»)."""
    _tenant(principal)
    if estado is not None and estado not in ESTADOS_AJUSTE:
        raise ApiError(422, "estado_invalido", f"Estado inválido: {estado}.")
    filas, total = await ajustes.listar(
        contrato_id=contrato_id, estado=estado, limite=params.page_size, desplazamiento=params.offset
    )
    return build_page([_ajuste_out(v) for v in filas], total, params)


@router.post("/ajustes/{ajuste_id}/aprobar", response_model=AjusteOut)
async def aprobar_ajuste(
    ajuste_id: uuid.UUID, principal: Annotated[Principal, Depends(require(SECCION, write=True))]
) -> AjusteOut:
    """El asesor aprueba el incremento propuesto. El aviso escrito al arrendatario sale en el cron diario."""
    _tenant(principal)
    try:
        v = await ajustes.aprobar(ajuste_id, aprobado_por=principal.admin.id)
    except AjusteError as exc:
        raise _error(exc) from exc
    await record_audit(
        f"admin:{principal.admin.id}",
        "inmobiliario.ajuste_canon_aprobado",
        input_data={"ajuste_id": str(ajuste_id), "contrato_id": str(v.contrato_id)},
    )
    return _ajuste_out(v)


@router.post("/ajustes/{ajuste_id}/descartar", response_model=AjusteOut)
async def descartar_ajuste(
    ajuste_id: uuid.UUID, principal: Annotated[Principal, Depends(require(SECCION, write=True))]
) -> AjusteOut:
    _tenant(principal)
    try:
        v = await ajustes.descartar(ajuste_id)
    except AjusteError as exc:
        raise _error(exc) from exc
    await record_audit(
        f"admin:{principal.admin.id}",
        "inmobiliario.ajuste_canon_descartado",
        input_data={"ajuste_id": str(ajuste_id), "contrato_id": str(v.contrato_id)},
    )
    return _ajuste_out(v)


@router.post("", response_model=ContratoOut, status_code=201)
async def crear(
    cuerpo: ContratoIn, principal: Annotated[Principal, Depends(require(SECCION, write=True))]
) -> ContratoOut:
    _tenant(principal)
    try:
        v = await contratos.crear_borrador(
            inmueble_id=cuerpo.inmueble_id,
            arrendatario_customer_id=cuerpo.arrendatario_customer_id,
            canon=cuerpo.canon,
            dia_pago=cuerpo.dia_pago,
            fecha_inicio=cuerpo.fecha_inicio,
            fecha_fin=cuerpo.fecha_fin,
            moneda=cuerpo.moneda,
            uso=cuerpo.uso,
            regla_incremento=cuerpo.regla_incremento,
            puntos_adicionales=cuerpo.puntos_adicionales,
            creado_por=principal.admin.id,
        )
    except ContratoError as exc:
        raise _error(exc) from exc
    await record_audit(
        f"admin:{principal.admin.id}",
        "inmobiliario.contrato_creado",
        input_data={"contrato_id": str(v.id)},
    )
    return _out(v)


@router.get("/{contrato_id}", response_model=ContratoDetalle)
async def ver(
    contrato_id: uuid.UUID, principal: Annotated[Principal, Depends(require(SECCION))]
) -> ContratoDetalle:
    _tenant(principal)
    try:
        v = await contratos.obtener(contrato_id)
        cargos = await contratos.cargos_de(contrato_id)
    except ContratoError as exc:
        raise _error(exc) from exc
    return ContratoDetalle(
        **_out(v).model_dump(),
        cargos=[
            CargoOut(
                id=c.id,
                charge_id=c.charge_id,
                periodo=c.periodo,
                monto=c.monto,
                moneda=c.moneda,
                vencimiento=c.vencimiento,
                estado=c.estado,  # type: ignore[arg-type]
                pagado_at=c.pagado_at,
            )
            for c in cargos
        ],
    )


@router.put("/{contrato_id}", response_model=ContratoOut)
async def editar(
    contrato_id: uuid.UUID,
    cuerpo: ContratoEdicion,
    principal: Annotated[Principal, Depends(require(SECCION, write=True))],
) -> ContratoOut:
    """Solo un borrador se edita."""
    _tenant(principal)
    try:
        v = await contratos.editar_borrador(contrato_id, cuerpo.model_dump(exclude_unset=True))
    except ContratoError as exc:
        raise _error(exc) from exc
    await record_audit(
        f"admin:{principal.admin.id}",
        "inmobiliario.contrato_editado",
        input_data={"contrato_id": str(contrato_id)},
    )
    return _out(v)


@router.post("/{contrato_id}/vigente", response_model=ContratoOut)
async def marcar_vigente(
    contrato_id: uuid.UUID, principal: Annotated[Principal, Depends(require(SECCION, write=True))]
) -> ContratoOut:
    """Marca el contrato vigente y crea su cobro. Volver a llamarlo sobre uno que quedó sin cobro lo reintenta."""
    _tenant(principal)
    try:
        v = await contratos.marcar_vigente(contrato_id)
    except ContratoError as exc:
        raise _error(exc) from exc
    await record_audit(
        f"admin:{principal.admin.id}",
        "inmobiliario.contrato_vigente",
        input_data={"contrato_id": str(contrato_id)},
    )
    return _out(v)


@router.post("/{contrato_id}/terminar", response_model=ContratoOut)
async def terminar(
    contrato_id: uuid.UUID, principal: Annotated[Principal, Depends(require(SECCION, write=True))]
) -> ContratoOut:
    _tenant(principal)
    try:
        v = await contratos.terminar(contrato_id, actor=f"admin:{principal.admin.id}")
    except ContratoError as exc:
        raise _error(exc) from exc
    await record_audit(
        f"admin:{principal.admin.id}",
        "inmobiliario.contrato_terminado",
        input_data={"contrato_id": str(contrato_id)},
    )
    return _out(v)
