"""API de tipos de pago del negocio (ADR-0220, SPEC-59, HU-PAG-02).

- `/pack/payments/types`: lo que el negocio ofrece para cobrar (contra entrega, transferencia por cuenta bancaria,
  pago en línea por cuenta de pasarela). Leer pide la sección `settings`; escribir, `settings` de escritura.
  Crear, editar, predeterminar o borrar una transferencia o un pago en línea decide a dónde va el dinero de los
  clientes: además exige ser propietario del negocio o admin de plataforma (403 si no). Apagar o encender un tipo, y la
  selección por agente, bastan con `settings` de escritura.
- `/pack/commerce/agents/{id}/payment-types`: cuáles de esos tipos ofrece UN agente. Sin selección guardada usa el
  valor por defecto (todo lo activo que no es en línea y el pago en línea predeterminado).

Las reglas viven en `core.payments.tipos` (puras) y `core.payments.tipos_servicio` (con base de datos); aquí solo HTTP.
Errores: 422 si lo enviado no es válido para su `kind`; 409 si choca con una regla del negocio (no quedar sin un tipo
activo, contra entrega no se borra, cuenta repetida) o con el tope del plan (`plan_limit_tipos_de_pago`); 404 si el
tipo o el agente no existe en ESTE negocio.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel, Field
from sqlalchemy import text

from core.api.deps import Principal, require, require_owner_or_master
from core.api.errors import ApiError
from core.api.plan_limits import plan_limit_error, plan_limit_responses
from core.billing.enforcement import QuotaExceeded, quota_decision
from core.db.session import get_session
from core.payments import tipos_servicio as svc
from core.payments.tipos import (
    CONTRA_ENTREGA,
    KINDS_CONTADOS,
    PAGO_EN_LINEA,
    TRANSFERENCIA,
    Tipo,
    normalizar_config,
    normalizar_instrucciones,
    normalizar_nombre,
    tipos_del_agente,
)

router = APIRouter(tags=["tipos de pago"])

Kind = Literal["contra_entrega", "transferencia", "pago_en_linea"]
_CATALOGO = (
    (CONTRA_ENTREGA, "Contra entrega", False, False),
    (TRANSFERENCIA, "Pago con transferencia", True, True),
    (PAGO_EN_LINEA, "Pago en línea", True, True),
)


# ------------------------------------------------------------------ esquemas
class TipoDePagoOut(BaseModel):
    id: uuid.UUID
    kind: Kind
    nombre: str
    enabled: bool = Field(description="Apagado: el agente no lo ofrece, pero sigue contando para el tope del plan.")
    is_default: bool = Field(description="Solo un pago en línea: con el que cobra un agente sin selección y un cobro sin agente.")
    position: int
    instructions: str
    config: dict[str, Any] = Field(description="Por `kind`: transferencia {entity, accountNumber, …}; pago en línea {cuenta_id}.")


class KindOut(BaseModel):
    kind: Kind
    nombre: str
    cuenta_para_el_tope: bool = Field(description="Si cada tipo de este `kind` consume cupo de `tipos_de_pago`.")
    requiere_config: bool


class UsoOut(BaseModel):
    usados: int
    limite: int | None = Field(description="`null` = sin tope. Contra entrega no cuenta.")


class TiposDePagoOut(BaseModel):
    items: list[TipoDePagoOut]
    kinds: list[KindOut]
    uso: UsoOut


class TipoDePagoIn(BaseModel):
    kind: Kind
    nombre: str = Field(max_length=200)
    config: dict[str, Any] = Field(default_factory=dict, max_length=20)
    instructions: str = Field(default="", max_length=2000)
    enabled: bool = True


class TipoDePagoPatch(BaseModel):
    nombre: str | None = Field(default=None, max_length=200)
    enabled: bool | None = None
    instructions: str | None = Field(default=None, max_length=2000)
    config: dict[str, Any] | None = Field(default=None, max_length=20)


class SeleccionIn(BaseModel):
    type_ids: list[uuid.UUID] = Field(
        max_length=50,
        description="Los tipos del negocio que ofrece el agente (a lo sumo un pago en línea). Para volver al valor por defecto, `DELETE`."
    )


class SeleccionOut(BaseModel):
    personalizada: bool = Field(description="`false`: el agente usa el valor por defecto (nadie eligió).")
    items: list[TipoDePagoOut]


# ------------------------------------------------------------------ helpers
def _out(t: Tipo) -> TipoDePagoOut:
    return TipoDePagoOut(
        id=t.id, kind=t.kind, nombre=t.nombre, enabled=t.enabled, is_default=t.is_default,  # type: ignore[arg-type]
        position=t.position, instructions=t.instructions, config=t.config,
    )


def _solo_dueno_si_mueve_dinero(kind: str, principal: Principal) -> None:
    """Las cuentas de cobro las cambia el propietario (o el master): contra entrega no maneja ninguna."""
    if kind != CONTRA_ENTREGA:
        require_owner_or_master(principal)


def _negocio(principal: Principal) -> uuid.UUID:
    if principal.tenant_id is None:
        raise ApiError.bad_request("Selecciona un negocio.", code="no_tenant")
    return principal.tenant_id


def _invalido(exc: ValueError) -> ApiError:
    return ApiError(422, "validation_error", str(exc))


def _regla(exc: ValueError) -> ApiError:
    return ApiError(409, "payment_type_rule", str(exc))


def _no_existe(_: LookupError) -> ApiError:
    return ApiError.not_found("Tipo de pago no encontrado.")


async def _catalogo(tenant_id: uuid.UUID, items: list[Tipo]) -> TiposDePagoOut:
    decision = await quota_decision(tenant_id, svc.METRICA)
    usados = sum(1 for t in items if t.kind in KINDS_CONTADOS)
    return TiposDePagoOut(
        items=[_out(t) for t in items],
        kinds=[KindOut(kind=k, nombre=n, cuenta_para_el_tope=c, requiere_config=r) for k, n, c, r in _CATALOGO],  # type: ignore[arg-type]
        uso=UsoOut(usados=usados, limite=decision.limit),
    )


# ------------------------------------------------------------------ tipos del negocio
@router.get("/pack/payments/types", response_model=TiposDePagoOut, summary="Tipos de pago del negocio, catálogo y uso del plan")
async def listar_tipos(principal: Annotated[Principal, Depends(require("settings"))]) -> TiposDePagoOut:
    return await _catalogo(_negocio(principal), await svc.listar())


@router.post(
    "/pack/payments/types",
    status_code=201,
    response_model=TipoDePagoOut,
    summary="Registrar un tipo de pago",
    responses=plan_limit_responses("tipos_de_pago"),
)
async def crear_tipo(
    body: TipoDePagoIn, principal: Annotated[Principal, Depends(require("settings", write=True))]
) -> TipoDePagoOut:
    _negocio(principal)
    _solo_dueno_si_mueve_dinero(body.kind, principal)
    try:
        normalizar_nombre(body.nombre)
        normalizar_instrucciones(body.instructions)
        if body.kind != CONTRA_ENTREGA:
            normalizar_config(body.kind, body.config)
    except ValueError as exc:
        raise _invalido(exc) from exc
    try:
        creado = await svc.crear(body.kind, body.nombre, body.config, instructions=body.instructions, enabled=body.enabled)
    except QuotaExceeded as exc:
        raise plan_limit_error(exc) from exc
    except ValueError as exc:
        raise _regla(exc) from exc
    return _out(creado)


@router.patch(
    "/pack/payments/types/{tipo_id}",
    response_model=TipoDePagoOut,
    summary="Editar, apagar o encender un tipo de pago",
    responses={404: {"description": "El tipo no existe en este negocio."}},
)
async def editar_tipo(
    tipo_id: uuid.UUID, body: TipoDePagoPatch, principal: Annotated[Principal, Depends(require("settings", write=True))]
) -> TipoDePagoOut:
    _negocio(principal)
    actual = next((t for t in await svc.listar() if t.id == tipo_id), None)
    if actual is None:
        raise _no_existe(LookupError())
    if body.model_fields_set - {"enabled"}:  # apagar o encender no mueve dinero; el resto del contenido sí
        _solo_dueno_si_mueve_dinero(actual.kind, principal)
    try:
        if body.nombre is not None:
            normalizar_nombre(body.nombre)
        if body.instructions is not None:
            normalizar_instrucciones(body.instructions)
        if body.config is not None:
            normalizar_config(actual.kind, body.config)
    except ValueError as exc:
        raise _invalido(exc) from exc
    try:
        editado = await svc.actualizar(
            tipo_id, nombre=body.nombre, enabled=body.enabled, instructions=body.instructions, config=body.config
        )
    except LookupError as exc:
        raise _no_existe(exc) from exc
    except ValueError as exc:
        raise _regla(exc) from exc
    return _out(editado)


@router.post(
    "/pack/payments/types/{tipo_id}/default",
    response_model=TipoDePagoOut,
    summary="Marcar un pago en línea como el predeterminado",
    responses={404: {"description": "El tipo no existe en este negocio."}},
)
async def predeterminar_tipo(
    tipo_id: uuid.UUID, principal: Annotated[Principal, Depends(require("settings", write=True))]
) -> TipoDePagoOut:
    _negocio(principal)
    require_owner_or_master(principal)  # solo un pago en línea puede ser el predeterminado
    try:
        await svc.predeterminar(tipo_id)
    except LookupError as exc:
        raise _no_existe(exc) from exc
    except ValueError as exc:
        raise _regla(exc) from exc
    return _out(next(t for t in await svc.listar() if t.id == tipo_id))


@router.delete(
    "/pack/payments/types/{tipo_id}",
    status_code=204,
    summary="Borrar un tipo de pago (baja lógica; libera cupo del plan)",
    responses={404: {"description": "El tipo no existe en este negocio."}},
)
async def borrar_tipo(
    tipo_id: uuid.UUID, principal: Annotated[Principal, Depends(require("settings", write=True))]
) -> Response:
    _negocio(principal)
    actual = next((t for t in await svc.listar() if t.id == tipo_id), None)
    if actual is None:
        raise _no_existe(LookupError())
    _solo_dueno_si_mueve_dinero(actual.kind, principal)
    try:
        await svc.borrar(tipo_id)
    except LookupError as exc:
        raise _no_existe(exc) from exc
    except ValueError as exc:
        raise _regla(exc) from exc
    return Response(status_code=204)


# ------------------------------------------------------------------ selección del agente
async def _agente_existe(agent_id: uuid.UUID, tenant_id: uuid.UUID) -> None:
    """Además de la RLS, el filtro explícito por negocio y que el agente no esté dado de baja."""
    async with get_session() as session:
        fila = (
            await session.execute(
                text("select 1 from agents where id = :a and tenant_id = :t and deleted_at is null"),
                {"a": agent_id, "t": tenant_id},
            )
        ).first()
    if fila is None:
        raise ApiError.not_found("Agente no encontrado.")


async def _seleccion_out(agent_id: uuid.UUID) -> SeleccionOut:
    seleccion = await svc.seleccion_de(agent_id)
    ofrecidos = tipos_del_agente(await svc.listar(), seleccion)
    return SeleccionOut(personalizada=seleccion is not None, items=[_out(t) for t in ofrecidos])


@router.get(
    "/pack/commerce/agents/{agent_id}/payment-types",
    response_model=SeleccionOut,
    summary="Tipos de pago que ofrece el agente",
    responses={404: {"description": "El agente no existe en este negocio."}},
)
async def ver_seleccion(agent_id: uuid.UUID, principal: Annotated[Principal, Depends(require("settings"))]) -> SeleccionOut:
    await _agente_existe(agent_id, _negocio(principal))
    return await _seleccion_out(agent_id)


@router.put(
    "/pack/commerce/agents/{agent_id}/payment-types",
    response_model=SeleccionOut,
    summary="Elegir los tipos de pago que ofrece el agente",
    responses={404: {"description": "El agente no existe en este negocio."}},
)
async def guardar_seleccion(
    agent_id: uuid.UUID, body: SeleccionIn, principal: Annotated[Principal, Depends(require("settings", write=True))]
) -> SeleccionOut:
    await _agente_existe(agent_id, _negocio(principal))
    try:
        await svc.guardar_seleccion(agent_id, body.type_ids)
    except ValueError as exc:
        raise _invalido(exc) from exc
    return await _seleccion_out(agent_id)


@router.delete(
    "/pack/commerce/agents/{agent_id}/payment-types",
    status_code=204,
    summary="Volver al valor por defecto (el agente deja de tener selección propia)",
    responses={404: {"description": "El agente no existe en este negocio."}},
)
async def quitar_seleccion(
    agent_id: uuid.UUID, principal: Annotated[Principal, Depends(require("settings", write=True))]
) -> Response:
    await _agente_existe(agent_id, _negocio(principal))
    await svc.quitar_seleccion(agent_id)
    return Response(status_code=204)

