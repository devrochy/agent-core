"""Plataforma (master): programa de referidos (HU-REF-04, SPEC-55, ADR-0214 §4 y §7).

`/api/v1/admin/platform/referidos/programa`. Solo el admin `master`:

- `GET`: la configuración vigente (apagada y con los valores de D-83 si nunca se tocó);
- `PUT`: cambia parámetros. Solo los campos que vienen; el conjunto se valida completo y, si algo falla, no cambia nada;
- `POST …/encender` y `…/apagar`: el interruptor, con motivo. Encender exige que `credit_grants` admita `bonificacion`.

El programa vive en el vendedor: `?vendedor_id=` (de la allowlist `PROVISIONING_SELLER_TENANTS`) o, sin él, el primero
de la lista. Cada cambio sube `version` y queda en la auditoría del vendedor. Nada de esto devuelve datos personales.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict, Field

from core.admin.roles import es_master
from core.api.deps import Principal, get_principal
from core.api.errors import ApiError
from core.provisioning.vendedores import primer_vendedor, vendedores_configurados
from core.referrals import programa

router = APIRouter(prefix="/admin/platform/referidos/programa", tags=["admin · plataforma"])


def _require_master(principal: Principal) -> None:
    # Solo `master`: el tester del centro de pruebas (SPEC-30) no cambia lo que regala la plataforma.
    if not es_master(principal.admin):
        raise ApiError.forbidden("Solo el admin de plataforma puede gestionar el programa de referidos.")


def _actor(principal: Principal) -> str:
    return f"admin:{principal.admin.email}"


def _vendedor(vendedor_id: uuid.UUID | None) -> uuid.UUID:
    """El vendedor pedido, si está en la allowlist; sin pedirlo, el primero. Cualquier otro: 404 sin distinguir."""
    elegido = vendedor_id or primer_vendedor()
    if elegido is None or elegido not in vendedores_configurados():
        raise ApiError.not_found("No hay un negocio vendedor configurado para el programa de referidos.")
    return elegido


# ------------------------------------------------------------------ modelos
class ReferidosRecompensaOut(BaseModel):
    referidor: int
    referido: int


class ReferidosProgramaOut(BaseModel):
    vendedor_id: uuid.UUID
    activo: bool
    version: int
    espera_dias: int
    vigencia_atribucion_dias: int
    vigencia_pago_dias: int
    espera_sin_ciclo_max_dias: int
    proveedores_que_califican: list[str]
    referidor_plan_minimo: str
    tope_otorgados_mes_referidor: int
    tope_creditos_mes_referidor: int
    tope_creditos_mes_programa: int
    recompensas: dict[str, ReferidosRecompensaOut]
    techo_recompensa: int = Field(description="Techo duro por abono (`REFERIDOS_MAX_RECOMPENSA`).")
    actualizado_por: str | None = None
    actualizado_en: str | None = None
    motivo: str | None = None


class ReferidosRecompensaIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    referidor: int | None = None
    referido: int | None = None


class ReferidosProgramaIn(BaseModel):
    """Parches parciales: lo que no viene no cambia. `activo` no está: el interruptor es `encender` y `apagar`."""

    model_config = ConfigDict(extra="forbid")

    espera_dias: int | None = None
    vigencia_atribucion_dias: int | None = None
    vigencia_pago_dias: int | None = None
    espera_sin_ciclo_max_dias: int | None = None
    proveedores_que_califican: list[str] | None = None
    referidor_plan_minimo: str | None = None
    tope_otorgados_mes_referidor: int | None = None
    tope_creditos_mes_referidor: int | None = None
    tope_creditos_mes_programa: int | None = None
    recompensas: dict[str, ReferidosRecompensaIn] | None = None
    motivo: str | None = Field(default=None, max_length=300)


class ReferidosInterruptorIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    motivo: str = Field(min_length=1, max_length=300)


def _salida(vendedor: uuid.UUID, config: dict[str, Any]) -> ReferidosProgramaOut:
    return ReferidosProgramaOut(
        vendedor_id=vendedor,
        techo_recompensa=programa.techo_recompensa(),
        **{k: config[k] for k in ReferidosProgramaOut.model_fields if k not in {"vendedor_id", "techo_recompensa"}},
    )


def _error(exc: programa.ProgramaInvalido) -> ApiError:
    return ApiError.bad_request(str(exc), exc.codigo, fields=exc.campos or None)


# ------------------------------------------------------------------ rutas
@router.get("", response_model=ReferidosProgramaOut)
async def ver_programa(
    principal: Annotated[Principal, Depends(get_principal)],
    vendedor_id: Annotated[uuid.UUID | None, Query()] = None,
) -> ReferidosProgramaOut:
    """La configuración vigente. Sin nada guardado: apagado y con los valores por defecto de D-83."""
    _require_master(principal)
    vendedor = _vendedor(vendedor_id)
    try:
        return _salida(vendedor, await programa.leer(vendedor))
    except LookupError as exc:
        raise ApiError.not_found(str(exc)) from exc


@router.put("", response_model=ReferidosProgramaOut)
async def cambiar_programa(
    payload: ReferidosProgramaIn,
    principal: Annotated[Principal, Depends(get_principal)],
    vendedor_id: Annotated[uuid.UUID | None, Query()] = None,
) -> ReferidosProgramaOut:
    """Cambia parámetros; sube `version` y audita. Un monto sobre el techo duro es 400 `recompensa_sobre_techo`."""
    _require_master(principal)
    vendedor = _vendedor(vendedor_id)
    cambios = payload.model_dump(exclude_none=True, exclude={"motivo"})
    recompensas = {plan: montos for plan, montos in (cambios.get("recompensas") or {}).items() if montos}
    if recompensas:
        cambios["recompensas"] = recompensas
    else:
        cambios.pop("recompensas", None)
    if not cambios:
        raise ApiError.bad_request("No hay nada que cambiar.", "sin_cambios")
    try:
        config = await programa.actualizar(vendedor, cambios, por=_actor(principal), motivo=payload.motivo)
    except programa.ProgramaInvalido as exc:
        raise _error(exc) from exc
    except LookupError as exc:
        raise ApiError.not_found(str(exc)) from exc
    return _salida(vendedor, config)


async def _fijar(
    payload: ReferidosInterruptorIn, principal: Principal, vendedor_id: uuid.UUID | None, *, encender: bool
) -> ReferidosProgramaOut:
    _require_master(principal)
    vendedor = _vendedor(vendedor_id)
    if not payload.motivo.strip():
        raise ApiError.bad_request("Indica el motivo.", fields={"motivo": "Obligatorio."})
    try:
        config = await programa.fijar_activo(vendedor, encender=encender, motivo=payload.motivo, por=_actor(principal))
    except programa.NoSePuedeEncender as exc:
        raise ApiError(409, "no_se_puede_encender", str(exc)) from exc
    except LookupError as exc:
        raise ApiError.not_found(str(exc)) from exc
    return _salida(vendedor, config)


@router.post("/encender", response_model=ReferidosProgramaOut)
async def encender_programa(
    payload: ReferidosInterruptorIn,
    principal: Annotated[Principal, Depends(get_principal)],
    vendedor_id: Annotated[uuid.UUID | None, Query()] = None,
) -> ReferidosProgramaOut:
    """Enciende el programa. 409 si `credit_grants` no admite `bonificacion`."""
    return await _fijar(payload, principal, vendedor_id, encender=True)


@router.post("/apagar", response_model=ReferidosProgramaOut)
async def apagar_programa(
    payload: ReferidosInterruptorIn,
    principal: Annotated[Principal, Depends(get_principal)],
    vendedor_id: Annotated[uuid.UUID | None, Query()] = None,
) -> ReferidosProgramaOut:
    """Apaga el programa: congela todo sin perder estado (nadie nace ni califica y el cron no libera)."""
    return await _fijar(payload, principal, vendedor_id, encender=False)
