"""Rutas públicas de la tienda: configuración publicada, catálogo, fotos y compra (HU-TDA-02, 03 y 07, ADR-0235 §3-6).

Sin sesión. Solo `POST …/pedidos` crea pedidos, y `POST …/pedidos/pago` pide su link de pago. Reglas de esta superficie:

- **El negocio sale solo de la dirección.** `resolver_tienda` es el único punto que la traduce, con
  `storefront_resolve` (HU-TDA-04). La dirección no es el slug: los archivos se abren con el slug del negocio resuelto.
- **Una dirección anterior sigue abriendo**, para no romper una foto ya compartida; `/resolver` dice a cuál ir.
- **Pausada, solo responde por los pedidos ya hechos** (`…/pedidos/estado` y `…/pago`), y solo con su token.
- **Un solo 404.** Dirección inexistente, tienda en borrador, pausada o retirada, negocio suspendido o sin Comercio y
  tienda apagada en la plataforma responden igual, y todos suman al mismo cupo de fallos de la IP.
- **Con `X-Vista-Previa`, las rutas de lectura abren la versión que dice el token** (HU-TDA-11), publicada o no: sin compra
  ni chat y sin caché. Un token alterado o vencido da el mismo 404. Las rutas de compra y de pedidos no lo miran.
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
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field
from sqlalchemy import text
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect

from core import almacenamiento
from core.almacenamiento.metadatos import sin_metadatos
from core.api.errors import ApiError
from core.config import get_settings
from core.db.session import get_session
from core.security import rate_limit
from core.security.login_lockout import client_ip
from core.shared.logger import get_logger
from core.shared.tenant import tenant_scope, tenant_slug
from pack_commerce.foto_pedido import moneda_del_negocio
from pack_commerce.fotos import key_foto_valida

from . import (
    catalogo,
    checkout,
    direccion,
    logo,
    pedido_publico,
    servicio,
    transferencia,
    vista_previa,
)
from .configuracion import ConfigTienda, leer

log = get_logger(__name__)

class _CuerpoCorto(APIRoute):
    """FastAPI lee el cuerpo entero antes de mirar el cupo: aquí se corta mientras llega, sin creerle a `Content-Length`."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        atender = super().get_route_handler()

        async def con_tope(request: Request) -> Response:
            if request.method == "POST":
                cuerpo = bytearray()
                try:
                    async for parte in request.stream():
                        cuerpo.extend(parte)
                        if len(cuerpo) > _MAX_CUERPO:
                            raise ApiError(413, "cuerpo_muy_grande", "El pedido es demasiado grande.")
                except ClientDisconnect:
                    raise ApiError.bad_request("La conexión se cortó.", "conexion_cortada") from None
                request._body = bytes(cuerpo)
            return await atender(request)

        return con_tope


router = APIRouter(prefix=catalogo.PREFIJO, tags=["public · tienda"], route_class=_CuerpoCorto)

PACK_ID = "pack_commerce"

_VENTANA_S = 60
_LECTURAS = 240  # por tienda e IP; holgado porque los celulares comparten IP de salida
_FOTOS = 900  # aparte: una sola página pide decenas
_COTIZACIONES = 30
_MAX_CUERPO = 64 * 1024
_PEDIDOS = 10  # intentos de compra por tienda e IP en diez minutos
_PEDIDOS_VENTANA_S = 600
_TURNO_S = 45  # más que Turnstile (8 s) y la transacción
_FALLOS = 30  # direcciones que no abren, por IP
_DESCARGAS = 30  # facturas pedidas por tienda e IP en diez minutos
_PAGOS = 20  # links pedidos por tienda e IP en diez minutos: cada uno habla con la pasarela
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
    pausada: bool = False
    previa: bool = False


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
    marca_propia: bool = Field(description="Su plan quita la marca de la plataforma. Falso: el pie dice «Creada con SolversHub».")
    compra: checkout.CompraPublica | None = Field(
        default=None, description="Cómo se compra. Nulo: hoy la tienda es solo vitrina y no se muestra el carrito."
    )
    config: ConfigTienda


def _no_existe() -> HTTPException:
    return HTTPException(404, detail="not_found", headers={"Cache-Control": "no-store"})


def _demasiadas(espera_s: int = _VENTANA_S) -> HTTPException:
    return HTTPException(
        429, detail="rate_limited", headers={"Cache-Control": "no-store", "Retry-After": str(espera_s)}
    )


# ------------------------------------------------------------------ de la dirección a la tienda
def subdominio_de(host: str) -> str | None:
    """`negocio` o su host según `TIENDA_URL` → `negocio`. Otro dominio o un nombre mal formado → `None`."""
    nombre = host.strip().lower().rsplit(":", 1)[0].removesuffix(".")
    _, _, dominio = get_settings().tienda_url.partition("{subdominio}.")
    if dominio:
        nombre = nombre.removesuffix(f".{dominio.rsplit(':', 1)[0]}")
    return nombre if direccion.ETIQUETA.fullmatch(nombre) else None


async def resolver_tienda(
    subdominio: str, *, con_chat: bool = False, admite_pausada: bool = False
) -> TiendaAbierta | None:
    """La tienda publicada de esa dirección, o `None` si por cualquier motivo no se puede mostrar.

    `con_chat` busca además la página del asistente: solo la pide `/resolver`, no cada foto.
    `admite_pausada` es para quien ya compró: pausar deja de vender, pero su pedido sigue en pie."""
    from core.agents.instalaciones_agente import packs_del_negocio

    if not get_settings().tienda_enabled:
        return None
    async with get_session() as session:  # sin negocio todavía: solo negocios activos y tiendas vivas
        fila = (
            await session.execute(
                text("select tenant_id, status, subdominio from storefront_resolve(:s)"), {"s": subdominio}
            )
        ).one_or_none()
    abiertas = ("publicada", "pausada") if admite_pausada else ("publicada",)
    if fila is None or fila.status not in abiertas:
        return None
    tenant_id = fila.tenant_id
    async with tenant_scope(tenant_id):
        estado = await servicio.estado(tenant_id)
        if estado.tienda is None or estado.tienda.status not in abiertas or estado.publicada is None:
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
            pausada=estado.tienda.status == "pausada",
        )


async def resolver_previa(token: str) -> TiendaAbierta | None:
    """La versión de un enlace de vista previa, o `None` si no se puede mostrar."""
    from core.agents.instalaciones_agente import packs_del_negocio

    permiso = vista_previa.leer(token)
    if permiso is None or not get_settings().tienda_enabled:
        return None
    async with tenant_scope(permiso.tenant_id):
        async with get_session() as session:
            activo = await session.execute(
                text("select 1 from tenants where id = :t and status = 'active' and deleted_at is null"),
                {"t": permiso.tenant_id},
            )
            if activo.scalar_one_or_none() is None:
                return None
        version = await servicio.version(permiso.tenant_id, permiso.version_id)
        if version is None or version.storefront_id != permiso.tienda_id:
            return None
        if PACK_ID not in await packs_del_negocio(permiso.tenant_id):
            return None
    return TiendaAbierta(
        tenant_id=permiso.tenant_id,
        tienda_id=permiso.tienda_id,
        version_id=permiso.version_id,
        subdominio=vista_previa.SUBDOMINIO,
        config=leer(version.config, version.schema_version),
        previa=True,
    )


async def _marca_propia(tenant_id: uuid.UUID) -> bool:
    """Si el plan del negocio quita el pie «Creada con SolversHub». Como en el chat web, una falla deja la marca a la vista."""
    from core.billing.features_del_plan import marca_propia_del_negocio

    try:
        return await marca_propia_del_negocio(tenant_id)
    except Exception as exc:  # el plan nunca tumba la tienda
        log.warning("tienda_marca_propia_error", tenant_id=str(tenant_id), error=type(exc).__name__)
        return False


def _cache(t: TiendaAbierta, publicada: str) -> str:
    return "no-store" if t.previa else publicada


def _origen(ip: str) -> str:
    """La IP para los cupos. Una conexión IPv6 recibe un bloque /64 entero: cuenta como una sola."""
    try:
        v6 = ipaddress.IPv6Address(ip)
    except ValueError:
        return ip
    return str(ipaddress.IPv6Network((v6, 64), strict=False).network_address)


def _cupo_de_fallos(origen: str) -> rate_limit.Bucket:
    return rate_limit.Bucket(f"rl:tienda:fallos:{origen}", _FALLOS, _VENTANA_S)


async def _abrir(
    request: Request, host: str, *, cupo: str, limite: int, con_chat: bool = False, admite_pausada: bool = False,
    previa: str | None = None,
) -> TiendaAbierta:
    """Cuenta la visita antes de tocar la base y abre la tienda, o levanta 429 o el 404 único.

    `previa` es el token de una vista previa: manda sobre la dirección."""
    ip = _origen(client_ip(request))
    subdominio = vista_previa.SUBDOMINIO if previa else subdominio_de(host)
    fallos = _cupo_de_fallos(ip)
    # Lo que no puede ser una dirección no entra a la clave: el texto es del visitante.
    visita = rate_limit.Bucket(f"rl:tienda:{cupo}:{subdominio or '!'}:{ip}", limite, _VENTANA_S)
    conocida = f"rl:tienda:conocida:{subdominio}" if subdominio and not previa else None
    if await rate_limit.hit(visita, guards=(fallos,), known_key=conocida, name="tienda"):
        raise _demasiadas()
    if previa:
        tienda = await resolver_previa(previa)
    elif subdominio:
        tienda = await resolver_tienda(subdominio, con_chat=con_chat, admite_pausada=admite_pausada)
    else:
        tienda = None
    if tienda is None:
        # Con el cupo lleno, 429 también aquí: una tienda recién cerrada sigue «conocida» y un 404 la delataría.
        raise _demasiadas() if await rate_limit.hit(fallos, name="tienda_fallos") else _no_existe()
    if conocida and not tienda.pausada:
        await rate_limit.remember(conocida, _CONOCIDA_S, name="tienda")
    return tienda


_Previa = Annotated[
    str | None, Header(alias="X-Vista-Previa", description="Token de una vista previa: abre esa versión sin publicarla.")
]


async def _por_ruta(request: Request, subdominio: str, previa: _Previa = None) -> TiendaAbierta:
    return await _abrir(request, subdominio, cupo="leer", limite=_LECTURAS, previa=previa)


async def _por_ruta_foto(request: Request, subdominio: str, previa: _Previa = None) -> TiendaAbierta:
    return await _abrir(request, subdominio, cupo="fotos", limite=_FOTOS, previa=previa)


async def _por_ruta_cotizar(request: Request, subdominio: str) -> TiendaAbierta:
    return await _abrir(request, subdominio, cupo="cotizar", limite=_COTIZACIONES)


async def _por_ruta_comprar(request: Request, subdominio: str) -> TiendaAbierta:
    """Como `_por_ruta`, sin la cabecera de vista previa: con ese token no se compra."""
    return await _abrir(request, subdominio, cupo="leer", limite=_LECTURAS)


_Tienda = Annotated[TiendaAbierta, Depends(_por_ruta)]

_404: dict[int | str, dict[str, Any]] = {404: {"description": "`not_found`: no hay nada publicado en esa dirección."}}


# ------------------------------------------------------------------ rutas
@router.get("/resolver", response_model=TiendaPublica, responses=_404)
async def resolver(
    request: Request,
    response: Response,
    host: Annotated[str, Query(min_length=1, max_length=260)],
    previa: _Previa = None,
) -> TiendaPublica:
    """La configuración publicada de la tienda de `host`. No incluye las secciones que el dueño ocultó."""
    t = await _abrir(request, host, cupo="leer", limite=_LECTURAS, con_chat=True, previa=previa)
    anterior = not t.previa and subdominio_de(host) != t.subdominio
    response.headers["Cache-Control"] = "no-store" if anterior else _cache(t, CACHE_CATALOGO)
    visibles = [b for b in t.config.bloques if b.visible]
    compra = None
    if not t.previa:
        async with tenant_scope(t.tenant_id):
            compra = await checkout.compra(t.tenant_id, t.config, fresca=False)
    else:
        try:
            async with tenant_scope(t.tenant_id):
                await servicio.marcar_vista(t.tenant_id, t.version_id)
        except Exception as exc:  # anotar que se vio no puede impedir verla
            log.warning("tienda_vista_sin_anotar", tenant_id=str(t.tenant_id), error=type(exc).__name__)
    return TiendaPublica(
        subdominio=t.subdominio,
        tienda_id=t.tienda_id,
        version_id=t.version_id,
        logo_url=f"{catalogo.PREFIJO}/{t.subdominio}/logo?v={t.config.marca.logo[:12]}" if t.config.marca.logo else None,
        redirige_a=direccion.url_de(t.subdominio) if anterior else None,
        asistente_url=t.asistente_url,
        marca_propia=await _marca_propia(t.tenant_id),
        compra=compra,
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
    response.headers["Cache-Control"] = _cache(t, CACHE_CATALOGO)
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
    response.headers["Cache-Control"] = _cache(t, CACHE_CATALOGO)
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
    cabeceras = {"Cache-Control": _cache(t, CACHE_FOTO), "ETag": etag, "X-Content-Type-Options": "nosniff"}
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
    cabeceras = {"Cache-Control": _cache(t, CACHE_FOTO), "ETag": f'"{logo_id}"', "X-Content-Type-Options": "nosniff"}
    if request.headers.get("if-none-match") == cabeceras["ETag"]:
        return Response(status_code=304, headers=cabeceras)
    async with tenant_scope(t.tenant_id):
        slug = await tenant_slug(t.tenant_id)
    leido = await run_in_threadpool(_leer_logo, slug, logo_id) if slug else None
    if leido is None:
        raise _no_existe()
    return Response(leido[0], media_type=leido[1], headers=cabeceras)


# ------------------------------------------------------------------ comprar
_SOLO_VITRINA = {"code": "compra_no_disponible", "message": "Esta tienda no está recibiendo pedidos en este momento."}


async def _compra_abierta(t: TiendaAbierta, *, fresca: bool = True) -> checkout.CompraPublica:
    como = None if t.previa else await checkout.compra(t.tenant_id, t.config, fresca=fresca)
    if como is None:
        raise ApiError(409, **_SOLO_VITRINA)
    return como


@router.post("/{subdominio}/cotizar", response_model=checkout.Cotizacion, responses={
    **_404, 409: {"description": "`compra_no_disponible`: hoy es solo vitrina."},
})
async def cotizar(
    t: Annotated[TiendaAbierta, Depends(_por_ruta_cotizar)], carrito: checkout.CarritoIn, response: Response
) -> checkout.Cotizacion:
    """Precios y disponibilidad vigentes del carrito. No aparta unidades ni guarda nada."""
    response.headers["Cache-Control"] = "no-store"
    async with tenant_scope(t.tenant_id):
        checkout.exigir_unidades(carrito, await _compra_abierta(t, fresca=False))
        return await checkout.cotizar(t.tenant_id, t.subdominio, carrito.renglones)


@router.post(
    "/{subdominio}/pedidos",
    response_model=checkout.PedidoCreado,
    status_code=201,
    responses={
        **_404,
        200: {"model": checkout.PedidoCreado, "description": "Reintento con la misma `Idempotency-Key`: el pedido ya creado."},
        403: {"description": "`turnstile_failed`: falta la verificación o ya se usó. Pide otra y repite con la misma clave."},
        409: {
            "description": "`compra_no_disponible`, `metodo_no_disponible`, `bajo_el_minimo`, `aviso_cambio`, `en_curso` (repite en un momento), `idempotency_key_en_uso`, "
            "o `renglones_no_disponibles` y `cambio_el_precio`, con la cotización nueva en `details.cotizacion`."
        },
        413: {"description": "`cuerpo_muy_grande`."},
        422: {"description": "`validation_error`, `faltan_datos`, `demasiadas_unidades` o `entrega_no_disponible`."},
        429: {"description": "`rate_limited`, `tienda_ocupada` o `pedidos_sin_confirmar`: ese comprador ya tiene varios en espera."},
    },
)
async def crear_pedido(
    request: Request,
    response: Response,
    t: Annotated[TiendaAbierta, Depends(_por_ruta_comprar)],
    pedido: checkout.PedidoIn,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=16, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")],
) -> checkout.PedidoCreado:
    """Crea el pedido. El total lo calcula el servidor; un cuerpo con precios o descuentos se rechaza."""
    response.headers["Cache-Control"] = "no-store"
    ip = client_ip(request)
    cupo = rate_limit.Bucket(f"rl:tienda:pedir:{t.tienda_id}:{_origen(ip)}", _PEDIDOS, _PEDIDOS_VENTANA_S)
    # Sin poder contar no se crea: es la única ruta que aparta stock.
    if await rate_limit.hit(cupo, name="tienda_pedir", fail_closed=True):
        raise _demasiadas(_PEDIDOS_VENTANA_S)
    async with tenant_scope(t.tenant_id):
        # Antes que lo demás: a quien ya compró se le responde su pedido aunque la tienda haya cerrado las compras.
        ya = await checkout.existente(t.tenant_id, t.tienda_id, idempotency_key, pedido)
        if ya is None:
            como = await _compra_abierta(t)
            checkout.validar(pedido, como)
            turno = f"tienda:pedir:{t.tienda_id}:{idempotency_key}"
            # El token de Turnstile sirve una vez: sin este turno, un doble clic recibiría un rechazo en vez de su pedido.
            if not await rate_limit.acquire_slot(turno, _TURNO_S, name="tienda_pedir"):
                raise ApiError(409, "en_curso", "Estamos creando tu pedido. Espera un momento.", headers={"Retry-After": "2"})
            try:
                ya = await checkout.existente(t.tenant_id, t.tienda_id, idempotency_key, pedido)
                if ya is None:
                    if not await checkout.exigir_turnstile(t.subdominio, pedido.turnstile_token, ip):
                        raise ApiError(403, "turnstile_failed", "No pudimos verificar que eres una persona. Intenta de nuevo.")
                    creado, nuevo = await checkout.crear(
                        t.tenant_id, t.tienda_id, t.subdominio, idempotency_key, pedido, checkout.origen_de(t.tienda_id, _origen(ip)), como
                    )
                    if nuevo:
                        return creado
                    ya = creado
            finally:
                await rate_limit.release_slot(turno, name="tienda_pedir")
    response.status_code = 200
    return ya


# ------------------------------------------------------------------ el pedido ya hecho
_Token = Annotated[str, Header(alias="X-Pedido-Token", description="`token` que devolvió crear el pedido.")]


async def _por_ruta_pedido(request: Request, subdominio: str) -> TiendaAbierta:
    return await _abrir(request, subdominio, cupo="leer", limite=_LECTURAS, admite_pausada=True)


_TiendaDelPedido = Annotated[TiendaAbierta, Depends(_por_ruta_pedido)]


@asynccontextmanager
async def _sin_delatar(request: Request, t: TiendaAbierta) -> AsyncIterator[None]:
    """Con una tienda pausada, un token que no abre nada recibe lo mismo que una dirección que no existe, cupo incluido."""
    try:
        yield
    except ApiError as exc:
        if t.pausada and exc.status_code == 404:
            lleno = await rate_limit.hit(_cupo_de_fallos(_origen(client_ip(request))), name="tienda_fallos")
            raise (_demasiadas() if lleno else _no_existe()) from None
        raise


_404_PEDIDO: dict[int | str, dict[str, Any]] = {
    404: {"description": "`not_found`: no hay tienda en esa dirección · `pedido_no_encontrado`: ese token no abre un pedido de esta tienda."}
}


@router.get("/{subdominio}/pedidos/estado", response_model=pedido_publico.PedidoPublico, responses=_404_PEDIDO)
async def ver_pedido(request: Request, t: _TiendaDelPedido, response: Response, token: _Token = "") -> pedido_publico.PedidoPublico:
    """En qué va el pedido. No cambia nada: volver de la pasarela no es un pago."""
    response.headers["Cache-Control"] = "no-store"
    async with _sin_delatar(request, t), tenant_scope(t.tenant_id):
        return await pedido_publico.ver(t.tenant_id, token)


@router.post(
    "/{subdominio}/pedidos/pago",
    response_model=pedido_publico.PagoDelPedido,
    responses={
        **_404_PEDIDO,
        409: {
            "description": "`no_se_puede_pagar`: pagado, vencido, cerrado o sin pago en línea · `pago_recibido`: ya hay un pago, se está "
            "confirmando · `pago_en_proceso`: el banco no ha respondido · `sin_tiempo` · `en_curso`: repite en un momento."
        },
        429: {"description": "`rate_limited`."},
        503: {"description": "`pasarela_no_disponible`: el pedido sigue apartado, se puede repetir."},
    },
)
async def pagar_pedido(request: Request, t: _TiendaDelPedido, response: Response, token: _Token = "") -> pedido_publico.PagoDelPedido:
    """La página de la pasarela para pagar el pedido. Repetirlo devuelve el mismo link mientras sirva."""
    response.headers["Cache-Control"] = "no-store"
    async with tenant_scope(t.tenant_id):
        async with _sin_delatar(request, t):
            order = await pedido_publico.pagable(t.tenant_id, token)
        cupo = rate_limit.Bucket(f"rl:tienda:pagar:{t.tienda_id}:{_origen(client_ip(request))}", _PAGOS, _PEDIDOS_VENTANA_S)
        if await rate_limit.hit(cupo, name="tienda_pagar", fail_closed=True):
            raise _demasiadas(_PEDIDOS_VENTANA_S)
        turno = f"tienda:pagar:{order.id}"
        # Dos a la vez crearían dos links en la pasarela y uno quedaría huérfano.
        if not await rate_limit.acquire_slot(turno, pedido_publico.TURNO_S, name="tienda_pagar"):
            raise ApiError(409, "en_curso", "Estamos abriendo el pago. Espera un momento.", headers={"Retry-After": "2"})
        try:
            return await pedido_publico.pedir_link(t.tenant_id, order, t.subdominio)
        finally:
            await rate_limit.release_slot(turno, name="tienda_pagar")


@router.post(
    "/{subdominio}/pedidos/documento",
    response_model=pedido_publico.DescargaDelDocumento,
    responses={
        **_404_PEDIDO,
        409: {"description": "`documento_no_disponible`: no hay factura o todavía no está lista."},
        429: {"description": "`rate_limited`."},
    },
)
async def descargar_documento(
    request: Request, t: _TiendaDelPedido, response: Response, token: _Token = ""
) -> pedido_publico.DescargaDelDocumento:
    """Un enlace corto al PDF de la factura del pedido. Es `POST` porque cada llamada firma uno nuevo."""
    response.headers["Cache-Control"] = "no-store"
    async with tenant_scope(t.tenant_id):
        # La llave primero: contar antes distinguiría una tienda pausada de una dirección que no existe.
        async with _sin_delatar(request, t):
            order = await pedido_publico.del_token(t.tenant_id, token)
        cupo = rate_limit.Bucket(f"rl:tienda:documento:{t.tienda_id}:{_origen(client_ip(request))}", _DESCARGAS, _PEDIDOS_VENTANA_S)
        if await rate_limit.hit(cupo, name="tienda_documento"):
            raise _demasiadas(_PEDIDOS_VENTANA_S)
        return await pedido_publico.descargar(order)


@router.post(
    "/{subdominio}/pedidos/codigo",
    response_model=transferencia.EnlaceDeWhatsApp,
    responses={
        **_404_PEDIDO,
        409: {
            "description": "`no_se_puede_transferir`: pagado, vencido, cerrado o con otra forma de pago · `whatsapp_no_disponible`: el "
            "negocio no está atendiendo; el pedido sigue apartado hasta que venza."
        },
        429: {"description": "`rate_limited`."},
    },
)
async def pedir_codigo(request: Request, t: _TiendaDelPedido, response: Response, token: _Token = "") -> transferencia.EnlaceDeWhatsApp:
    """El enlace de WhatsApp para pagar el pedido por transferencia. Pídelo al tocar el botón. Repetirlo da el mismo código."""
    response.headers["Cache-Control"] = "no-store"
    async with tenant_scope(t.tenant_id):
        async with _sin_delatar(request, t):
            order = await pedido_publico.del_token(t.tenant_id, token)
        cupo = rate_limit.Bucket(f"rl:tienda:codigo:{t.tienda_id}:{_origen(client_ip(request))}", _PAGOS, _PEDIDOS_VENTANA_S)
        if await rate_limit.hit(cupo, name="tienda_codigo", fail_closed=True):
            raise _demasiadas(_PEDIDOS_VENTANA_S)
        return await transferencia.enlace_de_whatsapp(t.tenant_id, order)
