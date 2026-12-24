"""Rutas públicas de la tienda: configuración publicada, catálogo, producto, foto y logo (HU-TDA-02 y 03, ADR-0235 §3-4).

Solo lectura y sin sesión. Reglas de esta superficie:

- **El negocio sale solo de la dirección.** `resolver_tienda` es el único punto que la traduce, con
  `storefront_resolve` (HU-TDA-04). La dirección no es el slug: los archivos se abren con el slug del negocio resuelto.
- **Una dirección anterior sigue abriendo**, para no romper una foto ya compartida; `/resolver` dice a cuál ir.
- **Un solo 404.** Dirección inexistente, tienda en borrador, pausada o retirada, negocio suspendido o sin Comercio y
  tienda apagada en la plataforma responden igual, y todos suman al mismo cupo de fallos de la IP.
- **La mora no cierra la vitrina** (D-SPEC-63-5): quien la retira, a los 30 días, es el cron.
- **Cada visita se cuenta por tienda e IP.** La tienda llama desde un solo servidor: debe reenviar
  `X-Forwarded-For` completa, o todas las visitas compartirían un cupo.
- La caché es solo HTTP y corta: pausar la tienda tarda, como mucho, `CACHE_CATALOGO` en verse. Una
  foto ya descargada puede seguir en el navegador lo que dure `CACHE_FOTO`.
"""

from __future__ import annotations

import hashlib
import ipaddress
import uuid
from dataclasses import dataclass
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import text
from starlette.concurrency import run_in_threadpool

from core import almacenamiento
from core.almacenamiento.metadatos import sin_metadatos
from core.config import get_settings
from core.db.session import get_session
from core.security import rate_limit
from core.security.login_lockout import client_ip
from core.shared.logger import get_logger
from core.shared.tenant import tenant_scope, tenant_slug
from pack_commerce.foto_pedido import moneda_del_negocio
from pack_commerce.fotos import key_foto_valida

from . import catalogo, direccion, logo, servicio
from .configuracion import ConfigTienda, leer

log = get_logger(__name__)
router = APIRouter(prefix=catalogo.PREFIJO, tags=["public · tienda"])

PACK_ID = "pack_commerce"

_VENTANA_S = 60
_LECTURAS = 240  # por tienda e IP; holgado porque los celulares comparten IP de salida
_FOTOS = 900  # aparte: una sola página pide decenas
_FALLOS = 30  # direcciones que no abren, por IP
_CONOCIDA_S = 900

CACHE_CATALOGO = "public, max-age=60"
CACHE_FOTO = "public, max-age=3600"

_TIPOS_DE_FOTO = {".jpg": "image/jpeg", ".png": "image/png", ".webp": "image/webp", ".gif": "image/gif"}


@dataclass(frozen=True)
class TiendaAbierta:
    tenant_id: uuid.UUID
    tienda_id: uuid.UUID
    version_id: uuid.UUID
    subdominio: str  # el vigente, aunque se haya entrado por uno anterior
    config: ConfigTienda
    asistente_url: str | None = None


class TiendaPublica(BaseModel):
    subdominio: str
    tienda_id: uuid.UUID
    version_id: uuid.UUID
    logo_url: str | None
    redirige_a: str | None = Field(
        default=None,
        description="Se entró por una dirección anterior: URL vigente, sin barra final. Se le agrega la ruta pedida.",
    )
    asistente_url: str | None = Field(
        default=None, description="Página del chat para incrustar. Sin ella no se muestra el botón, aunque `config` lo pida."
    )
    config: ConfigTienda


def _no_existe() -> HTTPException:
    return HTTPException(404, detail="not_found", headers={"Cache-Control": "no-store"})


def _demasiadas() -> HTTPException:
    return HTTPException(
        429, detail="rate_limited", headers={"Cache-Control": "no-store", "Retry-After": str(_VENTANA_S)}
    )


# ------------------------------------------------------------------ de la dirección a la tienda
def subdominio_de(host: str) -> str | None:
    """`negocio` o su host según `TIENDA_URL` → `negocio`. Otro dominio o un nombre mal formado → `None`."""
    nombre = host.strip().lower().rsplit(":", 1)[0].removesuffix(".")
    _, _, dominio = get_settings().tienda_url.partition("{subdominio}.")
    if dominio:
        nombre = nombre.removesuffix(f".{dominio.rsplit(':', 1)[0]}")
    return nombre if direccion.ETIQUETA.fullmatch(nombre) else None


async def resolver_tienda(subdominio: str, *, con_chat: bool = False) -> TiendaAbierta | None:
    """La tienda publicada de esa dirección, o `None` si por cualquier motivo no se puede mostrar.

    `con_chat` busca además la página del asistente: solo la pide `/resolver`, no cada foto."""
    from core.agents.instalaciones_agente import packs_del_negocio

    if not get_settings().tienda_enabled:
        return None
    async with get_session() as session:  # sin negocio todavía: solo negocios activos y tiendas vivas
        fila = (
            await session.execute(
                text("select tenant_id, status, subdominio from storefront_resolve(:s)"), {"s": subdominio}
            )
        ).one_or_none()
    if fila is None or fila.status != "publicada":
        return None
    tenant_id = fila.tenant_id
    async with tenant_scope(tenant_id):
        estado = await servicio.estado(tenant_id)
        if estado.tienda is None or estado.tienda.status != "publicada" or estado.publicada is None:
            return None
        if PACK_ID not in await packs_del_negocio(tenant_id):
            return None
        return TiendaAbierta(
            tenant_id=tenant_id,
            tienda_id=estado.tienda.id,
            version_id=estado.publicada.id,
            subdominio=fila.subdominio,
            config=leer(estado.publicada.config, estado.publicada.schema_version),
            asistente_url=await servicio.url_del_chat(tenant_id, estado) if con_chat else None,
        )


def _origen(ip: str) -> str:
    """La IP para los cupos. Una conexión IPv6 recibe un bloque /64 entero: cuenta como una sola."""
    try:
        v6 = ipaddress.IPv6Address(ip)
    except ValueError:
        return ip
    return str(ipaddress.IPv6Network((v6, 64), strict=False).network_address)


async def _abrir(request: Request, host: str, *, cupo: str, limite: int, con_chat: bool = False) -> TiendaAbierta:
    """Cuenta la visita antes de tocar la base y abre la tienda, o levanta 429 o el 404 único."""
    ip = _origen(client_ip(request))
    subdominio = subdominio_de(host)
    fallos = rate_limit.Bucket(f"rl:tienda:fallos:{ip}", _FALLOS, _VENTANA_S)
    # Lo que no puede ser una dirección no entra a la clave: el texto es del visitante.
    visita = rate_limit.Bucket(f"rl:tienda:{cupo}:{subdominio or '!'}:{ip}", limite, _VENTANA_S)
    conocida = f"rl:tienda:conocida:{subdominio}" if subdominio else None
    if await rate_limit.hit(visita, guards=(fallos,), known_key=conocida, name="tienda"):
        raise _demasiadas()
    tienda = await resolver_tienda(subdominio, con_chat=con_chat) if subdominio else None
    if tienda is None or conocida is None:
        # Con el cupo lleno, 429 también aquí: una tienda recién cerrada sigue «conocida» y un 404 la delataría.
        raise _demasiadas() if await rate_limit.hit(fallos, name="tienda_fallos") else _no_existe()
    await rate_limit.remember(conocida, _CONOCIDA_S, name="tienda")
    return tienda


async def _por_ruta(request: Request, subdominio: str) -> TiendaAbierta:
    return await _abrir(request, subdominio, cupo="leer", limite=_LECTURAS)


async def _por_ruta_foto(request: Request, subdominio: str) -> TiendaAbierta:
    return await _abrir(request, subdominio, cupo="fotos", limite=_FOTOS)


_Tienda = Annotated[TiendaAbierta, Depends(_por_ruta)]

_404: dict[int | str, dict[str, Any]] = {404: {"description": "`not_found`: no hay nada publicado en esa dirección."}}


# ------------------------------------------------------------------ rutas
@router.get("/resolver", response_model=TiendaPublica, responses=_404)
async def resolver(
    request: Request, response: Response, host: Annotated[str, Query(min_length=1, max_length=260)]
) -> TiendaPublica:
    """La configuración publicada de la tienda de `host`. No incluye las secciones que el dueño ocultó."""
    t = await _abrir(request, host, cupo="leer", limite=_LECTURAS, con_chat=True)
    anterior = subdominio_de(host) != t.subdominio
    response.headers["Cache-Control"] = "no-store" if anterior else CACHE_CATALOGO
    visibles = [b for b in t.config.bloques if b.visible]
    return TiendaPublica(
        subdominio=t.subdominio,
        tienda_id=t.tienda_id,
        version_id=t.version_id,
        logo_url=f"{catalogo.PREFIJO}/{t.subdominio}/logo?v={t.config.marca.logo[:12]}" if t.config.marca.logo else None,
        redirige_a=direccion.url_de(t.subdominio) if anterior else None,
        asistente_url=t.asistente_url,
        config=t.config.model_copy(update={"bloques": visibles}),
    )


@router.get("/{subdominio}/catalogo", response_model=catalogo.CatalogoPublico, responses=_404)
async def ver_catalogo(
    t: _Tienda,
    response: Response,
    categoria: Annotated[uuid.UUID | None, Query(description="Incluye sus subcategorías.")] = None,
    ids: Annotated[
        list[uuid.UUID] | None,
        Query(max_length=24, description="Solo estos productos, en este orden. Los que no existan se omiten."),
    ] = None,
    orden: Annotated[catalogo.Orden | None, Query(description="Por defecto, el de la tienda.")] = None,
    limit: Annotated[int, Query(ge=1, le=48)] = 24,
    cursor: Annotated[str | None, Query(max_length=2_000)] = None,
) -> catalogo.CatalogoPublico:
    """Una página de productos con precio y disponibilidad. El precio es informativo: manda el del checkout."""
    async with tenant_scope(t.tenant_id):
        visibles = await catalogo.categorias(t.tenant_id)
        try:
            productos, siguiente = await catalogo.listar(
                t.tenant_id,
                t.subdominio,
                orden=orden or t.config.catalogo.orden,
                mostrar_agotados=t.config.catalogo.mostrar_agotados,
                limite=limit,
                visibles=visibles,
                categoria_id=categoria,
                ids=ids,
                cursor=cursor,
            )
        except catalogo.CursorInvalido as exc:
            raise HTTPException(400, detail="cursor_invalido", headers={"Cache-Control": "no-store"}) from exc
        moneda = await moneda_del_negocio()
    response.headers["Cache-Control"] = CACHE_CATALOGO
    return catalogo.CatalogoPublico(moneda=moneda, categorias=visibles, productos=productos, siguiente=siguiente)


@router.get("/{subdominio}/productos/{producto_id}", response_model=catalogo.ProductoDetallePublico, responses=_404)
async def ver_producto(t: _Tienda, producto_id: uuid.UUID, response: Response) -> catalogo.ProductoDetallePublico:
    """Un producto. Agotado también se muestra, para no romper un enlace compartido."""
    async with tenant_scope(t.tenant_id):
        visibles = await catalogo.categorias(t.tenant_id)
        producto = await catalogo.ver_producto(t.tenant_id, t.subdominio, producto_id, visibles)
        if producto is None:
            raise _no_existe()
        moneda = await moneda_del_negocio()
    response.headers["Cache-Control"] = CACHE_CATALOGO
    return catalogo.ProductoDetallePublico(moneda=moneda, producto=producto)


def _leer_foto(key: str, slug: str) -> tuple[bytes, str] | None:
    """La foto sin metadatos y su tipo. `slug` es la carpeta del negocio: una clave de otro no abre nada."""
    if not key_foto_valida(key, slug):
        return None
    ruta = almacenamiento.abrir(key, dentro_de=almacenamiento.carpeta_de("producto", slug))
    tipo = _TIPOS_DE_FOTO.get(ruta.suffix.lower()) if ruta else None
    if ruta is None or tipo is None:
        return None
    try:
        return sin_metadatos(ruta.read_bytes()), tipo
    except (OSError, ValueError):
        log.warning("tienda_foto_ilegible", key=key)
        return None


@router.get("/{subdominio}/fotos/{producto_id}", response_class=Response, responses=_404)
async def ver_foto(
    request: Request, t: Annotated[TiendaAbierta, Depends(_por_ruta_foto)], producto_id: uuid.UUID
) -> Response:
    """La foto vigente del producto. La dirección no vence; `v` solo renueva la caché y aquí se ignora."""
    async with tenant_scope(t.tenant_id):
        key = await catalogo.clave_de_foto(t.tenant_id, producto_id)
        slug = await tenant_slug(t.tenant_id)
    etag = f'"{hashlib.sha256((key or "").encode()).hexdigest()[:24]}"'
    cabeceras = {"Cache-Control": CACHE_FOTO, "ETag": etag, "X-Content-Type-Options": "nosniff"}
    if key and request.headers.get("if-none-match") == etag:  # cada foto subida estrena clave: no hay que leerla
        return Response(status_code=304, headers=cabeceras)
    foto = await run_in_threadpool(_leer_foto, key, slug) if key and slug else None
    if foto is None:
        raise _no_existe()
    contenido, tipo = foto
    return Response(contenido, media_type=tipo, headers=cabeceras)


def _leer_logo(slug: str, logo_id: str) -> tuple[bytes, str] | None:
    encontrado = logo.abrir(slug, logo_id)
    if encontrado is None:
        return None
    ruta, tipo = encontrado
    try:
        return ruta.read_bytes(), tipo  # se guardó ya sin metadatos
    except OSError:
        return None


@router.get("/{subdominio}/logo", response_class=Response, responses=_404)
async def ver_logo(request: Request, t: Annotated[TiendaAbierta, Depends(_por_ruta_foto)]) -> Response:
    """El logo de la versión publicada. `v` solo renueva la caché y aquí se ignora."""
    logo_id = t.config.marca.logo
    if logo_id is None:
        raise _no_existe()
    cabeceras = {"Cache-Control": CACHE_FOTO, "ETag": f'"{logo_id}"', "X-Content-Type-Options": "nosniff"}
    if request.headers.get("if-none-match") == cabeceras["ETag"]:
        return Response(status_code=304, headers=cabeceras)
    async with tenant_scope(t.tenant_id):
        slug = await tenant_slug(t.tenant_id)
    leido = await run_in_threadpool(_leer_logo, slug, logo_id) if slug else None
    if leido is None:
        raise _no_existe()
    return Response(leido[0], media_type=leido[1], headers=cabeceras)
