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

from fastapi import APIRouter, Depends, File, Response, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy import text

from core import almacenamiento
from core.admin.permissions import effective_access
from core.agents.sincronizar_pagos import sincronizar_tras_cambio_de_pagos
from core.api.deps import Principal, require, require_owner_or_master
from core.api.errors import ApiError
from core.api.plan_limits import plan_limit_error, plan_limit_responses
from core.billing.enforcement import QuotaExceeded, quota_decision
from core.db.session import get_session
from core.payments import entidades
from core.payments import tipos_servicio as svc
from core.payments.tipos import (
    CLAVE_QR,
    CONTRA_ENTREGA,
    KINDS_CONTADOS,
    PAGO_EN_LINEA,
    TRANSFERENCIA,
    Tipo,
    normalizar_config,
    normalizar_instrucciones,
    normalizar_nombre,
    qr_key_de,
    qr_key_valida,
    tipos_del_agente,
)
from core.security.roles import actua_como_master
from core.shared.tenant import current_tenant_slug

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
    config: dict[str, Any] = Field(description="Por `kind`: transferencia {entity, accountNumber, documentType?, …}; pago en línea {cuenta_id}.")
    tiene_qr: bool = Field(description="Solo transferencia: la cuenta tiene un código QR subido. Se ve con `GET …/{id}/qr`.")


class QrOut(BaseModel):
    url: str = Field(description="URL firmada del QR, para mostrarlo ya (no guardarla).")
    expires_in: int = Field(description="Segundos de vida de la URL.")


class CatalogoEntidadesOut(BaseModel):
    bancos: list[str]
    billeteras: list[str]
    tipos_de_cuenta: list[str]
    tipos_de_documento: list[str]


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
        position=t.position, instructions=t.instructions,
        config={k: v for k, v in t.config.items() if k != CLAVE_QR},  # la key del archivo no sale de la API
        tiene_qr=qr_key_de(t) is not None,
    )


def _solo_dueno_si_mueve_dinero(kind: str, principal: Principal) -> None:
    """Las cuentas de cobro las cambia el propietario (o el master): contra entrega no maneja ninguna."""
    if kind != CONTRA_ENTREGA:
        require_owner_or_master(principal)


async def _sincronizar_agentes(principal: Principal, agent_id: uuid.UUID | None = None) -> None:
    """Tras cambiar los pagos, pone al día a los agentes. Publicar pide también `connections` con escritura (como el
    editor): sin ese permiso solo se corrige el borrador."""
    tid = _negocio(principal)
    puede = actua_como_master(principal.admin) or await effective_access(principal.admin, "connections", tid) == "write"
    await sincronizar_tras_cambio_de_pagos(tid, agent_id, admin_id=principal.admin.id, puede_publicar=puede)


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
@router.get(
    "/pack/payments/types/catalogo",
    response_model=CatalogoEntidadesOut,
    summary="Sugerencias para registrar una cuenta: bancos, billeteras, tipos de cuenta y de documento",
)
async def catalogo_de_entidades(_: Annotated[Principal, Depends(require("settings"))]) -> CatalogoEntidadesOut:
    return CatalogoEntidadesOut(**entidades.catalogo())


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
    await _sincronizar_agentes(principal)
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
    await _sincronizar_agentes(principal)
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
    await _sincronizar_agentes(principal)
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
        qr = await svc.borrar(tipo_id)
    except LookupError as exc:
        raise _no_existe(exc) from exc
    except ValueError as exc:
        raise _regla(exc) from exc
    await _borrar_archivo_qr(qr)  # tras la baja lógica: un archivo huérfano es menos malo que una key colgando
    await _sincronizar_agentes(principal)
    return Response(status_code=204)


# ------------------------------------------------------------------ QR de la cuenta (SPEC-59)
async def _carpeta_qr() -> tuple[str, str]:
    """`(slug, carpeta)` del negocio de la sesión: el archivo solo se lee y se borra dentro de SU carpeta."""
    slug = await current_tenant_slug()
    if not slug:
        raise ApiError.bad_request("Selecciona un negocio.", code="no_tenant")
    return slug, almacenamiento.carpeta_de("qr_pago", slug)


async def _borrar_archivo_qr(key: str | None) -> None:
    if not key:
        return
    slug, carpeta = await _carpeta_qr()
    if qr_key_valida(key, slug):
        almacenamiento.borrar(key, dentro_de=carpeta)


async def _transferencia_del_negocio(tipo_id: uuid.UUID) -> Tipo:
    actual = next((t for t in await svc.listar() if t.id == tipo_id), None)  # `listar` es del negocio de la sesión (RLS)
    if actual is None:
        raise _no_existe(LookupError())
    if actual.kind != TRANSFERENCIA:
        raise _regla(ValueError("Solo una cuenta de transferencia lleva código QR."))
    return actual


@router.put(
    "/pack/payments/types/{tipo_id}/qr",
    response_model=TipoDePagoOut,
    summary="Subir o reemplazar el código QR de una cuenta de transferencia (PNG, JPEG o WEBP, hasta 2 MB)",
    responses={404: {"description": "El tipo no existe en este negocio."}, 400: {"description": "Imagen no válida."}},
)
async def subir_qr(
    tipo_id: uuid.UUID,
    file: Annotated[UploadFile, File()],
    principal: Annotated[Principal, Depends(require("settings", write=True))],
) -> TipoDePagoOut:
    _negocio(principal)
    require_owner_or_master(principal)  # el QR dice a dónde paga el cliente
    await _transferencia_del_negocio(tipo_id)
    slug, _ = await _carpeta_qr()
    maximo = almacenamiento.PERFILES["qr_pago"].max_bytes
    contenido = await file.read(maximo + 1)
    try:
        ref = almacenamiento.guardar(
            "qr_pago", contenido, mimetype=file.content_type, tenant_slug=slug, nombre_base=str(tipo_id)
        )
    except almacenamiento.StorageInvalido as exc:
        raise ApiError.bad_request(str(exc), exc.codigo) from exc
    try:
        anterior = await svc.fijar_qr(tipo_id, ref.key, slug=slug)
    except LookupError as exc:
        almacenamiento.borrar(ref.key, dentro_de=almacenamiento.carpeta_de("qr_pago", slug))
        raise _no_existe(exc) from exc
    except ValueError as exc:
        almacenamiento.borrar(ref.key, dentro_de=almacenamiento.carpeta_de("qr_pago", slug))
        raise _regla(exc) from exc
    except Exception:
        almacenamiento.borrar(ref.key, dentro_de=almacenamiento.carpeta_de("qr_pago", slug))
        raise
    if anterior and anterior != ref.key:  # otra extensión es otro archivo; con la misma ya se pisó
        await _borrar_archivo_qr(anterior)
    return _out(next(t for t in await svc.listar() if t.id == tipo_id))


@router.delete(
    "/pack/payments/types/{tipo_id}/qr",
    status_code=204,
    summary="Quitar el código QR de una cuenta de transferencia (borra el archivo)",
    responses={404: {"description": "El tipo no existe en este negocio."}},
)
async def quitar_qr(
    tipo_id: uuid.UUID, principal: Annotated[Principal, Depends(require("settings", write=True))]
) -> Response:
    _negocio(principal)
    require_owner_or_master(principal)
    await _transferencia_del_negocio(tipo_id)
    slug, _ = await _carpeta_qr()
    try:
        anterior = await svc.fijar_qr(tipo_id, None, slug=slug)
    except LookupError as exc:
        raise _no_existe(exc) from exc
    await _borrar_archivo_qr(anterior)
    return Response(status_code=204)


@router.get(
    "/pack/payments/types/{tipo_id}/qr",
    response_model=QrOut,
    summary="URL firmada de corta vida para mostrar el QR de la cuenta",
    responses={404: {"description": "El tipo no existe en este negocio o no tiene QR."}},
)
async def ver_qr(tipo_id: uuid.UUID, principal: Annotated[Principal, Depends(require("settings"))]) -> QrOut:
    _negocio(principal)
    actual = await _transferencia_del_negocio(tipo_id)
    key = qr_key_de(actual)
    slug, carpeta = await _carpeta_qr()
    if key is None or not qr_key_valida(key, slug) or almacenamiento.abrir(key, dentro_de=carpeta) is None:
        raise ApiError.not_found("Esta cuenta no tiene código QR.")
    return QrOut(url=almacenamiento.url(key, almacenamiento.URL_TTL_UI), expires_in=almacenamiento.URL_TTL_UI)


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
    await _sincronizar_agentes(principal, agent_id)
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
    await _sincronizar_agentes(principal, agent_id)
    return Response(status_code=204)

