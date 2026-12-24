"""Búsqueda de inmuebles con filtros duros y consultas geoespaciales (ADR-0156, HU-INMO-14, design.md «Geo»).

Toda la búsqueda es una consulta parametrizada del SERVIDOR bajo RLS (`get_session` fija `app.tenant_id`): además de la
policy, filtra por `tenant_id`, `deleted_at IS NULL` y `estado_comercial = 'publicado'`. El modelo solo aporta criterios
(operación, tipo, precio…); el punto de referencia sale de la ubicación que el CLIENTE confirmó (`ubicacion`), nunca de
coordenadas que escriba el modelo.

- **Duros** (todos se cumplen): operación (una `venta_arriendo` sirve a las dos), tipo, precio con la tolerancia de
  presupuesto del negocio, habitaciones, baños, área, características indispensables, texto libre (`tsv`), zona (con sus
  zonas hijas), radio, rango (`radio_min_m`) y cercanía a categorías de POI (`cercanias` precalculadas, HU-INMO-13).
- **Geo bajo RLS.** `ST_DWithin` no es LEAKPROOF: el planificador no lo usa como condición de índice antes de la policy.
  Se acota primero con `lat`/`lng` BETWEEN (caja que contiene el círculo) y se mide la distancia exacta solo sobre eso. Sin
  SECURITY DEFINER ni BYPASSRLS (ADR-0156).
- **Privacidad.** La distancia exacta no sale de este módulo hacia el cliente: quien la muestre la pasa por
  `cercanias.redondear_distancia` (100 m, D-SPEC-28-8), para que no se pueda triangular la dirección reservada.
- **Sin puntaje aquí.** El orden es por distancia (con punto) o por antigüedad de publicación; el puntaje, la explicación y
  la relajación de filtros viven en `recomendacion.py` (HU-INMO-15), que usa este módulo para traer los candidatos.
"""

from __future__ import annotations

import math
import re
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import text

from core.db.session import get_session
from core.shared.tenant import get_current_tenant_id
from pack_inmobiliario.config import InmobiliarioConfig
from pack_inmobiliario.models import CATEGORIAS_POI

OPERACIONES_BUSQUEDA = ("venta", "arriendo")
# Filtros que el cliente puede declarar indispensables: la relajación (HU-INMO-15) nunca los toca. La operación y las
# características indispensables (`caracteristicas`) no son relajables nunca, con o sin esta marca.
INDISPENSABLES_VALIDOS = ("presupuesto", "radio", "habitaciones", "cercanias", "tipo")
MAX_TEXTO = 200
MAX_TIPOS = 5
MAX_CARACTERISTICAS = 10
MAX_PRECIO = Decimal("100000000000")  # tope de cordura: 10¹¹ en la moneda del negocio
METROS_POR_GRADO = 111_320.0
CELDA_GRUESA_DECIMALES = 2  # ~1,1 km: lo que se registra del punto, nunca la coordenada cruda


class FiltroInvalido(ValueError):
    """Un criterio que el modelo mandó mal (tipo desconocido, número negativo…). El mensaje se le devuelve para que lo corrija."""


@dataclass(frozen=True)
class Punto:
    """Punto de referencia de la búsqueda. Viene del servidor (ubicación confirmada por el cliente)."""

    lat: float
    lng: float
    zona_id: uuid.UUID | None = None
    zona_nombre: str | None = None
    contexto: str | None = None  # urbano | suburbano | rural
    fuente: str = "pin"  # pin | zona | poi | geocodificador (de `ubicacion.Candidato`)
    nombre: str | None = None  # cómo llamó el cliente al lugar («Unicentro»): para las razones, nunca coordenadas


@dataclass(frozen=True)
class Filtros:
    operacion: str
    tipos: tuple[str, ...] = ()
    precio_min: Decimal | None = None
    precio_max: Decimal | None = None
    habitaciones_min: int | None = None
    banos_min: Decimal | None = None
    area_min: Decimal | None = None
    area_max: Decimal | None = None
    caracteristicas: tuple[str, ...] = ()
    texto: str | None = None
    cercanias: dict[str, int] = field(default_factory=dict)
    # Cómo se usa la ubicación: por zona (con sus hijas) o por círculo (con radio mínimo opcional para «entre 1 y 3 km»).
    por_zona: bool = False
    radio_m: int | None = None
    radio_min_m: int | None = None
    # HU-INMO-15: lo deseable solo puntúa (no filtra); lo indispensable no se relaja; las zonas vecinas amplían la zona.
    deseables: tuple[str, ...] = ()
    indispensables: frozenset[str] = frozenset()
    zonas_extra: tuple[uuid.UUID, ...] = ()


@dataclass(frozen=True)
class Inmueble:
    """Un resultado. `distancia_m` es EXACTA y de uso interno: se redondea antes de mostrarla (ver módulo)."""

    id: uuid.UUID
    codigo: str
    titulo: str | None
    tipo: str
    operacion: str
    precio: Decimal | None
    habitaciones: int | None
    banos: Decimal | None
    area_m2: Decimal | None
    caracteristicas: tuple[str, ...]
    barrio: str | None
    distancia_m: float | None
    sobre_presupuesto: bool = False  # dentro de la tolerancia pero por encima de lo que dijo el cliente
    publicado_at: datetime | None = None
    largo_descripcion: int = 0
    parqueaderos: int | None = None


@dataclass(frozen=True)
class Resultado:
    inmuebles: list[Inmueble]
    total: int  # cuántos cumplen los filtros (se muestran hasta `max_resultados`)
    latencia_ms: int


# ------------------------------------------------------------------------------------------------ validación
def _tenant() -> uuid.UUID:
    tenant_id = get_current_tenant_id()
    if tenant_id is None:
        raise RuntimeError("tenant_id requerido: usar dentro de tenant_scope()")
    return tenant_id


def _numero(valor: Any, nombre: str, *, maximo: Decimal = MAX_PRECIO) -> Decimal | None:
    if valor is None or valor == "":
        return None
    if isinstance(valor, bool):
        raise FiltroInvalido(f"`{nombre}` debe ser un número.")
    try:
        n = Decimal(str(valor).strip())
    except (InvalidOperation, ValueError):
        raise FiltroInvalido(f"`{nombre}` debe ser un número.") from None
    if not n.is_finite() or n < 0 or n > maximo:
        raise FiltroInvalido(f"`{nombre}` está fuera de rango.")
    return n


PASO_M = 100


def a_paso(metros: int) -> int:
    return int(metros / PASO_M + 0.5) * PASO_M


_a_paso = a_paso


def _entero(valor: Any, nombre: str, *, maximo: int) -> int | None:
    n = _numero(valor, nombre, maximo=Decimal(maximo))
    return None if n is None else int(n)


def _lista(valor: Any, nombre: str, *, maximo: int) -> list[str]:
    if valor is None:
        return []
    if isinstance(valor, str):
        valor = [valor]
    if not isinstance(valor, (list, tuple)) or not all(isinstance(v, str) for v in valor):
        raise FiltroInvalido(f"`{nombre}` debe ser una lista de textos.")
    if len(valor) > maximo:
        raise FiltroInvalido(f"`{nombre}` admite hasta {maximo} valores.")
    return [v.strip().lower() for v in valor if v.strip()]


def filtros_desde_argumentos(args: dict[str, Any], config: InmobiliarioConfig, punto: Punto | None) -> Filtros:
    """Valida lo que mandó el modelo contra la configuración del negocio. Lanza `FiltroInvalido` con un mensaje accionable."""
    operacion = str(args.get("operacion") or "").strip().lower()
    if operacion not in OPERACIONES_BUSQUEDA:
        raise FiltroInvalido("Falta la operación: pregunta si busca para arriendo o para compra (venta).")

    tipos_validos = {t.lower() for t in config.tipos_inmueble}
    tipos = _lista(args.get("tipos"), "tipos", maximo=MAX_TIPOS)
    desconocidos = [t for t in tipos if t not in tipos_validos]
    if desconocidos:
        raise FiltroInvalido(f"Tipo de inmueble desconocido: {', '.join(desconocidos)}. Los que maneja el negocio: {', '.join(sorted(tipos_validos))}.")

    vocabulario = {c.lower() for c in config.caracteristicas}
    caracteristicas = _lista(args.get("caracteristicas"), "caracteristicas", maximo=MAX_CARACTERISTICAS)
    desconocidas = [c for c in caracteristicas if c not in vocabulario]
    if desconocidas:
        raise FiltroInvalido(f"Característica desconocida: {', '.join(desconocidas)}. Las que maneja el negocio: {', '.join(sorted(vocabulario))}.")

    precio_min, precio_max = _numero(args.get("precio_min"), "precio_min"), _numero(args.get("precio_max"), "precio_max")
    if precio_min is not None and precio_max is not None and precio_min > precio_max:
        raise FiltroInvalido("`precio_min` no puede ser mayor que `precio_max`.")
    area_min, area_max = _numero(args.get("area_min"), "area_min"), _numero(args.get("area_max"), "area_max")
    if area_min is not None and area_max is not None and area_min > area_max:
        raise FiltroInvalido("`area_min` no puede ser mayor que `area_max`.")

    texto = str(args.get("texto") or "").strip()[:MAX_TEXTO] or None
    if texto and not re.search(r"\w", texto):
        texto = None

    deseables = _lista(args.get("caracteristicas_deseables"), "caracteristicas_deseables", maximo=MAX_CARACTERISTICAS)
    desconocidas = [c for c in deseables if c not in vocabulario]
    if desconocidas:
        raise FiltroInvalido(f"Característica desconocida: {', '.join(desconocidas)}. Las que maneja el negocio: {', '.join(sorted(vocabulario))}.")
    deseables = [c for c in deseables if c not in caracteristicas]  # lo indispensable ya filtra
    indispensables = _lista(args.get("indispensables"), "indispensables", maximo=len(INDISPENSABLES_VALIDOS))
    invalidos = [i for i in indispensables if i not in INDISPENSABLES_VALIDOS]
    if invalidos:
        raise FiltroInvalido(f"`indispensables` admite: {', '.join(INDISPENSABLES_VALIDOS)}.")

    cercanias: dict[str, int] = {}
    crudas = args.get("cercanias") or {}
    if not isinstance(crudas, dict):
        raise FiltroInvalido("`cercanias` debe ser un objeto {categoría: metros}.")
    for categoria, metros in crudas.items():
        if categoria not in CATEGORIAS_POI:
            raise FiltroInvalido(f"Categoría de cercanía desconocida: {categoria}. Las posibles: {', '.join(CATEGORIAS_POI)}.")
        valor = _entero(metros, f"cercanias.{categoria}", maximo=config.radio_cercania_max_m)
        cercanias[categoria] = max(PASO_M, _a_paso(valor or config.radio_cercania_max_m))

    radio_m = _entero(args.get("radio_m"), "radio_m", maximo=10**7)
    radio_min_m = _entero(args.get("radio_min_m"), "radio_min_m", maximo=10**7)
    # Los radios van a múltiplos de 100 m (la granularidad con la que se muestra la distancia): con radios libres, varias
    # búsquedas de 1000, 999, 998… delatarían la distancia exacta de un inmueble (D-SPEC-28-8).
    if radio_m is not None:
        radio_m = max(PASO_M, min(_a_paso(radio_m), _a_paso(config.radio_max_m)))
    if radio_min_m is not None:
        radio_min_m = _a_paso(radio_min_m) or None
    if radio_min_m is not None and radio_m is not None and radio_min_m >= radio_m:
        raise FiltroInvalido("`radio_min_m` debe ser menor que `radio_m`.")

    por_zona = False
    if punto is not None:
        if radio_min_m is not None and radio_m is None:
            raise FiltroInvalido("Con `radio_min_m` hay que indicar también `radio_m` (por ejemplo, entre 1 y 3 km).")
        if radio_m is None and punto.fuente == "zona" and punto.zona_id is not None:
            por_zona = True
        elif radio_m is None:
            radio_m = min(config.radio_suburbano_m if punto.contexto in ("suburbano", "rural") else config.radio_urbano_m, config.radio_max_m)
    elif radio_m is not None or radio_min_m is not None:
        raise FiltroInvalido("Hay radio pero no hay lugar de referencia confirmado: ubícalo primero con `inmo_resolver_ubicacion`.")

    return Filtros(
        operacion=operacion,
        tipos=tuple(tipos),
        precio_min=precio_min,
        precio_max=precio_max,
        habitaciones_min=_entero(args.get("habitaciones_min"), "habitaciones_min", maximo=50),
        banos_min=_numero(args.get("banos_min"), "banos_min", maximo=Decimal(50)),
        area_min=area_min,
        area_max=area_max,
        caracteristicas=tuple(caracteristicas),
        texto=texto,
        cercanias=cercanias,
        por_zona=por_zona,
        radio_m=radio_m,
        radio_min_m=radio_min_m,
        deseables=tuple(dict.fromkeys(deseables)),
        indispensables=frozenset(indispensables),
    )


# ------------------------------------------------------------------------------------------------ consulta
def _caja(lat: float, lng: float, radio_m: float) -> tuple[float, float, float, float]:
    """Caja lat/lng que contiene el círculo (con 1 % de holgura): lo único que usa el índice bajo RLS."""
    dlat = radio_m * 1.01 / METROS_POR_GRADO
    dlng = dlat / max(math.cos(math.radians(lat)), 0.01)
    return lat - dlat, lat + dlat, lng - dlng, lng + dlng


def _escapar_like(valor: str) -> str:
    return valor.replace("\\", "").replace("%", "").replace("_", "")


def construir_consulta(
    filtros: Filtros,
    config: InmobiliarioConfig,
    punto: Punto | None,
    *,
    limite: int | None = None,
    excluir: Sequence[uuid.UUID] = (),
    publicados_desde: datetime | None = None,
) -> tuple[str, dict[str, Any]]:
    """SQL y parámetros de la búsqueda. Todo valor va como parámetro; el SQL solo cambia de forma por qué filtros hay.

    `limite` (por defecto `max_resultados`) permite traer los candidatos que se puntúan; `excluir` son los inmuebles que el
    cliente descartó (HU-INMO-15): nunca vuelven a salir. `publicados_desde` (HU-INMO-22) deja solo lo publicado después de esa
    marca: las alertas cruzan cada perfil con lo nuevo usando EXACTAMENTE los mismos filtros duros de la búsqueda."""
    columna_precio = "canon_mensual" if filtros.operacion == "arriendo" else "precio_venta"
    donde = [
        "i.tenant_id = :tenant_id",
        "i.deleted_at IS NULL",
        "i.estado_comercial = 'publicado'",
        "(i.operacion = :operacion OR i.operacion = 'venta_arriendo')",
    ]
    p: dict[str, Any] = {"tenant_id": _tenant(), "operacion": filtros.operacion, "limite": limite or config.max_resultados}
    if excluir:
        donde.append("i.id <> ALL(:excluir)")
        p["excluir"] = list(excluir)
    if publicados_desde is not None:
        donde.append("i.publicado_at > :publicados_desde")
        p["publicados_desde"] = publicados_desde
    if filtros.tipos:
        donde.append("i.tipo = ANY(:tipos)")
        p["tipos"] = list(filtros.tipos)
    if filtros.precio_min is not None:
        donde.append(f"i.{columna_precio} >= :precio_min")
        p["precio_min"] = filtros.precio_min
    if filtros.precio_max is not None:
        # Filtro duro con la tolerancia del negocio (design.md «Filtros duros»): 3 millones con 10 % admite hasta 3,3.
        donde.append(f"i.{columna_precio} <= :precio_tope")
        p["precio_tope"] = filtros.precio_max * (Decimal(100) + Decimal(config.tolerancia_presupuesto_pct)) / Decimal(100)
    if filtros.habitaciones_min is not None:
        donde.append("i.habitaciones >= :habitaciones_min")
        p["habitaciones_min"] = filtros.habitaciones_min
    if filtros.banos_min is not None:
        donde.append("i.banos >= :banos_min")
        p["banos_min"] = filtros.banos_min
    area = "coalesce(i.area_construida_m2, i.area_privada_m2, i.area_lote_m2)"
    if filtros.area_min is not None:
        donde.append(f"{area} >= :area_min")
        p["area_min"] = filtros.area_min
    if filtros.area_max is not None:
        donde.append(f"{area} <= :area_max")
        p["area_max"] = filtros.area_max
    if filtros.caracteristicas:
        donde.append("i.caracteristicas @> CAST(:caracteristicas AS text[])")
        p["caracteristicas"] = list(filtros.caracteristicas)
    if filtros.texto:
        # `tsv` no trae la ciudad: con «Manizales» como texto, un inmueble de Manizales no salía. Se suma aquí y no en la
        # columna: bajo RLS el índice de `tsv` no se usa (`@@` no es leakproof), así que no cambia el plan.
        donde.append(
            "(i.tsv || to_tsvector('spanish'::regconfig, pack_inmobiliario_unaccent(coalesce(i.ciudad, '')))) "
            "@@ websearch_to_tsquery('spanish'::regconfig, pack_inmobiliario_unaccent(:texto))"
        )
        p["texto"] = filtros.texto
    for n, (categoria, metros) in enumerate(sorted(filtros.cercanias.items())):
        donde.append(
            f"EXISTS (SELECT 1 FROM pack_inmobiliario_cercanias c{n} WHERE c{n}.tenant_id = i.tenant_id "
            f"AND c{n}.inmueble_id = i.id AND c{n}.categoria = :cat{n} AND c{n}.distancia_m <= :cm{n})"
        )
        p[f"cat{n}"], p[f"cm{n}"] = categoria, metros

    previo = ""
    distancia = "NULL::float8"
    sobre = "false"
    orden: list[str] = []
    if filtros.precio_max is not None:
        sobre = f"(i.{columna_precio} > :precio_max)"
        p["precio_max"] = filtros.precio_max
        orden.append("sobre")  # primero lo que cabe en el presupuesto del cliente
    if punto is not None and filtros.por_zona and punto.zona_id is not None:
        previo = (
            "WITH RECURSIVE zs AS ("
            " SELECT z.id, 0 AS prof FROM pack_inmobiliario_zonas z WHERE z.tenant_id = :tenant_id AND z.id = ANY(:zona_ids) AND z.deleted_at IS NULL"
            " UNION"
            " SELECT h.id, zs.prof + 1 FROM pack_inmobiliario_zonas h JOIN zs ON h.padre_id = zs.id"
            " WHERE h.tenant_id = :tenant_id AND h.deleted_at IS NULL AND zs.prof < 5) "
        )
        donde.append("i.zona_id IN (SELECT id FROM zs)")
        p["zona_ids"] = [punto.zona_id, *filtros.zonas_extra]
    elif punto is not None and filtros.radio_m is not None:
        lat_min, lat_max, lng_min, lng_max = _caja(punto.lat, punto.lng, filtros.radio_m)
        centro = "CAST(ST_SetSRID(ST_MakePoint(:lng, :lat), 4326) AS geography)"
        donde += [
            "i.lat BETWEEN :lat_min AND :lat_max",
            "i.lng BETWEEN :lng_min AND :lng_max",
            f"ST_DWithin(i.geom, {centro}, :radio_m)",
        ]
        p.update(lat=punto.lat, lng=punto.lng, lat_min=lat_min, lat_max=lat_max, lng_min=lng_min, lng_max=lng_max)
        p["radio_m"] = float(filtros.radio_m)
        if filtros.radio_min_m:
            donde.append(f"NOT ST_DWithin(i.geom, {centro}, :radio_min_m)")
            p["radio_min_m"] = float(filtros.radio_min_m)
        distancia = f"ST_Distance(i.geom, {centro})"
        # Por la distancia REDONDEADA y luego por antigüedad: ordenar por la exacta revelaría el orden de dos inmuebles que
        # se muestran a la misma distancia.
        orden.append("floor(ST_Distance(i.geom, " + centro + ") / 100.0 + 0.5)")

    sql = (
        f"{previo}SELECT i.id, i.codigo, i.titulo, i.tipo, i.operacion, i.{columna_precio} AS precio, i.habitaciones, i.banos, "
        f"{area} AS area_m2, i.caracteristicas, coalesce(zb.nombre, i.barrio_texto) AS barrio, {distancia} AS dist_m, {sobre} AS sobre, "
        "i.publicado_at, coalesce(char_length(i.descripcion), 0) AS largo_desc, i.parqueaderos, count(*) OVER () AS total "
        "FROM pack_inmobiliario_inmuebles i "
        "LEFT JOIN pack_inmobiliario_zonas zb ON zb.tenant_id = i.tenant_id AND zb.id = i.zona_id "
        f"WHERE {' AND '.join(donde)} ORDER BY {', '.join([*orden, 'i.publicado_at DESC NULLS LAST', 'i.codigo'])} LIMIT :limite"
    )
    return sql, p


async def buscar(
    filtros: Filtros,
    punto: Punto | None,
    config: InmobiliarioConfig,
    *,
    limite: int | None = None,
    excluir: Sequence[uuid.UUID] = (),
    publicados_desde: datetime | None = None,
) -> Resultado:
    """Corre la búsqueda en el negocio actual (bajo RLS) y devuelve hasta `limite` (por defecto `max_resultados`) inmuebles
    con el total que cumple los filtros, sin contar los `excluir`."""
    inicio = time.perf_counter()
    sql, parametros = construir_consulta(
        filtros, config, punto, limite=limite, excluir=excluir, publicados_desde=publicados_desde
    )
    async with get_session() as session:
        filas = (await session.execute(text(sql), parametros)).all()
    inmuebles = [
        Inmueble(
            id=f.id,
            codigo=f.codigo,
            titulo=f.titulo,
            tipo=f.tipo,
            operacion=f.operacion,
            precio=f.precio,
            habitaciones=f.habitaciones,
            banos=f.banos,
            area_m2=f.area_m2,
            caracteristicas=tuple(f.caracteristicas or ()),
            barrio=f.barrio,
            distancia_m=float(f.dist_m) if f.dist_m is not None else None,
            sobre_presupuesto=bool(f.sobre),
            publicado_at=f.publicado_at,
            largo_descripcion=int(f.largo_desc or 0),
            parqueaderos=f.parqueaderos,
        )
        for f in filas
    ]
    total = int(filas[0].total) if filas else 0
    return Resultado(inmuebles, total, int((time.perf_counter() - inicio) * 1000))


# ------------------------------------------------------------------------------------------------ registro
def parametros_registrables(filtros: Filtros, punto: Punto | None) -> dict[str, Any]:
    """Lo que queda en `busquedas.parametros`: criterios sin coordenada cruda (zona o celda gruesa) ni texto libre
    (un indicador y su hash, design.md «Tablas»)."""
    import hashlib

    datos: dict[str, Any] = {
        "operacion": filtros.operacion,
        "tipos": list(filtros.tipos),
        "precio_min": str(filtros.precio_min) if filtros.precio_min is not None else None,
        "precio_max": str(filtros.precio_max) if filtros.precio_max is not None else None,
        "habitaciones_min": filtros.habitaciones_min,
        "banos_min": str(filtros.banos_min) if filtros.banos_min is not None else None,
        "area_min": str(filtros.area_min) if filtros.area_min is not None else None,
        "area_max": str(filtros.area_max) if filtros.area_max is not None else None,
        "caracteristicas": list(filtros.caracteristicas),
        "cercanias": dict(filtros.cercanias),
        "radio_m": filtros.radio_m,
        "radio_min_m": filtros.radio_min_m,
        "deseables": list(filtros.deseables),
        "indispensables": sorted(filtros.indispensables),
    }
    if filtros.texto:
        datos["texto"] = {"presente": True, "hash": hashlib.sha256(filtros.texto.lower().encode()).hexdigest()[:12]}
    if punto is not None:
        if filtros.por_zona and punto.zona_nombre:
            datos["ubicacion"] = {"zona": punto.zona_nombre}
        else:
            datos["ubicacion"] = {
                "celda": [round(punto.lat, CELDA_GRUESA_DECIMALES), round(punto.lng, CELDA_GRUESA_DECIMALES)],
                **({"zona": punto.zona_nombre} if punto.zona_nombre else {}),
            }
    return {k: v for k, v in datos.items() if v not in (None, [], {})}


async def registrar_busqueda(
    *,
    customer_id: uuid.UUID,
    conversation_id: uuid.UUID,
    filtros: Filtros,
    punto: Punto | None,
    total: int,
    latencia_ms: int,
    relajaciones: list[dict[str, Any]] | None = None,
) -> uuid.UUID:
    """Una fila de `busquedas` (append-only) en el negocio actual."""
    import json

    from pack_inmobiliario.models import Busqueda

    async with get_session() as session:
        fila = Busqueda(
            customer_id=customer_id,
            conversation_id=conversation_id,
            parametros=json.loads(json.dumps(parametros_registrables(filtros, punto))),
            total_resultados=total,
            latencia_ms=latencia_ms,
            relajaciones=json.loads(json.dumps(relajaciones or [])),
        )
        session.add(fila)
        await session.flush()
        return fila.id


__all__ = [
    "FiltroInvalido",
    "Filtros",
    "Inmueble",
    "Punto",
    "Resultado",
    "a_paso",
    "buscar",
    "construir_consulta",
    "filtros_desde_argumentos",
    "parametros_registrables",
    "registrar_busqueda",
]
