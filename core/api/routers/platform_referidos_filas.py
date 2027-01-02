"""Plataforma (master): bandeja de referidos y anulación (HU-REF-09, SPEC-55, ADR-0214 §9 y §10).

`/api/v1/admin/platform/referidos`. Solo el admin `master` (no el tester: anular decide sobre regalos con costo real):

- `GET`: la bandeja entre negocios, del más reciente al más antiguo, paginada por `(created_at, id)`. Los ids salen de
  `referral_bandeja` (función `SECURITY DEFINER`: solo ids) y el contenido se lee fila por fila bajo el `tenant_scope`
  de su dueño (el referidor), como la bandeja de feedback.
- `POST /{id}/anular`: `atribuido | en_espera → anulado` con motivo. Idempotente por estado: anular lo ya anulado
  responde 200 sin escribir; un `otorgado` es 409 `ya_otorgado` (el abono no se deshace: no hay abonos negativos).

El motivo del master va a la auditoría, nunca al texto público de la fila (ADR-0214 §8). Nada de esto devuelve correos,
teléfonos ni documentos: el nombre del negocio referido es el de su alta.
"""

from __future__ import annotations

import base64
import uuid
from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import select, text

from core.api.deps import Principal, get_principal
from core.api.errors import ApiError
from core.db.models import Referral, Tenant
from core.db.session import get_session
from core.referrals.anulacion import ANULA_POR_MASTER, anular_en_sesion
from core.referrals.consumidores import MARCA_REVERSA_TRAS_OTORGAR
from core.security.roles import es_master
from core.shared.tenant import tenant_scope

router = APIRouter(prefix="/admin/platform/referidos", tags=["admin · plataforma"])

Estado = Literal["atribuido", "en_espera", "otorgado", "anulado", "rechazado"]
LIMITE_POR_DEFECTO = 25
LIMITE_MAXIMO = 50  # se piden limit+1 filas y `referral_bandeja` recorta a 100


def _require_master(principal: Principal) -> None:
    if not es_master(principal.admin):
        raise ApiError.forbidden("Solo el admin de plataforma puede gestionar los referidos.")


# ------------------------------------------------------------------ modelos
class ReferidoFila(BaseModel):
    id: uuid.UUID
    referidor_id: uuid.UUID
    referidor_nombre: str
    referido_nombre: str
    estado: Estado
    via: str
    plan_id: str | None = None
    recompensa_referidor: int | None = None
    recompensa_referido: int | None = None
    created_at: datetime
    calificado_en: datetime | None = None
    libera_en: datetime | None = None
    otorgado_en: datetime | None = None
    anulado_en: datetime | None = None
    motivo_codigo: str | None = Field(
        default=None,
        description="Interno, solo master: `pago_revertido`, `anulado_por_master`, `referido_suspendido`, "
        "`referido_eliminado`, `pago_no_vigente`, `referidor_sin_ciclo`, `sin_pago_en_vigencia` o una regla del antiabuso.",
    )
    regalo_referido_estado: str | None = Field(default=None, description="`pendiente`, `entregado` u `omitido`.")
    pago_revertido: bool = Field(
        default=False,
        description="El pago que calificó al referido se revirtió y el regalo ya se otorgó: el abono no se deshace "
        "(no hay abonos negativos) y se resuelve a mano. Hoy no hay acción que lo limpie.",
    )
    puede_anular: bool = Field(default=False, description="`atribuido` o `en_espera`.")


class ReferidosBandeja(BaseModel):
    items: list[ReferidoFila]
    next_cursor: str | None = None


class ReferidoAnularIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    motivo: Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=300)]


# ------------------------------------------------------------------ utilidades
def _cursor(created_at: datetime, referral_id: uuid.UUID) -> str:
    return base64.urlsafe_b64encode(f"{created_at.isoformat()}|{referral_id}".encode()).decode()


def _parse_cursor(raw: str) -> tuple[datetime, uuid.UUID]:
    try:
        ts, _, rid = base64.urlsafe_b64decode(raw.encode()).decode().partition("|")
        return datetime.fromisoformat(ts), uuid.UUID(rid)
    except ValueError as exc:
        raise ApiError(400, "cursor_invalido", "El cursor de paginación no es válido.") from exc


async def _nombres(ids: set[uuid.UUID]) -> dict[uuid.UUID, str]:
    if not ids:
        return {}
    async with get_session() as session:
        filas = (
            await session.execute(select(Tenant.id, Tenant.name).where(Tenant.id.in_(ids)))
        ).all()
    return {f.id: f.name for f in filas}


def _fila(fila: Referral, nombres: dict[uuid.UUID, str]) -> ReferidoFila:
    return ReferidoFila(
        id=fila.id,
        referidor_id=fila.tenant_id,
        referidor_nombre=nombres.get(fila.tenant_id, ""),
        referido_nombre=fila.referido_nombre,
        estado=fila.estado,  # type: ignore[arg-type]  # CHECK de la tabla: solo los cinco estados
        via=fila.via,
        plan_id=fila.plan_id,
        recompensa_referidor=fila.recompensa_referidor,
        recompensa_referido=fila.recompensa_referido,
        created_at=fila.created_at,
        calificado_en=fila.calificado_en,
        libera_en=fila.libera_en,
        otorgado_en=fila.otorgado_en,
        anulado_en=fila.anulado_en,
        motivo_codigo=fila.motivo_codigo,
        regalo_referido_estado=fila.regalo_referido_estado,
        # Un `otorgado` cuyo pago se revirtió: el abono no se deshace y alguien tiene que resolverlo a mano.
        pago_revertido=fila.estado == "otorgado" and fila.ultimo_motivo_espera == MARCA_REVERSA_TRAS_OTORGAR,
        puede_anular=fila.estado in ("atribuido", "en_espera"),
    )


# ------------------------------------------------------------------ rutas
@router.get(
    "", response_model=ReferidosBandeja, responses={400: {"description": "`cursor_invalido`"}}
)
async def bandeja(
    principal: Annotated[Principal, Depends(get_principal)],
    estado: Annotated[Estado | None, Query()] = None,
    tenant_id: Annotated[
        uuid.UUID | None, Query(description="Solo los referidos de este referidor.")
    ] = None,
    cursor: Annotated[str | None, Query(max_length=200)] = None,
    limit: Annotated[int, Query(ge=1, le=LIMITE_MAXIMO)] = LIMITE_POR_DEFECTO,
) -> ReferidosBandeja:
    """Los referidos de todos los negocios, del más reciente al más antiguo, paginados por `(created_at, id)`."""
    _require_master(principal)
    antes = _parse_cursor(cursor) if cursor else (None, None)
    async with tenant_scope(None):
        async with get_session() as session:
            ids = (
                await session.execute(
                    text(
                        "SELECT id, tenant_id, created_at FROM referral_bandeja(:e, :t, :cts, :cid, :lim)"
                    ),
                    {
                        "e": estado,
                        "t": tenant_id,
                        "cts": antes[0],
                        "cid": antes[1],
                        "lim": limit + 1,
                    },
                )
            ).all()
    hay_mas = len(ids) > limit
    ids = ids[:limit]

    # Contenido bajo la RLS de cada referidor: una consulta por referidor de la página, no por fila.
    por_referidor: dict[uuid.UUID, list[uuid.UUID]] = {}
    for fila in ids:
        por_referidor.setdefault(fila.tenant_id, []).append(fila.id)
    contenido: dict[uuid.UUID, Referral] = {}
    for referidor, referral_ids in por_referidor.items():
        async with tenant_scope(referidor):
            async with get_session() as session:
                filas = (
                    (
                        await session.execute(
                            select(Referral).where(
                                Referral.tenant_id == referidor, Referral.id.in_(referral_ids)
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
        contenido.update({f.id: f for f in filas})

    nombres = await _nombres(set(por_referidor))
    return ReferidosBandeja(
        items=[_fila(contenido[f.id], nombres) for f in ids if f.id in contenido],
        next_cursor=_cursor(ids[-1].created_at, ids[-1].id) if hay_mas and ids else None,
    )


@router.post(
    "/{referral_id}/anular",
    response_model=ReferidoFila,
    responses={
        403: {"description": "Solo el master."},
        404: {"description": "No existe el referido."},
        409: {
            "description": "`ya_otorgado` (el abono no se deshace) o `referido_cerrado` (rechazado)."
        },
    },
)
async def anular(
    referral_id: uuid.UUID,
    payload: ReferidoAnularIn,
    principal: Annotated[Principal, Depends(get_principal)],
) -> ReferidoFila:
    """`atribuido | en_espera → anulado`. Ya anulado: 200 sin cambios. Otorgado: 409 `ya_otorgado`."""
    _require_master(principal)
    async with tenant_scope(None):
        async with get_session() as session:
            referidor = (
                await session.execute(text("SELECT referral_tenant_de(:i)"), {"i": referral_id})
            ).scalar_one_or_none()
    if referidor is None:
        raise ApiError.not_found("No existe ese referido.")

    async with tenant_scope(referidor):
        async with get_session() as session:
            fila = (
                await session.execute(
                    select(Referral)
                    .where(Referral.tenant_id == referidor, Referral.id == referral_id)
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if fila is None:
                raise ApiError.not_found("No existe ese referido.")
            if fila.estado == "otorgado":
                raise ApiError(
                    409,
                    "ya_otorgado",
                    "El regalo ya se otorgó y no se puede anular: no hay abonos negativos.",
                    details={"estado": fila.estado},
                )
            if fila.estado == "rechazado":
                raise ApiError(409, "referido_cerrado", "El referido ya fue rechazado.", details={"estado": fila.estado})
            if fila.estado in ("atribuido", "en_espera"):
                await anular_en_sesion(
                    session,
                    fila,
                    ANULA_POR_MASTER,
                    datetime.now(UTC),
                    desde=fila.estado,
                    actor=f"admin:{principal.admin.id}",
                    detalle={"motivo": payload.motivo},
                )
                await session.flush()
                await session.refresh(fila)
    return _fila(fila, await _nombres({referidor}))
