"""Zonas por negocio: barrios, localidades y municipios (ADR-0156 §2, HU-INMO-12).

Cada negocio guarda SU copia de las zonas (las de OpenStreetMap se importan por ciudad con Overpass, ODbL permite
guardar; las propias van con `fuente = 'negocio'`). Todo corre dentro de un `tenant_scope()` y bajo RLS, y cada consulta
filtra además por `tenant_id` y `deleted_at IS NULL` (defensa en profundidad).

Lo que ofrece a quien busca (HU-INMO-14/18/35), como funciones planas:

- `buscar_zonas`: por trigramas sobre el nombre normalizado y sus alias («Chapinero» → «Chapinero Alto», «Chapinero Central»).
- `zona_de_punto`: la zona más específica que contiene un punto.

Overpass sale por `plugin_http` hacia el mismo host (y lista cerrada) que los puntos de interés.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import text

from core.db.session import get_session
from core.mcp.types import plugin_http
from core.shared.logger import get_logger
from core.shared.tenant import get_current_tenant_id
from pack_inmobiliario import cercanias
from pack_inmobiliario.cercanias import ErrorDescarga, normalizar_nombre

log = get_logger(__name__)

NETWORK = cercanias.NETWORK  # misma lista cerrada que los puntos de interés (ADR-0052)

# Una consulta por ciudad (uso justo de Overpass): relaciones administrativas de nivel 8 a 10 y lugares con nombre.
NIVEL_A_TIPO: Mapping[str, str] = {"8": "municipio", "9": "localidad", "10": "barrio"}
LUGAR_A_TIPO: Mapping[str, str] = {"neighbourhood": "barrio", "quarter": "sector", "suburb": "localidad"}
UMBRAL_SIMILITUD = 0.4
LOTE_ZONAS = 200


@dataclass(frozen=True)
class ZonaOsm:
    """Una zona ya normalizada (de OSM o del seed): su geometría va como WKT `MULTIPOLYGON` en lng/lat."""

    nombre: str
    tipo: str
    wkt: str
    fuente_id: str
    alias: tuple[str, ...] = ()
    contexto: str = "urbano"
    fuente: str = "osm"


@dataclass(frozen=True)
class ZonaEncontrada:
    id: uuid.UUID
    nombre: str
    tipo: str
    contexto: str
    ciudad: str | None
    lat: float
    lng: float
    padre_id: uuid.UUID | None
    similitud: float
    exacta: bool


@dataclass
class ResultadoImportacion:
    ciudades: int = 0
    escritas: int = 0
    retiradas: int = 0
    omitidas: list[str] = field(default_factory=list)


def _tenant() -> uuid.UUID:
    tenant_id = get_current_tenant_id()
    if tenant_id is None:
        raise RuntimeError("tenant_id requerido: usar dentro de tenant_scope()")
    return tenant_id


# ------------------------------------------------------------------------------------------------ consultas
_BUSCAR = text(
    """
    SELECT z.id, z.nombre, z.tipo, z.contexto, z.ciudad, ST_Y(z.centroide) AS lat, ST_X(z.centroide) AS lng, z.padre_id,
           greatest(similarity(z.nombre_norm, :q),
                    coalesce((SELECT max(similarity(a, :q)) FROM unnest(z.alias) AS a), 0)) AS sim,
           (z.nombre_norm = :q OR :q = ANY(z.alias)) AS exacta
      FROM pack_inmobiliario_zonas z
     WHERE z.tenant_id = :tenant_id AND z.deleted_at IS NULL
       AND (z.nombre_norm % :q OR z.nombre_norm LIKE :patron OR :q = ANY(z.alias)
            OR EXISTS (SELECT 1 FROM unnest(z.alias) AS a WHERE a % :q))
       AND (CAST(:ciudad AS text) IS NULL OR z.ciudad IS NULL OR lower(z.ciudad) = :ciudad)
  ORDER BY exacta DESC, sim DESC, z.nombre_norm, z.id
     LIMIT :limite
    """
)


async def buscar_zonas(consulta: str, *, ciudad: str | None = None, limite: int = 5) -> list[ZonaEncontrada]:
    """Zonas del negocio que se parecen al texto: igualdad (nombre o alias), prefijo o trigramas, las más parecidas primero.
    `ciudad` acota a esa ciudad (sin tildes ni mayúsculas); una zona sin ciudad cuenta para cualquiera."""
    q = normalizar_nombre(consulta)
    if len(q) < 3:
        return []
    ciudad_norm = normalizar_nombre(ciudad) if ciudad else None
    async with get_session() as session:
        filas = (
            await session.execute(
                _BUSCAR,
                {
                    "tenant_id": _tenant(),
                    "q": q,
                    "patron": f"{q.replace('%', '').replace('_', '')}%",
                    "ciudad": ciudad_norm,
                    "limite": max(1, min(limite, 20)),
                },
            )
        ).all()
    return [
        ZonaEncontrada(f.id, f.nombre, f.tipo, f.contexto, f.ciudad, f.lat, f.lng, f.padre_id, float(f.sim), bool(f.exacta))
        for f in filas
        if f.exacta or f.sim >= UMBRAL_SIMILITUD or q in f.nombre.lower()
    ]


async def zona_de_punto(lat: float, lng: float) -> ZonaEncontrada | None:
    """La zona más específica del negocio que contiene el punto (barrio antes que localidad antes que municipio)."""
    async with get_session() as session:
        fila = (
            await session.execute(
                text(
                    """
                    SELECT z.id, z.nombre, z.tipo, z.contexto, z.ciudad, ST_Y(z.centroide) AS lat, ST_X(z.centroide) AS lng,
                           z.padre_id
                      FROM pack_inmobiliario_zonas z
                     WHERE z.tenant_id = :tenant_id AND z.id = pack_inmobiliario_zona_de(:tenant_id, :lng, :lat)
                    """
                ),
                {"tenant_id": _tenant(), "lat": lat, "lng": lng},
            )
        ).first()
    if fila is None:
        return None
    return ZonaEncontrada(fila.id, fila.nombre, fila.tipo, fila.contexto, fila.ciudad, fila.lat, fila.lng, fila.padre_id, 1.0, True)


# ------------------------------------------------------------------------------------------------ OpenStreetMap
def consulta_overpass_zonas(bbox: cercanias.Bbox) -> str:
    """Overpass QL de las zonas del rectángulo (sur, oeste, norte, este) con su geometría."""
    caja = f"({bbox.sur:.6f},{bbox.oeste:.6f},{bbox.norte:.6f},{bbox.este:.6f})"
    return (
        "[out:json][timeout:120];("
        f'rel["boundary"="administrative"]["admin_level"~"^(8|9|10)$"]["name"]{caja};'
        f'rel["place"~"^(neighbourhood|quarter|suburb)$"]["name"]{caja};'
        f'way["place"~"^(neighbourhood|quarter|suburb)$"]["name"]{caja};'
        ");out geom tags;"
    )


def _tipo_osm(tags: Mapping[str, Any]) -> str | None:
    if tags.get("boundary") == "administrative":
        return NIVEL_A_TIPO.get(str(tags.get("admin_level")))
    return LUGAR_A_TIPO.get(str(tags.get("place")))


def _unir_anillos(tramos: Sequence[Sequence[tuple[float, float]]]) -> list[list[tuple[float, float]]]:
    """Une tramos de línea (lng, lat) que comparten extremos hasta cerrar anillos. Lo que no cierra se descarta."""
    pendientes = [list(t) for t in tramos if len(t) >= 2]
    cerrados: list[list[tuple[float, float]]] = []
    while pendientes:
        actual = pendientes.pop()
        avanzo = True
        while avanzo and actual[0] != actual[-1]:
            avanzo = False
            for i, otro in enumerate(pendientes):
                if actual[-1] == otro[0]:
                    actual += otro[1:]
                elif actual[-1] == otro[-1]:
                    actual += otro[::-1][1:]
                elif actual[0] == otro[-1]:
                    actual = otro + actual[1:]
                elif actual[0] == otro[0]:
                    actual = otro[::-1] + actual[1:]
                else:
                    continue
                pendientes.pop(i)
                avanzo = True
                break
        if actual[0] == actual[-1] and len(actual) >= 4:
            cerrados.append(actual)
    return cerrados


def _wkt(anillos: Sequence[Sequence[tuple[float, float]]]) -> str:
    poligonos = ",".join("((" + ",".join(f"{x:.7f} {y:.7f}" for x, y in anillo) + "))" for anillo in anillos)
    return f"MULTIPOLYGON({poligonos})"


def _punto(nodo: Any) -> tuple[float, float] | None:
    try:
        return (float(nodo["lon"]), float(nodo["lat"]))
    except (KeyError, TypeError, ValueError):
        return None


def parsear_overpass_zonas(payload: Any) -> list[ZonaOsm]:
    """Overpass JSON (`out geom tags`) → zonas. Descarta lo que no cierra un anillo o no tiene nombre. Solo se usan los
    contornos exteriores; los huecos no cambian a qué barrio pertenece un inmueble."""
    elementos = payload.get("elements") if isinstance(payload, dict) else None
    vistas: dict[str, ZonaOsm] = {}
    for el in elementos if isinstance(elementos, list) else []:
        if not isinstance(el, dict) or el.get("type") not in ("relation", "way"):
            continue
        tags = el.get("tags") if isinstance(el.get("tags"), dict) else {}
        nombre = str(tags.get("name") or "").strip()
        tipo = _tipo_osm(tags)
        if not nombre or tipo is None:
            continue
        if el["type"] == "way":
            puntos = [p for p in (_punto(n) for n in el.get("geometry") or []) if p]
            anillos = _unir_anillos([puntos])
        else:
            tramos = []
            for miembro in el.get("members") or []:
                if isinstance(miembro, dict) and miembro.get("role") == "outer" and miembro.get("type") == "way":
                    tramos.append([p for p in (_punto(n) for n in miembro.get("geometry") or []) if p])
            anillos = _unir_anillos(tramos)
        if not anillos:
            continue
        alias = tuple(
            dict.fromkeys(
                normalizar_nombre(str(tags[c]))
                for c in ("alt_name", "old_name", "short_name")
                if tags.get(c) and normalizar_nombre(str(tags[c])) != normalizar_nombre(nombre)
            )
        )
        fuente_id = f"{el['type']}/{el.get('id')}"
        vistas[fuente_id] = ZonaOsm(nombre, tipo, _wkt(anillos), fuente_id, alias)
    return list(vistas.values())


async def descargar_zonas_osm(bbox: cercanias.Bbox) -> list[ZonaOsm]:
    """Baja de Overpass las zonas del rectángulo. Lanza `ErrorDescarga` si algo sale mal."""
    respuesta = await plugin_http(NETWORK).request(
        "POST",
        cercanias.OVERPASS_URL,
        data={"data": consulta_overpass_zonas(bbox)},
        headers={"User-Agent": "solvershub-agent-core/inmobiliario (zonas)"},
        timeout=cercanias.OVERPASS_TIMEOUT_S,
    )
    if "error" in respuesta:
        raise ErrorDescarga(str(respuesta["error"]))
    if respuesta.get("status") != 200:
        raise ErrorDescarga(f"Overpass respondió {respuesta.get('status')}")
    return parsear_overpass_zonas(respuesta.get("data"))


# ------------------------------------------------------------------------------------------------ escritura por negocio
_UPSERT_ZONA = text(
    """
    INSERT INTO pack_inmobiliario_zonas
        (id, tenant_id, nombre, nombre_norm, alias, tipo, contexto, ciudad, fuente, fuente_id, geom, centroide,
         refrescado_at, created_at, updated_at)
    SELECT :id, :tenant_id, :nombre, :nombre_norm, CAST(:alias AS text[]), :tipo, :contexto, :ciudad, :fuente, :fuente_id,
           g.geom, ST_PointOnSurface(g.geom), :ahora, :ahora, :ahora
      FROM (SELECT ST_Multi(ST_CollectionExtract(ST_MakeValid(ST_GeomFromText(:wkt, 4326)), 3)) AS geom) g
     WHERE NOT ST_IsEmpty(g.geom)
    ON CONFLICT (tenant_id, fuente, fuente_id) WHERE deleted_at IS NULL DO UPDATE SET
        nombre = EXCLUDED.nombre,
        nombre_norm = EXCLUDED.nombre_norm,
        alias = EXCLUDED.alias,
        tipo = EXCLUDED.tipo,
        ciudad = EXCLUDED.ciudad,
        geom = EXCLUDED.geom,
        centroide = EXCLUDED.centroide,
        refrescado_at = EXCLUDED.refrescado_at,
        updated_at = EXCLUDED.updated_at
    WHERE pack_inmobiliario_zonas.tenant_id = :tenant_id
    """
)


async def escribir_zonas(zonas: Sequence[ZonaOsm], *, ciudad: str | None, ahora: datetime | None = None) -> int:
    """Upsert por `(tenant_id, fuente, fuente_id)`: la misma zona no se duplica al refrescar. Devuelve cuántas quedaron."""
    ahora = ahora or datetime.now(UTC)
    tenant_id = _tenant()
    escritas = 0
    async with get_session() as session:
        # Carrera con `purge_tenant`: FOR SHARE la serializa y no quedan zonas de un negocio purgado o suspendido.
        activo = (
            await session.execute(
                text("SELECT 1 FROM tenants WHERE id = :t AND status = 'active' AND deleted_at IS NULL FOR SHARE"),
                {"t": tenant_id},
            )
        ).first()
        if activo is None:
            raise RuntimeError("negocio no activo: no se escriben zonas")
        for z in zonas:
            hecho = await session.execute(
                _UPSERT_ZONA,
                {
                    "id": uuid.uuid4(),
                    "tenant_id": tenant_id,
                    "nombre": z.nombre[:200],
                    "nombre_norm": normalizar_nombre(z.nombre),
                    "alias": list(z.alias),
                    "tipo": z.tipo,
                    "contexto": z.contexto,
                    "ciudad": ciudad,
                    "fuente": z.fuente,
                    "fuente_id": z.fuente_id,
                    "wkt": z.wkt,
                    "ahora": ahora,
                },
            )
            escritas += hecho.rowcount or 0
    return escritas


async def retirar_zonas_osm_ausentes(*, ciudad: str | None, desde: datetime) -> int:
    """Marca `deleted_at` en las zonas de OSM de la ciudad que la última descarga ya no trajo (no se borra: invariante 8).
    Las del negocio (`fuente = 'negocio'`) y las del ejemplo no se tocan."""
    async with get_session() as session:
        hecho = await session.execute(
            text(
                """
                UPDATE pack_inmobiliario_zonas SET deleted_at = :ahora, updated_at = :ahora
                 WHERE tenant_id = :tenant_id AND fuente = 'osm' AND deleted_at IS NULL AND fuente_id NOT LIKE 'ejemplo/%'
                   AND refrescado_at < :desde AND ciudad IS NOT DISTINCT FROM CAST(:ciudad AS text)
                """
            ),
            {"tenant_id": _tenant(), "ahora": datetime.now(UTC), "desde": desde, "ciudad": ciudad},
        )
        return hecho.rowcount or 0


async def asignar_padres() -> int:
    """Cuelga cada zona sin padre de la zona de mayor jerarquía más pequeña que contiene su punto interior (barrio →
    localidad → municipio). Solo toca las que no tienen padre: lo que el negocio fijó a mano se respeta."""
    async with get_session() as session:
        hecho = await session.execute(
            text(
                """
                UPDATE pack_inmobiliario_zonas z SET padre_id = (
                        SELECT c.id FROM pack_inmobiliario_zonas c
                         WHERE c.tenant_id = z.tenant_id AND c.deleted_at IS NULL AND c.id <> z.id
                           AND CASE c.tipo WHEN 'barrio' THEN 1 WHEN 'sector' THEN 2 WHEN 'localidad' THEN 3 ELSE 4 END
                             > CASE z.tipo WHEN 'barrio' THEN 1 WHEN 'sector' THEN 2 WHEN 'localidad' THEN 3 ELSE 4 END
                           AND ST_Contains(c.geom, z.centroide)
                      ORDER BY CASE c.tipo WHEN 'barrio' THEN 1 WHEN 'sector' THEN 2 WHEN 'localidad' THEN 3 ELSE 4 END,
                               ST_Area(c.geom::geography), c.id
                         LIMIT 1
                  )
                 WHERE z.tenant_id = :tenant_id AND z.deleted_at IS NULL AND z.padre_id IS NULL
                """
            ),
            {"tenant_id": _tenant()},
        )
        return hecho.rowcount or 0


async def reasignar_zonas_de_inmuebles() -> int:
    """Recalcula `zona_id` de los inmuebles ubicados del negocio con las zonas actuales (el trigger solo lo hace cuando
    cambian las coordenadas). Un inmueble con zona fijada a mano no se toca solo si ya la tiene y sigue existiendo."""
    async with get_session() as session:
        hecho = await session.execute(
            text(
                """
                UPDATE pack_inmobiliario_inmuebles i
                   SET zona_id = pack_inmobiliario_zona_de(i.tenant_id, i.lng, i.lat)
                 WHERE i.tenant_id = :tenant_id AND i.deleted_at IS NULL AND i.lat IS NOT NULL AND i.lng IS NOT NULL
                   AND i.zona_id IS DISTINCT FROM pack_inmobiliario_zona_de(i.tenant_id, i.lng, i.lat)
                """
            ),
            {"tenant_id": _tenant()},
        )
        return hecho.rowcount or 0


async def importar_zonas_negocio(descargar: Any = None) -> ResultadoImportacion:
    """Importa de OpenStreetMap las zonas de las ciudades del negocio actual (el rectángulo de sus inmuebles ubicados),
    las escribe, retira las que OSM ya no trae, cuelga cada zona de su padre y recalcula `zona_id` de los inmuebles. Una
    descarga vacía no retira nada. `descargar` se inyecta en las pruebas."""
    descargar = descargar or descargar_zonas_osm
    resultado = ResultadoImportacion()
    for _, (ciudad, caja) in (await cercanias.bbox_por_ciudad(1000)).items():
        try:
            zonas = await descargar(caja)
        except ErrorDescarga as exc:
            log.warning("inmobiliario_zonas_descarga_fallo", error=str(exc)[:200])
            resultado.omitidas.append(ciudad)
            continue
        inicio = datetime.now(UTC)
        resultado.escritas += await escribir_zonas(zonas, ciudad=ciudad, ahora=inicio)
        if zonas:
            resultado.retiradas += await retirar_zonas_osm_ausentes(ciudad=ciudad, desde=inicio)
        resultado.ciudades += 1
    if resultado.escritas:
        await asignar_padres()
        await reasignar_zonas_de_inmuebles()
    log.info(
        "inmobiliario_zonas_importadas",
        tenant_id=str(_tenant()),
        ciudades=resultado.ciudades,
        escritas=resultado.escritas,
        retiradas=resultado.retiradas,
        fuente=cercanias.ATRIBUCION,
    )
    return resultado


VIGENCIA_ZONAS_DIAS = 90


async def _zonas_vigentes() -> bool:
    """¿El negocio actual ya tiene zonas de OSM refrescadas dentro de la vigencia (o propias suyas)? Las zonas casi no cambian."""
    async with get_session() as session:
        fila = (
            await session.execute(
                text(
                    "SELECT max(refrescado_at) FROM pack_inmobiliario_zonas WHERE tenant_id = :t AND deleted_at IS NULL "
                    "AND fuente_id NOT LIKE 'ejemplo/%'"
                ),
                {"t": _tenant()},
            )
        ).scalar()
    return fila is not None and fila > datetime.now(UTC) - timedelta(days=VIGENCIA_ZONAS_DIAS)


async def importar_zonas_todos(descargar: Any = None) -> int:
    """El cron: para cada negocio con el pack y sin zonas recientes, importa las de sus ciudades. Un negocio que falla no
    corta a los demás. Devuelve las zonas escritas."""
    from core.shared.tenant import tenant_scope

    total = 0
    for tenant_id in await cercanias._negocios_activos():
        try:
            async with tenant_scope(tenant_id):
                if await _zonas_vigentes():
                    continue
                total += (await importar_zonas_negocio(descargar)).escritas
        except Exception as exc:
            log.error("inmobiliario_zonas_negocio_fallo", tenant_id=str(tenant_id), error=type(exc).__name__)
    return total
