"""Puntos de interés y cercanías precalculadas (ADR-0156 §1, HU-INMO-13).

Dos trabajos, dos crons (`jobs.py`):

- `refrescar_pois` (diario, por ciudad vencida): baja de OpenStreetMap los puntos de interés alrededor de los inmuebles de cada ciudad y los
  escribe en las tablas DE CADA NEGOCIO (ODbL permite guardar; hay que atribuir «© OpenStreetMap contributors»). Se baja
  UNA vez por ciudad (la caché vive solo durante la corrida) y cada negocio escribe su copia dentro de su `tenant_scope`.
  Idempotente: el mismo elemento de OSM (`fuente_id`) se actualiza, no se duplica; lo que OSM ya no trae se marca con
  `deleted_at` (sin borrado físico). Los puntos propios del negocio (`fuente = 'negocio'`) no se tocan.
- `recalcular_cercanias` (nocturno): para cada inmueble vigente y ubicado, el POI más cercano de cada categoría dentro
  del radio máximo (2 km por defecto) y cuántos hay en el radio de conteo. Es incremental: solo los inmuebles sin cálculo,
  editados después de su último cálculo, o cuando algún POI del negocio cambió después.

La red sale por `plugin_http(NETWORK)` (ADR-0052): el host de Overpass está fijo en el código y en el manifest, nunca
viene de la configuración. Todo SQL corre bajo RLS y además filtra por `tenant_id` (ADR-0012). Las distancias se guardan
exactas; quien las muestra al cliente las redondea (`redondear_distancia`, 100 m: design.md «Explicación»).
"""

from __future__ import annotations

import math
import time
import unicodedata
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select, text

from core.db.models import Tenant
from core.db.session import get_session
from core.mcp.types import plugin_http
from core.shared.logger import get_logger
from core.shared.tenant import get_current_tenant_id, tenant_scope
from pack_inmobiliario.config import InmobiliarioConfig
from pack_inmobiliario.models import CATEGORIAS_POI

log = get_logger(__name__)

PLUGIN_ID = "pack_inmobiliario"
# Única salida a red del pack (ADR-0052): lista cerrada en el código. Debe coincidir con el manifest del pyproject.
OVERPASS_HOST = "overpass-api.de"
NETWORK = (OVERPASS_HOST,)
OVERPASS_URL = f"https://{OVERPASS_HOST}/api/interpreter"
OVERPASS_TIMEOUT_S = 120.0
ATRIBUCION = "© OpenStreetMap contributors (ODbL)"
# Un rectángulo más grande que esto no es una ciudad: se omite en lugar de pedirle a Overpass medio país.
MAX_GRADOS_BBOX = 1.0
# Filas por INSERT … ON CONFLICT (un negocio grande no manda miles de parámetros de golpe).
LOTE_UPSERT = 500

# Etiquetas de OSM de cada categoría, en el orden en que se prueban para clasificar un elemento con varias.
ETIQUETAS_OSM: Mapping[str, tuple[tuple[str, str], ...]] = {
    "colegio": (("amenity", "school"),),
    "universidad": (("amenity", "university"), ("amenity", "college")),
    "transporte_masivo": (
        ("amenity", "bus_station"),
        ("railway", "station"),
        ("railway", "subway_entrance"),
        ("railway", "tram_stop"),
        ("aerialway", "station"),
        ("public_transport", "station"),
    ),
    "supermercado": (("shop", "supermarket"),),
    "parque": (("leisure", "park"),),
    "hospital": (("amenity", "hospital"), ("amenity", "clinic")),
    "centro_comercial": (("shop", "mall"),),
}


class ErrorDescarga(RuntimeError):
    """La descarga de OpenStreetMap falló (red, Overpass o respuesta truncada). El mensaje no lleva datos de negocio."""


@dataclass(frozen=True)
class PoiOsm:
    """Un punto de interés ya normalizado (de OSM o del seed)."""

    categoria: str
    nombre: str | None
    lat: float
    lng: float
    fuente_id: str
    fuente: str = "osm"


@dataclass(frozen=True)
class Bbox:
    sur: float
    oeste: float
    norte: float
    este: float

    def une(self, otro: Bbox) -> Bbox:
        return Bbox(
            min(self.sur, otro.sur), min(self.oeste, otro.oeste), max(self.norte, otro.norte), max(self.este, otro.este)
        )

    def contiene(self, lat: float, lng: float) -> bool:
        return self.sur <= lat <= self.norte and self.oeste <= lng <= self.este

    @property
    def valido(self) -> bool:
        return (self.norte - self.sur) <= MAX_GRADOS_BBOX and (self.este - self.oeste) <= MAX_GRADOS_BBOX

    def clave(self) -> tuple[float, float, float, float]:
        return (self.sur, self.oeste, self.norte, self.este)


@dataclass(frozen=True)
class ResultadoRecalculo:
    inmuebles: int
    filas: int
    duracion_ms: int


@dataclass(frozen=True)
class ResultadoRefresco:
    recibidos: int
    escritos: int
    retirados: int


def normalizar_nombre(nombre: str) -> str:
    """Minúsculas, sin tildes y con espacios simples: lo que se compara por trigramas."""
    sin_tildes = "".join(c for c in unicodedata.normalize("NFKD", nombre) if not unicodedata.combining(c))
    return " ".join(sin_tildes.lower().split())


def redondear_distancia(distancia_m: int | float | None) -> int | None:
    """Redondea a 100 m (no se puede triangular la dirección reservada, D-SPEC-28-8). Nunca devuelve 0: «a menos de
    100 m» se muestra como 100."""
    if distancia_m is None:
        return None
    return max(100, math.floor(float(distancia_m) / 100.0 + 0.5) * 100)


# Constantes de la corrida: un presupuesto por debajo del `task_time_limit` de Celery (300 s). Lo que no alcanza se retoma en
# la corrida siguiente (los crons son diarios y solo atienden lo vencido).
PRESUPUESTO_S = 200.0
VIGENCIA_POIS = timedelta(days=30)
BUFFER_BBOX_M = 500


def _tenant() -> uuid.UUID:
    tenant_id = get_current_tenant_id()
    if tenant_id is None:
        raise RuntimeError("tenant_id requerido: usar dentro de tenant_scope()")
    return tenant_id


async def _config(config: InmobiliarioConfig | None) -> InmobiliarioConfig:
    if config is not None:
        return config
    from core.plugin_manager import plugin_manager
    from core.shared.exceptions import PluginError

    try:
        cargada = await plugin_manager.load_config(PLUGIN_ID)
    except PluginError:  # proceso sin los plugins escaneados (CLI, pruebas): valores por defecto
        return InmobiliarioConfig()
    return cargada if isinstance(cargada, InmobiliarioConfig) else InmobiliarioConfig()


# ------------------------------------------------------------------------------------------------ OpenStreetMap
def consulta_overpass(bbox: Bbox) -> str:
    """Consulta Overpass QL con las etiquetas de las siete categorías dentro del rectángulo (sur, oeste, norte, este)."""
    caja = f"({bbox.sur:.6f},{bbox.oeste:.6f},{bbox.norte:.6f},{bbox.este:.6f})"
    filtros = [
        f'nwr["{clave}"="{valor}"]{caja};' for etiquetas in ETIQUETAS_OSM.values() for clave, valor in etiquetas
    ]
    return f"[out:json][timeout:90];({''.join(filtros)});out center tags;"


def _categoria_de(tags: Mapping[str, Any]) -> str | None:
    for categoria, etiquetas in ETIQUETAS_OSM.items():
        if any(tags.get(clave) == valor for clave, valor in etiquetas):
            return categoria
    return None


def parsear_overpass(payload: Any) -> list[PoiOsm]:
    """De la respuesta de Overpass a puntos de interés. Un nodo trae `lat`/`lon`; una vía o relación, `center`.

    Lanza `ErrorDescarga` si la respuesta no es la esperada o Overpass avisa que se cortó (`remark` de error de tiempo o
    de memoria): una descarga incompleta NO debe usarse, porque retiraría puntos que sí existen."""
    if not isinstance(payload, dict) or not isinstance(payload.get("elements"), list):
        raise ErrorDescarga("respuesta de Overpass sin elementos")
    remark = str(payload.get("remark") or "")
    if "runtime error" in remark.lower() or "out of memory" in remark.lower():
        raise ErrorDescarga("Overpass cortó la respuesta")
    vistos: dict[str, PoiOsm] = {}
    for elemento in payload["elements"]:
        if not isinstance(elemento, dict):
            continue
        tags = elemento.get("tags")
        tipo, osm_id = elemento.get("type"), elemento.get("id")
        if not isinstance(tags, dict) or tipo not in {"node", "way", "relation"} or not isinstance(osm_id, int):
            continue
        categoria = _categoria_de(tags)
        if categoria is None:
            continue
        centro = elemento if tipo == "node" else elemento.get("center")
        if not isinstance(centro, dict):
            continue
        lat, lng = centro.get("lat"), centro.get("lon")
        if not isinstance(lat, int | float) or not isinstance(lng, int | float):
            continue
        if not (-90 <= lat <= 90 and -180 <= lng <= 180) or math.isnan(lat) or math.isnan(lng):
            continue
        # Sin nombre en OSM queda NULL: el texto «sin nombre» lo resuelve quien lo muestra (ADR-0017, no va en código).
        nombre = str(tags.get("name") or "").strip()[:200] or None
        fuente_id = f"{tipo}/{osm_id}"
        vistos[fuente_id] = PoiOsm(categoria, nombre, float(lat), float(lng), fuente_id)
    return list(vistos.values())


async def descargar_osm(bbox: Bbox) -> list[PoiOsm]:
    """Baja de Overpass los puntos de interés del rectángulo. Lanza `ErrorDescarga` si algo sale mal."""
    respuesta = await plugin_http(NETWORK).request(
        "POST",
        OVERPASS_URL,
        data={"data": consulta_overpass(bbox)},
        headers={"User-Agent": "solvershub-agent-core/inmobiliario (puntos de interes)"},
        timeout=OVERPASS_TIMEOUT_S,
    )
    if "error" in respuesta:
        # `ScopedHttp` ya trae un mensaje sin la URL completa; no se arrastra más detalle.
        raise ErrorDescarga(str(respuesta["error"]))
    if respuesta.get("status") != 200:
        raise ErrorDescarga(f"Overpass respondió {respuesta.get('status')}")
    return parsear_overpass(respuesta.get("data"))


# ------------------------------------------------------------------------------------------------ escritura por negocio
_UPSERT_POI = text(
    """
    INSERT INTO pack_inmobiliario_pois
        (id, tenant_id, categoria, nombre, nombre_norm, ciudad, lat, lng, geom, fuente, fuente_id, refrescado_at,
         created_at, updated_at)
    VALUES
        (:id, :tenant_id, :categoria, :nombre, :nombre_norm, :ciudad, :lat, :lng,
         ST_SetSRID(ST_MakePoint(:lng, :lat), 4326)::geography, :fuente, :fuente_id, :ahora, :ahora, :ahora)
    ON CONFLICT (tenant_id, fuente, fuente_id) WHERE deleted_at IS NULL DO UPDATE SET
        categoria = EXCLUDED.categoria,
        nombre = EXCLUDED.nombre,
        nombre_norm = EXCLUDED.nombre_norm,
        ciudad = EXCLUDED.ciudad,
        lat = EXCLUDED.lat,
        lng = EXCLUDED.lng,
        geom = EXCLUDED.geom,
        refrescado_at = EXCLUDED.refrescado_at,
        -- `updated_at` solo avanza si el punto cambió de verdad: es lo que dispara el recálculo de las cercanías.
        updated_at = CASE
            WHEN pack_inmobiliario_pois.categoria IS DISTINCT FROM EXCLUDED.categoria
              OR pack_inmobiliario_pois.nombre IS DISTINCT FROM EXCLUDED.nombre
              OR NOT ST_OrderingEquals(pack_inmobiliario_pois.geom::geometry, EXCLUDED.geom::geometry)
            THEN EXCLUDED.updated_at ELSE pack_inmobiliario_pois.updated_at END
    WHERE pack_inmobiliario_pois.tenant_id = :tenant_id
    """
)


async def escribir_pois(pois: Sequence[PoiOsm], *, ciudad: str | None, ahora: datetime | None = None) -> int:
    """Upsert de los puntos en el negocio actual por `(fuente, fuente_id)`. Devuelve cuántos se enviaron."""
    tenant_id = _tenant()
    ahora = ahora or datetime.now(UTC)
    for categoria in {p.categoria for p in pois}:
        if categoria not in CATEGORIAS_POI:
            raise ValueError(f"categoría de punto de interés desconocida: {categoria}")
    escritos = 0
    for inicio in range(0, len(pois), LOTE_UPSERT):
        lote = pois[inicio : inicio + LOTE_UPSERT]
        filas = [
            {
                "id": uuid.uuid4(),
                "tenant_id": tenant_id,
                "categoria": p.categoria,
                "nombre": p.nombre,
                "nombre_norm": normalizar_nombre(p.nombre or ""),
                "ciudad": ciudad,
                "lat": p.lat,
                "lng": p.lng,
                "fuente": p.fuente,
                "fuente_id": p.fuente_id,
                "ahora": ahora,
            }
            for p in lote
        ]
        async with get_session() as session:
            # Carrera con `purge_tenant`: la purga toma el negocio con FOR UPDATE, así que esta lectura con FOR SHARE las
            # serializa y no queda ninguna fila huérfana de un negocio ya purgado o suspendido.
            activo = (
                await session.execute(
                    text("SELECT 1 FROM tenants WHERE id = :t AND status = 'active' AND deleted_at IS NULL FOR SHARE"),
                    {"t": tenant_id},
                )
            ).first()
            if activo is None:
                raise RuntimeError("negocio no activo: no se escriben puntos de interés")
            await session.execute(_UPSERT_POI, filas)
        escritos += len(filas)
    return escritos


async def retirar_pois_osm_ausentes(*, ciudad: str | None, desde: datetime) -> int:
    """Marca `deleted_at` en los POI de OSM de la ciudad que esta corrida NO volvió a ver (`refrescado_at < desde`).
    Sin borrado físico. Los puntos del negocio (`fuente = 'negocio'`) no se tocan."""
    async with get_session() as session:
        resultado = await session.execute(
            text(
                """
                UPDATE pack_inmobiliario_pois
                   SET deleted_at = :desde, updated_at = :desde
                 WHERE tenant_id = :tenant_id AND fuente = 'osm' AND deleted_at IS NULL
                   AND ciudad IS NOT DISTINCT FROM :ciudad AND refrescado_at < :desde
                """
            ),
            {"tenant_id": _tenant(), "ciudad": ciudad, "desde": desde},
        )
        return int(getattr(resultado, "rowcount", 0) or 0)


async def refrescar_negocio(pois: Sequence[PoiOsm], *, ciudad: str | None) -> ResultadoRefresco:
    """Escribe en el negocio actual el resultado de una descarga completa de OSM y retira lo que ya no viene.

    Una descarga vacía NO retira nada: sin puntos no hay forma de distinguir «la ciudad ya no tiene colegios» de una
    descarga rota."""
    inicio = datetime.now(UTC)
    escritos = await escribir_pois(pois, ciudad=ciudad, ahora=inicio)
    retirados = await retirar_pois_osm_ausentes(ciudad=ciudad, desde=inicio) if pois else 0
    return ResultadoRefresco(recibidos=len(pois), escritos=escritos, retirados=retirados)


# ------------------------------------------------------------------------------------------------ ciudades y rectángulos
async def bbox_por_ciudad(margen_m: int, *, solo_vencidas: bool = False) -> dict[str, tuple[str, Bbox]]:
    """Por ciudad (clave normalizada) del negocio actual: su nombre y el rectángulo de sus inmuebles ubicados, más un
    margen. Solo cuenta inmuebles vivos con ubicación; los que no tienen ciudad usan la de la configuración."""
    cfg = await _config(None)
    margen_lat = margen_m / 111_320.0
    vigentes: set[str] = set()
    if solo_vencidas:
        # Ciudades cuyos puntos de OSM se refrescaron hace menos de `VIGENCIA_POIS`: no se vuelven a bajar.
        async with get_session() as session:
            filas_v = await session.execute(
                text(
                    "SELECT ciudad FROM pack_inmobiliario_pois WHERE tenant_id = :t AND fuente = 'osm' "
                    "AND deleted_at IS NULL AND fuente_id NOT LIKE 'ejemplo/%' GROUP BY ciudad HAVING max(refrescado_at) > :corte"
                ),
                {"t": _tenant(), "corte": datetime.now(UTC) - VIGENCIA_POIS},
            )
            vigentes = {normalizar_nombre(f[0]) for f in filas_v if f[0]}
    async with get_session() as session:
        filas = (
            await session.execute(
                text(
                    """
                    SELECT coalesce(nullif(btrim(ciudad), ''), :defecto) AS ciudad,
                           min(lat) AS sur, min(lng) AS oeste, max(lat) AS norte, max(lng) AS este
                      FROM pack_inmobiliario_inmuebles
                     WHERE tenant_id = :tenant_id AND deleted_at IS NULL AND geom IS NOT NULL
                  GROUP BY 1
                    """
                ),
                {"tenant_id": _tenant(), "defecto": cfg.ciudad_por_defecto},
            )
        ).all()
    salida: dict[str, tuple[str, Bbox]] = {}
    for ciudad, sur, oeste, norte, este in filas:
        if not ciudad:
            continue
        lat_media = (sur + norte) / 2
        margen_lng = margen_m / (111_320.0 * max(0.1, math.cos(math.radians(lat_media))))
        caja = Bbox(sur - margen_lat, oeste - margen_lng, norte + margen_lat, este + margen_lng)
        if not caja.valido:
            # Un inmueble con coordenadas absurdas no debe estirar la ciudad de los demás negocios.
            log.warning("inmobiliario_pois_bbox_invalido", tenant_id=str(_tenant()))
            continue
        if normalizar_nombre(ciudad) in vigentes:
            continue
        salida[normalizar_nombre(ciudad)] = (ciudad, caja)
    return salida


async def _negocios_activos() -> list[uuid.UUID]:
    """Negocios activos que tienen el pack entre sus habilidades (`packs_del_negocio`, molde de pack-subscriptions)."""
    from core.agents.instalaciones_agente import packs_del_negocio

    async with get_session() as session:
        todos = list(
            (await session.execute(select(Tenant.id).where(Tenant.deleted_at.is_(None), Tenant.status == "active")))
            .scalars()
            .all()
        )
    con_pack: list[uuid.UUID] = []
    for tenant_id in todos:
        try:
            async with tenant_scope(tenant_id):
                if PLUGIN_ID in await packs_del_negocio(tenant_id):
                    con_pack.append(tenant_id)
        except Exception as exc:
            log.error("inmobiliario_negocio_pack_fallo", tenant_id=str(tenant_id), error=type(exc).__name__)
    return con_pack


async def refrescar_todos(descargar: Any = None, *, presupuesto_s: float = PRESUPUESTO_S) -> int:
    """El cron diario de puntos de interés. Recorre los negocios con el pack, junta los rectángulos por ciudad, baja cada
    ciudad UNA vez y cada negocio escribe lo que cae en SU rectángulo. Solo atiende las ciudades vencidas (sin puntos de
    OSM o refrescados hace más de 30 días) y corta al agotar `presupuesto_s`: lo que falta se retoma en la corrida
    siguiente. Un negocio o una ciudad que falla no corta a los demás. Devuelve los puntos escritos. `descargar` se inyecta en las pruebas; en producción es `descargar_osm`."""
    descargar = descargar or descargar_osm
    limite = time.monotonic() + presupuesto_s
    por_negocio: dict[uuid.UUID, dict[str, tuple[str, Bbox]]] = {}
    for tenant_id in await _negocios_activos():
        try:
            async with tenant_scope(tenant_id):
                cfg = await _config(None)
                cajas = await bbox_por_ciudad(cfg.radio_cercania_max_m + BUFFER_BBOX_M, solo_vencidas=True)
            if cajas:
                por_negocio[tenant_id] = cajas
        except Exception as exc:
            log.error("inmobiliario_pois_negocio_fallo", tenant_id=str(tenant_id), fase="bbox", error=type(exc).__name__)
    unidas: dict[str, Bbox] = {}
    for cajas in por_negocio.values():
        for clave, (_, caja) in cajas.items():
            unidas[clave] = unidas[clave].une(caja) if clave in unidas else caja
    # Caché de la corrida: vive en esta variable local y muere con ella (nada a nivel de módulo, design.md).
    descargadas: dict[str, list[PoiOsm]] = {}
    for clave, caja in unidas.items():
        if time.monotonic() > limite:
            log.warning("inmobiliario_pois_presupuesto_agotado", pendientes=len(unidas) - len(descargadas))
            break
        if not caja.valido:
            log.warning("inmobiliario_pois_ciudad_omitida", motivo="rectangulo_demasiado_grande")
            continue
        try:
            descargadas[clave] = await descargar(caja)
        except ErrorDescarga as exc:
            log.warning("inmobiliario_pois_descarga_fallo", error=str(exc)[:200])
    total = 0
    for tenant_id, cajas in por_negocio.items():
        if time.monotonic() > limite + 60:  # la escritura es rápida; el margen evita cortar a medias un negocio
            break
        for clave, (ciudad, caja) in cajas.items():
            if clave not in descargadas:
                continue
            propios = [p for p in descargadas[clave] if caja.contiene(p.lat, p.lng)]
            try:
                async with tenant_scope(tenant_id):
                    resultado = await refrescar_negocio(propios, ciudad=ciudad)
                total += resultado.escritos
                log.info(
                    "inmobiliario_pois_refrescados",
                    tenant_id=str(tenant_id),
                    escritos=resultado.escritos,
                    retirados=resultado.retirados,
                    fuente=ATRIBUCION,
                )
            except Exception as exc:
                log.error(
                    "inmobiliario_pois_negocio_fallo", tenant_id=str(tenant_id), fase="escritura", error=type(exc).__name__
                )
    return total


# ------------------------------------------------------------------------------------------------ cercanías
_RECALCULAR = text(
    """
    WITH objetivo AS (
        SELECT i.id, i.geom, i.lat, i.lng
          FROM pack_inmobiliario_inmuebles i
         WHERE i.tenant_id = :tenant_id AND i.deleted_at IS NULL
           AND i.estado_comercial <> 'retirado' AND i.geom IS NOT NULL
           AND (
                :todos
                OR NOT EXISTS (
                    SELECT 1 FROM pack_inmobiliario_cercanias c
                     WHERE c.tenant_id = i.tenant_id AND c.inmueble_id = i.id AND c.calculado_at >= i.updated_at
                       AND c.calculado_at >= coalesce(
                           (SELECT max(p.updated_at) FROM pack_inmobiliario_pois p WHERE p.tenant_id = :tenant_id),
                           '-infinity'::timestamptz)
                )
                OR (SELECT count(*) FROM pack_inmobiliario_cercanias c
                     WHERE c.tenant_id = i.tenant_id AND c.inmueble_id = i.id) < cardinality(CAST(:categorias AS text[]))
           )
    )
    INSERT INTO pack_inmobiliario_cercanias
        (tenant_id, inmueble_id, categoria, poi_id, distancia_m, conteo_radio, calculado_at)
    SELECT :tenant_id, o.id, c.categoria, cerca.poi_id, cerca.distancia_m, coalesce(cerca.n, 0), :ahora
      FROM objetivo o
     CROSS JOIN unnest(CAST(:categorias AS text[])) AS c(categoria)
      LEFT JOIN LATERAL (
            -- Un solo recorrido por inmueble y categoría: el más cercano y cuántos hay en el radio de conteo. El rango por
            -- lat/lng (float8, LEAKPROOF) usa el índice (tenant_id, categoria, lat) aun con RLS forzada; `ST_DWithin`
            -- mide la distancia exacta sobre lo que queda.
            SELECT (array_agg(x.id ORDER BY x.d, x.id))[1] AS poi_id,
                   round(min(x.d))::int AS distancia_m,
                   count(*) FILTER (WHERE x.d <= :radio_conteo)::int AS n
              FROM (
                    SELECT p.id, ST_Distance(p.geom, o.geom) AS d
                      FROM pack_inmobiliario_pois p
                     WHERE p.tenant_id = :tenant_id AND p.categoria = c.categoria AND p.deleted_at IS NULL
                       AND p.lat BETWEEN o.lat - :dlat AND o.lat + :dlat
                       AND p.lng BETWEEN o.lng - :dlat / greatest(cos(radians(o.lat)), 0.01)
                                     AND o.lng + :dlat / greatest(cos(radians(o.lat)), 0.01)
                       AND ST_DWithin(p.geom, o.geom, :radio_max)
              ) x
      ) cerca ON true
    ON CONFLICT (tenant_id, inmueble_id, categoria) DO UPDATE SET
        poi_id = EXCLUDED.poi_id,
        distancia_m = EXCLUDED.distancia_m,
        conteo_radio = EXCLUDED.conteo_radio,
        calculado_at = EXCLUDED.calculado_at
    """
)


async def recalcular_negocio(config: InmobiliarioConfig | None = None, *, todos: bool = False) -> ResultadoRecalculo:
    """Recalcula las cercanías de los inmuebles vigentes (no retirados) y ubicados del negocio actual (los pendientes, o todos con `todos`).

    Un solo SQL: por inmueble y categoría, el POI más cercano dentro del radio máximo (`LATERAL` + `ST_DWithin` sobre el
    GIST `(tenant_id, geom)`) y el conteo en el radio de conteo. Sin POI cerca, la fila queda con `poi_id` y
    `distancia_m` en NULL."""
    cfg = await _config(config)
    inicio = time.perf_counter()
    ahora = datetime.now(UTC)
    async with get_session() as session:
        resultado = await session.execute(
            _RECALCULAR,
            {
                "tenant_id": _tenant(),
                "todos": todos,
                "categorias": list(CATEGORIAS_POI),
                "radio_max": float(cfg.radio_cercania_max_m),
                # Grados de latitud del radio, con un 1 % de holgura (el elipsoide pesa menos de 0,5 %).
                "dlat": cfg.radio_cercania_max_m / 110_574.0 * 1.01,
                "radio_conteo": float(min(cfg.radio_conteo_m, cfg.radio_cercania_max_m)),
                "ahora": ahora,
            },
        )
        filas = int(getattr(resultado, "rowcount", 0) or 0)
    duracion = int((time.perf_counter() - inicio) * 1000)
    inmuebles = filas // len(CATEGORIAS_POI)
    log.info("inmobiliario_cercanias_recalculadas", tenant_id=str(_tenant()), inmuebles=inmuebles, duracion_ms=duracion)
    return ResultadoRecalculo(inmuebles=inmuebles, filas=filas, duracion_ms=duracion)


async def recalcular_todos(*, presupuesto_s: float = PRESUPUESTO_S) -> int:
    """El cron nocturno: recorre los negocios y recalcula los inmuebles pendientes. Uno que falla no corta a los demás; al
    agotar el presupuesto la corrida termina y los pendientes se atienden la noche siguiente."""
    total = 0
    limite = time.monotonic() + presupuesto_s
    for tenant_id in await _negocios_activos():
        if time.monotonic() > limite:
            log.warning("inmobiliario_cercanias_presupuesto_agotado")
            break
        try:
            async with tenant_scope(tenant_id):
                total += (await recalcular_negocio()).inmuebles
        except Exception as exc:
            log.error("inmobiliario_cercanias_negocio_fallo", tenant_id=str(tenant_id), error=type(exc).__name__)
    return total


async def cercanias_de(inmueble_ids: Iterable[uuid.UUID]) -> dict[uuid.UUID, dict[str, dict[str, Any]]]:
    """Cercanías ya calculadas de los inmuebles dados (negocio actual): `{inmueble: {categoria: {...}}}` con la distancia
    EXACTA; quien la muestre al cliente la pasa por `redondear_distancia`. Solo categorías con un POI dentro del radio."""
    ids = list(inmueble_ids)
    if not ids:
        return {}
    async with get_session() as session:
        filas = (
            await session.execute(
                text(
                    """
                    SELECT c.inmueble_id, c.categoria, c.distancia_m, c.conteo_radio, p.nombre
                      FROM pack_inmobiliario_cercanias c
                      JOIN pack_inmobiliario_pois p ON p.tenant_id = c.tenant_id AND p.id = c.poi_id
                     WHERE c.tenant_id = :tenant_id AND c.inmueble_id = ANY(:ids) AND c.distancia_m IS NOT NULL
                       AND p.deleted_at IS NULL
                    """
                ),
                {"tenant_id": _tenant(), "ids": ids},
            )
        ).all()
    salida: dict[uuid.UUID, dict[str, dict[str, Any]]] = {}
    for inmueble_id, categoria, distancia, conteo, nombre in filas:
        salida.setdefault(inmueble_id, {})[categoria] = {
            "distancia_m": distancia,
            "conteo_radio": conteo,
            "nombre": nombre,
        }
    return salida


# Configuración del negocio para los demás módulos del pack (zonas, ubicación): con valores por defecto fuera de un proceso con plugins.
cargar_config = _config
