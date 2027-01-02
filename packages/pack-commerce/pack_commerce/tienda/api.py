"""API del panel para la tienda virtual (HU-TDA-01, ADR-0235): `/api/v1/pack/commerce/tienda`.

Usa la sección `pack_commerce`. Con `TIENDA_ENABLED` apagada, leer dice `enabled: false` y crear, publicar o reanudar
responden 404; pausar sigue disponible. Ninguna ruta es pública: la vitrina llega con HU-TDA-02.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, File, Query, UploadFile
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from starlette.concurrency import run_in_threadpool

from core import almacenamiento
from core.api.deps import Principal, require
from core.api.errors import ApiError
from core.api.plan_limits import plan_limit_error
from core.billing.enforcement import PlanNoIncluye
from core.billing.features_del_plan import tienda_del_negocio
from core.config import get_settings
from core.security import rate_limit
from core.shared.tenant import tenant_slug
from pack_commerce.models import StorefrontVersion

from . import colores, direccion, logo, servicio, vista_previa
from .configuracion import ConfigTienda, leer

router = APIRouter(prefix="/api/v1/pack/commerce/tienda", tags=["pack · comercio"])

PACK_ID = "pack_commerce"

_Lector = Annotated[Principal, Depends(require(PACK_ID))]
_Editor = Annotated[Principal, Depends(require(PACK_ID, write=True))]

_404: dict[str, Any] = {"description": "`not_found`: no existe en este negocio, o la tienda está apagada en la plataforma."}
_409: dict[str, Any] = {
    "description": (
        "`tienda_cambio`: otra persona la cambió, hay que releer · `comercio_inactivo` · `estado_invalido` · "
        "`plan_feature_not_included` (`error.details = {feature, plan}`) · `suscripcion_no_vigente`. No se escribió nada."
    )
}
_409_DIRECCION: dict[str, Any] = {
    "description": _409["description"]
    + " De la dirección: `subdominio_no_disponible` (`error.details.alternativas`) · `direcciones_al_tope` · "
    "`ya_tiene_direccion`."
}
_409_PUBLICAR: dict[str, Any] = {
    "description": _409_DIRECCION["description"]
    + " Con contenido de la IA: `propuesta_sin_elegir` · `falta_vista_previa` · `falta_confirmar`."
}
_429: dict[str, Any] = {"description": "`rate_limited`: demasiados nombres seguidos (60 por minuto y negocio)."}
_422_DIRECCION: dict[str, Any] = {
    "description": "`subdominio_invalido`: `error.details.alternativas` propone otros.",
    # Declarar el 422 quita el esquema que FastAPI documenta solo, y para un cliente generado eso es un retiro.
    "content": {"application/json": {"schema": {"$ref": "#/components/schemas/HTTPValidationError"}}},
}
_422: dict[str, Any] = {
    "description": (
        "`validation_error`: `error.fields` dice qué campo falla · `contraste_insuficiente`: además "
        "`error.details.colores = [{campo, actual, propuesto}]`."
    )
}


# ------------------------------------------------------------------ esquemas
class TiendaVersionOut(BaseModel):
    id: uuid.UUID
    number: int
    origin: Literal["manual", "ia"]
    base_version_id: uuid.UUID | None
    created_by: uuid.UUID | None
    created_at: datetime
    first_published_at: datetime | None
    falta_ver: bool = Field(default=False, description="Tiene contenido de la IA y nadie la abrió en la vista previa.")
    falta_aceptar: bool = Field(default=False, description="Al publicarla hay que mandar `confirmo_revision`.")


class TiendaVersionDetalleOut(TiendaVersionOut):
    config: ConfigTienda
    logo_url: str | None = Field(default=None, description="Enlace firmado de vida corta del logo de esta versión.")


class TiendaOut(BaseModel):
    enabled: bool = Field(description="La plataforma tiene encendida la tienda.")
    included_in_plan: bool = Field(description="El plan del negocio incluye la tienda (desde Basic).")
    status: Literal["sin_crear", "borrador", "publicada", "pausada", "retirada"]
    lock_version: int = Field(description="Se devuelve en cada escritura. 0 si todavía no hay tienda.")
    draft: TiendaVersionDetalleOut | None = Field(default=None, description="Cambios guardados sin publicar.")
    published: TiendaVersionDetalleOut | None = Field(default=None, description="Lo que ve el público.")
    published_at: datetime | None = None
    subdominio: str | None = Field(default=None, description="Se toma al publicar por primera vez.")
    url: str | None = Field(default=None, description="Dirección pública de la tienda.")
    asistente_visible: bool = Field(
        default=False,
        description=(
            "La tienda publicada muestra el botón del chat. `false` con el asistente encendido: el chat web está apagado o "
            "no admite la tienda, o la suscripción no está al día."
        ),
    )
    ineligible_since: datetime | None = Field(
        default=None, description="Desde cuándo el plan o la suscripción no dan derecho a la tienda. A los 30 días se retira."
    )


class TiendaVersionesOut(BaseModel):
    items: list[TiendaVersionOut]
    next_before: int | None = Field(default=None, description="Valor de `before` para la página siguiente.")


class TiendaVistaPreviaOut(BaseModel):
    url: str = Field(description="Abre esa versión en la tienda, sin compra ni chat. Quien tenga el enlace puede verla.")
    expires_at: datetime


class TiendaLogoOut(BaseModel):
    logo: str = Field(description="Va en `config.marca.logo`.")
    url: str = Field(description="Enlace firmado de vida corta, para verlo en el editor.")
    colores: list[str] = Field(
        default_factory=list, max_length=5, description="Los de la imagen, el principal primero. Vacío si no se pudieron leer."
    )


class _Entrada(BaseModel):
    model_config = ConfigDict(extra="forbid")


_Subdominio = Annotated[str, StringConstraints(strip_whitespace=True, to_lower=True, min_length=1, max_length=80)]


class TiendaValidarIn(_Entrada):
    config: ConfigTienda


class TiendaBorradorIn(_Entrada):
    config: ConfigTienda
    lock_version: int = Field(ge=0)


class TiendaPublicarIn(_Entrada):
    version_id: uuid.UUID = Field(description="La versión que se revisó en la vista previa, o una anterior.")
    lock_version: int = Field(ge=1)
    subdominio: _Subdominio | None = Field(
        default=None, description="Dirección para la primera publicación. Sin él, sale del nombre de la marca."
    )
    confirmo_revision: bool = Field(
        default=False,
        description="«Revisé la tienda y puedo usar esta marca». Obligatorio si la versión tiene `falta_aceptar`.",
    )


class TiendaSubdominioIn(_Entrada):
    subdominio: _Subdominio
    lock_version: int = Field(ge=1)


class TiendaSubdominioDisponibleOut(BaseModel):
    subdominio: str = Field(description="El nombre que sale del texto, sin tildes ni espacios. Puede quedar vacío.")
    url: str | None
    disponible: bool
    alternativas: list[str] = Field(description="Hasta tres nombres libres, si ese no está disponible.")


class TiendaCambioIn(_Entrada):
    lock_version: int = Field(ge=1)


# ------------------------------------------------------------------ ayudas
def _tenant(principal: Principal) -> uuid.UUID:
    if principal.tenant_id is None:
        raise ApiError.bad_request("Elige un negocio.", "tenant_required")
    return principal.tenant_id


def _version_out(v: StorefrontVersion) -> TiendaVersionOut:
    return TiendaVersionOut.model_validate(v, from_attributes=True)


async def _detalle_out(tenant_id: uuid.UUID, v: StorefrontVersion | None) -> TiendaVersionDetalleOut | None:
    if v is None:
        return None
    config = leer(v.config, v.schema_version)
    slug = await tenant_slug(tenant_id) if config.marca.logo else None
    return TiendaVersionDetalleOut(
        **_version_out(v).model_dump(),
        config=config,
        logo_url=logo.url(slug, config.marca.logo) if slug and config.marca.logo else None,
    )


async def _tienda_out(tenant_id: uuid.UUID, estado: servicio.EstadoTienda) -> TiendaOut:
    tienda = estado.tienda
    comun: dict[str, Any] = {
        "enabled": get_settings().tienda_enabled,
        "included_in_plan": await tienda_del_negocio(tenant_id),
    }
    if tienda is None:
        return TiendaOut(**comun, status="sin_crear", lock_version=0)
    return TiendaOut(
        **comun,
        status=tienda.status,  # type: ignore[arg-type]
        lock_version=tienda.lock_version,
        draft=await _detalle_out(tenant_id, estado.borrador),
        published=await _detalle_out(tenant_id, estado.publicada),
        published_at=tienda.published_at,
        subdominio=estado.subdominio,
        url=direccion.url_de(estado.subdominio) if estado.subdominio else None,
        asistente_visible=tienda.status == "publicada" and await servicio.url_del_chat(tenant_id, estado) is not None,
        ineligible_since=tienda.ineligible_since,
    )


async def _exigir_disponible(tenant_id: uuid.UUID) -> None:
    """La plataforma la tiene encendida y el negocio tiene Comercio en algún agente activo (ADR-0206 §5)."""
    if not get_settings().tienda_enabled:
        raise ApiError.not_found("La tienda todavía no está disponible.")
    from core.agents.instalaciones_agente import packs_del_negocio

    if PACK_ID not in await packs_del_negocio(tenant_id):
        raise ApiError(409, "comercio_inactivo", "Activa Comercio en un agente para usar la tienda.")


async def _contar_nombre(tenant_id: uuid.UUID) -> None:
    """Un solo cupo para todo lo que responde si un nombre está tomado: consultar, cambiar y publicar eligiendo uno."""
    if await rate_limit.hit(rate_limit.Bucket(f"rl:tienda:disponible:{tenant_id}", 60, 60), name="tienda_disponible"):
        raise ApiError(429, "rate_limited", "Espera un momento y vuelve a intentarlo.")


@asynccontextmanager
async def _errores() -> AsyncIterator[None]:
    try:
        yield
    except servicio.TiendaError as exc:
        raise ApiError(exc.status, exc.code, exc.message, details=exc.details) from exc
    except PlanNoIncluye as exc:
        raise plan_limit_error(exc) from exc
    except servicio.ContrasteInsuficiente as exc:
        raise ApiError(
            422,
            "contraste_insuficiente",
            "Hay textos que no se leerían bien sobre su fondo.",
            fields={
                f"config.{c.campo}": (
                    f"No se lee bien sobre su fondo. Prueba con {c.propuesto}."
                    if c.propuesto
                    else "Ningún color se lee bien sobre los dos fondos: usa un fondo y una superficie más parecidos."
                )
                for c in exc.colores
            },
            details={"colores": [{**c.model_dump(), "campo": f"config.{c.campo}"} for c in exc.colores]},
        ) from exc


async def _auditar(principal: Principal, accion: str, estado: servicio.EstadoTienda, **datos: Any) -> None:
    from core.shared.audit import record_audit

    tienda = estado.tienda
    if estado.sitios_del_chat:
        datos["sitios_del_chat"] = list(estado.sitios_del_chat)
    await record_audit(
        f"admin:{principal.admin.email}",
        accion,
        input_data=datos or None,
        output_data={"storefront_id": str(tienda.id), "status": tienda.status} if tienda else None,
    )


# ------------------------------------------------------------------ rutas
@router.get("", response_model=TiendaOut)
async def ver_tienda(principal: _Lector) -> TiendaOut:
    """La tienda del negocio con su borrador y lo publicado. Sin tienda, `status = sin_crear`."""
    return await _tienda_out(_tenant(principal), await servicio.estado(_tenant(principal)))


@router.post("/validar", status_code=204, responses={422: _422})
async def validar_configuracion(payload: TiendaValidarIn, principal: _Editor) -> None:
    """Revisa una configuración sin guardarla."""
    async with _errores():
        servicio.validar(payload.config)


@router.put("/borrador", response_model=TiendaOut, responses={404: _404, 409: _409, 422: _422})
async def guardar_borrador(payload: TiendaBorradorIn, principal: _Editor) -> TiendaOut:
    """Guarda la configuración como borrador (una versión nueva). La tienda publicada no cambia."""
    await _exigir_disponible(_tenant(principal))
    async with _errores():
        estado = await servicio.guardar_borrador(
            _tenant(principal), payload.config, lock_version=payload.lock_version, autor=principal.admin.id
        )
    return await _tienda_out(_tenant(principal), estado)


@router.post(
    "/logo",
    status_code=201,
    response_model=TiendaLogoOut,
    responses={400: {"description": "La imagen no sirve: tipo, tamaño (2 MB) o archivo dañado."}, 404: _404, 409: _409},
)
async def subir_logo(archivo: Annotated[UploadFile, File()], principal: _Editor) -> TiendaLogoOut:
    """Sube un logo (PNG, JPEG o WebP). No cambia la tienda: hay que guardarlo en el borrador y publicar."""
    tenant_id = _tenant(principal)
    await _exigir_disponible(tenant_id)
    slug = await tenant_slug(tenant_id)
    if slug is None:
        raise ApiError.bad_request("No hay negocio activo.", "no_tenant")
    contenido = await archivo.read(almacenamiento.PERFILES[logo.PERFIL].max_bytes + 1)
    try:
        ref = await run_in_threadpool(logo.guardar, slug, contenido, archivo.content_type)
    except almacenamiento.StorageInvalido as exc:
        raise ApiError.bad_request(str(exc), exc.codigo) from exc
    except logo.DemasiadosLogos as exc:
        raise ApiError(409, "logos_al_tope", f"Ya subiste {logo.MAX_LOGOS} logos. Usa uno de los anteriores.") from exc
    logo_id = ref.key.rsplit("/", 1)[-1].split(".")[0]
    encontrado = logo.abrir(slug, logo_id)
    tonos = await run_in_threadpool(colores.del_logo, encontrado[0]) if encontrado else []
    return TiendaLogoOut(logo=logo_id, url=ref.url, colores=tonos)


@router.get("/versiones", response_model=TiendaVersionesOut)
async def listar_versiones(
    principal: _Lector,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    before: Annotated[int | None, Query(ge=1, description="Solo versiones con número menor.")] = None,
    publicadas: Annotated[bool, Query(description="Solo las que se publicaron alguna vez.")] = False,
) -> TiendaVersionesOut:
    filas = await servicio.versiones(_tenant(principal), limite=limit + 1, antes_de=before, publicadas=publicadas)
    items = [_version_out(v) for v in filas[:limit]]
    return TiendaVersionesOut(items=items, next_before=items[-1].number if len(filas) > limit else None)


@router.get("/versiones/{version_id}", response_model=TiendaVersionDetalleOut, responses={404: _404})
async def ver_version(version_id: uuid.UUID, principal: _Lector) -> TiendaVersionDetalleOut:
    tenant_id = _tenant(principal)
    detalle = await _detalle_out(tenant_id, await servicio.version(tenant_id, version_id))
    if detalle is None:
        raise ApiError.not_found("Esa versión no existe.")
    return detalle


@router.post(
    "/versiones/{version_id}/vista-previa",
    status_code=201,
    response_model=TiendaVistaPreviaOut,
    responses={404: _404, 409: {**_409, "description": "`comercio_inactivo`: el negocio no tiene Comercio."}},
)
async def crear_vista_previa(version_id: uuid.UUID, principal: _Lector) -> TiendaVistaPreviaOut:
    """Un enlace de una hora para ver esa versión en la tienda, publicada o no. No cambia nada."""
    tenant_id = _tenant(principal)
    await _exigir_disponible(tenant_id)
    v = await servicio.version(tenant_id, version_id)
    if v is None:
        raise ApiError.not_found("Esa versión no existe.")
    url, vence = vista_previa.enlace(vista_previa.Permiso(tenant_id, v.storefront_id, v.id))
    return TiendaVistaPreviaOut(url=url, expires_at=vence)


@router.get(
    "/subdominio/disponible",
    response_model=TiendaSubdominioDisponibleOut,
    responses={429: _429},
)
async def ver_disponibilidad(
    principal: _Editor, nombre: Annotated[str, Query(min_length=1, max_length=120)]
) -> TiendaSubdominioDisponibleOut:
    """La dirección que saldría de `nombre` y si se puede usar. No la aparta: se toma al publicar o al cambiarla."""
    tenant_id = _tenant(principal)
    await _contar_nombre(tenant_id)
    subdominio, disponible, alternativas = await servicio.disponibilidad(tenant_id, nombre)
    return TiendaSubdominioDisponibleOut(
        subdominio=subdominio,
        url=direccion.url_de(subdominio) if subdominio else None,
        disponible=disponible,
        alternativas=alternativas,
    )


@router.put(
    "/subdominio",
    response_model=TiendaOut,
    responses={404: _404, 409: _409_DIRECCION, 422: _422_DIRECCION, 429: _429},
)
async def cambiar_subdominio(payload: TiendaSubdominioIn, principal: _Editor) -> TiendaOut:
    """Cambia la dirección de la tienda. La anterior sigue siendo suya y lleva a la nueva."""
    await _exigir_disponible(_tenant(principal))
    await _contar_nombre(_tenant(principal))
    async with _errores():
        estado = await servicio.cambiar_subdominio(
            _tenant(principal), payload.subdominio, lock_version=payload.lock_version
        )
    await _auditar(principal, "tienda.cambiar_direccion", estado, subdominio=payload.subdominio)
    return await _tienda_out(_tenant(principal), estado)


@router.post(
    "/publicar",
    response_model=TiendaOut,
    responses={404: _404, 409: _409_PUBLICAR, 422: _422_DIRECCION, 429: _429},
)
async def publicar(payload: TiendaPublicarIn, principal: _Editor) -> TiendaOut:
    """Publica una versión. La primera vez, la tienda toma su dirección. Con una anterior, la tienda vuelve a como estaba. Ninguna versión se borra."""
    await _exigir_disponible(_tenant(principal))
    if payload.subdominio:
        await _contar_nombre(_tenant(principal))
    async with _errores():
        estado = await servicio.publicar(
            _tenant(principal),
            payload.version_id,
            lock_version=payload.lock_version,
            autor=principal.admin.id,
            subdominio=payload.subdominio,
            confirmo_revision=payload.confirmo_revision,
        )
    datos = {"confirmo_revision": True} if payload.confirmo_revision else {}
    await _auditar(principal, "tienda.publicar", estado, version_id=str(payload.version_id), **datos)
    return await _tienda_out(_tenant(principal), estado)


@router.post("/pausar", response_model=TiendaOut, responses={404: _404, 409: _409})
async def pausar(payload: TiendaCambioIn, principal: _Editor) -> TiendaOut:
    async with _errores():
        estado = await servicio.pausar(_tenant(principal), lock_version=payload.lock_version)
    await _auditar(principal, "tienda.pausar", estado)
    return await _tienda_out(_tenant(principal), estado)


@router.post("/reanudar", response_model=TiendaOut, responses={404: _404, 409: _409})
async def reanudar(payload: TiendaCambioIn, principal: _Editor) -> TiendaOut:
    await _exigir_disponible(_tenant(principal))
    async with _errores():
        estado = await servicio.reanudar(_tenant(principal), lock_version=payload.lock_version)
    await _auditar(principal, "tienda.reanudar", estado)
    return await _tienda_out(_tenant(principal), estado)
