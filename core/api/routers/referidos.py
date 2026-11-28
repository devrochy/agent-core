"""Referidos del owner: su código y sus referidos (HU-REF-10, SPEC-55, ADR-0214 §9).

`/api/v1/referidos`. Sección RBAC `referidos` (grupo «Cuenta», solo owner: el colaborador no la hereda y el owner no
se la puede conceder). El master la usa como el resto de las secciones del negocio activo.

- `GET /mi-codigo`: el código del negocio, el enlace para compartir, el estado del programa y lo que paga hoy
  (informativo). Si el negocio no tiene código lo crea, de forma idempotente. Funciona con el programa apagado.
- `GET /mis-referidos?estado=&cursor=&limit=`: referidos del negocio, del más nuevo al más viejo, con un resumen.
- `POST /mi-codigo/regenerar`: retira el código y crea otro. `Idempotency-Key` obligatoria (400 si falta); con la misma
  clave devuelve el mismo código nuevo. Las atribuciones que ya tenía el prospecto con el código anterior siguen
  valiendo.

Nunca salen `referido_tenant_id`, el motivo interno, huellas ni datos personales del referido.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, Query
from pydantic import BaseModel, Field

from core.api.deps import Principal, require
from core.api.errors import ApiError
from core.referrals import mi_programa as svc
from core.shared.audit import record_audit
from core.shared.tenant import tenant_scope

router = APIRouter(prefix="/referidos", tags=["referidos"])

Estado = Literal["atribuido", "en_espera", "otorgado", "anulado", "rechazado"]


class ReferidosRecompensa(BaseModel):
    plan: str = Field(description="Id del plan que paga el referido (`basic`, `premium`, `empresarial`).")
    plan_nombre: str
    referidor: int = Field(description="Créditos que recibe quien refiere.")
    referido: int = Field(description="Créditos de bienvenida del negocio referido.")


class ReferidosPrograma(BaseModel):
    activo: bool = Field(description="Si el programa está encendido. Apagado, el código existe pero nadie califica.")
    espera_dias: int | None = Field(description="Días entre el primer pago del referido y el abono.")
    recompensas: list[ReferidosRecompensa] = Field(
        description="Lo que paga hoy cada plan: informativo, al calificar se congela lo vigente de ese día."
    )


class ReferidosMiCodigo(BaseModel):
    codigo: str = Field(description="8 caracteres sin `0 O 1 I L`.")
    enlace: str = Field(description="Enlace para compartir: la landing con `?ref=CODIGO`.")
    programa: ReferidosPrograma


class ReferidosReferido(BaseModel):
    id: uuid.UUID
    nombre: str = Field(description="Nombre del negocio referido al momento del alta.")
    estado: Estado
    plan: str | None = Field(description="Plan con el que calificó (`null` hasta que paga).")
    plan_nombre: str | None
    recompensa: int | None = Field(description="Créditos que le tocan a quien refiere (`null` hasta calificar).")
    libera_en: datetime | None = Field(description="Fecha estimada del abono; solo mientras está `en_espera`.")
    otorgado_en: datetime | None
    motivo_publico: str | None = Field(description="Motivo genérico de un `anulado` o `rechazado`.")
    created_at: datetime


class ReferidosResumen(BaseModel):
    creditos_ganados: int = Field(description="Suma de la recompensa de los `otorgado`.")
    creditos_en_espera: int = Field(description="Suma de la recompensa de los `en_espera`.")
    referidos_activos: int = Field(description="Referidos `atribuido`, `en_espera` u `otorgado`.")
    referidos_total: int = Field(description="Todos los referidos del negocio, sea cual sea su estado.")
    por_estado: dict[str, int] = Field(description="Conteo por cada estado (siempre vienen los cinco).")


class ReferidosPagina(BaseModel):
    items: list[ReferidosReferido]
    next_cursor: str | None
    resumen: ReferidosResumen = Field(description="Del negocio completo: no cambia con el filtro ni la página.")


# La cabecera es obligatoria en el contrato; el código la recibe opcional para responder 400 propio (no 422).
_CABECERA_IDEMPOTENCIA = {
    "parameters": [
        {
            "name": "Idempotency-Key",
            "in": "header",
            "required": True,
            "description": "Una por acción del usuario; se repite solo en los reintentos de esa misma acción.",
            "schema": {"type": "string", "minLength": 8, "maxLength": 128, "pattern": "^[A-Za-z0-9_.:-]{8,128}$"},
        }
    ]
}
_ERRORES_REGENERAR: dict[int | str, dict[str, Any]] = {
    400: {"description": "`idempotency_key_requerida` o `idempotency_key_invalida`."},
    403: {"description": "Solo el propietario del negocio."},
    503: {"description": "`idempotencia_no_disponible` o `codigo_no_disponible`: no se cambió nada; reintentar."},
}


def _tenant(principal: Principal) -> uuid.UUID:
    if principal.tenant_id is None:
        raise ApiError.not_found()
    return principal.tenant_id


def _error(exc: svc.ErrorReferidos) -> ApiError:
    return ApiError(exc.status, exc.code, exc.message)


async def _mi_codigo(codigo: str) -> ReferidosMiCodigo:
    return ReferidosMiCodigo(
        codigo=codigo, enlace=svc.enlace(codigo), programa=ReferidosPrograma(**await svc.recompensas_vigentes())
    )


@router.get("/mi-codigo", response_model=ReferidosMiCodigo, responses={403: {"description": "Solo el propietario."}})
async def get_mi_codigo(principal: Annotated[Principal, Depends(require("referidos"))]) -> ReferidosMiCodigo:
    """Mi código de referido y el enlace para compartirlo. Lo crea la primera vez."""
    try:
        codigo = await svc.obtener_o_crear_codigo(_tenant(principal))
    except svc.ErrorReferidos as exc:
        raise _error(exc) from exc
    return await _mi_codigo(codigo)


@router.get(
    "/mis-referidos",
    response_model=ReferidosPagina,
    responses={
        400: {"description": "`cursor_invalido`."},
        403: {"description": "Solo el propietario."},
        422: {"description": "`estado_invalido` o `validation_error`."},
    },
)
async def get_mis_referidos(
    principal: Annotated[Principal, Depends(require("referidos"))],
    estado: Annotated[Estado | None, Query()] = None,
    cursor: Annotated[str | None, Query(max_length=200)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> ReferidosPagina:
    """Mis referidos, del más nuevo al más viejo, con el resumen de créditos."""
    try:
        pagina = await svc.listar_referidos(_tenant(principal), estado=estado, cursor=cursor, limit=limit)
    except svc.ErrorReferidos as exc:
        raise _error(exc) from exc
    return ReferidosPagina.model_validate(pagina)


@router.post(
    "/mi-codigo/regenerar",
    response_model=ReferidosMiCodigo,
    responses=_ERRORES_REGENERAR,
    openapi_extra=_CABECERA_IDEMPOTENCIA,
)
async def post_regenerar(
    principal: Annotated[Principal, Depends(require("referidos", write=True))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key", include_in_schema=False)] = None,
) -> ReferidosMiCodigo:
    """Retira mi código y crea otro. Idempotente por `Idempotency-Key`: la misma clave devuelve el mismo código nuevo."""
    tenant_id = _tenant(principal)
    # Regenerar invalida enlaces ya compartidos: es solo del propietario (ADR-0214 §9), no del master que actúa como él.
    if not any(rol == "owner" for (tid, _n, rol) in principal.tenants if tid == tenant_id):
        raise ApiError.forbidden("Solo el propietario del negocio puede regenerar su código.")
    try:
        codigo, repetido = await svc.regenerar_codigo(tenant_id, idempotency_key)
    except svc.ErrorReferidos as exc:
        raise _error(exc) from exc
    if not repetido:
        async with tenant_scope(tenant_id):
            await record_audit(
                f"admin:{principal.admin.email}", "referidos.codigo_regenerado", output_data={"codigo": codigo}
            )
    return await _mi_codigo(codigo)
