"""Resolver de ubicación con confirmación (ADR-0156 §3, HU-INMO-12, design.md «Geocodificación»).

«Cerca de Unicentro» o «en Chapinero» se convierte en un lugar CONFIRMADO por quien busca; el modelo nunca elige ni copia
coordenadas. Orden de resolución:

1. **Pin primero.** Si el cliente compartió su ubicación (`core.mcp.ubicacion.ultima_ubicacion`) y la usa, es ese punto y no
   se geocodifica.
2. **Zonas y puntos de interés del negocio** por trigramas (`zonas.buscar_zonas`, `pois.nombre_norm`).
3. **`geocache`** del negocio (la consulta como HMAC por negocio, nunca el texto).
4. **Geocodificador de la plataforma** (`core.geocoding`, LocationIQ) con la cuota del negocio; el resultado se guarda solo
   si la licencia del proveedor lo permite y solo hasta `vigencia_licencia`.

Con más de un candidato (o con uno solo que no es el pin) el resultado es `por_confirmar` y los candidatos (máximo 3) quedan
en Redis con índices opacos; el cliente elige y `confirmar` valida el índice contra lo que el SERVIDOR guardó. Un
geocodificador caído, sin cuota o sin configurar NO inventa nada: el resultado es `no_disponible` y se pide el pin o el
barrio. Los logs llevan estado y conteos, nunca el texto, las coordenadas ni la dirección.
"""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import text

from core.db.session import get_session
from core.geocoding import (
    GeocodingError,
    consumir_cuota,
    geocodificar_candidatos,
    huella_de_consulta,
    proveedor_vigente,
    vigencia_licencia,
)
from core.geocoding import disponible as geocodificador_disponible
from core.mcp.types import ToolContext
from core.mcp.ubicacion import ultima_ubicacion
from core.memory.working import get_redis
from core.shared.logger import get_logger
from core.shared.tenant import get_current_tenant_id
from pack_inmobiliario import zonas
from pack_inmobiliario.cercanias import normalizar_nombre
from pack_inmobiliario.suprimir import clave_redis

log = get_logger(__name__)

MAX_CANDIDATOS = 3
TTL_CANDIDATOS_S = 1800
TTL_CONFIRMADA_S = 86_400  # igual que la ventana del pin y que la sesión de WhatsApp
PREFIJO_FILA = "ubi:"
PRECISIONES_NO_CACHEABLES = ("exacta", "calle")

ESTADO_CONFIRMADA = "confirmada"
ESTADO_POR_CONFIRMAR = "por_confirmar"
ESTADO_NO_ENCONTRADA = "no_encontrada"
ESTADO_NO_DISPONIBLE = "no_disponible"
FUENTES = ("pin", "zona", "poi", "geocodificador")


@dataclass(frozen=True)
class Candidato:
    """Un lugar posible. `fuente` dice de dónde salió; `lat`/`lng` son del SERVIDOR y no se le muestran al modelo."""

    fuente: str  # pin | zona | poi | geocodificador
    nombre: str
    lat: float
    lng: float
    zona_id: uuid.UUID | None = None
    zona_nombre: str | None = None
    tipo: str | None = None  # barrio | localidad | municipio | sector | categoría del POI
    contexto: str | None = None  # urbano | suburbano | rural
    precision: str | None = None
    proveedor: str | None = None

    def a_json(self) -> dict[str, Any]:
        datos = asdict(self)
        datos["zona_id"] = str(self.zona_id) if self.zona_id else None
        return datos

    @classmethod
    def de_json(cls, datos: dict[str, Any]) -> Candidato:
        zona = datos.get("zona_id")
        return cls(
            fuente=str(datos["fuente"]),
            nombre=str(datos["nombre"]),
            lat=float(datos["lat"]),
            lng=float(datos["lng"]),
            zona_id=uuid.UUID(zona) if zona else None,
            zona_nombre=datos.get("zona_nombre"),
            tipo=datos.get("tipo"),
            contexto=datos.get("contexto"),
            precision=datos.get("precision"),
            proveedor=datos.get("proveedor"),
        )


@dataclass(frozen=True)
class Resolucion:
    estado: str
    candidatos: list[Candidato] = field(default_factory=list)
    mensaje: str = ""


def _tenant() -> uuid.UUID:
    tenant_id = get_current_tenant_id()
    if tenant_id is None:
        raise RuntimeError("tenant_id requerido: usar dentro de tenant_scope()")
    return tenant_id


# ------------------------------------------------------------------------------------------------ fuentes locales
async def _pois_parecidos(q: str, limite: int) -> list[Candidato]:
    async with get_session() as session:
        filas = (
            await session.execute(
                text(
                    """
                    SELECT p.nombre, p.categoria, p.lat, p.lng, similarity(p.nombre_norm, :q) AS sim
                      FROM pack_inmobiliario_pois p
                     WHERE p.tenant_id = :tenant_id AND p.deleted_at IS NULL AND p.nombre IS NOT NULL
                       AND (p.nombre_norm % :q OR p.nombre_norm LIKE :patron)
                  ORDER BY (p.nombre_norm = :q) DESC, sim DESC, p.nombre_norm, p.id
                     LIMIT :limite
                    """
                ),
                {"tenant_id": _tenant(), "q": q, "patron": f"{q.replace('%', '').replace('_', '')}%", "limite": limite},
            )
        ).all()
    return [
        Candidato("poi", f.nombre, f.lat, f.lng, tipo=f.categoria)
        for f in filas
        if f.sim >= zonas.UMBRAL_SIMILITUD or q in normalizar_nombre(f.nombre)
    ]


async def _locales(texto: str, ciudad: str | None) -> list[Candidato]:
    q = normalizar_nombre(texto)
    encontradas = await zonas.buscar_zonas(texto, ciudad=ciudad, limite=MAX_CANDIDATOS)
    candidatos = [
        Candidato("zona", z.nombre, z.lat, z.lng, zona_id=z.id, zona_nombre=z.nombre, tipo=z.tipo, contexto=z.contexto)
        for z in encontradas
    ]
    if len(candidatos) < MAX_CANDIDATOS:
        candidatos += await _pois_parecidos(q, MAX_CANDIDATOS - len(candidatos))
    return candidatos[:MAX_CANDIDATOS]


async def _con_zona(c: Candidato) -> Candidato:
    """Completa la zona (barrio) y el contexto de un candidato con coordenadas pero sin zona."""
    if c.zona_id is not None:
        return c
    zona = await zonas.zona_de_punto(c.lat, c.lng)
    if zona is None:
        return c
    return Candidato(**{**asdict(c), "zona_id": zona.id, "zona_nombre": zona.nombre, "contexto": c.contexto or zona.contexto})


# ------------------------------------------------------------------------------------------------ geocache
async def _leer_cache(proveedor: str, huella: str, sesgo: str) -> list[Candidato] | None:
    async with get_session() as session:
        fila = (
            await session.execute(
                text(
                    """
                    SELECT candidatos FROM pack_inmobiliario_geocache
                     WHERE tenant_id = :tenant_id AND proveedor = :proveedor AND consulta_hmac = :huella
                       AND sesgo_ciudad = :sesgo AND deleted_at IS NULL AND expira_at > now()
                    """
                ),
                {"tenant_id": _tenant(), "proveedor": proveedor, "huella": huella, "sesgo": sesgo},
            )
        ).first()
    if fila is None:
        return None
    try:
        return [Candidato.de_json(c) for c in fila[0]]
    except (KeyError, TypeError, ValueError):
        return None  # fila ilegible: se trata como ausente y se vuelve a consultar


async def _guardar_cache(proveedor: str, huella: str, sesgo: str, candidatos: list[Candidato]) -> bool:
    """Guarda el resultado SOLO si la licencia del proveedor lo permite, hasta `vigencia_licencia`. Devuelve si guardó."""
    vigencia = vigencia_licencia(proveedor)
    if vigencia is None:
        return False
    if any(c.precision in PRECISIONES_NO_CACHEABLES for c in candidatos):
        return False  # la dirección de una casa no se retiene: no hay forma de ligarla al titular para suprimirla
    ahora = datetime.now(UTC)
    async with get_session() as session:
        await session.execute(
            text(
                """
                INSERT INTO pack_inmobiliario_geocache
                    (id, tenant_id, consulta_hmac, sesgo_ciudad, proveedor, candidatos, expira_at, created_at)
                VALUES (:id, :tenant_id, :huella, :sesgo, :proveedor, CAST(:candidatos AS jsonb), :expira, :ahora)
                ON CONFLICT (tenant_id, proveedor, consulta_hmac, sesgo_ciudad) WHERE deleted_at IS NULL DO UPDATE SET
                    candidatos = EXCLUDED.candidatos, expira_at = EXCLUDED.expira_at, created_at = EXCLUDED.created_at
                """
            ),
            {
                "id": uuid.uuid4(),
                "tenant_id": _tenant(),
                "huella": huella,
                "sesgo": sesgo,
                "proveedor": proveedor,
                "candidatos": json.dumps([c.a_json() for c in candidatos]),
                "expira": ahora + vigencia,
                "ahora": ahora,
            },
        )
    return True


async def expirar_geocache(ahora: datetime | None = None) -> int:
    """Anula las coordenadas de lo vencido y lo marca `deleted_at` (el runtime no borra). Corre bajo el negocio actual."""
    ahora = ahora or datetime.now(UTC)
    async with get_session() as session:
        hecho = await session.execute(
            text(
                """
                UPDATE pack_inmobiliario_geocache SET candidatos = '[]'::jsonb, deleted_at = :ahora
                 WHERE tenant_id = :tenant_id AND deleted_at IS NULL AND expira_at <= :ahora
                """
            ),
            {"tenant_id": _tenant(), "ahora": ahora},
        )
        return hecho.rowcount or 0


# ------------------------------------------------------------------------------------------------ resolver
MAX_GEOCODIFICACIONES_POR_CONVERSACION = 10  # por día: un chat abierto no puede gastar la cuota de la plataforma
_CORREO = re.compile(r"\S+@\S+")
_DIGITOS_LARGOS = re.compile(r"\d(?:[\s.-]?\d){7,}")


def _limpiar_para_proveedor(consulta: str) -> str:
    """Solo se envía el lugar: sin correos ni secuencias largas de dígitos (teléfonos, documentos) que el cliente o el modelo
    hayan pegado en el texto (ADR-0154 §3). El «# 10-34» de una dirección colombiana queda intacto."""
    return " ".join(_DIGITOS_LARGOS.sub(" ", _CORREO.sub(" ", consulta)).split())


async def _dentro_del_tope_de_conversacion(conversacion: uuid.UUID) -> bool:
    redis = get_redis()
    clave = clave_redis(_tenant(), conversacion, "geocodificaciones")
    usadas = await redis.incr(clave)
    if usadas == 1:
        await redis.expire(clave, 86_400)
    return int(usadas) <= MAX_GEOCODIFICACIONES_POR_CONVERSACION


# Sin lugar también se busca: insistir en el barrio dejaba al cliente sin ver ningún inmueble (prueba del 2026-12-22).
_SIGUE_SIN_LUGAR = (
    " Si nombró un sitio o una dirección, pídele una sola vez el barrio o que comparta su ubicación (el clip → Ubicación). Si ya "
    "te dio el barrio o solo sabe la ciudad, no insistas: busca con `inmo_buscar` sin `usar_ubicacion_confirmada`, con lo demás "
    "que pidió, y dile que son opciones de toda la oferta y no solo de ese lugar."
)
SIN_GEOCODIFICADOR = "No pude ubicar ese lugar en este momento; no supongas coordenadas." + _SIGUE_SIN_LUGAR
NO_ENCONTRADO = "No encontré ese lugar." + _SIGUE_SIN_LUGAR


async def resolver_texto(
    texto: str, *, ciudad: str | None = None, usar_geocodificador: bool = True, conversacion: uuid.UUID | None = None
) -> Resolucion:
    """Un lugar escrito → candidatos por confirmar, sin elegir. No guarda estado: ver `resolver_ubicacion`."""
    consulta = " ".join((texto or "").split())
    if len(consulta) < 3:
        return Resolucion(ESTADO_NO_ENCONTRADA, mensaje="Pregúntale a qué lugar, barrio o dirección se refiere.")
    locales = await _locales(consulta, ciudad)
    if locales:
        return Resolucion(ESTADO_POR_CONFIRMAR, [await _con_zona(c) for c in locales])
    if not usar_geocodificador:
        return Resolucion(ESTADO_NO_ENCONTRADA, mensaje=NO_ENCONTRADO)

    tenant_id = _tenant()
    sesgo = normalizar_nombre(ciudad) if ciudad else ""
    huella = huella_de_consulta(tenant_id, normalizar_nombre(consulta), sesgo)
    if not geocodificador_disponible():
        return Resolucion(ESTADO_NO_DISPONIBLE, mensaje=SIN_GEOCODIFICADOR)
    proveedor = proveedor_vigente()
    cacheados = await _leer_cache(proveedor, huella, sesgo)
    if cacheados:
        log.info("inmobiliario_ubicacion_cache_acierto", tenant_id=str(tenant_id), candidatos=len(cacheados))
        return Resolucion(ESTADO_POR_CONFIRMAR, cacheados[:MAX_CANDIDATOS])
    try:
        if conversacion is not None and not await _dentro_del_tope_de_conversacion(conversacion):
            raise GeocodingError(429, "geocoding_tope_conversacion", "Demasiadas consultas de lugar en esta conversación.")
        await consumir_cuota(tenant_id)
        encontrados = await geocodificar_candidatos(
            f"{_limpiar_para_proveedor(consulta)}, {ciudad}" if ciudad else _limpiar_para_proveedor(consulta),
            limite=MAX_CANDIDATOS,
        )
    except GeocodingError as exc:
        # Timeout, cuota agotada, proveedor caído o sin configurar: nada se inventa, se pide el pin o el barrio.
        log.warning("inmobiliario_ubicacion_geocodificador_fallo", tenant_id=str(tenant_id), codigo=exc.code, status=exc.status)
        return Resolucion(ESTADO_NO_DISPONIBLE, mensaje=SIN_GEOCODIFICADOR)
    if not encontrados:
        return Resolucion(ESTADO_NO_ENCONTRADA, mensaje=NO_ENCONTRADO)
    candidatos = [
        await _con_zona(
            Candidato(
                "geocodificador",
                e.nombre.split(",")[0].strip() or e.nombre,
                e.latitud,
                e.longitud,
                tipo=e.tipo,
                precision=e.precision,
                proveedor=e.proveedor,
            )
        )
        for e in encontrados
    ]
    guardado = await _guardar_cache(proveedor, huella, sesgo, candidatos)
    log.info("inmobiliario_ubicacion_geocodificada", tenant_id=str(tenant_id), candidatos=len(candidatos), cache=guardado)
    return Resolucion(ESTADO_POR_CONFIRMAR, candidatos)


async def resolver_pin(context: ToolContext) -> Resolucion:
    """El pin que compartió el cliente: se usa tal cual, sin geocodificar. Sin pin vigente (24 h, mismo episodio) no hay."""
    pin = await ultima_ubicacion(context)
    if pin is None:
        return Resolucion(
            ESTADO_NO_ENCONTRADA,
            mensaje="No tengo su ubicación compartida. Pídele que la comparta (el clip → Ubicación) o que te diga el barrio.",
        )
    candidato = await _con_zona(Candidato("pin", "tu ubicación compartida", pin.lat, pin.lng, precision="exacta"))
    return Resolucion(ESTADO_CONFIRMADA, [candidato])


# ------------------------------------------------------------------------------------------------ estado en Redis
def _clave(context: ToolContext, nombre: str) -> str:
    return clave_redis(_tenant(), context.conversation_id, nombre)


async def guardar_candidatos(context: ToolContext, candidatos: list[Candidato]) -> None:
    await get_redis().set(
        _clave(context, "ubicacion_candidatos"), json.dumps([c.a_json() for c in candidatos]), ex=TTL_CANDIDATOS_S
    )


async def candidatos_guardados(context: ToolContext) -> list[Candidato]:
    crudo = await get_redis().get(_clave(context, "ubicacion_candidatos"))
    if not crudo:
        return []
    try:
        return [Candidato.de_json(c) for c in json.loads(crudo)]
    except (KeyError, TypeError, ValueError):
        return []


async def guardar_confirmada(context: ToolContext, candidato: Candidato) -> None:
    redis = get_redis()
    await redis.set(_clave(context, "ubicacion_confirmada"), json.dumps(candidato.a_json()), ex=TTL_CONFIRMADA_S)
    await redis.unlink(_clave(context, "ubicacion_candidatos"))  # clave de Redis, no fila de negocio


async def ubicacion_confirmada(context: ToolContext) -> Candidato | None:
    """El lugar que el cliente confirmó en esta conversación (24 h), para la búsqueda (HU-INMO-14), la captación
    (HU-INMO-18) y el entorno (HU-INMO-35). Las coordenadas son del servidor: nunca pasan por el modelo."""
    crudo = await get_redis().get(_clave(context, "ubicacion_confirmada"))
    if not crudo:
        return None
    try:
        return Candidato.de_json(json.loads(crudo))
    except (KeyError, TypeError, ValueError):
        return None


async def _ultimo_texto_del_cliente(context: ToolContext) -> str:
    async with get_session() as session:
        fila = (
            await session.execute(
                text(
                    "SELECT content FROM messages WHERE tenant_id = :t AND conversation_id = :c AND direction = 'inbound' "
                    "AND deleted_at IS NULL ORDER BY created_at DESC, id DESC LIMIT 1"
                ),
                {"t": _tenant(), "c": context.conversation_id},
            )
        ).first()
    return str(fila[0] or "") if fila else ""


def _eleccion_en_el_texto(texto: str, candidatos: list[Candidato], titulo_max: int) -> int | None:
    """Qué candidato (1..n) eligió el cliente según LO QUE ESCRIBIÓ: el número, o el título de la fila que tocó (la lista
    de WhatsApp devuelve el título como texto del mensaje). Sin coincidencia única, `None`."""
    limpio = normalizar_nombre(texto).strip(" .")
    if limpio.isdigit() and 1 <= int(limpio) <= len(candidatos):
        return int(limpio)
    coinciden = [
        n
        for n, c in enumerate(candidatos, start=1)
        if limpio and limpio in (normalizar_nombre(c.nombre), normalizar_nombre(c.nombre[:titulo_max]))
    ]
    return coinciden[0] if len(coinciden) == 1 else None


async def confirmar(context: ToolContext, titulo_max: int = 24) -> Candidato | None:
    """Confirma el candidato que ELIGIÓ EL CLIENTE, leído por el servidor de su último mensaje (número o título de la fila
    tocada) y cruzado con los candidatos que el servidor guardó. El modelo no aporta la elección (ADR-0156 §3: no elige
    él); `None` si no hay candidatos vigentes o el cliente no eligió uno."""
    guardados = await candidatos_guardados(context)
    if not guardados:
        return None
    n = _eleccion_en_el_texto(await _ultimo_texto_del_cliente(context), guardados, titulo_max)
    if n is None:
        return None
    elegido = guardados[n - 1]
    await guardar_confirmada(context, elegido)
    return elegido


async def expirar_geocache_todos() -> int:
    """El cron: anula lo vencido de TODOS los negocios no borrados (también suspendidos o sin el pack activo: la licencia
    del proveedor vence igual). Cada uno bajo su `tenant_scope`; uno que falla no corta a los demás."""
    from sqlalchemy import select

    from core.db.models import Tenant
    from core.shared.tenant import tenant_scope

    async with get_session() as session:
        negocios = list((await session.execute(select(Tenant.id).where(Tenant.deleted_at.is_(None)))).scalars())
    total = 0
    for tenant_id in negocios:
        try:
            async with tenant_scope(tenant_id):
                total += await expirar_geocache()
        except Exception as exc:
            log.error("inmobiliario_expirar_geocache_fallo", tenant_id=str(tenant_id), error=type(exc).__name__)
    return total
