"""Mercado e inventario para el dueño y el asesor (HU-INMO-41, REQ-INMO-15).

Describe SOLO el inventario del negocio (no es un índice de la ciudad). Todo sale de tablas del pack —inmuebles, zonas, historial
de precio (HU-INMO-39), visitas y cálculos de precio sugerido (HU-INMO-33)— con consultas agregadas bajo RLS en la sesión del
negocio; ninguna vista SQL ni materializada (no tienen RLS). Cada consulta filtra además por `tenant_id`.

- **Precio por zona.** Por zona, operación y tipo: mediana de precio/m² de lo publicado, número de inmuebles, mediana de días en
  el mercado, y la serie mensual (precio publicado al cierre de cada mes, reconstruido con `precio_historial`, y precio de
  cierre real de los inmuebles vendidos o arrendados ese mes). Un inmueble «venta_arriendo» cuenta en las dos operaciones.
- **Estancados.** Publicados hace más de `dias_estancado` y sin ninguna visita no cancelada, con su precio frente al último rango
  del CMA de la operación si existe.
- **Atípicos.** `marcar_atipicos` (puro): un precio/m² fuera de 1,5 × IQR o con |z| > 3 de su zona, tipo y operación. Lo usa la
  importación CSV como advertencia, nunca como error.
- **Asesor.** `asesor_admin_id` filtra TODAS las cifras de Mercado a sus inmuebles; el API lo fija para quien no es propietario. (La
  advertencia de atípicos de la importación compara contra todo el inventario del negocio, como el listado del inventario.)
"""

from __future__ import annotations

import statistics
import unicodedata
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select, text

from core.db.models import AppSettings
from core.db.session import get_session
from core.shared.tenant import get_current_tenant_id

OPERACIONES_MERCADO = ("venta", "arriendo")
ESTADOS_ACTIVOS = ("publicado", "reservado")
CERRADO_DE_OPERACION = {"venta": "vendido", "arriendo": "arrendado"}
SIN_ZONA = "Sin zona"
FACTOR_IQR = 1.5
UMBRAL_Z = 3.0
MESES_MAX = 24
TOPE_ESTANCADOS = 200


class MercadoError(Exception):
    def __init__(self, codigo: str, mensaje: str) -> None:
        super().__init__(mensaje)
        self.codigo = codigo


def _tenant() -> uuid.UUID:
    tenant_id = get_current_tenant_id()
    if tenant_id is None:
        raise RuntimeError("tenant_id requerido: usar dentro de tenant_scope()")
    return tenant_id


# ------------------------------------------------------------------------------------------------ estadística (pura)
def clave_zona(texto: str | None) -> str:
    """Zona para comparar entre filas: sin tildes, en minúsculas y sin espacios sobrantes. Vacía → «sin zona»."""
    if not texto or not texto.strip():
        return SIN_ZONA.lower()
    sin_tildes = "".join(
        c for c in unicodedata.normalize("NFD", texto) if unicodedata.category(c) != "Mn"
    )
    return " ".join(sin_tildes.lower().split())


def precio_m2(precio: Decimal | float | None, area: Decimal | float | None) -> float | None:
    """Precio por m²; `None` si falta alguno o no son positivos."""
    if precio is None or area is None or float(precio) <= 0 or float(area) <= 0:
        return None
    return float(precio) / float(area)


def cuartiles(valores: list[float]) -> tuple[float, float]:
    """Q1 y Q3 (método inclusivo, el mismo de `percentile_cont`). Pide al menos 2 valores."""
    q = statistics.quantiles(valores, n=4, method="inclusive")
    return q[0], q[2]


@dataclass(frozen=True)
class Atipico:
    motivo: str  # iqr | z
    mediana: float
    limite_bajo: float
    limite_alto: float


def evaluar_atipico(valor: float, muestra: list[float], *, min_muestra: int) -> Atipico | None:
    """¿`valor` es atípico frente a `muestra` (que ya lo incluye)? Fuera de 1,5 × IQR, o |z| > 3. Sin muestra suficiente, no se juzga."""
    if len(muestra) < max(min_muestra, 4):
        return None
    q1, q3 = cuartiles(muestra)
    iqr = q3 - q1
    bajo, alto = q1 - FACTOR_IQR * iqr, q3 + FACTOR_IQR * iqr
    mediana = statistics.median(muestra)
    if valor < bajo or valor > alto:
        return Atipico("iqr", mediana, bajo, alto)
    desviacion = statistics.stdev(muestra)
    if desviacion > 0 and abs(valor - statistics.fmean(muestra)) / desviacion > UMBRAL_Z:
        return Atipico("z", mediana, bajo, alto)
    return None


def marcar_atipicos(
    filas: list[tuple[Any, tuple[str, str, str], float]],
    *,
    min_muestra: int,
    poblacion: dict[tuple[str, str, str], list[float]] | None = None,
) -> dict[Any, Atipico]:
    """`filas`: `(id_de_fila, (zona, tipo, operacion), precio_m2)`. La muestra de cada grupo es `poblacion` (el inventario que ya
    existe) más las propias `filas`. Devuelve `{id_de_fila: Atipico}` solo de las que lo son (una fila puede repetir id con otra
    operación: la clave es `(id, operacion)` si se necesita; aquí el id lo pone quien llama)."""
    muestras: dict[tuple[str, str, str], list[float]] = {
        g: list(v) for g, v in (poblacion or {}).items()
    }
    for _id, grupo, valor in filas:
        muestras.setdefault(grupo, []).append(valor)
    marcadas: dict[Any, Atipico] = {}
    for id_fila, grupo, valor in filas:
        resultado = evaluar_atipico(valor, muestras[grupo], min_muestra=min_muestra)
        if resultado is not None:
            marcadas[id_fila] = resultado
    return marcadas


def variacion_pct(serie: list[float | None]) -> float | None:
    """Variación porcentual entre los dos últimos puntos con dato de la serie (más viejo → más nuevo)."""
    con_dato = [v for v in serie if v is not None]
    if len(con_dato) < 2 or con_dato[-2] <= 0:
        return None
    return round((con_dato[-1] - con_dato[-2]) / con_dato[-2] * 100, 1)


def posicion_en_rango(precio: float, bajo: float | None, alto: float | None) -> str | None:
    """Precio del inmueble frente al rango del CMA: por_debajo | dentro | por_encima; `None` sin rango."""
    if bajo is None or alto is None:
        return None
    if precio < bajo:
        return "por_debajo"
    return "por_encima" if precio > alto else "dentro"


# ------------------------------------------------------------------------------------------------ resultados
@dataclass(frozen=True)
class PuntoMes:
    mes: str
    n_publicados: int
    mediana_publicado_m2: float | None
    n_cierres: int
    mediana_cierre_m2: float | None


@dataclass
class GrupoMercado:
    zona: str
    operacion: str
    tipo: str
    n_inmuebles: int = 0
    mediana_m2: float | None = None
    dias_mercado_mediana: float | None = None
    n_cierres: int = 0
    mediana_cierre_m2: float | None = None
    dias_hasta_cierre_mediana: float | None = None
    variacion_mensual_pct: float | None = None
    tendencia: list[PuntoMes] = field(default_factory=list)


@dataclass(frozen=True)
class RangoCma:
    bajo: Decimal | None
    medio: Decimal | None
    alto: Decimal | None
    calculado_at: datetime


@dataclass(frozen=True)
class Estancado:
    inmueble_id: uuid.UUID
    codigo: str
    titulo: str | None
    zona: str
    tipo: str
    operacion: str
    precio: Decimal
    precio_m2: float | None
    dias_publicado: int
    asesor_admin_id: uuid.UUID | None
    cma: RangoCma | None
    posicion_cma: str | None


@dataclass(frozen=True)
class Mercado:
    meses: list[str]
    grupos: list[GrupoMercado]


# ------------------------------------------------------------------------------------------------ SQL
_BASE = """
    base AS (
        SELECT i.id, i.codigo, i.titulo, i.tipo, i.estado_comercial, i.publicado_at, i.cerrado_at, i.asesor_admin_id,
               o.op AS operacion,
               COALESCE(z.nombre, NULLIF(btrim(i.barrio_texto), ''), :sin_zona) AS zona,
               CASE o.op WHEN 'venta' THEN 'precio_venta' ELSE 'canon_mensual' END AS campo,
               CASE o.op WHEN 'venta' THEN i.precio_venta ELSE i.canon_mensual END AS precio,
               CASE WHEN i.estado_comercial = CASE o.op WHEN 'venta' THEN 'vendido' ELSE 'arrendado' END THEN i.precio_cierre END AS cierre,
               COALESCE(i.area_construida_m2, i.area_privada_m2) AS area
          FROM pack_inmobiliario_inmuebles i
          CROSS JOIN (VALUES ('venta'), ('arriendo')) AS o(op)
          LEFT JOIN pack_inmobiliario_zonas z ON z.tenant_id = i.tenant_id AND z.id = i.zona_id AND z.deleted_at IS NULL
         WHERE i.tenant_id = :tenant_id AND i.deleted_at IS NULL
           AND (i.operacion = o.op OR i.operacion = 'venta_arriendo')
           AND COALESCE(i.area_construida_m2, i.area_privada_m2) > 0
           {filtro_asesor}
    )
"""
# Filtros opcionales sobre `base`; cada uno es un texto fijo del módulo, los valores viajan como parámetros.
_FILTROS = {
    "operacion": "operacion = :operacion",
    "tipo": "tipo = :tipo",
    "zona": "zona = :zona",
}


def _con_base(asesor_admin_id: uuid.UUID | None) -> str:
    return _BASE.format(
        filtro_asesor="AND i.asesor_admin_id = :asesor_admin_id" if asesor_admin_id else ""
    )


def _donde(operacion: str | None, tipo: str | None, zona: str | None) -> tuple[str, dict[str, Any]]:
    cond, params = [], {}
    for nombre, valor in (("operacion", operacion), ("tipo", tipo), ("zona", zona)):
        if valor:
            cond.append(_FILTROS[nombre])
            params[nombre] = valor
    return ("WHERE " + " AND ".join(cond)) if cond else "", params


def sql_resumen(
    asesor_admin_id: uuid.UUID | None, operacion: str | None, tipo: str | None, zona: str | None
) -> tuple[str, dict[str, Any]]:
    """Una fila por (zona, operación, tipo): inmuebles activos con su mediana de precio/m² y de días en el mercado, y los cierres."""
    donde, params = _donde(operacion, tipo, zona)
    consulta = (
        "WITH"
        + _con_base(asesor_admin_id)
        + f""", f AS (SELECT * FROM base {donde})
        SELECT zona, operacion, tipo,
               count(*) FILTER (WHERE estado_comercial = ANY(:activos) AND precio > 0) AS n_inmuebles,
               percentile_cont(0.5) WITHIN GROUP (ORDER BY precio / area)
                   FILTER (WHERE estado_comercial = ANY(:activos) AND precio > 0) AS mediana_m2,
               percentile_cont(0.5) WITHIN GROUP (ORDER BY EXTRACT(EPOCH FROM (CAST(:ahora AS timestamptz) - publicado_at)) / 86400)
                   FILTER (WHERE estado_comercial = ANY(:activos) AND precio > 0 AND publicado_at IS NOT NULL) AS dias_mercado,
               count(*) FILTER (WHERE cierre > 0 AND cerrado_at IS NOT NULL) AS n_cierres,
               percentile_cont(0.5) WITHIN GROUP (ORDER BY cierre / area)
                   FILTER (WHERE cierre > 0 AND cerrado_at IS NOT NULL) AS mediana_cierre_m2,
               percentile_cont(0.5) WITHIN GROUP (ORDER BY EXTRACT(EPOCH FROM (cerrado_at - publicado_at)) / 86400)
                   FILTER (WHERE cierre > 0 AND cerrado_at IS NOT NULL AND publicado_at IS NOT NULL) AS dias_hasta_cierre
          FROM f
         GROUP BY zona, operacion, tipo
        HAVING count(*) FILTER (WHERE (estado_comercial = ANY(:activos) AND precio > 0) OR (cierre > 0 AND cerrado_at IS NOT NULL)) > 0
         ORDER BY zona, operacion, tipo"""
    )
    return consulta, {
        **params,
        "sin_zona": SIN_ZONA,
        "activos": list(ESTADOS_ACTIVOS),
    }


def sql_tendencia(
    asesor_admin_id: uuid.UUID | None, operacion: str | None, tipo: str | None, zona: str | None
) -> tuple[str, dict[str, Any]]:
    """Serie mensual por grupo. El precio publicado de cada mes es el vigente a su cierre: el último `valor_nuevo` del historial
    anterior a esa fecha; si el inmueble aún no había cambiado, el `valor_anterior` del primer cambio; si nunca cambió, el actual."""
    donde, params = _donde(operacion, tipo, zona)
    consulta = (
        "WITH"
        + _con_base(asesor_admin_id)
        + f""", f AS (SELECT * FROM base {donde}),
        meses AS (
            SELECT date_trunc('month', CAST(:ahora AS timestamptz) AT TIME ZONE CAST(:tz AS text)) - make_interval(months => k) AS ini
              FROM generate_series(0, CAST(:n_meses AS int) - 1) AS k
        ),
        limites AS (SELECT ini, (ini AT TIME ZONE CAST(:tz AS text)) AS desde, ((ini + interval '1 month') AT TIME ZONE CAST(:tz AS text)) AS hasta FROM meses),
        publicados AS (
            SELECT f.zona, f.operacion, f.tipo, l.ini, p.valor / f.area AS m2
              FROM f JOIN limites l ON f.publicado_at < l.hasta AND (f.cerrado_at IS NULL OR f.cerrado_at >= l.hasta)
              CROSS JOIN LATERAL (
                  SELECT COALESCE(
                      (SELECT h.valor_nuevo FROM pack_inmobiliario_precio_historial h
                        WHERE h.tenant_id = :tenant_id AND h.inmueble_id = f.id AND h.campo = f.campo
                          AND h.created_at < l.hasta AND h.valor_nuevo > 0 ORDER BY h.created_at DESC LIMIT 1),
                      (SELECT h.valor_anterior FROM pack_inmobiliario_precio_historial h
                        WHERE h.tenant_id = :tenant_id AND h.inmueble_id = f.id AND h.campo = f.campo
                          AND h.valor_anterior > 0 ORDER BY h.created_at ASC LIMIT 1),
                      f.precio) AS valor
              ) p
             WHERE f.estado_comercial IN ('publicado', 'reservado', 'vendido', 'arrendado') AND p.valor > 0
        ),
        cierres AS (
            SELECT f.zona, f.operacion, f.tipo, l.ini, f.cierre / f.area AS m2
              FROM f JOIN limites l ON f.cerrado_at >= l.desde AND f.cerrado_at < l.hasta
             WHERE f.cierre > 0
        ),
        a AS (
            SELECT zona, operacion, tipo, ini, count(*) AS n, percentile_cont(0.5) WITHIN GROUP (ORDER BY m2) AS mediana
              FROM publicados GROUP BY zona, operacion, tipo, ini
        ),
        b AS (
            SELECT zona, operacion, tipo, ini, count(*) AS n, percentile_cont(0.5) WITHIN GROUP (ORDER BY m2) AS mediana
              FROM cierres GROUP BY zona, operacion, tipo, ini
        )
        SELECT COALESCE(a.zona, b.zona) AS zona, COALESCE(a.operacion, b.operacion) AS operacion, COALESCE(a.tipo, b.tipo) AS tipo,
               to_char(COALESCE(a.ini, b.ini), 'YYYY-MM') AS mes,
               COALESCE(a.n, 0) AS n_publicados, a.mediana AS mediana_publicado_m2,
               COALESCE(b.n, 0) AS n_cierres, b.mediana AS mediana_cierre_m2
          FROM a FULL JOIN b USING (zona, operacion, tipo, ini)
         ORDER BY 1, 2, 3, 4"""
    )
    return consulta, {**params, "sin_zona": SIN_ZONA}


def sql_estancados(
    asesor_admin_id: uuid.UUID | None, operacion: str | None, tipo: str | None, zona: str | None
) -> tuple[str, dict[str, Any]]:
    donde, params = _donde(operacion, tipo, zona)
    consulta = (
        "WITH"
        + _con_base(asesor_admin_id)
        + f""", f AS (SELECT * FROM base {donde})
        SELECT f.id, f.codigo, f.titulo, f.zona, f.tipo, f.operacion, f.precio, f.area, f.publicado_at, f.asesor_admin_id,
               c.rango_bajo, c.rango_medio, c.rango_alto, c.created_at AS cma_at
          FROM f
          LEFT JOIN LATERAL (
              SELECT k.rango_bajo, k.rango_medio, k.rango_alto, k.created_at
                FROM pack_inmobiliario_cma_calculos k
               WHERE k.tenant_id = :tenant_id AND k.inmueble_id = f.id AND k.operacion = f.operacion AND k.rango_medio IS NOT NULL
               ORDER BY k.created_at DESC LIMIT 1
          ) c ON TRUE
         WHERE f.estado_comercial = 'publicado' AND f.precio > 0 AND f.publicado_at IS NOT NULL
           AND f.publicado_at <= CAST(:ahora AS timestamptz) - make_interval(days => CAST(:dias AS int))
           AND NOT EXISTS (
               SELECT 1 FROM pack_inmobiliario_visitas v
                WHERE v.tenant_id = :tenant_id AND v.inmueble_id = f.id AND v.deleted_at IS NULL AND v.estado <> 'cancelada'
           )
         ORDER BY f.publicado_at ASC, f.codigo, f.operacion
         LIMIT :tope"""
    )
    return consulta, {**params, "sin_zona": SIN_ZONA}


async def _zona_horaria(session: Any, tenant_id: uuid.UUID) -> str:
    tz = (
        await session.execute(
            select(AppSettings.timezone).where(AppSettings.tenant_id == tenant_id)
        )
    ).scalar_one_or_none()
    try:
        ZoneInfo(tz or "America/Bogota")
    except Exception:  # una zona mal escrita no debe tumbar el tablero
        return "America/Bogota"
    return tz or "America/Bogota"


def _validar(operacion: str | None) -> None:
    if operacion and operacion not in OPERACIONES_MERCADO:
        raise MercadoError("operacion_invalida", "La operación debe ser venta o arriendo.")


async def mercado(
    *,
    meses: int = 6,
    operacion: str | None = None,
    tipo: str | None = None,
    zona: str | None = None,
    asesor_admin_id: uuid.UUID | None = None,
    ahora: datetime | None = None,
) -> Mercado:
    """Precio por zona, operación y tipo con su tendencia mensual. Todo bajo RLS en una sola sesión del negocio."""
    _validar(operacion)
    if not 1 <= meses <= MESES_MAX:
        raise MercadoError("meses_invalidos", f"Los meses deben estar entre 1 y {MESES_MAX}.")
    tenant_id = _tenant()
    ahora = ahora or datetime.now(UTC)
    extra: dict[str, Any] = {"tenant_id": tenant_id, "ahora": ahora}
    if asesor_admin_id:
        extra["asesor_admin_id"] = asesor_admin_id
    async with get_session() as session:
        tz = await _zona_horaria(session, tenant_id)
        sql_r, par_r = sql_resumen(asesor_admin_id, operacion, tipo, zona)
        sql_t, par_t = sql_tendencia(asesor_admin_id, operacion, tipo, zona)
        resumen = (await session.execute(text(sql_r), {**par_r, **extra})).mappings().all()
        serie = (
            (await session.execute(text(sql_t), {**par_t, **extra, "tz": tz, "n_meses": meses}))
            .mappings()
            .all()
        )
    grupos: dict[tuple[str, str, str], GrupoMercado] = {}
    for f in resumen:
        g = GrupoMercado(
            zona=f["zona"], operacion=f["operacion"], tipo=f["tipo"], n_inmuebles=f["n_inmuebles"],
            mediana_m2=_redondear(f["mediana_m2"]), dias_mercado_mediana=_redondear(f["dias_mercado"], 1),
            n_cierres=f["n_cierres"], mediana_cierre_m2=_redondear(f["mediana_cierre_m2"]),
            dias_hasta_cierre_mediana=_redondear(f["dias_hasta_cierre"], 1),
        )  # fmt: skip
        grupos[(g.zona, g.operacion, g.tipo)] = g
    etiquetas = _etiquetas_de_meses(ahora, tz, meses)
    puntos: dict[tuple[str, str, str], dict[str, PuntoMes]] = {}
    for f in serie:
        puntos.setdefault((f["zona"], f["operacion"], f["tipo"]), {})[f["mes"]] = PuntoMes(
            f["mes"],
            f["n_publicados"],
            _redondear(f["mediana_publicado_m2"]),
            f["n_cierres"],
            _redondear(f["mediana_cierre_m2"]),
        )
    for clave, g in grupos.items():
        por_mes = puntos.get(clave, {})
        g.tendencia = [por_mes.get(m, PuntoMes(m, 0, None, 0, None)) for m in etiquetas]
        g.variacion_mensual_pct = variacion_pct([p.mediana_publicado_m2 for p in g.tendencia])
    return Mercado(meses=etiquetas, grupos=list(grupos.values()))


def _etiquetas_de_meses(ahora: datetime, tz: str, meses: int) -> list[str]:
    local = ahora.astimezone(ZoneInfo(tz))
    total = local.year * 12 + local.month - 1
    return [f"{(total - k) // 12:04d}-{(total - k) % 12 + 1:02d}" for k in range(meses - 1, -1, -1)]


def _redondear(valor: Any, decimales: int = 0) -> float | None:
    if valor is None:
        return None
    return round(float(valor), decimales) if decimales else float(round(float(valor)))


async def estancados(
    *,
    dias: int,
    operacion: str | None = None,
    tipo: str | None = None,
    zona: str | None = None,
    asesor_admin_id: uuid.UUID | None = None,
    ahora: datetime | None = None,
) -> list[Estancado]:
    """Publicados hace más de `dias` días sin ninguna visita no cancelada, del más viejo al más nuevo."""
    _validar(operacion)
    if dias < 1:
        raise MercadoError("dias_invalidos", "Los días deben ser al menos 1.")
    tenant_id = _tenant()
    ahora = ahora or datetime.now(UTC)
    extra: dict[str, Any] = {
        "tenant_id": tenant_id,
        "ahora": ahora,
        "dias": dias,
        "tope": TOPE_ESTANCADOS,
    }
    if asesor_admin_id:
        extra["asesor_admin_id"] = asesor_admin_id
    sql, params = sql_estancados(asesor_admin_id, operacion, tipo, zona)
    async with get_session() as session:
        filas = (await session.execute(text(sql), {**params, **extra})).mappings().all()
    salida: list[Estancado] = []
    for f in filas:
        m2 = precio_m2(f["precio"], f["area"])
        cma = (
            RangoCma(f["rango_bajo"], f["rango_medio"], f["rango_alto"], f["cma_at"])
            if f["cma_at"] is not None
            else None
        )
        salida.append(
            Estancado(
                inmueble_id=f["id"], codigo=f["codigo"], titulo=f["titulo"], zona=f["zona"], tipo=f["tipo"], operacion=f["operacion"],
                precio=f["precio"], precio_m2=round(m2) if m2 is not None else None,
                dias_publicado=(ahora - f["publicado_at"]).days, asesor_admin_id=f["asesor_admin_id"], cma=cma,
                posicion_cma=posicion_en_rango(float(f["precio"]), _f(cma.bajo) if cma else None, _f(cma.alto) if cma else None),
            )
        )  # fmt: skip
    return salida


def _f(valor: Decimal | None) -> float | None:
    return None if valor is None else float(valor)


async def plan_de_consulta(nombre: str, *, asesor_admin_id: uuid.UUID | None = None, ahora: datetime | None = None) -> list[str]:
    """`EXPLAIN` de una consulta del módulo (`resumen`, `tendencia` o `estancados`) en la sesión del negocio, con la RLS vigente:
    las líneas del plan. Sirve para revisar los índices con datos reales (DoD de la HU)."""
    constructores = {"resumen": sql_resumen, "tendencia": sql_tendencia, "estancados": sql_estancados}
    if nombre not in constructores:
        raise MercadoError("consulta_desconocida", f"Consultas: {', '.join(constructores)}.")
    sql, params = constructores[nombre](asesor_admin_id, None, None, None)
    extra: dict[str, Any] = {"tenant_id": _tenant(), "ahora": ahora or datetime.now(UTC), "tz": "America/Bogota", "n_meses": 6, "dias": 60, "tope": TOPE_ESTANCADOS}
    if asesor_admin_id:
        extra["asesor_admin_id"] = asesor_admin_id
    async with get_session() as session:
        filas = await session.execute(text("EXPLAIN " + sql), {**params, **extra})
        return [f[0] for f in filas]
