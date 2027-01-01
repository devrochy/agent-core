"""Leer el manual de marca: pedirlo, leerlo en el worker, confirmarlo y borrar lo que llegó (HU-TDA-16, ADR-0235).

- **El PDF no llega:** el navegador manda el texto de las páginas o, si no tienen, hojas dibujadas.
- **Un manual ya leído no se lee ni se cobra otra vez:** se busca por su huella, dentro del negocio.
- **El texto y las hojas duran lo que la lectura.** Se borran al terminar, salga como salga, y `barrer` quita lo que deje un
  worker caído. Quedan la marca encontrada, la que confirmó el dueño y la huella.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_CEILING, Decimal
from typing import Any

from sqlalchemy import select
from starlette.concurrency import run_in_threadpool

from core import almacenamiento
from core.almacenamiento.perfiles import PERFILES, StorageInvalido, validar
from core.db.session import get_session
from core.onboarding import tenants_root
from core.shared.logger import get_logger
from core.shared.tenant import tenant_slug
from pack_commerce.models import StorefrontGeneration

from . import generaciones as gen
from . import logo, marca, servicio
from .marca import LecturaIn, MarcaConfirmada, MarcaLeida
from .servicio import TiendaError

log = get_logger(__name__)

PERFIL = "manual_marca"
MAX_BYTES = PERFILES[PERFIL].max_bytes
# Costo de referencia: el máximo de texto que se le manda a la IA, y una hoja de cuatro páginas. Sin medir todavía.
_TEXTO_USD = Decimal("0.0019")
_TOKENS_HOJA = (4_000, 600)
_MAX_TOKENS = 1_500
_TIMEOUT_S = 90
_SOBRA = 2 * gen.VENCE + timedelta(minutes=10)  # en cola y corriendo: pasado esto nadie la está usando


@dataclass(frozen=True)
class EstimadoMarca:
    creditos_texto: int
    creditos_hojas: list[int]  # con 1, 2… hojas. Vacío: la plataforma no puede leer imágenes
    disponibles: int | None
    restantes_hoy: int


@dataclass(frozen=True)
class ResumenMarca:
    estimado: EstimadoMarca
    ultima: StorefrontGeneration | None
    confirmada: StorefrontGeneration | None


# ------------------------------------------------------------------ costo
def _vision() -> Any | None:
    """La visión de la plataforma, también si el negocio tiene su llave. `None` si no está configurada."""
    from core.media.config import MediaConfigError, resolve_vision_config

    try:
        return resolve_vision_config(None)
    except MediaConfigError:
        return None


def _creditos(usd: Decimal, concepto: Any) -> Decimal:
    from core.ia.tarifario import creditos_por_evento, trm_vigente

    return creditos_por_evento(usd, concepto, "platform", trm_vigente())


def _arriba(valor: Decimal) -> int:
    return int(valor.to_integral_value(rounding=ROUND_CEILING))


def creditos_texto() -> int:
    return _arriba(_creditos(_TEXTO_USD, "llm_turn"))


def creditos_hojas() -> list[int]:
    from core.media.catalog import vision_cost_usd

    if (config := _vision()) is None:
        return []
    una = _creditos(Decimal(str(vision_cost_usd(config.provider, config.model, *_TOKENS_HOJA))), "vision")
    return [_arriba(una * n) for n in range(1, marca.MAX_HOJAS + 1)]


# ------------------------------------------------------------------ consultas
def _leida(huella: str | None = None) -> list[Any]:
    g = StorefrontGeneration
    filtro = [g.kind == gen.MARCA, g.status == "lista"]
    return [*filtro, g.input["huella"].astext == huella] if huella else filtro


async def resumen(tenant_id: uuid.UUID) -> ResumenMarca:
    """Lo que cuesta, lo que queda hoy, en qué va la última lectura y la marca que el dueño ya confirmó."""
    hoy = await gen._hoy(tenant_id)
    async with get_session() as session:
        await gen._vencer(session, tenant_id, datetime.now(UTC))
        ultima = await gen._una(session, tenant_id, StorefrontGeneration.kind == gen.MARCA)
        # La última que confirmó, no la última que se leyó: un manual de antes se puede volver a confirmar.
        confirmada = (
            await session.execute(
                select(StorefrontGeneration)
                .where(gen._de(tenant_id), *_leida(), StorefrontGeneration.result.has_key("confirmada_at"))
                .order_by(StorefrontGeneration.result["confirmada_at"].astext.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        restantes = await gen._restantes(session, tenant_id, hoy, gen.MARCA)
    texto = creditos_texto()
    e = await gen._estimar(tenant_id, restantes, texto)
    return ResumenMarca(EstimadoMarca(texto, creditos_hojas(), e.disponibles, restantes), ultima, confirmada)


async def por_huella(tenant_id: uuid.UUID, huella: str) -> StorefrontGeneration | None:
    """La última vez que se leyó ese archivo en este negocio."""
    async with get_session() as session:
        return await gen._una(session, tenant_id, *_leida(huella))


async def ver(tenant_id: uuid.UUID, lectura_id: uuid.UUID) -> StorefrontGeneration | None:
    return await gen.ver(tenant_id, lectura_id, gen.MARCA)


def encontrada(g: StorefrontGeneration) -> MarcaLeida | None:
    return MarcaLeida.model_validate(g.result["marca"]) if g.result else None


def confirmada(g: StorefrontGeneration) -> MarcaConfirmada | None:
    return MarcaConfirmada.model_validate(g.result["confirmada"]) if g.result and "confirmada" in g.result else None


# ------------------------------------------------------------------ pedirla
def _limpias(hojas: Sequence[bytes]) -> list[bytes]:
    salida = []
    for contenido in hojas:
        try:
            validar(PERFILES[PERFIL], "image/jpeg", None, contenido)
            limpia = marca.limpiar_hoja(contenido)
            validar(PERFILES[PERFIL], "image/jpeg", None, limpia)
        except (StorageInvalido, marca.HojaInvalida) as exc:
            raise TiendaError(422, "hoja_invalida", "Una de las páginas no se pudo leer. Prueba otra vez con el manual.") from exc
        salida.append(limpia)
    return salida


def _revisar(datos: LecturaIn, hojas: Sequence[bytes]) -> None:
    """Lo que el panel ya cumple: aquí no se confía en él."""
    numeros = datos.numeros()
    con_texto = any(p.texto.strip() for p in datos.paginas)
    if datos.modo == "texto":
        bien = con_texto and not hojas
    else:
        bien = not any(p.texto for p in datos.paginas) and len(hojas) == marca.hojas_de(len(numeros))
    if not bien or sorted(set(numeros)) != numeros:
        raise TiendaError(422, "lectura_invalida", "Las páginas no llegaron completas. Prueba otra vez con el manual.")


async def pedir(
    tenant_id: uuid.UUID,
    datos: LecturaIn,
    hojas: Sequence[bytes],
    *,
    clave: uuid.UUID,
    confirmo_creditos: int,
    autor: uuid.UUID | None,
) -> tuple[StorefrontGeneration, bool]:
    """Deja la lectura lista para el worker. La misma lectura del mismo archivo, ya completa, devuelve la que hay."""
    await servicio._exigir_derecho(tenant_id)
    _revisar(datos, hojas)
    async with get_session() as session:
        filas = await session.execute(
            select(StorefrontGeneration)
            .where(gen._de(tenant_id), *_leida(datos.huella))
            .order_by(StorefrontGeneration.created_at.desc())
            .limit(20)
        )
        for g in filas.scalars():
            if g.input["paginas"] == datos.numeros() and g.input["modo"] == datos.modo and not g.result["marca"]["sin_leer"]:
                return g, False
    if datos.modo == "imagen":
        costos = creditos_hojas()
        if not costos:
            raise TiendaError(
                409, "imagenes_no_disponibles", "Ahora no podemos leer manuales escaneados. Sigue con tu logo y las preguntas."
            )
        estimado = costos[len(hojas) - 1]
    else:
        estimado = creditos_texto()
    limpias = await run_in_threadpool(_limpias, hojas)
    entrada: dict[str, Any] = {"huella": datos.huella, "modo": datos.modo, "paginas": datos.numeros()}
    if datos.modo == "texto":
        entrada["textos"] = [p.texto.replace("\x00", "") for p in datos.paginas]  # JSONB no admite el nulo
    g, nueva = await gen.pedir(
        tenant_id, gen.MARCA, entrada, clave=clave, confirmo_creditos=confirmo_creditos, autor=autor, estimado=estimado
    )
    if nueva and limpias:
        slug = await tenant_slug(tenant_id) or ""
        try:
            await run_in_threadpool(_guardar_hojas, slug, g.id, limpias)
        except Exception as exc:
            log.error("tienda_marca_sin_guardar", tenant_id=str(tenant_id), error=type(exc).__name__)
            await gen._fallar(tenant_id, g.id, "interno")
            await limpiar(tenant_id, g.id)
            return await ver(tenant_id, g.id) or g, False
    return g, nueva


# ------------------------------------------------------------------ las hojas
def _carpeta(slug: str) -> str:
    return almacenamiento.carpeta_de(PERFIL, slug)


def _guardar_hojas(slug: str, lectura_id: uuid.UUID, hojas: Sequence[bytes]) -> None:
    for i, contenido in enumerate(hojas):
        almacenamiento.guardar(
            PERFIL, contenido, mimetype="image/jpeg", tenant_slug=slug, subcarpeta=str(lectura_id), nombre_base=f"hoja-{i}"
        )


def _leer_hoja(slug: str, lectura_id: uuid.UUID, i: int) -> bytes | None:
    carpeta = _carpeta(slug)
    ruta = almacenamiento.abrir(f"{carpeta}/{lectura_id}/hoja-{i}.jpg", dentro_de=carpeta)
    return ruta.read_bytes() if ruta else None


def _borrar_hojas(slug: str, lectura_id: str) -> None:
    carpeta = _carpeta(slug)
    fisica = tenants_root() / carpeta / lectura_id
    if not fisica.is_dir() or fisica.is_symlink():
        return
    for archivo in fisica.iterdir():
        if archivo.name.startswith("."):  # un temporal a medio escribir
            archivo.unlink(missing_ok=True)
        else:
            almacenamiento.borrar(f"{carpeta}/{lectura_id}/{archivo.name}", dentro_de=carpeta)
    fisica.rmdir()


async def limpiar(tenant_id: uuid.UUID, lectura_id: uuid.UUID) -> None:
    """Borra el texto y las hojas de una lectura terminada. No levanta: lo que falle lo quita el barrido."""
    try:
        async with get_session() as session:
            g = await gen._una(
                session, tenant_id, StorefrontGeneration.id == lectura_id, StorefrontGeneration.kind == gen.MARCA, bloquear=True
            )
            if g is None or g.status in gen.ACTIVAS:
                return
            if "textos" in g.input:
                g.input = {k: v for k, v in g.input.items() if k != "textos"}
        await run_in_threadpool(_borrar_hojas, await tenant_slug(tenant_id) or "", str(lectura_id))
    except Exception as exc:
        log.warning("tienda_marca_sin_limpiar", tenant_id=str(tenant_id), error=type(exc).__name__)


def _viejas(slug: str, limite: float) -> list[str]:
    raiz = tenants_root() / _carpeta(slug)
    return [c.name for c in raiz.iterdir() if c.is_dir() and c.stat().st_mtime < limite] if raiz.is_dir() else []


async def barrer(tenant_id: uuid.UUID, *, ahora: datetime) -> None:
    """Lo que dejó un worker caído (dentro del `tenant_scope`)."""
    async with get_session() as session:
        ids = (
            await session.execute(
                select(StorefrontGeneration.id).where(
                    gen._de(tenant_id),
                    StorefrontGeneration.kind == gen.MARCA,
                    StorefrontGeneration.status.not_in(gen.ACTIVAS),
                    StorefrontGeneration.input.has_key("textos"),
                )
            )
        ).scalars()
        pendientes = list(ids)
    for lectura_id in pendientes:
        await limpiar(tenant_id, lectura_id)
    slug = await tenant_slug(tenant_id)
    if slug:
        for carpeta in await run_in_threadpool(_viejas, slug, time.time() - _SOBRA.total_seconds()):
            await run_in_threadpool(_borrar_hojas, slug, carpeta)


# ------------------------------------------------------------------ leerla (worker)
async def _con_texto(tenant_id: uuid.UUID, g: StorefrontGeneration, resultado: dict[str, Any]) -> tuple[MarcaLeida, Decimal | None]:
    from core.ia.estructurado import generar_estructurado

    paginas = [marca.PaginaTexto(numero=n, texto=t) for n, t in zip(g.input["paginas"], g.input["textos"], strict=True)]
    r = await generar_estructurado(
        tenant_id,
        playbook=marca.PLAYBOOK,
        esquema=marca.RespuestaTexto,
        entrada=marca.entrada_texto(paginas),
        kind="generacion",
        result=resultado,
        proveedor=gen._proveedor,
        key_mode="platform",
        max_tokens=_MAX_TOKENS,
        temperatura=0,
        timeout_s=_TIMEOUT_S,
    )
    return marca.de_texto(r.datos, paginas), r.consumo.credits


@dataclass(frozen=True)
class _Hoja:
    paginas: list[int]
    leida: tuple[MarcaLeida, list[str]] | None = None
    creditos: Decimal | None = None
    respondio: bool = False


async def _una_hoja(tenant_id: uuid.UUID, g: StorefrontGeneration, slug: str, i: int, resultado: dict[str, Any]) -> _Hoja:
    from core.ia.estructurado import ErrorFormato, ErrorProveedor, Imagen, reconocer_imagen

    paginas = g.input["paginas"][i * marca.POR_HOJA : (i + 1) * marca.POR_HOJA]
    contenido = await run_in_threadpool(_leer_hoja, slug, g.id, i)
    config = _vision()
    if contenido is None or config is None:
        return _Hoja(paginas)
    try:
        r = await reconocer_imagen(
            tenant_id,
            playbook=marca.PLAYBOOK,
            esquema=marca.RespuestaHoja,
            imagen=Imagen(contenido, "image/jpeg"),
            entrada=marca.entrada_hoja(paginas),
            kind="generacion",
            result={**resultado, "hoja": i + 1},
            max_tokens=_MAX_TOKENS,
            config=config,
        )
    except ErrorProveedor:
        return _Hoja(paginas)
    except ErrorFormato as exc:
        return _Hoja(paginas, creditos=exc.consumo.credits, respondio=True)
    except Exception as exc:  # una respuesta rota de la IA no tumba lo leído en las demás hojas
        log.warning("tienda_marca_hoja_fallida", tenant_id=str(tenant_id), error=type(exc).__name__)
        return _Hoja(paginas)
    try:
        leida = await run_in_threadpool(marca.de_hoja, r.datos, contenido, paginas)
    except Exception as exc:  # ya se cobró: la hoja queda sin leer y lo demás sigue
        log.warning("tienda_marca_hoja_fallida", tenant_id=str(tenant_id), error=type(exc).__name__)
        return _Hoja(paginas, creditos=r.consumo.credits, respondio=True)
    return _Hoja(paginas, leida, r.consumo.credits, True)


async def ejecutar(tenant_id: uuid.UUID, g: StorefrontGeneration) -> None:
    from core.ia.estructurado import ErrorFormato, ErrorProveedor

    resultado = {"proposito": "tienda_marca", "generation_id": str(g.id)}
    if not await gen._cambiar(tenant_id, g.id, ("corriendo",), called_at=datetime.now(UTC)):
        return
    if g.input["modo"] == "texto":
        try:
            leida, creditos = await _con_texto(tenant_id, g, resultado)
        except ErrorProveedor:
            return await gen._fallar(tenant_id, g.id, "proveedor", sin_respuesta=True)
        except ErrorFormato as exc:
            return await gen._fallar(tenant_id, g.id, "formato", creditos=exc.consumo.credits)
    else:
        slug = await tenant_slug(tenant_id) or ""
        cuantas = marca.hojas_de(len(g.input["paginas"]))
        # A la vez: una por una, cinco respuestas lentas no cabrían en el plazo.
        hojas = await asyncio.gather(*(_una_hoja(tenant_id, g, slug, i, resultado) for i in range(cuantas)))
        cobrado = [h.creditos for h in hojas if h.creditos is not None]
        creditos = sum(cobrado, Decimal(0)) if cobrado else None
        leidas = [h.leida for h in hojas if h.leida]
        if not any(h.respondio for h in hojas):
            return await gen._fallar(tenant_id, g.id, "proveedor", sin_respuesta=True)
        if not leidas:
            return await gen._fallar(tenant_id, g.id, "formato", creditos=creditos)
        leida = marca.juntar(leidas, [n for h in hojas if not h.leida for n in h.paginas])
    lista = await gen._cambiar(
        tenant_id,
        g.id,
        ("corriendo",),
        status="lista",
        result={"marca": leida.model_dump(mode="json")},
        credits=creditos,
        finished_at=datetime.now(UTC),
    )
    if not lista:  # venció mientras la IA respondía: lo que costó se anota igual
        await gen._cambiar(tenant_id, g.id, ("fallida",), credits=creditos)
        log.warning("tienda_generacion_tarde", tenant_id=str(tenant_id))


# ------------------------------------------------------------------ confirmarla
async def confirmar(tenant_id: uuid.UUID, lectura_id: uuid.UUID, datos: MarcaConfirmada) -> StorefrontGeneration:
    """Guarda la marca como la dejó el dueño. No cambia la tienda: sirve para proponer."""
    if datos.logo and logo.abrir(await tenant_slug(tenant_id) or "", datos.logo) is None:
        raise TiendaError(422, "logo_inexistente", "Ese logo no existe en tu negocio. Súbelo otra vez.")
    async with get_session() as session:
        g = await gen._una(
            session, tenant_id, StorefrontGeneration.id == lectura_id, StorefrontGeneration.kind == gen.MARCA, bloquear=True
        )
        if g is None:
            raise TiendaError(404, "not_found", "Esa lectura no existe.")
        if g.status != "lista":
            raise TiendaError(409, "estado_invalido", "Esa lectura todavía no está lista.")
        cuando = datetime.now(UTC).isoformat(timespec="microseconds")
        g.result = {**(g.result or {}), "confirmada": datos.model_dump(mode="json"), "confirmada_at": cuando}
        await session.flush()
        return g
