"""La ayuda vista por el equipo de SolversHub: `/api/v1/platform/ayuda` (SPEC-64, ADR-0240 §2, §8 y §10).

- `contenido` (HU-AYU-03): publicar, ver las versiones y volver a una anterior.
- `consultas` y `resumen` (HU-AYU-07): qué se preguntó en todos los negocios y cuánto va gastado.

Solo `role == "master"`: lo publicado lo leen todos los negocios, las preguntas son texto de clientes y el tester es una
cuenta de pruebas. No depende de `AYUDA_ENABLED`: el contenido se publica antes de encender, y lo ya preguntado se puede
revisar después de apagar.
"""

from __future__ import annotations

import base64
import uuid
from datetime import UTC, date, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Response
from pydantic import BaseModel, ConfigDict, Field

from core.api.deps import Principal, get_principal
from core.api.errors import ApiError
from core.ayuda import bandeja, contenido
from core.ayuda.consultas import Motivo, Superficie
from core.ayuda.nivel import Nivel
from core.config import get_settings
from core.security.roles import es_master

router = APIRouter(prefix="/platform/ayuda", tags=["plataforma · ayuda"])


async def _master(principal: Annotated[Principal, Depends(get_principal)]) -> Principal:
    if not es_master(principal.admin):
        raise ApiError.forbidden("Solo el master administra la ayuda.")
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


# ------------------------------------------------------------------------- preguntas y gasto
Resultado = Literal[
    "en_proceso", "respondida", "sin_respuesta", "fuera_de_tema", "requiere_administrador", "solo_enlaces", "error"
]


class AyudaFuenteCitada(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    slug: str
    ancla: str
    titulo: str | None = Field(description="Nulo si la sección ya no está en la guía vigente.")


class AyudaConsultaRecibida(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    tenant_id: uuid.UUID
    tenant_name: str
    created_at: datetime
    pregunta: str | None = Field(description="Nula cuando ya se venció su conservación (`AYUDA_RETENCION_DIAS`).")
    respuesta: str | None
    resultado: Resultado
    nivel: Nivel
    superficie: Superficie
    ruta: str | None = Field(description="Pantalla de origen, sin ids.")
    util: bool | None
    motivo_no_util: Motivo | None
    fuentes: list[AyudaFuenteCitada]
    contenido_version: int | None = Field(description="Versión de la guía con la que se respondió.")


class AyudaConsultasRecibidas(BaseModel):
    items: list[AyudaConsultaRecibida]
    next_cursor: str | None


class AyudaResumen(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    encendida: bool = Field(description="`AYUDA_ENABLED` en este ambiente.")
    mes: date = Field(description="Primer día del mes, en UTC.")
    preguntas: int = Field(description="Sin contar las que fallaron ni las que están en curso.")
    respondidas: int
    sin_respuesta: int
    no_sirvieron: int
    fallidas: int
    porcentaje_respondidas: float | None = Field(description="Nulo si no hubo preguntas.")
    gasto_usd: float = Field(description="Con la tarifa del tope; incluye lo que costaron las fallidas.")
    tope_usd: float
    usd_por_mil: float | None = Field(description="Costo por cada 1.000 preguntas. Nulo si no hubo.")


def _cursor(creada: datetime, consulta_id: uuid.UUID) -> str:
    return base64.urlsafe_b64encode(f"{creada.isoformat()}|{consulta_id}".encode()).decode()


def _leer_cursor(crudo: str) -> bandeja.Cursor:
    try:
        ts, _, cid = base64.urlsafe_b64decode(crudo.encode()).decode().partition("|")
        creada = datetime.fromisoformat(ts)
        if creada.tzinfo is None:
            raise ValueError("sin zona")
        return creada.astimezone(UTC), uuid.UUID(cid)
    except (ValueError, OverflowError) as exc:
        raise ApiError(400, "cursor_invalido", "El cursor de paginación no es válido.") from exc


@router.get(
    "/consultas", response_model=AyudaConsultasRecibidas, responses={400: {"description": "`cursor_invalido`"}}
)
async def listar_consultas(
    _: Master,
    resultado: Resultado | None = None,
    util: Annotated[bool | None, Query(description="`false`: las que no sirvieron.")] = None,
    cursor: Annotated[str | None, Query(max_length=200)] = None,
    limit: Annotated[int, Query(ge=1, le=50)] = 25,
):
    """Preguntas de todos los negocios, de la más nueva a la más vieja. No dice quién preguntó."""
    items, sigue = await bandeja.listar(
        resultado=resultado, util=util, antes=_leer_cursor(cursor) if cursor else None, limite=limit
    )
    return AyudaConsultasRecibidas(
        items=[AyudaConsultaRecibida.model_validate(c) for c in items], next_cursor=_cursor(*sigue) if sigue else None
    )


@router.get("/resumen", response_model=AyudaResumen)
async def ver_resumen(
    _: Master,
    mes: Annotated[
        str | None, Query(pattern=r"^20[0-9]{2}-(0[1-9]|1[0-2])$", description="`AAAA-MM`; por defecto, el mes en curso.")
    ] = None,
):
    """Cifras del mes, también de las preguntas cuyo texto ya se venció."""
    r = await bandeja.resumen(date.fromisoformat(f"{mes}-01") if mes else None)
    return AyudaResumen.model_validate({**vars(r), "encendida": get_settings().ayuda_enabled})
