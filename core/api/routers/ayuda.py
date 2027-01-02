"""Chat de ayuda de la plataforma: `/api/v1/ayuda` (SPEC-64, HU-AYU-04, ADR-0240).

Una sola API para el panel y la APK, con cualquier rol del negocio. Responde cómo se usa SolversHub con la wiki
publicada; no lee ni cambia nada del negocio y no gasta sus créditos.

- `GET /ayuda?seccion=`: si está disponible, preguntas de ejemplo y correo de soporte.
- `POST /ayuda/preguntas`: pregunta y espera la respuesta. `Idempotency-Key` obligatoria: un reintento con la misma
  clave devuelve la misma respuesta (200) sin volver a pagarla.
- `GET /ayuda/conversaciones/{id}`: lo ya preguntado en una conversación; solo su autor, 404 para cualquier otro.
- `POST /ayuda/preguntas/{id}/calificacion`: si sirvió o no; se puede cambiar.

Sin `AYUDA_ENABLED` todas responden 404 y los clientes ocultan la entrada.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import asdict
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, Query, Response
from pydantic import BaseModel, ConfigDict, Field

from core.api.deps import Principal, get_principal
from core.api.errors import ApiError
from core.ayuda import consultas as svc
from core.ayuda import contenido
from core.ayuda.nivel import Nivel, nivel_de
from core.ayuda.sugerencias import sugerencias
from core.config import get_settings
from core.security.roles import actua_como_master


def _habilitada() -> None:
    if not get_settings().ayuda_enabled:
        raise ApiError(404, "ayuda_apagada", "La ayuda no está disponible.")


router = APIRouter(prefix="/ayuda", tags=["ayuda"], dependencies=[Depends(_habilitada)])

_CLAVE = re.compile(r"[A-Za-z0-9_.:-]{8,128}")
_CABECERA_IDEMPOTENCIA = {
    "parameters": [
        {
            "name": "Idempotency-Key",
            "in": "header",
            "required": True,
            "description": "Una por pregunta; se repite solo al reintentar esa misma pregunta.",
            "schema": {"type": "string", "minLength": 8, "maxLength": 128, "pattern": "^[A-Za-z0-9_.:-]{8,128}$"},
        }
    ]
}


class AyudaInicio(BaseModel):
    disponible: bool = Field(description="`false` si todavía no se ha publicado contenido: no se puede preguntar.")
    sugerencias: list[str] = Field(description="Preguntas de ejemplo para la sección y el nivel de quien pregunta.")
    correo_soporte: str


class AyudaPregunta(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pregunta: str = Field(description="De 2 a 1.000 caracteres.")
    superficie: svc.Superficie
    conversacion_id: uuid.UUID | None = Field(default=None, description="Para seguir una conversación ya empezada.")
    ruta: str | None = Field(default=None, max_length=2000, description="Pantalla de origen. Se guarda sin ids.")


class AyudaFuente(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    titulo: str
    pagina: str
    slug: str = Field(description="Página de la guía: `/help/<slug>#<ancla>`.")
    ancla: str = Field(description="Vacía si la fuente es la página completa.")


class AyudaRespuesta(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    conversacion_id: uuid.UUID
    pregunta: str | None = Field(description="Nula cuando ya se venció su conservación.")
    respuesta: str | None = Field(description="Markdown simple y sin enlaces. Nula cuando ya se venció.")
    resultado: svc.Resultado
    fuentes: list[AyudaFuente]
    acciones: list[Literal["reportar_problema", "escribir_a_soporte"]] = Field(
        description="Salidas que se ofrecen cuando la ayuda no alcanzó."
    )
    util: bool | None
    motivo_no_util: svc.Motivo | None
    created_at: datetime


class AyudaConversacion(BaseModel):
    conversacion_id: uuid.UUID
    preguntas: list[AyudaRespuesta]


class AyudaCalificacion(BaseModel):
    model_config = ConfigDict(extra="forbid")

    util: bool
    motivo_no_util: svc.Motivo | None = Field(default=None, description="Solo cuando no sirvió.")


_APAGADA: dict[str, Any] = {"description": "`ayuda_apagada` (`AYUDA_ENABLED`): ocultar la entrada."}
_NO_ENCONTRADA: dict[str, Any] = {"description": "`not_found`: no existe o es de otra persona; `ayuda_apagada`: ocultar la entrada."}
_SIN_NEGOCIO: dict[str, Any] = {"description": "`sin_negocio`: la cuenta no tiene un negocio activo."}
_ERRORES_PREGUNTA: dict[int | str, dict[str, Any]] = {
    200: {"description": "La clave ya se había respondido: devuelve esa respuesta.", "model": AyudaRespuesta},
    400: {"description": "`idempotency_key_requerida`, `idempotency_key_invalida` o `sin_negocio`."},
    404: {"description": "`not_found`: la conversación no existe o es de otra persona; `ayuda_apagada`: ocultar la entrada."},
    409: {"description": "`pregunta_en_proceso` (con `Retry-After`), `idempotency_key_en_uso` o `idempotency_key_vencida`: las dos últimas piden una clave nueva."},
    422: {"description": "`pregunta_invalida` o `validation_error`."},
    429: {"description": "`demasiadas_preguntas` o `demasiadas_preguntas_del_negocio`, con `Retry-After`."},
    503: {"description": "`ayuda_no_disponible` o `ayuda_sin_contenido`, con `Retry-After`. No cuenta para el límite."},
}


def _negocio(principal: Principal) -> uuid.UUID:
    if principal.tenant_id is None:
        raise ApiError(400, "sin_negocio", "Elige un negocio para usar la ayuda.")
    return principal.tenant_id


def _nivel(principal: Principal) -> Nivel:
    """Lo decide el servidor con los permisos de la sesión; el cliente no lo envía (ADR-0240 §4)."""
    rol = next((r for t, _nombre, r in principal.tenants if t == principal.tenant_id), None)
    return nivel_de(
        es_plataforma=actua_como_master(principal.admin), rol_en_negocio=rol, permisos=principal.permissions
    )


def _error(exc: svc.ErrorAyuda) -> ApiError:
    return ApiError(exc.status, exc.code, exc.message, headers=exc.headers)


def _respuesta(c: svc.Consulta) -> AyudaRespuesta:
    salidas = ["reportar_problema", "escribir_a_soporte"] if c.resultado in ("sin_respuesta", "solo_enlaces") else []
    return AyudaRespuesta.model_validate({**asdict(c), "acciones": salidas})


Sesion = Annotated[Principal, Depends(get_principal)]


@router.get("", response_model=AyudaInicio, responses={400: _SIN_NEGOCIO, 404: _APAGADA})
async def inicio(
    principal: Sesion,
    seccion: Annotated[str | None, Query(max_length=80, description="Clave de la sección donde se abre.")] = None,
):
    _negocio(principal)
    return AyudaInicio(
        disponible=await contenido.vigente() is not None,
        sugerencias=sugerencias(seccion, _nivel(principal)),
        correo_soporte=get_settings().ayuda_correo_soporte,
    )


@router.post(
    "/preguntas",
    response_model=AyudaRespuesta,
    status_code=201,
    responses=_ERRORES_PREGUNTA,
    openapi_extra=_CABECERA_IDEMPOTENCIA,
)
async def preguntar(
    cuerpo: AyudaPregunta,
    principal: Sesion,
    response: Response,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key", include_in_schema=False)] = None,
):
    tenant_id = _negocio(principal)
    if not idempotency_key:
        raise ApiError(400, "idempotency_key_requerida", "Falta la cabecera Idempotency-Key.")
    if not _CLAVE.fullmatch(idempotency_key):
        raise ApiError(400, "idempotency_key_invalida", "La cabecera Idempotency-Key no es válida.")
    try:
        consulta, nueva = await svc.preguntar(
            svc.Pregunta(
                tenant_id=tenant_id,
                admin_id=principal.admin.id,
                nivel=_nivel(principal),
                texto=cuerpo.pregunta,
                superficie=cuerpo.superficie,
                clave=idempotency_key,
                conversacion_id=cuerpo.conversacion_id,
                ruta=cuerpo.ruta,
            )
        )
    except svc.ErrorAyuda as exc:
        raise _error(exc) from exc
    if not nueva:
        response.status_code = 200
    return _respuesta(consulta)


@router.get(
    "/conversaciones/{conversacion_id}",
    response_model=AyudaConversacion,
    responses={400: _SIN_NEGOCIO, 404: _NO_ENCONTRADA},
)
async def ver_conversacion(conversacion_id: uuid.UUID, principal: Sesion):
    try:
        consultas = await svc.conversacion(
            _negocio(principal), principal.admin.id, conversacion_id, _nivel(principal)
        )
    except svc.ErrorAyuda as exc:
        raise _error(exc) from exc
    return AyudaConversacion(conversacion_id=conversacion_id, preguntas=[_respuesta(c) for c in consultas])


@router.post(
    "/preguntas/{consulta_id}/calificacion", status_code=204, responses={400: _SIN_NEGOCIO, 404: _NO_ENCONTRADA}
)
async def calificar(consulta_id: uuid.UUID, cuerpo: AyudaCalificacion, principal: Sesion) -> None:
    try:
        await svc.calificar(
            _negocio(principal), principal.admin.id, consulta_id, util=cuerpo.util, motivo=cuerpo.motivo_no_util
        )
    except svc.ErrorAyuda as exc:
        raise _error(exc) from exc
