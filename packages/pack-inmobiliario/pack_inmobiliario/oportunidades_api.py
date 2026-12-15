"""API del tablero de oportunidades para el panel (ADR-0077/0079, HU-INMO-20).

Montada en `/api/v1/pack/inmobiliario/oportunidades`. Lista con filtros, resumen por etapa, alta, ficha con su historia,
cambio de etapa y reasignación. Permiso: sub-sección `pack_inmobiliario:oportunidades` (ADR-0063); lo que cambia algo
exige escritura. Un colaborador que NO es propietario ve y mueve solo las oportunidades que son suyas (design.md
«Panel»); reasignar es del propietario. El negocio sale SIEMPRE del principal (`get_principal`), nunca del cuerpo.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from core.api.deps import Principal, es_owner_o_master, require
from core.api.errors import ApiError
from core.api.pagination import Page, PageParams, build_page, page_params
from core.db.session import get_session
from core.shared.audit import record_audit
from pack_inmobiliario import oportunidades
from pack_inmobiliario.models import ETAPAS_OPORTUNIDAD, Oportunidad
from pack_inmobiliario.oportunidades import OportunidadError, OportunidadVista, actor_de

SECCION = "pack_inmobiliario:oportunidades"
router = APIRouter(prefix="/api/v1/pack/inmobiliario/oportunidades", tags=["pack · inmobiliario"])

_ESTADOS_HTTP = {
    "oportunidad_inexistente": 404,
    "cliente_inexistente": 404,
    "inmueble_inexistente": 404,
    "oportunidad_cerrada": 409,
    "asesor_invalido": 422,
    "motivo_invalido": 422,
}


def _error(exc: OportunidadError) -> ApiError:
    return ApiError(_ESTADOS_HTTP.get(exc.codigo, 422), exc.codigo, str(exc))


class OportunidadOut(BaseModel):
    id: uuid.UUID
    customer_id: uuid.UUID
    tipo: Literal["compra", "arriendo", "captacion"]
    etapa: str
    inmueble_id: uuid.UUID | None
    zona_id: uuid.UUID | None
    asesor_admin_id: uuid.UUID | None
    valor_estimado: Decimal | None
    motivo_perdida: str | None
    ultima_actividad_at: datetime
    cerrada_at: datetime | None
    created_at: datetime
    creada: bool = False
    motivo_asignacion: str | None = None


class OportunidadIn(BaseModel):
    customer_id: uuid.UUID
    tipo: Literal["compra", "arriendo", "captacion"]
    inmueble_id: uuid.UUID | None = None
    zona_id: uuid.UUID | None = None
    valor_estimado: Decimal | None = Field(default=None, ge=0)


class EtapaIn(BaseModel):
    etapa: str
    motivo_perdida: str | None = Field(default=None, max_length=40)
    nota: str | None = Field(default=None, max_length=300)


class AsesorIn(BaseModel):
    asesor_admin_id: uuid.UUID


class EventoOut(BaseModel):
    id: uuid.UUID
    tipo: str
    etapa_antes: str | None
    etapa_despues: str | None
    asesor_antes: uuid.UUID | None
    asesor_despues: uuid.UUID | None
    actor: str
    detalle: dict[str, object]
    created_at: datetime


class OportunidadDetalle(OportunidadOut):
    eventos: list[EventoOut]


class ResumenEtapa(BaseModel):
    etapa: str
    total: int


class ResumenOut(BaseModel):
    etapas: list[ResumenEtapa]
    sin_asesor: int


def _tenant(principal: Principal) -> uuid.UUID:
    if principal.tenant_id is None:
        raise ApiError.forbidden("Selecciona un negocio.")
    return principal.tenant_id


def _visible_para(principal: Principal) -> uuid.UUID | None:
    """`None` = ve todo (propietario o master); si no, solo las suyas."""
    return None if es_owner_o_master(principal) else principal.admin.id


def _out(v: OportunidadVista) -> OportunidadOut:
    return OportunidadOut(**v.__dict__)


async def _visible(principal: Principal, oportunidad_id: uuid.UUID) -> OportunidadVista:
    try:
        v = await oportunidades.obtener(oportunidad_id)
    except OportunidadError as exc:
        raise _error(exc) from exc
    mio = _visible_para(principal)
    if mio is not None and v.asesor_admin_id != mio:
        raise ApiError.not_found("La oportunidad no existe en este negocio.")
    return v


@router.get("", response_model=Page[OportunidadOut])
async def listar(
    principal: Annotated[Principal, Depends(require(SECCION))],
    params: Annotated[PageParams, Depends(page_params)],
    etapa: str | None = None,
    asesor_admin_id: uuid.UUID | None = None,
    tipo: Literal["compra", "arriendo", "captacion"] | None = None,
    abiertas: bool = False,
    customer_id: uuid.UUID | None = None,
) -> Page[OportunidadOut]:
    _tenant(principal)
    if etapa is not None and etapa not in ETAPAS_OPORTUNIDAD:
        raise ApiError(422, "etapa_invalida", f"Etapa inválida: {etapa}.")
    mio = _visible_para(principal)
    filas, total = await oportunidades.listar(
        etapa=etapa,
        asesor_admin_id=mio or asesor_admin_id,
        tipo=tipo,
        solo_abiertas=abiertas,
        customer_id=customer_id,
        limite=params.page_size,
        desplazamiento=params.offset,
    )
    return build_page([_out(v) for v in filas], total, params)


@router.get("/resumen", response_model=ResumenOut)
async def resumen(principal: Annotated[Principal, Depends(require(SECCION))]) -> ResumenOut:
    """Cuántas oportunidades hay en cada etapa (las columnas del tablero) y cuántas abiertas siguen sin asesor."""
    tid = _tenant(principal)
    mio = _visible_para(principal)
    base = [Oportunidad.tenant_id == tid, Oportunidad.deleted_at.is_(None)]
    if mio is not None:
        base.append(Oportunidad.asesor_admin_id == mio)
    async with get_session() as session:
        por_etapa = dict(
            (await session.execute(select(Oportunidad.etapa, func.count()).where(*base).group_by(Oportunidad.etapa))).all()
        )
        sin_asesor = (
            await session.execute(
                select(func.count()).where(*base, Oportunidad.asesor_admin_id.is_(None), Oportunidad.cerrada_at.is_(None))
            )
        ).scalar_one()
    return ResumenOut(
        etapas=[ResumenEtapa(etapa=e, total=int(por_etapa.get(e, 0))) for e in ETAPAS_OPORTUNIDAD],
        sin_asesor=int(sin_asesor),
    )


@router.post("", response_model=OportunidadOut, status_code=201)
async def crear(
    cuerpo: OportunidadIn,
    response: Response,
    principal: Annotated[Principal, Depends(require(SECCION, write=True))],
) -> OportunidadOut:
    _tenant(principal)
    try:
        v = await oportunidades.crear_oportunidad(
            cuerpo.customer_id,
            cuerpo.tipo,
            zona_id=cuerpo.zona_id,
            inmueble_id=cuerpo.inmueble_id,
            valor_estimado=cuerpo.valor_estimado,
            actor=actor_de(principal.admin.id),
        )
    except OportunidadError as exc:
        raise _error(exc) from exc
    if not v.creada:
        # Ya existía una abierta: 200, y solo se devuelve si es visible para quien pregunta (no es un oráculo).
        mio = _visible_para(principal)
        if mio is not None and v.asesor_admin_id != mio:
            raise ApiError.not_found("La oportunidad no existe en este negocio.")
        response.status_code = 200
    else:
        await record_audit(
            f"admin:{principal.admin.id}", "inmobiliario.oportunidad_creada", input_data={"oportunidad_id": str(v.id)}
        )
    return _out(v)


@router.get("/{oportunidad_id}", response_model=OportunidadDetalle)
async def ver(
    oportunidad_id: uuid.UUID, principal: Annotated[Principal, Depends(require(SECCION))]
) -> OportunidadDetalle:
    _tenant(principal)
    v = await _visible(principal, oportunidad_id)
    eventos = await oportunidades.eventos_de(oportunidad_id)
    return OportunidadDetalle(
        **_out(v).model_dump(),
        eventos=[
            EventoOut(
                id=e.id,
                tipo=e.tipo,
                etapa_antes=e.etapa_antes,
                etapa_despues=e.etapa_despues,
                asesor_antes=e.asesor_antes,
                asesor_despues=e.asesor_despues,
                actor=e.actor,
                detalle=e.detalle,
                created_at=e.created_at,
            )
            for e in eventos
        ],
    )


@router.put("/{oportunidad_id}/etapa", response_model=OportunidadOut)
async def cambiar_etapa(
    oportunidad_id: uuid.UUID,
    cuerpo: EtapaIn,
    principal: Annotated[Principal, Depends(require(SECCION, write=True))],
) -> OportunidadOut:
    _tenant(principal)
    await _visible(principal, oportunidad_id)
    try:
        v = await oportunidades.mover_etapa(
            oportunidad_id,
            cuerpo.etapa,
            actor=actor_de(principal.admin.id),
            motivo_perdida=cuerpo.motivo_perdida,
            nota=cuerpo.nota,
        )
    except OportunidadError as exc:
        raise _error(exc) from exc
    await record_audit(
        f"admin:{principal.admin.id}",
        "inmobiliario.oportunidad_etapa",
        input_data={"oportunidad_id": str(oportunidad_id), "etapa": v.etapa},
    )
    return _out(v)


@router.put("/{oportunidad_id}/asesor", response_model=OportunidadOut)
async def reasignar(
    oportunidad_id: uuid.UUID,
    cuerpo: AsesorIn,
    principal: Annotated[Principal, Depends(require(SECCION, write=True))],
) -> OportunidadOut:
    """Reasignar exige escritura en la sección; un colaborador solo alcanza las que son suyas (404 si no)."""
    _tenant(principal)
    await _visible(principal, oportunidad_id)
    try:
        v = await oportunidades.reasignar(oportunidad_id, cuerpo.asesor_admin_id, actor=actor_de(principal.admin.id))
    except OportunidadError as exc:
        raise _error(exc) from exc
    await record_audit(
        f"admin:{principal.admin.id}",
        "inmobiliario.oportunidad_asesor",
        input_data={"oportunidad_id": str(oportunidad_id), "asesor_admin_id": str(cuerpo.asesor_admin_id)},
    )
    return _out(v)
