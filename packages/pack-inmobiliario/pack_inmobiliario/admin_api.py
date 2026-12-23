"""API admin del pack inmobiliario para el panel (ADR-0077/0079, HU-INMO-11).

Montada en `/api/v1/pack/inmobiliario`. Cubre el inventario (lista con filtros, ficha, alta y edición, estado, pin en el
mapa y fotos), la importación CSV con vista previa, los asesores y las captaciones por validar (aprobar o rechazar).

Permisos (sub-secciones del pack, ADR-0063): `pack_inmobiliario:inventario` y `pack_inmobiliario:captaciones`; las que
cambian algo exigen escritura. Un colaborador que NO es propietario ve las captaciones que son suyas o aún no tienen asesor
(design.md «Panel»). El negocio sale SIEMPRE del principal (`get_principal`), nunca del cuerpo.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, File, Query, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import select, text

from core import almacenamiento
from core.api.deps import Principal, es_owner_o_master, require
from core.api.errors import ApiError
from core.api.pagination import Page, PageParams, build_page, page_params
from core.db.models import Admin
from core.db.session import get_session
from core.qa.contrato_importacion import TOPE_BYTES
from core.shared.audit import record_audit
from core.shared.tenant import tenant_slug
from pack_inmobiliario import captaciones, importacion, inventario
from pack_inmobiliario.config import InmobiliarioConfig
from pack_inmobiliario.inventario import InventarioError
from pack_inmobiliario.inventario import _tenant as _tenant_id
from pack_inmobiliario.models import (
    ESTADOS_COMERCIALES,
    OPERACIONES,
    Captacion,
    Inmueble,
    Medio,
)

PLUGIN_ID = "pack_inmobiliario"
SECCION_INVENTARIO = "pack_inmobiliario:inventario"
SECCION_CAPTACIONES = "pack_inmobiliario:captaciones"
router = APIRouter(prefix="/api/v1/pack/inmobiliario", tags=["pack · inmobiliario"])

_ESTADOS_HTTP = {
    "inmueble_inexistente": 404,
    "captacion_inexistente": 404,
    "medio_inexistente": 404,
    "codigo_duplicado": 409,
    "conflicto": 409,
    "estado_invalido": 409,
    "captacion_cerrada": 409,
    "archivo_muy_grande": 413,
}


def _error(exc: InventarioError) -> ApiError:
    return ApiError(_ESTADOS_HTTP.get(exc.codigo, 422), exc.codigo, str(exc))


# ------------------------------------------------------------------ esquemas
class FotoOut(BaseModel):
    id: uuid.UUID
    url: str
    orden: int
    es_portada: bool
    tipo: str


class InmuebleResumen(BaseModel):
    id: uuid.UUID
    codigo: str
    operacion: str
    tipo: str
    estado_comercial: str
    titulo: str | None
    barrio_texto: str | None
    ciudad: str | None
    precio_venta: Decimal | None
    canon_mensual: Decimal | None
    habitaciones: int | None
    area_construida_m2: Decimal | None
    ubicacion_confirmada: bool
    tiene_ubicacion: bool
    asesor_admin_id: uuid.UUID | None
    portada_url: str | None = None


class InmuebleOut(InmuebleResumen):
    estado_fisico: str | None
    valor_administracion: Decimal | None
    moneda: str
    banos: Decimal | None
    area_privada_m2: Decimal | None
    area_lote_m2: Decimal | None
    estrato: int | None
    parqueaderos: int | None
    piso: int | None
    antiguedad_anios: int | None
    precio_cierre: Decimal | None
    cerrado_at: datetime | None
    caracteristicas: list[str]
    descripcion: str | None
    direccion: str | None
    lat: float | None
    lng: float | None
    ubicacion_fuente: str | None
    ubicacion_precision: str | None
    ubicacion_confirmada_at: datetime | None
    propietario_customer_id: uuid.UUID | None
    captacion_id: uuid.UUID | None
    publicado_at: datetime | None
    updated_at: datetime
    fotos: list[FotoOut]


class InmuebleIn(BaseModel):
    """Alta y edición: solo los campos editables; el estado y el pin tienen sus propias rutas."""

    codigo: str | None = Field(default=None, max_length=40)
    operacion: Literal["venta", "arriendo", "venta_arriendo"] | None = None
    tipo: str | None = None
    estado_fisico: str | None = None
    precio_venta: Decimal | None = Field(default=None, gt=0)
    canon_mensual: Decimal | None = Field(default=None, gt=0)
    valor_administracion: Decimal | None = Field(default=None, ge=0)
    habitaciones: int | None = Field(default=None, ge=0)
    banos: Decimal | None = Field(default=None, ge=0)
    area_construida_m2: Decimal | None = Field(default=None, gt=0)
    area_privada_m2: Decimal | None = Field(default=None, gt=0)
    area_lote_m2: Decimal | None = Field(default=None, gt=0)
    estrato: int | None = Field(default=None, ge=1, le=6)
    parqueaderos: int | None = Field(default=None, ge=0)
    piso: int | None = None
    antiguedad_anios: int | None = Field(default=None, ge=0)
    precio_cierre: Decimal | None = Field(default=None, gt=0)  # al pasar a arrendado o vendido (opcional)
    cerrado_at: datetime | None = None
    caracteristicas: list[str] | None = None
    titulo: str | None = None
    descripcion: str | None = None
    direccion: str | None = None
    barrio_texto: str | None = None
    ciudad: str | None = None
    propietario_customer_id: uuid.UUID | None = None
    asesor_admin_id: uuid.UUID | None = None


class EstadoIn(BaseModel):
    estado: Literal["borrador", "en_validacion", "publicado", "reservado", "arrendado", "vendido", "retirado"]


class UbicacionIn(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)


class ResumenInventario(BaseModel):
    por_estado: dict[str, int]
    total: int
    sin_ubicacion: int


class AsesorOut(BaseModel):
    id: uuid.UUID
    admin_id: uuid.UUID
    nombre: str
    email: str
    operaciones: list[str]
    activo: bool
    inmuebles: int


class OpcionesInventario(BaseModel):
    operaciones: list[str]
    estados: list[str]
    tipos: list[str]
    caracteristicas: list[str]
    asesores: list[AsesorOut]


class ErrorFilaOut(BaseModel):
    fila: int
    codigo: str | None
    columna: str | None
    mensaje: str


class AdvertenciaFilaOut(BaseModel):
    fila: int
    codigo: str
    operacion: str
    precio_m2: int
    mediana_m2: int
    mensaje: str


class ReporteImportacionOut(BaseModel):
    total: int
    nuevos: int
    actualizados: int
    sin_cambios: int
    invalidas: int
    errores: list[ErrorFilaOut]
    errores_omitidos: int
    advertencias: list[AdvertenciaFilaOut] = []  # precios por m² atípicos (HU-INMO-41): no bloquean la fila
    columnas_ignoradas: list[str]
    aplicado: bool


class CaptacionOut(BaseModel):
    id: uuid.UUID
    canal: str
    estado: str
    datos: dict[str, Any]
    fotos: list[str]
    inmueble_id: uuid.UUID | None
    asesor_admin_id: uuid.UUID | None
    motivo_rechazo: str | None
    created_at: datetime
    revisada_at: datetime | None


class ValidacionesOut(BaseModel):
    ubicacion: bool
    fotos: int
    duplicados: list[dict[str, Any]]


class CaptacionDetalle(CaptacionOut):
    validaciones: ValidacionesOut


class CaptacionIn(BaseModel):
    datos: InmuebleIn
    propietario_customer_id: uuid.UUID | None = None
    lat: float | None = Field(default=None, ge=-90, le=90)
    lng: float | None = Field(default=None, ge=-180, le=180)


class RechazoIn(BaseModel):
    motivo: str = Field(min_length=1, max_length=500)


class AprobacionOut(BaseModel):
    inmueble_id: uuid.UUID


# ------------------------------------------------------------------ conversiones
def _resumen(i: Inmueble, portada: str | None = None) -> dict[str, Any]:
    return {
        "id": i.id,
        "codigo": i.codigo,
        "operacion": i.operacion,
        "tipo": i.tipo,
        "estado_comercial": i.estado_comercial,
        "titulo": i.titulo,
        "barrio_texto": i.barrio_texto,
        "ciudad": i.ciudad,
        "precio_venta": i.precio_venta,
        "canon_mensual": i.canon_mensual,
        "habitaciones": i.habitaciones,
        "area_construida_m2": i.area_construida_m2,
        "ubicacion_confirmada": i.ubicacion_confirmada_at is not None,
        "tiene_ubicacion": i.lat is not None,
        "asesor_admin_id": i.asesor_admin_id,
        "portada_url": portada,
    }


def _foto(m: Medio, slug: str | None) -> FotoOut | None:
    """`None` si el archivo no es de la carpeta del inmueble: no se firma."""
    if m.tipo == "video_url":
        url = m.storage_key
    elif inventario.archivo_de("inmueble", m.storage_key, slug, m.inmueble_id):
        url = almacenamiento.url(m.storage_key)
    else:
        return None
    return FotoOut(id=m.id, url=url, orden=m.orden, es_portada=m.es_portada, tipo=m.tipo)


async def _detalle(inmueble_id: uuid.UUID) -> InmuebleOut:
    i = await inventario.obtener_inmueble(inmueble_id)
    medios = await inventario.listar_medios(inmueble_id)
    slug = await tenant_slug(_tenant_id())
    fotos = [f for m in medios if (f := _foto(m, slug)) is not None]
    portada = next((f.url for f in fotos if f.es_portada), fotos[0].url if fotos else None)
    return InmuebleOut(
        **_resumen(i, portada),
        estado_fisico=i.estado_fisico,
        valor_administracion=i.valor_administracion,
        moneda=i.moneda,
        banos=i.banos,
        area_privada_m2=i.area_privada_m2,
        area_lote_m2=i.area_lote_m2,
        estrato=i.estrato,
        parqueaderos=i.parqueaderos,
        piso=i.piso,
        antiguedad_anios=i.antiguedad_anios,
        precio_cierre=i.precio_cierre,
        cerrado_at=i.cerrado_at,
        caracteristicas=list(i.caracteristicas or []),
        descripcion=i.descripcion,
        direccion=i.direccion,
        lat=i.lat,
        lng=i.lng,
        ubicacion_fuente=i.ubicacion_fuente,
        ubicacion_precision=i.ubicacion_precision,
        ubicacion_confirmada_at=i.ubicacion_confirmada_at,
        propietario_customer_id=i.propietario_customer_id,
        captacion_id=i.captacion_id,
        publicado_at=i.publicado_at,
        updated_at=i.updated_at,
        fotos=fotos,
    )


def _captacion(c: Captacion, slug: str | None) -> dict[str, Any]:
    return {
        "id": c.id,
        "canal": c.canal,
        "estado": c.estado,
        "datos": c.datos,
        # Solo se firman claves de la carpeta de ESTA captación: firmar es la única frontera del servidor de archivos.
        "fotos": [almacenamiento.url(k) for k in c.fotos if inventario.archivo_de("captacion", k, slug, c.id)],
        "inmueble_id": c.inmueble_id,
        "asesor_admin_id": c.asesor_admin_id,
        "motivo_rechazo": c.motivo_rechazo,
        "created_at": c.created_at,
        "revisada_at": c.revisada_at,
    }


async def _captacion_out(captacion_id: uuid.UUID) -> CaptacionOut:
    c = await captaciones.obtener_captacion(captacion_id)
    return CaptacionOut(**_captacion(c, await tenant_slug(_tenant_id())))


def _tenant(principal: Principal) -> uuid.UUID:
    if principal.tenant_id is None:
        raise ApiError.forbidden("Selecciona un negocio.")
    return principal.tenant_id


def _visible_para(principal: Principal) -> uuid.UUID | None:
    """`None` = ve todo (propietario o master); si no, solo lo suyo (y lo sin asignar)."""
    return None if es_owner_o_master(principal) else principal.admin.id


def _solo_campos(cuerpo: BaseModel) -> dict[str, Any]:
    return cuerpo.model_dump(exclude_unset=True)


async def _config() -> InmobiliarioConfig:
    return await inventario._config(None)


# ------------------------------------------------------------------ inventario
@router.get("/inmuebles", response_model=Page[InmuebleResumen])
async def listar_inmuebles(
    principal: Annotated[Principal, Depends(require(SECCION_INVENTARIO))],
    params: Annotated[PageParams, Depends(page_params)],
    q: str | None = Query(default=None, max_length=80),
    operacion: str | None = None,
    estado: str | None = None,
    tipo: str | None = None,
    asesor_admin_id: uuid.UUID | None = None,
    sin_ubicacion: bool = False,
) -> Page[InmuebleResumen]:
    _tenant(principal)
    if operacion and operacion not in OPERACIONES:
        raise ApiError(422, "filtro_invalido", "Operación inválida.")
    if estado and estado not in ESTADOS_COMERCIALES:
        raise ApiError(422, "filtro_invalido", "Estado inválido.")
    filas, total = await inventario.buscar_inmuebles(
        operacion=operacion,
        estado=estado,
        tipo=tipo,
        asesor_admin_id=asesor_admin_id,
        q=q,
        sin_ubicacion=sin_ubicacion,
        limite=params.page_size,
        desplazamiento=params.offset,
    )
    portadas = await _portadas([f.id for f in filas])
    items = [InmuebleResumen(**_resumen(f, portadas.get(f.id))) for f in filas]
    return build_page(items, total, params)


async def _portadas(ids: list[uuid.UUID]) -> dict[uuid.UUID, str]:
    """URL firmada de la portada (o la primera foto) de cada inmueble de la página, en una sola consulta."""
    if not ids:
        return {}
    slug = await tenant_slug(_tenant_id())
    async with get_session() as session:
        medios = (
            await session.execute(
                select(Medio)
                .where(Medio.tenant_id == _tenant_id(), Medio.inmueble_id.in_(ids), Medio.tipo == "foto", Medio.deleted_at.is_(None))
                .order_by(Medio.es_portada.desc(), Medio.orden)
            )
        ).scalars()
        salida: dict[uuid.UUID, str] = {}
        for m in medios:
            if inventario.archivo_de("inmueble", m.storage_key, slug, m.inmueble_id):
                salida.setdefault(m.inmueble_id, almacenamiento.url(m.storage_key))
        return salida


@router.get("/inmuebles/resumen", response_model=ResumenInventario)
async def resumen_inventario(principal: Annotated[Principal, Depends(require(SECCION_INVENTARIO))]) -> ResumenInventario:
    _tenant(principal)
    por_estado = await inventario.conteo_por_estado()
    _filas, sin = await inventario.buscar_inmuebles(sin_ubicacion=True, limite=1)
    return ResumenInventario(por_estado=por_estado, total=sum(por_estado.values()), sin_ubicacion=sin)


@router.get("/opciones", response_model=OpcionesInventario)
async def opciones(principal: Annotated[Principal, Depends(require(SECCION_INVENTARIO))]) -> OpcionesInventario:
    _tenant(principal)
    cfg = await _config()
    return OpcionesInventario(
        operaciones=list(OPERACIONES),
        estados=list(ESTADOS_COMERCIALES),
        tipos=cfg.tipos_inmueble,
        caracteristicas=cfg.caracteristicas,
        asesores=await _asesores(),
    )


@router.get("/inmuebles/{inmueble_id}", response_model=InmuebleOut)
async def ver_inmueble(
    inmueble_id: uuid.UUID, principal: Annotated[Principal, Depends(require(SECCION_INVENTARIO))]
) -> InmuebleOut:
    _tenant(principal)
    try:
        return await _detalle(inmueble_id)
    except InventarioError as exc:
        raise _error(exc) from exc


@router.post("/inmuebles", response_model=InmuebleOut, status_code=201)
async def crear_inmueble(
    cuerpo: InmuebleIn, principal: Annotated[Principal, Depends(require(SECCION_INVENTARIO, write=True))]
) -> InmuebleOut:
    _tenant(principal)
    try:
        inmueble_id = await inventario.crear_inmueble(_solo_campos(cuerpo), actor_admin_id=principal.admin.id)
        return await _detalle(inmueble_id)
    except InventarioError as exc:
        raise _error(exc) from exc


@router.patch("/inmuebles/{inmueble_id}", response_model=InmuebleOut)
async def editar_inmueble(
    inmueble_id: uuid.UUID,
    cuerpo: InmuebleIn,
    principal: Annotated[Principal, Depends(require(SECCION_INVENTARIO, write=True))],
) -> InmuebleOut:
    _tenant(principal)
    try:
        await inventario.actualizar_inmueble(inmueble_id, _solo_campos(cuerpo), actor_admin_id=principal.admin.id)
        return await _detalle(inmueble_id)
    except InventarioError as exc:
        raise _error(exc) from exc


@router.put("/inmuebles/{inmueble_id}/estado", response_model=InmuebleOut)
async def cambiar_estado(
    inmueble_id: uuid.UUID,
    cuerpo: EstadoIn,
    principal: Annotated[Principal, Depends(require(SECCION_INVENTARIO, write=True))],
) -> InmuebleOut:
    _tenant(principal)
    try:
        await inventario.cambiar_estado(inmueble_id, cuerpo.estado, actor_admin_id=principal.admin.id)
        await record_audit(
            f"admin:{principal.admin.id}", "inmobiliario.inmueble_estado", input_data={"inmueble_id": str(inmueble_id), "estado": cuerpo.estado}
        )
        return await _detalle(inmueble_id)
    except InventarioError as exc:
        raise _error(exc) from exc


@router.put("/inmuebles/{inmueble_id}/ubicacion", response_model=InmuebleOut)
async def poner_pin(
    inmueble_id: uuid.UUID,
    cuerpo: UbicacionIn,
    principal: Annotated[Principal, Depends(require(SECCION_INVENTARIO, write=True))],
) -> InmuebleOut:
    """El asesor pone el pin: queda `ubicacion_fuente = 'panel'` y confirmada."""
    _tenant(principal)
    try:
        await inventario.fijar_ubicacion(inmueble_id, cuerpo.lat, cuerpo.lng, actor_admin_id=principal.admin.id)
        return await _detalle(inmueble_id)
    except InventarioError as exc:
        raise _error(exc) from exc


@router.post("/inmuebles/{inmueble_id}/fotos", response_model=InmuebleOut, status_code=201)
async def subir_foto(
    inmueble_id: uuid.UUID,
    file: Annotated[UploadFile, File()],
    principal: Annotated[Principal, Depends(require(SECCION_INVENTARIO, write=True))],
) -> InmuebleOut:
    """Foto del inmueble: se valida (tipo y magic bytes) y se guarda bajo `<slug>/inmuebles/<id>/`."""
    _tenant(principal)
    try:
        await inventario.obtener_inmueble(inmueble_id)  # 404 antes de escribir el archivo
        maximo = almacenamiento.PERFILES["inmueble"].max_bytes
        contenido = await file.read(maximo + 1)
        async with get_session() as session:
            slug = (await session.execute(text("select slug from tenants where id = :t"), {"t": principal.tenant_id})).scalar_one()
        try:
            ref = almacenamiento.guardar(
                "inmueble", contenido, mimetype=file.content_type, tenant_slug=slug, subcarpeta=str(inmueble_id), nombre=file.filename
            )
        except almacenamiento.StorageInvalido as exc:
            raise ApiError.bad_request(str(exc), exc.codigo) from exc
        existentes = await inventario.listar_medios(inmueble_id)
        await inventario.agregar_medio(
            inmueble_id,
            tipo="foto",
            storage_key=ref.key,
            orden=len(existentes),
            es_portada=not any(m.es_portada for m in existentes),
        )
        return await _detalle(inmueble_id)
    except InventarioError as exc:
        raise _error(exc) from exc


@router.put("/inmuebles/{inmueble_id}/fotos/{medio_id}/portada", response_model=InmuebleOut)
async def foto_de_portada(
    inmueble_id: uuid.UUID,
    medio_id: uuid.UUID,
    principal: Annotated[Principal, Depends(require(SECCION_INVENTARIO, write=True))],
) -> InmuebleOut:
    _tenant(principal)
    try:
        await inventario.fijar_portada(inmueble_id, medio_id)
        return await _detalle(inmueble_id)
    except InventarioError as exc:
        raise _error(exc) from exc


@router.delete("/inmuebles/{inmueble_id}/fotos/{medio_id}", response_model=InmuebleOut)
async def quitar_foto(
    inmueble_id: uuid.UUID,
    medio_id: uuid.UUID,
    principal: Annotated[Principal, Depends(require(SECCION_INVENTARIO, write=True))],
) -> InmuebleOut:
    """Quita la foto del inmueble (borrado lógico: el archivo se conserva)."""
    _tenant(principal)
    try:
        await inventario.quitar_medio(inmueble_id, medio_id)
        return await _detalle(inmueble_id)
    except InventarioError as exc:
        raise _error(exc) from exc


# ------------------------------------------------------------------ importación
def _reporte(r: importacion.ReporteImportacion) -> ReporteImportacionOut:
    return ReporteImportacionOut(
        total=r.total,
        nuevos=r.nuevos,
        actualizados=r.actualizados,
        sin_cambios=r.sin_cambios,
        invalidas=r.invalidas,
        errores=[ErrorFilaOut(**e.__dict__) for e in r.errores[: importacion.TOPE_ERRORES_MOSTRADOS]],
        errores_omitidos=max(0, len(r.errores) - importacion.TOPE_ERRORES_MOSTRADOS),
        advertencias=[AdvertenciaFilaOut(**a.__dict__) for a in r.advertencias[: importacion.TOPE_ERRORES_MOSTRADOS]],
        columnas_ignoradas=r.ignoradas,
        aplicado=r.aplicado,
    )


async def _leer_archivo(file: UploadFile) -> bytes:
    return await file.read(TOPE_BYTES + 1)


@router.get(
    "/importacion/plantilla.csv",
    response_class=Response,
    responses={200: {"content": {"text/csv": {"schema": {"type": "string"}}}, "description": "Plantilla CSV."}},
)
async def plantilla(principal: Annotated[Principal, Depends(require(SECCION_INVENTARIO))]) -> Response:

    _tenant(principal)
    return Response(
        importacion.plantilla_csv(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="plantilla-inmuebles.csv"'},
    )


@router.post("/importacion/vista-previa", response_model=ReporteImportacionOut)
async def vista_previa(
    file: Annotated[UploadFile, File()],
    principal: Annotated[Principal, Depends(require(SECCION_INVENTARIO, write=True))],
) -> ReporteImportacionOut:
    """Valida el CSV fila por fila y dice qué se crearía, qué se actualizaría y qué filas están mal. No escribe."""
    _tenant(principal)
    try:
        return _reporte(await importacion.previsualizar(await _leer_archivo(file), actor_admin_id=principal.admin.id))
    except InventarioError as exc:
        raise _error(exc) from exc


@router.post("/importacion", response_model=ReporteImportacionOut)
async def importar(
    file: Annotated[UploadFile, File()],
    principal: Annotated[Principal, Depends(require(SECCION_INVENTARIO, write=True))],
) -> ReporteImportacionOut:
    """Importa las filas válidas (idempotente por `codigo`) e informa las inválidas una por una."""
    _tenant(principal)
    try:
        reporte = await importacion.importar(await _leer_archivo(file), actor_admin_id=principal.admin.id)
    except InventarioError as exc:
        raise _error(exc) from exc
    await record_audit(
        f"admin:{principal.admin.id}",
        "inmobiliario.importacion",
        output_data={"nuevos": reporte.nuevos, "actualizados": reporte.actualizados, "invalidas": reporte.invalidas},
    )
    return _reporte(reporte)


# ------------------------------------------------------------------ asesores
async def _asesores() -> list[AsesorOut]:
    asesores = await inventario.listar_asesores(solo_activos=False)
    if not asesores:
        return []
    async with get_session() as session:
        admins = {
            a.id: a
            for a in (await session.execute(select(Admin).where(Admin.id.in_([x.admin_id for x in asesores])))).scalars()
        }
        filas = await session.execute(
            text(
                "select asesor_admin_id, count(*) from pack_inmobiliario_inmuebles "
                "where tenant_id = :t and deleted_at is null and asesor_admin_id is not null group by 1"
            ),
            {"t": _tenant_id()},
        )
        conteos = {fila[0]: int(fila[1]) for fila in filas.all()}
    return [
        AsesorOut(
            id=a.id,
            admin_id=a.admin_id,
            nombre=(admins[a.admin_id].nombre if a.admin_id in admins else "") or (admins[a.admin_id].email if a.admin_id in admins else ""),
            email=admins[a.admin_id].email if a.admin_id in admins else "",
            operaciones=list(a.operaciones or []),
            activo=a.activo,
            inmuebles=conteos.get(a.admin_id, 0),
        )
        for a in asesores
    ]


@router.get("/asesores", response_model=list[AsesorOut])
async def listar_asesores(principal: Annotated[Principal, Depends(require(SECCION_INVENTARIO))]) -> list[AsesorOut]:
    _tenant(principal)
    return await _asesores()


# ------------------------------------------------------------------ captaciones
@router.get("/captaciones", response_model=Page[CaptacionOut])
async def listar_captaciones(
    principal: Annotated[Principal, Depends(require(SECCION_CAPTACIONES))],
    params: Annotated[PageParams, Depends(page_params)],
    estado: str | None = "por_validar",
) -> Page[CaptacionOut]:
    _tenant(principal)
    try:
        filas, total = await captaciones.buscar_captaciones(
            estado=estado, asesor_admin_id=_visible_para(principal), limite=params.page_size, desplazamiento=params.offset
        )
    except InventarioError as exc:
        raise _error(exc) from exc
    slug = await tenant_slug(_tenant_id())
    return build_page([CaptacionOut(**_captacion(c, slug)) for c in filas], total, params)


async def _visible(principal: Principal, captacion_id: uuid.UUID) -> Captacion:
    try:
        c = await captaciones.obtener_captacion(captacion_id)
    except InventarioError as exc:
        raise _error(exc) from exc
    mio = _visible_para(principal)
    if mio is not None and c.asesor_admin_id not in (None, mio):
        raise ApiError.not_found("La captación no existe en este negocio.")
    return c


@router.get("/captaciones/{captacion_id}", response_model=CaptacionDetalle)
async def ver_captacion(
    captacion_id: uuid.UUID, principal: Annotated[Principal, Depends(require(SECCION_CAPTACIONES))]
) -> CaptacionDetalle:
    _tenant(principal)
    c = await _visible(principal, captacion_id)
    validaciones = await captaciones.validaciones_de(captacion_id)
    return CaptacionDetalle(**_captacion(c, await tenant_slug(_tenant_id())), validaciones=ValidacionesOut(**validaciones))


@router.post("/captaciones", response_model=CaptacionOut, status_code=201)
async def crear_captacion(
    cuerpo: CaptacionIn, principal: Annotated[Principal, Depends(require(SECCION_CAPTACIONES, write=True))]
) -> CaptacionOut:
    _tenant(principal)
    datos = {k: (str(v) if isinstance(v, Decimal | uuid.UUID) else v) for k, v in _solo_campos(cuerpo.datos).items()}
    datos.pop("codigo", None)
    if cuerpo.lat is not None and cuerpo.lng is not None:
        datos["lat"], datos["lng"] = cuerpo.lat, cuerpo.lng
    try:
        captacion_id = await captaciones.crear_captacion(
            datos, propietario_customer_id=cuerpo.propietario_customer_id, actor_admin_id=principal.admin.id
        )
        return await _captacion_out(captacion_id)
    except InventarioError as exc:
        raise _error(exc) from exc


@router.post("/captaciones/{captacion_id}/fotos", response_model=CaptacionOut, status_code=201)
async def foto_de_captacion(
    captacion_id: uuid.UUID,
    file: Annotated[UploadFile, File()],
    principal: Annotated[Principal, Depends(require(SECCION_CAPTACIONES, write=True))],
) -> CaptacionOut:
    _tenant(principal)
    await _visible(principal, captacion_id)
    maximo = almacenamiento.PERFILES["captacion"].max_bytes
    contenido = await file.read(maximo + 1)
    try:
        await captaciones.agregar_foto(captacion_id, contenido=contenido, mimetype=file.content_type, nombre=file.filename)
    except InventarioError as exc:
        raise _error(exc) from exc
    return await _captacion_out(captacion_id)


@router.post("/captaciones/{captacion_id}/aprobar", response_model=AprobacionOut)
async def aprobar_captacion(
    captacion_id: uuid.UUID, principal: Annotated[Principal, Depends(require(SECCION_CAPTACIONES, write=True))]
) -> AprobacionOut:
    """Crea el inmueble en `borrador` con sus fotos y emite `captacion_aprobada`. Acción humana: el asistente no la ve."""
    _tenant(principal)
    await _visible(principal, captacion_id)
    try:
        inmueble_id = await captaciones.aprobar(captacion_id, actor_admin_id=principal.admin.id)
    except InventarioError as exc:
        raise _error(exc) from exc
    await record_audit(
        f"admin:{principal.admin.id}",
        "inmobiliario.captacion_aprobada",
        input_data={"captacion_id": str(captacion_id)},
        output_data={"inmueble_id": str(inmueble_id)},
    )
    return AprobacionOut(inmueble_id=inmueble_id)


@router.post("/captaciones/{captacion_id}/rechazar", response_model=CaptacionOut)
async def rechazar_captacion(
    captacion_id: uuid.UUID,
    cuerpo: RechazoIn,
    principal: Annotated[Principal, Depends(require(SECCION_CAPTACIONES, write=True))],
) -> CaptacionOut:
    _tenant(principal)
    await _visible(principal, captacion_id)
    try:
        await captaciones.rechazar(captacion_id, cuerpo.motivo, actor_admin_id=principal.admin.id)
    except InventarioError as exc:
        raise _error(exc) from exc
    await record_audit(
        f"admin:{principal.admin.id}", "inmobiliario.captacion_rechazada", input_data={"captacion_id": str(captacion_id)}
    )
    return await _captacion_out(captacion_id)
