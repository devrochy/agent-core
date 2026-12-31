"""Crear la tienda con IA: pedirla, hacerla en el worker, elegir una propuesta y volver atrás (HU-TDA-14, ADR-0235 §12).

- **Nada pisa el trabajo del dueño.** Generar deja dos versiones propuestas que no son el borrador ni se pueden publicar.
  Elegir una crea la versión del borrador, sobre lo que haya en ese momento, y guarda cuál reemplazó.
- **Una sola a la vez por negocio** (índice único parcial) y hasta `TOPE_DIA` al día en su zona horaria. `called_at` se
  escribe antes de llamar a la IA: si el worker se cae después, cuenta igual. Si el proveedor no respondió, se borra.
- **Un trabajo colgado no bloquea:** pasados `VENCE` se cierra al consultar, al crear y en el barrido.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_CEILING, ROUND_DOWN, Decimal
from typing import Any

from sqlalchemy import CursorResult, and_, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from starlette.concurrency import run_in_threadpool

from core.config import get_settings
from core.db.session import get_session
from core.shared.logger import get_logger
from core.shared.tenant import tenant_scope, tenant_slug
from pack_commerce.models import Storefront, StorefrontGeneration

from . import catalogo, colores, composicion, logo, servicio
from .composicion import ParteIA, RespuestasTienda
from .configuracion import ConfigTienda, leer
from .servicio import TiendaError

log = get_logger(__name__)

PACK_ID = "pack_commerce"
TAREA = "pack_commerce.generar_tienda"
TOPE_DIA = 5
MAX_INTENTOS_DIA = 10
VENCE = timedelta(minutes=10)
ACTIVAS = ("en_cola", "corriendo")

# Costo de referencia de una generación con la IA de la plataforma: 5.000 tokens de entrada y 2.000 de salida, por encima
# de un catálogo de 40 productos. Medido el 2026-12-31 con tres marcas de 5 productos: USD 0,0005 (HU-TDA-14).
COSTO_REFERENCIA_USD = Decimal("0.00126")
_MAX_TOKENS = 4_000
_TEMPERATURA = 0.8
_TIMEOUT_S = 120


@dataclass(frozen=True)
class Estimado:
    creditos: int
    disponibles: int | None  # None = el plan no tiene tope de créditos
    alcanza: bool
    restantes_hoy: int


@dataclass(frozen=True)
class Propuesta:
    version_id: uuid.UUID
    parte: ParteIA
    config: ConfigTienda


@dataclass(frozen=True)
class Resumen:
    estimado: Estimado
    ultima: StorefrontGeneration | None
    elegida: StorefrontGeneration | None  # la que se puede deshacer
    que_vende: str
    colores: list[str]


# ------------------------------------------------------------------ consultas
def _de(tenant_id: uuid.UUID) -> Any:
    return and_(StorefrontGeneration.tenant_id == tenant_id, StorefrontGeneration.deleted_at.is_(None))


async def _una(session: Any, tenant_id: uuid.UUID, *condiciones: Any, bloquear: bool = False) -> StorefrontGeneration | None:
    consulta = (
        select(StorefrontGeneration)
        .where(_de(tenant_id), *condiciones)
        .order_by(StorefrontGeneration.created_at.desc())
        .limit(1)
    )
    return (await session.execute(consulta.with_for_update() if bloquear else consulta)).scalar_one_or_none()


async def _vencer(session: Any, tenant_id: uuid.UUID, ahora: datetime) -> int:
    g, limite = StorefrontGeneration, ahora - VENCE
    r: CursorResult[Any] = await session.execute(
        update(g)
        .where(
            _de(tenant_id),
            or_(
                and_(g.status == "en_cola", g.created_at < limite),
                and_(g.status == "corriendo", g.started_at < limite),
            ),
        )
        .values(status="fallida", error_code="vencida", finished_at=ahora, updated_at=ahora)
        .execution_options(synchronize_session=False)
    )
    return r.rowcount


async def vencer(tenant_id: uuid.UUID, *, ahora: datetime) -> int:
    """Cierra los trabajos que nadie terminó (dentro del `tenant_scope`)."""
    async with get_session() as session:
        return await _vencer(session, tenant_id, ahora)


def creditos_estimados() -> int:
    from core.ia.tarifario import creditos_por_evento, trm_vigente

    creditos = creditos_por_evento(COSTO_REFERENCIA_USD, "llm_turn", "platform", trm_vigente())
    return int(creditos.to_integral_value(rounding=ROUND_CEILING))


async def _hoy(tenant_id: uuid.UUID) -> datetime:
    """Cuándo empezó el día en la zona del negocio. Abre su propia sesión: va antes de la que lo usa, nunca adentro."""
    from core.shared.tiempo_negocio import ahora_del_negocio

    return (await ahora_del_negocio(tenant_id)).replace(hour=0, minute=0, second=0, microsecond=0)


async def _restantes(session: Any, tenant_id: uuid.UUID, hoy: datetime) -> int:
    """Cuántas quedan hoy: cuenta las que llegaron a la IA y, aparte, los intentos."""
    intentos, llamadas = (
        await session.execute(
            select(func.count(), func.count(StorefrontGeneration.called_at)).where(
                _de(tenant_id), StorefrontGeneration.created_at >= hoy
            )
        )
    ).one()
    return max(0, min(TOPE_DIA - llamadas, MAX_INTENTOS_DIA - intentos))


async def _estimar(tenant_id: uuid.UUID, restantes: int) -> Estimado:
    from core.billing.creditos import ver_si_alcanza

    creditos = creditos_estimados()
    async with get_session() as session:
        saldo, cabe = await ver_si_alcanza(session, tenant_id, creditos)
    libres = None if saldo.disponible is None else int(saldo.disponible.to_integral_value(rounding=ROUND_DOWN))
    return Estimado(creditos, libres, cabe, restantes)


async def _negocio(tenant_id: uuid.UUID) -> tuple[str, str, str]:
    """Descripción, voz de marca e idioma del negocio."""
    from core.db.models import AppSettings

    async with get_session() as session:
        fila = (
            await session.execute(select(AppSettings).where(AppSettings.tenant_id == tenant_id))
        ).scalar_one_or_none()
    if fila is None:
        return "", "", "es"
    return fila.business_description or "", fila.brand_voice or "", fila.language or "es"


async def colores_del_logo(tenant_id: uuid.UUID, logo_id: str | None) -> list[str]:
    encontrado = logo.abrir(await tenant_slug(tenant_id) or "", logo_id) if logo_id else None
    return await run_in_threadpool(colores.del_logo, encontrado[0]) if encontrado else []


def _se_puede_volver(tienda: Storefront, g: StorefrontGeneration) -> bool:
    """Hay un borrador que salió de esta generación y todavía no se publicó."""
    return (
        g.chosen_at is not None
        and tienda.draft_version_id is not None
        and (tienda.published_at is None or tienda.published_at < g.chosen_at)
    )


async def _deshacible(session: Any, tenant_id: uuid.UUID, tienda: Storefront) -> StorefrontGeneration | None:
    g = (
        await session.execute(
            select(StorefrontGeneration)
            .where(_de(tenant_id), StorefrontGeneration.chosen_at.is_not(None))
            .order_by(StorefrontGeneration.chosen_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    return g if g and _se_puede_volver(tienda, g) else None


async def resumen(tenant_id: uuid.UUID) -> Resumen:
    """Lo que el panel necesita para ofrecerla: costo, saldo, lo que queda hoy y en qué va la última."""
    hoy = await _hoy(tenant_id)
    async with get_session() as session:
        await _vencer(session, tenant_id, datetime.now(UTC))
        tienda = await servicio._tienda(session, tenant_id)
        ultima = await _una(session, tenant_id)
        elegida = await _deshacible(session, tenant_id, tienda) if tienda else None
        actual = (
            await servicio._version(session, tenant_id, tienda.id, tienda.draft_version_id or tienda.published_version_id)
            if tienda
            else None
        )
        restantes = await _restantes(session, tenant_id, hoy)
    estimado = await _estimar(tenant_id, restantes)
    marca = leer(actual.config, actual.schema_version).marca if actual else None
    descripcion, _, _ = await _negocio(tenant_id)
    return Resumen(
        estimado, ultima, elegida, descripcion.strip()[:500], await colores_del_logo(tenant_id, marca.logo if marca else None)
    )


async def ver(tenant_id: uuid.UUID, generacion_id: uuid.UUID) -> StorefrontGeneration | None:
    async with get_session() as session:
        await _vencer(session, tenant_id, datetime.now(UTC))
        return await _una(session, tenant_id, StorefrontGeneration.id == generacion_id)


def _guardadas(g: StorefrontGeneration) -> list[tuple[uuid.UUID, ParteIA]]:
    return [
        (uuid.UUID(p["version_id"]), ParteIA.model_validate(p["parte"])) for p in (g.result or {}).get("propuestas", [])
    ]


def elegida(g: StorefrontGeneration) -> uuid.UUID | None:
    """Cuál de sus propuestas está puesta."""
    valor = (g.result or {}).get("elegida")
    return uuid.UUID(valor) if valor else None


async def propuestas(tenant_id: uuid.UUID, g: StorefrontGeneration) -> list[Propuesta]:
    salida = []
    async with get_session() as session:
        for version_id, parte in _guardadas(g):
            v = await servicio._version(session, tenant_id, g.storefront_id, version_id)
            if v is not None:
                salida.append(Propuesta(version_id, parte, leer(v.config, v.schema_version)))
    return salida


# ------------------------------------------------------------------ pedirla
async def crear(
    tenant_id: uuid.UUID,
    respuestas: RespuestasTienda,
    *,
    clave: uuid.UUID,
    confirmo_creditos: int,
    autor: uuid.UUID | None,
) -> tuple[StorefrontGeneration, bool]:
    """La generación y si es nueva. Repetir la clave, o pedir otra con una en marcha, devuelve la que ya hay."""
    from core.billing.creditos import alcanza

    await servicio._exigir_derecho(tenant_id)
    if respuestas.logo and logo.abrir(await tenant_slug(tenant_id) or "", respuestas.logo) is None:
        raise TiendaError(422, "logo_inexistente", "Ese logo no existe en tu negocio. Súbelo otra vez.")
    ahora = datetime.now(UTC)
    g = StorefrontGeneration

    async def _la_que_hay(session: Any) -> StorefrontGeneration | None:
        await _vencer(session, tenant_id, ahora)
        return await _una(session, tenant_id, g.idempotency_key == clave) or await _una(
            session, tenant_id, g.status.in_(ACTIVAS)
        )

    # Lo que abre otra sesión va antes de bloquear la tienda: con el candado puesto, varias peticiones del mismo negocio
    # dejarían sin conexiones a los demás.
    async with get_session() as session:
        if hay := await _la_que_hay(session):
            return hay, False
    hoy = await _hoy(tenant_id)
    estimado = creditos_estimados()
    if confirmo_creditos != estimado:
        raise TiendaError(
            409, "estimado_cambio", "El costo cambió. Revísalo y confirma otra vez.", {"estimado": estimado}
        )
    async with get_session() as session:
        await alcanza(session, tenant_id, estimado)
    try:
        async with get_session() as session:
            # La tienda bloqueada pone en fila las peticiones del negocio: el tope y «una sola a la vez» no se cruzan.
            tienda = await servicio._tienda(session, tenant_id, bloquear=True)
            if tienda is None:
                raise TiendaError(409, "sin_tienda", "Primero crea la tienda con la plantilla.")
            if hay := await _la_que_hay(session):
                return hay, False
            if await _restantes(session, tenant_id, hoy) == 0:
                raise TiendaError(
                    429, "generaciones_al_tope", "Ya usaste las propuestas de hoy. Mañana puedes pedir más."
                )
            nueva = g(
                tenant_id=tenant_id,
                storefront_id=tienda.id,
                idempotency_key=clave,
                input=respuestas.model_dump(mode="json"),
                base_version_id=tienda.draft_version_id or tienda.published_version_id,
                estimated_credits=estimado,
                created_by=autor,
                created_at=ahora,
            )
            session.add(nueva)
            await session.flush()
    except IntegrityError as exc:
        # La clave es única por negocio aunque la fila esté borrada; lo demás ya lo serializa la tienda bloqueada.
        if "uq_pack_commerce_storefront_generations" in str(exc.orig):
            raise TiendaError(409, "generacion_en_curso", "Ya hay una propuesta en marcha. Actualiza la página.") from exc
        raise
    return nueva, True


async def encolar(tenant_id: uuid.UUID, generacion_id: uuid.UUID) -> None:
    """La manda al worker, ya confirmada en la base. Sin cola se cierra: no se gastó nada y puede pedir otra."""
    from core.tasks.queue import task_queue

    try:
        await run_in_threadpool(
            task_queue.enqueue, TAREA, tenant_id=str(tenant_id), generacion_id=str(generacion_id)
        )
    except Exception as exc:
        log.error("tienda_generacion_sin_cola", tenant_id=str(tenant_id), error=type(exc).__name__)
        await _fallar(tenant_id, generacion_id, "cola")


# ------------------------------------------------------------------ hacerla (worker)
async def _cambiar(tenant_id: uuid.UUID, generacion_id: uuid.UUID, desde: Sequence[str], **valores: Any) -> bool:
    """Cambia la fila solo si sigue en uno de los estados `desde`: quien llega tarde no pisa a quien la cerró."""
    async with get_session() as session:
        r: CursorResult[Any] = await session.execute(
            update(StorefrontGeneration)
            .where(_de(tenant_id), StorefrontGeneration.id == generacion_id, StorefrontGeneration.status.in_(desde))
            .values(**valores, updated_at=datetime.now(UTC))
            .execution_options(synchronize_session=False)
        )
        return r.rowcount == 1


async def _fallar(
    tenant_id: uuid.UUID, generacion_id: uuid.UUID, codigo: str, *, creditos: Decimal | None = None, sin_respuesta: bool = False
) -> None:
    valores: dict[str, Any] = {"status": "fallida", "error_code": codigo, "finished_at": datetime.now(UTC)}
    if creditos is not None:
        valores["credits"] = creditos
    if sin_respuesta:
        valores["called_at"] = None
    cerrada = await _cambiar(tenant_id, generacion_id, ACTIVAS, **valores)
    if not cerrada and creditos is not None:  # venció mientras la IA respondía: lo que costó se anota igual
        await _cambiar(tenant_id, generacion_id, ("fallida",), credits=creditos)
    log.warning("tienda_generacion_fallo", tenant_id=str(tenant_id), codigo=codigo, cerrada=cerrada)


def _proveedor() -> Any:
    """Siempre la IA de la plataforma, también si el negocio tiene su llave."""
    from core.llm import resolve_provider

    return resolve_provider(thinking=False)


async def _contexto(tenant_id: uuid.UUID, g: StorefrontGeneration, nombre: str) -> composicion.Contexto:
    descripcion, voz, idioma = await _negocio(tenant_id)
    visibles = await catalogo.categorias(tenant_id)
    nombres = {c.id: c.nombre for c in visibles}
    productos: list[catalogo.ProductoPublico] = []
    for con_agotados in (False, True):  # primero lo que se puede comprar
        faltan = composicion.MAX_PRODUCTOS - len(productos)
        if faltan <= 0:
            break
        pagina, _ = await catalogo.listar(
            tenant_id, "", orden="recientes", mostrar_agotados=con_agotados, limite=composicion.MAX_PRODUCTOS, visibles=visibles
        )
        ya = {p.id for p in productos}
        productos += [p for p in pagina if p.id not in ya][:faltan]
    return composicion.Contexto(
        nombre=nombre,
        respuestas=RespuestasTienda.model_validate(g.input),
        productos=[
            composicion.ProductoParaIA(
                p.id, p.nombre, p.descripcion, nombres.get(p.categoria_id, "") if p.categoria_id else "", bool(p.foto_url)
            )
            for p in productos
        ],
        categorias=[c.nombre for c in visibles if c.padre_id is None],
        descripcion=descripcion,
        voz=voz,
        idioma=idioma,
    )


async def ejecutar(tenant_id: uuid.UUID, generacion_id: uuid.UUID) -> None:
    async with tenant_scope(tenant_id):
        async with get_session() as session:
            await _vencer(session, tenant_id, datetime.now(UTC))
        if not await _cambiar(tenant_id, generacion_id, ("en_cola",), status="corriendo", started_at=datetime.now(UTC)):
            return  # otro worker la tomó, venció o no es de este negocio
        try:
            await _ejecutar(tenant_id, generacion_id)
        except Exception as exc:
            # Solo la clase: el error puede traer textos del negocio.
            log.error("tienda_generacion_error", tenant_id=str(tenant_id), error=type(exc).__name__)
            await _fallar(tenant_id, generacion_id, "interno")


async def _ejecutar(tenant_id: uuid.UUID, generacion_id: uuid.UUID) -> None:
    from core.agents.instalaciones_agente import packs_del_negocio
    from core.billing.creditos import alcanza
    from core.billing.enforcement import PlanNoIncluye, QuotaExceeded
    from core.ia.estructurado import ErrorFormato, ErrorProveedor, generar_estructurado

    async with get_session() as session:
        g = await _una(session, tenant_id, StorefrontGeneration.id == generacion_id)
        assert g is not None
        base = await servicio._version(session, tenant_id, g.storefront_id, g.base_version_id)
        assert base is not None
    if not get_settings().tienda_enabled or PACK_ID not in await packs_del_negocio(tenant_id):
        return await _fallar(tenant_id, generacion_id, "sin_derecho")
    try:
        await servicio._exigir_derecho(tenant_id)
        async with get_session() as session:
            await alcanza(session, tenant_id, g.estimated_credits)
    except QuotaExceeded:
        return await _fallar(tenant_id, generacion_id, "sin_creditos")
    except (PlanNoIncluye, TiendaError):
        return await _fallar(tenant_id, generacion_id, "sin_derecho")

    config = leer(base.config, base.schema_version)
    contexto = await _contexto(tenant_id, g, config.marca.nombre)
    if not await _cambiar(tenant_id, generacion_id, ("corriendo",), called_at=datetime.now(UTC)):
        return None
    try:
        respuesta = await generar_estructurado(
            tenant_id,
            playbook=composicion.PLAYBOOK,
            esquema=composicion.RespuestaIA,
            entrada=composicion.entrada(contexto),
            kind="generacion",
            result={"proposito": "tienda_composicion", "generation_id": str(generacion_id)},
            proveedor=_proveedor,
            key_mode="platform",
            max_tokens=_MAX_TOKENS,
            temperatura=_TEMPERATURA,
            timeout_s=_TIMEOUT_S,
        )
    except ErrorProveedor:
        return await _fallar(tenant_id, generacion_id, "proveedor", sin_respuesta=True)
    except ErrorFormato as exc:
        return await _fallar(tenant_id, generacion_id, "formato", creditos=exc.consumo.credits)
    try:
        partes = composicion.componer(respuesta.datos, contexto)
        await _guardar(tenant_id, generacion_id, config, partes, respuesta.consumo.credits)
    except Exception as exc:
        log.error("tienda_generacion_sin_guardar", tenant_id=str(tenant_id), error=type(exc).__name__)
        await _fallar(tenant_id, generacion_id, "interno", creditos=respuesta.consumo.credits)


async def _guardar(
    tenant_id: uuid.UUID, generacion_id: uuid.UUID, base: ConfigTienda, partes: list[ParteIA], creditos: Decimal | None
) -> None:
    async with get_session() as session:
        # Bloquea la tienda antes de numerar: el dueño puede estar guardando a la vez. No sube `lock_version`: su
        # borrador no cambió y no tiene por qué releer.
        tienda = await servicio._tienda(session, tenant_id, bloquear=True)
        g = await _una(session, tenant_id, StorefrontGeneration.id == generacion_id, bloquear=True)
        if tienda is None or g is None or g.status != "corriendo":
            log.warning("tienda_generacion_tarde", tenant_id=str(tenant_id))
            if g is not None:
                g.credits = creditos
            return
        guardadas = []
        for parte in partes:
            v = await servicio.nueva_version(
                session,
                tienda,
                composicion.fusionar(base, parte, logo=g.input.get("logo")),
                base_version_id=g.base_version_id,
                autor=g.created_by,
                origin="ia",
                is_proposal=True,
                needs_preview=True,
                needs_acceptance=True,
            )
            guardadas.append({"version_id": str(v.id), "parte": parte.model_dump(mode="json", exclude_none=True)})
        g.result = {"propuestas": guardadas}
        g.status = "lista"
        g.credits = creditos
        g.finished_at = datetime.now(UTC)


# ------------------------------------------------------------------ elegir y volver
async def _para_escribir(
    session: Any, tenant_id: uuid.UUID, generacion_id: uuid.UUID, lock_version: int
) -> tuple[Storefront, StorefrontGeneration]:
    tienda = await servicio._tienda_para_escribir(session, tenant_id, lock_version)
    g = await _una(session, tenant_id, StorefrontGeneration.id == generacion_id, bloquear=True)
    if g is None or g.storefront_id != tienda.id:
        raise TiendaError(404, "not_found", "Esa propuesta no existe.")
    return tienda, g


async def elegir(
    tenant_id: uuid.UUID, generacion_id: uuid.UUID, version_id: uuid.UUID, *, lock_version: int, autor: uuid.UUID | None
) -> servicio.EstadoTienda:
    """Pone la propuesta en el borrador, conservando lo del dueño. Lo publicado no cambia."""
    slug = await tenant_slug(tenant_id) or ""
    async with get_session() as session:
        tienda, g = await _para_escribir(session, tenant_id, generacion_id, lock_version)
        partes = dict(_guardadas(g))
        propuesta = await servicio._version(session, tenant_id, tienda.id, version_id)
        if version_id not in partes or propuesta is None:
            raise TiendaError(404, "not_found", "Esa propuesta no existe.")
        previa = await _deshacible(session, tenant_id, tienda)
        repetida = previa is not None and previa.id == g.id
        vigente_id = tienda.draft_version_id or tienda.published_version_id
        # Si el borrador es otra propuesta sin tocar, se parte de lo que había antes de ella.
        sin_tocar = previa is not None and vigente_id == previa.chosen_version_id
        desde_id = previa.replaced_version_id if previa is not None and sin_tocar else vigente_id
        de_la_ia = [*partes.values(), *(p for _, p in (_guardadas(previa) if previa is not None and not repetida else []))]
        desde = await servicio._version(session, tenant_id, tienda.id, desde_id)
        inicial = await servicio._version(session, tenant_id, tienda.id, g.base_version_id)
        assert desde is not None and inicial is not None
        actual = leer(desde.config, desde.schema_version)
        # El logo que subió para generar, salvo que después haya puesto otro.
        cambio_el_logo = actual.marca.logo != leer(inicial.config, inicial.schema_version).marca.logo
        nuevo_logo = None if cambio_el_logo else g.input.get("logo")
        config = composicion.fusionar(actual, partes[version_id], logo=nuevo_logo, partes=de_la_ia)
        servicio.validar(config)
        if config.marca.logo and logo.abrir(slug, config.marca.logo) is None:
            raise TiendaError(422, "logo_inexistente", "El logo ya no está en tu negocio. Súbelo otra vez.")
        igual = leer(propuesta.config, propuesta.schema_version) == config
        nueva = await servicio.nueva_version(
            session,
            tienda,
            config,
            base_version_id=vigente_id,
            autor=autor,
            origin="ia",
            needs_preview=True,
            needs_acceptance=True,
            # Si se conservó algo que la propuesta no mostraba, hay que ver el resultado.
            previewed_at=propuesta.previewed_at if igual else None,
        )
        tienda.draft_version_id = nueva.id
        tienda.lock_version += 1
        if not repetida:
            g.replaced_version_id = vigente_id
        g.chosen_version_id = nueva.id
        g.chosen_at = datetime.now(UTC)
        g.result = {**(g.result or {}), "elegida": str(version_id)}
        await session.flush()
        return await servicio._estado(session, tenant_id, tienda)


async def volver(tenant_id: uuid.UUID, generacion_id: uuid.UUID, *, lock_version: int) -> servicio.EstadoTienda:
    """Deja el borrador como estaba antes de elegir. Lo guardado después sigue en las versiones."""
    async with get_session() as session:
        tienda, g = await _para_escribir(session, tenant_id, generacion_id, lock_version)
        ultima = await _deshacible(session, tenant_id, tienda)
        if ultima is None or ultima.id != g.id:
            raise TiendaError(409, "estado_invalido", "Ya no hay nada que deshacer.")
        anterior = g.replaced_version_id
        tienda.draft_version_id = None if anterior == tienda.published_version_id else anterior
        tienda.lock_version += 1
        g.chosen_version_id = g.chosen_at = g.replaced_version_id = None
        g.result = {k: v for k, v in (g.result or {}).items() if k != "elegida"}
        await session.flush()
        return await servicio._estado(session, tenant_id, tienda)


async def barrer(*, ahora: datetime) -> int:
    """Cierra en todos los negocios los trabajos colgados. Uno por uno: sin `tenant_scope` la RLS daría 0 filas."""
    from sqlalchemy import text

    total = 0
    async with get_session() as session:
        ids = (await session.execute(text("select id from tenants where deleted_at is null"))).scalars().all()
    for raw in ids:
        tenant_id = uuid.UUID(str(raw))
        try:
            async with tenant_scope(tenant_id):
                total += await vencer(tenant_id, ahora=ahora)
        except Exception as exc:
            log.warning("tienda_generaciones_barrido_fallo", tenant_id=str(tenant_id), error=type(exc).__name__)
    if total:
        log.info("tienda_generaciones_vencidas", total=total)
    return total
