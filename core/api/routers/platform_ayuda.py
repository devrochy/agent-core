"""Contenido del chat de ayuda: `/api/v1/platform/ayuda/contenido` (SPEC-64, HU-AYU-03, ADR-0240 §2).

Publicar, ver las versiones y volver a una anterior. Solo `role == "master"`: lo publicado lo leen todos los negocios,
y el tester es una cuenta de pruebas. No depende de `AYUDA_ENABLED`: el contenido se publica antes de encender.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel, ConfigDict

from core.api.deps import Principal, get_principal
from core.api.errors import ApiError
from core.ayuda import contenido
from core.security.roles import es_master

router = APIRouter(prefix="/platform/ayuda", tags=["plataforma · ayuda"])


async def _master(principal: Annotated[Principal, Depends(get_principal)]) -> Principal:
    if not es_master(principal.admin):
        raise ApiError.forbidden("Solo el master publica el contenido de la ayuda.")
    return principal


Master = Annotated[Principal, Depends(_master)]


class AyudaVersion(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    version: int
    secciones_total: int
    vigente: bool
    publicado_en: datetime


@router.get("/contenido", response_model=list[AyudaVersion])
async def listar_versiones(_: Master):
    """Las últimas 50 versiones publicadas, de la más nueva a la más vieja."""
    return await contenido.versiones()


@router.post(
    "/contenido",
    response_model=AyudaVersion,
    status_code=201,
    responses={200: {"model": AyudaVersion, "description": "Ese mismo contenido ya estaba publicado; queda vigente."}},
)
async def publicar(paquete: contenido.Paquete, principal: Master, response: Response):
    """Publica un paquete y lo deja vigente. Los demás procesos lo toman en menos de un minuto."""
    version, creada = await contenido.publicar(paquete, principal.admin.id)
    contenido.olvidar()
    if not creada:
        response.status_code = 200
    return version


@router.post("/contenido/{version}/activar", response_model=AyudaVersion)
async def activar(version: int, principal: Master):
    """Vuelve a una versión publicada antes."""
    activada = await contenido.activar(version, principal.admin.id)
    if activada is None:
        raise ApiError.not_found("Esa versión no existe.")
    contenido.olvidar()
    return activada
