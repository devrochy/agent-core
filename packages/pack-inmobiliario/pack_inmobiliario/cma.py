"""Precio sugerido por comparables, CMA (HU-INMO-33, ADR-0162 §4, design.md «Precio sugerido por comparables»).

Estima un rango de precio o de canon con inmuebles PARECIDOS del MISMO negocio. Es una ESTIMACIÓN orientativa, no un avalúo
(Ley 1673 de 2013): el texto nunca dice «avalúo» ni «valor comercial» y el cálculo no afirma nada que el negocio no pueda
sostener con sus propios comparables.

Tres capas, de afuera hacia adentro:

1. `candidatos`: SQL bajo RLS que preselecciona (misma operación, tipo compatible, área ±50 %, radio o misma zona, publicados
   o cierres recientes). Toda consulta lleva `tenant_id` además de la RLS.
2. Funciones PURAS (`puntuar`, `ajustar`, `percentil_ponderado`, `calcular_rango`): sin base de datos, con los coeficientes
   que llegan en `InmobiliarioConfig`. Es lo que se prueba sin infraestructura.
3. `calcular`: orquesta las dos y, si se pide, registra el cálculo y sus comparables (`cma_calculos`, `cma_comparables`).

Quién ve qué: el asesor ve el detalle (cada comparable con su puntaje y ajustes). El propietario y el cliente reciben solo el
rango, el número de comparables y la confianza, y solo si el negocio lo activa (`skills_analisis.PrecioSugeridoSkill`).
"""

from __future__ import annotations

import math
import time
import uuid
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import text

from core.db.session import get_session
from core.shared.logger import get_logger
from core.shared.tenant import get_current_tenant_id
from pack_inmobiliario.config import InmobiliarioConfig
from pack_inmobiliario.models import CmaCalculo, CmaComparable

log = get_logger(__name__)

OPERACIONES = ("venta", "arriendo")
MAX_CANDIDATOS = 200
AREA_MIN_FACTOR = Decimal("0.5")
AREA_MAX_FACTOR = Decimal("1.5")
M = 1 / 111_320  # un metro en grados de latitud
# Campos de una captación (`datos`) que describen el sujeto; nunca la dirección, el propietario ni lo que el modelo dijo.
CAMPOS_SUJETO = frozenset(
    {
        "operacion",
        "tipo",
        "area_privada_m2",
        "area_construida_m2",
        "habitaciones",
        "banos",
        "estrato",
        "antiguedad_anios",
        "parqueaderos",
        "caracteristicas",
        "lat",
        "lng",
    }
)
_ESTADOS_CIERRE = {"arriendo": "arrendado", "venta": "vendido"}


class CmaError(Exception):
    """Error de negocio del CMA con un código estable (el panel y la tool lo traducen)."""

    def __init__(self, codigo: str, mensaje: str) -> None:
        super().__init__(mensaje)
        self.codigo = codigo


def _tenant() -> uuid.UUID:
    tenant_id = get_current_tenant_id()
    if tenant_id is None:
        raise RuntimeError("tenant_id requerido: usar dentro de tenant_scope()")
    return tenant_id


# ------------------------------------------------------------------------------------------------ datos
@dataclass(frozen=True)
class Sujeto:
    """Lo que se valora: una captación o un inmueble normalizados a lo mismo. Sin dirección ni propietario."""

    tipo: str
    area_m2: Decimal
    habitaciones: int | None = None
    banos: Decimal | None = None
    estrato: int | None = None
    antiguedad_anios: int | None = None
    parqueaderos: int | None = None
    caracteristicas: tuple[str, ...] = ()
    lat: float | None = None
    lng: float | None = None
    zona_id: uuid.UUID | None = None
    inmueble_id: uuid.UUID | None = None  # el propio inmueble (o el creado por la captación): nunca es su comparable

    @property
    def tiene_coordenadas(self) -> bool:
        return self.lat is not None and self.lng is not None

    def atributos(self) -> dict[str, Any]:
        """Foto de lo usado para el cálculo (`atributos_usados`): sin dirección, coordenadas ni propietario."""
        return {
            "tipo": self.tipo,
            "area_m2": float(self.area_m2),
            "habitaciones": self.habitaciones,
            "banos": float(self.banos) if self.banos is not None else None,
            "estrato": self.estrato,
            "antiguedad_anios": self.antiguedad_anios,
            "parqueaderos": self.parqueaderos,
            "caracteristicas": list(self.caracteristicas),
            "con_coordenadas": self.tiene_coordenadas,
            "con_zona": self.zona_id is not None,
        }


@dataclass(frozen=True)
class Candidato:
    id: uuid.UUID
    codigo: str
    tipo: str
    area_m2: Decimal
    precio: Decimal  # canon, precio de venta o, si es un cierre, `precio_cierre`
    es_cierre: bool
    fecha_ref: datetime  # `cerrado_at` en un cierre; si no, la publicación
    habitaciones: int | None = None
    banos: Decimal | None = None
    estrato: int | None = None
    antiguedad_anios: int | None = None
    parqueaderos: int | None = None
    caracteristicas: tuple[str, ...] = ()
    zona_id: uuid.UUID | None = None
    barrio: str | None = None
    distancia_m: float | None = None


@dataclass(frozen=True)
class Evaluado:
    """Un candidato con su puntaje, sus ajustes y su precio por m² antes y después de ajustar."""

    candidato: Candidato
    puntaje: float
    desglose: dict[str, float]
    ajustes: dict[str, float]  # % por factor, ya con su tope
    ajuste_total_pct: float
    precio_m2: float
    precio_m2_ajustado: float


@dataclass
class ResultadoCma:
    operacion: str
    suficiente: bool
    n_comparables: int
    rango: tuple[Decimal, Decimal, Decimal] | None = None  # (bajo, medio, alto) ya redondeado
    dispersion: float | None = None
    confianza: str | None = None
    comparables: list[Evaluado] = field(default_factory=list)  # los que cuentan (puntaje ≥ mínimo), de mayor a menor puntaje
    candidatos_evaluados: int = 0
    cma_id: uuid.UUID | None = None


# ------------------------------------------------------------------------------------------------ puntaje
def _fraccion_ubicacion(c: Candidato, s: Sujeto, radio_max_m: int) -> float:
    """Fracción del factor ubicación (25 puntos: ≤ 300 m: 25; ≤ 1 km: 18; ≤ 2 km: 10; misma zona sin coordenadas: 12)."""
    if c.distancia_m is not None and s.tiene_coordenadas:
        if c.distancia_m <= 300:
            return 1.0
        if c.distancia_m <= 1000:
            return 18 / 25
        if c.distancia_m <= 2000:
            return 10 / 25
        return 5 / 25 if c.distancia_m <= radio_max_m else 0.0
    if s.zona_id is not None and c.zona_id == s.zona_id:
        return 12 / 25
    return 0.0


def _fraccion_estrato(c: Candidato, s: Sujeto) -> float:
    if c.estrato is None or s.estrato is None:
        return 0.0
    dif = abs(c.estrato - s.estrato)
    return 1.0 if dif == 0 else (7 / 15 if dif == 1 else 0.0)


def _diferencia_area(c: Candidato, s: Sujeto) -> float:
    """Diferencia relativa de área (sin signo) del comparable frente al sujeto."""
    return abs(float(c.area_m2) - float(s.area_m2)) / float(s.area_m2)


def _fraccion_area(c: Candidato, s: Sujeto) -> float:
    dif = _diferencia_area(c, s)
    if dif <= 0.10:
        return 1.0
    if dif <= 0.20:
        return 10 / 15
    return 5 / 15 if dif <= 0.30 else 0.0


def _fraccion_tipo(c: Candidato, s: Sujeto) -> float:
    return 1.0 if c.tipo == s.tipo else 0.5


def _fraccion_habitaciones_banos(c: Candidato, s: Sujeto) -> float:
    if None in (c.habitaciones, s.habitaciones, c.banos, s.banos):
        return 0.0
    dh = abs(int(c.habitaciones or 0) - int(s.habitaciones or 0))
    db = abs(float(c.banos or 0) - float(s.banos or 0))
    if dh == 0 and db == 0:
        return 1.0
    return 0.5 if dh <= 1 and db <= 1 else 0.0


def _fraccion_antiguedad(c: Candidato, s: Sujeto) -> float:
    if c.antiguedad_anios is None or s.antiguedad_anios is None:
        return 0.0
    dif = abs(c.antiguedad_anios - s.antiguedad_anios)
    return 1.0 if dif <= 5 else (0.5 if dif <= 15 else 0.0)


def _fraccion_parqueaderos(c: Candidato, s: Sujeto) -> float:
    if c.parqueaderos is None or s.parqueaderos is None:
        return 0.0
    return 1.0 if c.parqueaderos == s.parqueaderos else 0.0


def _fraccion_frescura(c: Candidato, config: InmobiliarioConfig, ahora: datetime) -> float:
    """Cierre ≤ 6 meses o publicado ≤ 90 días: completa; hasta el doble de ese plazo: la mitad; luego, nada."""
    umbral = config.cma_frescura_dias_cierre if c.es_cierre else config.cma_frescura_dias_publicado
    edad = max(0.0, (ahora - c.fecha_ref).total_seconds() / 86_400)
    if edad <= umbral:
        return 1.0
    return 0.5 if edad <= 2 * umbral else 0.0


def puntuar(c: Candidato, s: Sujeto, config: InmobiliarioConfig, ahora: datetime) -> tuple[float, dict[str, float]]:
    """Puntaje de similitud de 0 a 100 y su desglose por factor. Los pesos son configurables y se normalizan a 100."""
    fracciones = {
        "ubicacion": _fraccion_ubicacion(c, s, config.cma_radio_max_m),
        "estrato": _fraccion_estrato(c, s),
        "area": _fraccion_area(c, s),
        "tipo": _fraccion_tipo(c, s),
        "habitaciones_banos": _fraccion_habitaciones_banos(c, s),
        "antiguedad": _fraccion_antiguedad(c, s),
        "parqueaderos": _fraccion_parqueaderos(c, s),
        "frescura": _fraccion_frescura(c, config, ahora),
    }
    total_pesos = sum(max(0, p) for p in config.cma_pesos.values()) or 1
    desglose = {
        factor: round(max(0, config.cma_pesos.get(factor, 0)) * fraccion * 100 / total_pesos, 2)
        for factor, fraccion in fracciones.items()
    }
    return round(sum(desglose.values()), 2), desglose


# ------------------------------------------------------------------------------------------------ ajustes
def _tope(valor: float, tope: float) -> float:
    return max(-tope, min(tope, valor))


def ajustar(c: Candidato, s: Sujeto, config: InmobiliarioConfig) -> tuple[dict[str, float], float]:
    """Ajustes (en %) al precio por m² del comparable para parecerse al sujeto, con tope por factor y total.

    El signo es el de «cuánto más (o menos) valdría el comparable si fuera como el sujeto»: un comparable más grande, más viejo
    o de menor estrato que el sujeto sube; uno más chico, más nuevo o de mayor estrato baja. Un comparable publicado (no
    cerrado) baja además por el margen de negociación."""
    ajustes: dict[str, float] = {}
    dif_area_pct = (float(c.area_m2) - float(s.area_m2)) / float(s.area_m2) * 100
    ajustes["area"] = _tope(config.cma_ajuste_area_pct_por_pct * dif_area_pct, config.cma_tope_area_pct)
    if c.antiguedad_anios is not None and s.antiguedad_anios is not None:
        ajustes["antiguedad"] = _tope(
            config.cma_ajuste_antiguedad_pct_por_anio * (c.antiguedad_anios - s.antiguedad_anios), config.cma_tope_antiguedad_pct
        )
    if c.estrato is not None and s.estrato is not None:
        ajustes["estrato"] = _tope(
            -config.cma_ajuste_estrato_pct_por_nivel * (c.estrato - s.estrato), config.cma_tope_estrato_pct
        )
    otros = 0.0
    if c.parqueaderos is not None and s.parqueaderos is not None:
        otros -= config.cma_ajuste_parqueadero_pct * (c.parqueaderos - s.parqueaderos)
    for caracteristica, pct in config.cma_ajuste_caracteristicas_pct.items():
        otros -= pct * ((caracteristica in c.caracteristicas) - (caracteristica in s.caracteristicas))
    if otros:
        ajustes["parqueaderos_y_caracteristicas"] = _tope(otros, config.cma_tope_otros_pct)
    if not c.es_cierre and config.cma_descuento_negociacion_pct:
        ajustes["negociacion"] = -config.cma_descuento_negociacion_pct
    ajustes = {k: round(v, 2) for k, v in ajustes.items()}
    total = round(_tope(sum(ajustes.values()), config.cma_tope_total_pct), 2)
    return ajustes, total


# ------------------------------------------------------------------------------------------------ estadísticos
def percentil_ponderado(valores: list[float], pesos: list[float], q: float) -> float:
    """Percentil `q` (0 a 1) con pesos: interpola entre los puntos medios de cada peso acumulado (método de Hazen ponderado)."""
    if not valores or len(valores) != len(pesos):
        raise ValueError("valores y pesos deben tener el mismo tamaño y no estar vacíos")
    pares = sorted(zip(valores, pesos, strict=True))
    total = sum(p for _, p in pares)
    if total <= 0:
        raise ValueError("la suma de pesos debe ser positiva")
    acumulado = 0.0
    posiciones: list[float] = []
    for _, peso in pares:
        posiciones.append((acumulado + peso / 2) / total)
        acumulado += peso
    if q <= posiciones[0]:
        return pares[0][0]
    if q >= posiciones[-1]:
        return pares[-1][0]
    for (v0, _), (v1, _), p0, p1 in zip(pares, pares[1:], posiciones, posiciones[1:], strict=False):
        if p0 <= q <= p1:
            return v0 if p1 == p0 else v0 + (v1 - v0) * (q - p0) / (p1 - p0)
    return pares[-1][0]  # inalcanzable: las posiciones cubren [p0, pn]


def dispersion_ponderada(valores: list[float], pesos: list[float]) -> float:
    """Coeficiente de variación ponderado (desviación / media)."""
    total = sum(pesos)
    media = sum(v * p for v, p in zip(valores, pesos, strict=True)) / total
    if media == 0:
        return 0.0
    varianza = sum(p * (v - media) ** 2 for v, p in zip(valores, pesos, strict=True)) / total
    return math.sqrt(varianza) / abs(media)


def confianza(n: int, dispersion: float, config: InmobiliarioConfig) -> str:
    """Alta, media o baja según cuántos comparables hay y qué tan parecidos son sus precios."""
    if n >= config.cma_confianza_alta_n and dispersion <= config.cma_confianza_alta_dispersion:
        return "alta"
    if n >= config.cma_confianza_media_n and dispersion <= config.cma_confianza_media_dispersion:
        return "media"
    return "baja"


def redondear(valor: float, multiplo: int) -> Decimal:
    return Decimal(round(valor / multiplo) * multiplo)


def calcular_rango(
    candidatos: list[Candidato], s: Sujeto, operacion: str, config: InmobiliarioConfig, ahora: datetime
) -> ResultadoCma:
    """El cálculo completo SIN base de datos: puntúa, filtra por puntaje mínimo, ajusta y saca P25 / mediana / P75."""
    evaluados: list[Evaluado] = []
    for c in candidatos:
        if c.area_m2 <= 0 or c.precio <= 0:
            continue
        puntaje, desglose = puntuar(c, s, config, ahora)
        ajustes, total = ajustar(c, s, config)
        precio_m2 = float(c.precio) / float(c.area_m2)
        evaluados.append(Evaluado(c, puntaje, desglose, ajustes, total, precio_m2, precio_m2 * (1 + total / 100)))
    validos = sorted(
        (e for e in evaluados if e.puntaje >= config.cma_puntaje_min), key=lambda e: (-e.puntaje, e.candidato.codigo)
    )[: config.cma_max_comparables]
    resultado = ResultadoCma(
        operacion=operacion, suficiente=False, n_comparables=len(validos), candidatos_evaluados=len(evaluados)
    )
    if len(validos) < config.cma_min_comparables:
        return resultado
    valores = [e.precio_m2_ajustado for e in validos]
    pesos = [e.puntaje for e in validos]
    area = float(s.area_m2)
    multiplo = config.cma_redondeo_arriendo if operacion == "arriendo" else config.cma_redondeo_venta
    bajo, medio, alto = (redondear(percentil_ponderado(valores, pesos, q) * area, multiplo) for q in (0.25, 0.5, 0.75))
    dispersion = dispersion_ponderada(valores, pesos)
    resultado.suficiente = True
    resultado.rango = (bajo, medio, alto)
    resultado.dispersion = round(dispersion, 4)
    resultado.confianza = confianza(len(validos), dispersion, config)
    resultado.comparables = validos
    return resultado


# ------------------------------------------------------------------------------------------------ selección (SQL)
def _caja(lat: float, lng: float, radio_m: float) -> tuple[float, float, float, float]:
    dlat = radio_m * M
    dlng = radio_m * M / max(math.cos(math.radians(lat)), 0.01)
    return lat - dlat, lat + dlat, lng - dlng, lng + dlng


def construir_consulta(s: Sujeto, operacion: str, config: InmobiliarioConfig, ahora: datetime) -> tuple[str, dict[str, Any]]:
    """SQL y parámetros de la preselección. Todo valor va como parámetro (solo el nombre de la columna de precio y el estado de cierre salen de diccionarios cerrados); nada viene del modelo de lenguaje."""
    if operacion not in OPERACIONES:
        raise CmaError("operacion_invalida", "La operación debe ser venta o arriendo.")
    columna = "canon_mensual" if operacion == "arriendo" else "precio_venta"
    area = "coalesce(i.area_privada_m2, i.area_construida_m2)"
    tipos = [s.tipo, *config.cma_tipos_alternativos.get(s.tipo, [])]
    cierre = f"(i.estado_comercial = '{_ESTADOS_CIERRE[operacion]}' AND (i.operacion = :operacion OR i.operacion = 'venta_arriendo') AND i.precio_cierre IS NOT NULL AND i.cerrado_at >= :desde)"
    publicado = f"(i.estado_comercial = 'publicado' AND (i.operacion = :operacion OR i.operacion = 'venta_arriendo') AND i.{columna} IS NOT NULL)"
    p: dict[str, Any] = {
        "tenant_id": _tenant(),
        "operacion": operacion,
        "tipos": tipos,
        "area_min": s.area_m2 * AREA_MIN_FACTOR,
        "area_max": s.area_m2 * AREA_MAX_FACTOR,
        "desde": ahora - timedelta(days=30 * config.cma_meses_cierre),
        "excluir": [s.inmueble_id] if s.inmueble_id else [],
        "limite": MAX_CANDIDATOS,
    }
    donde = [
        "i.tenant_id = :tenant_id",
        "i.deleted_at IS NULL",
        "i.tipo = ANY(:tipos)",
        f"{area} BETWEEN :area_min AND :area_max",
        f"({publicado} OR {cierre})",
        "NOT (i.id = ANY(CAST(:excluir AS uuid[])))",
    ]
    distancia = "NULL::float8"
    if s.tiene_coordenadas and s.lat is not None and s.lng is not None:
        lat_min, lat_max, lng_min, lng_max = _caja(s.lat, s.lng, config.cma_radio_max_m)
        centro = "CAST(ST_SetSRID(ST_MakePoint(:lng, :lat), 4326) AS geography)"
        # La caja va ANTES de ST_DWithin: ST_DWithin no es LEAKPROOF y, bajo RLS, no entraría al índice (ver busqueda.py).
        geo = f"(i.lat BETWEEN :lat_min AND :lat_max AND i.lng BETWEEN :lng_min AND :lng_max AND ST_DWithin(i.geom, {centro}, :radio_m))"
        if s.zona_id is not None:
            geo = f"({geo} OR (i.lat IS NULL AND i.zona_id = :zona_id))"
            p["zona_id"] = s.zona_id
        donde.append(geo)
        distancia = f"CASE WHEN i.geom IS NOT NULL THEN ST_Distance(i.geom, {centro}) END"
        p.update(
            lat=s.lat, lng=s.lng, lat_min=lat_min, lat_max=lat_max, lng_min=lng_min, lng_max=lng_max,
            radio_m=float(config.cma_radio_max_m),
        )
    elif s.zona_id is not None:
        donde.append("i.zona_id = :zona_id")
        p["zona_id"] = s.zona_id
    else:
        raise CmaError("sujeto_sin_ubicacion", "Falta la ubicación confirmada del inmueble.")
    es_cierre = f"{cierre}"
    sql = (
        f"SELECT i.id, i.codigo, i.tipo, {area} AS area, i.habitaciones, i.banos, i.estrato, i.antiguedad_anios, i.parqueaderos, "
        f"i.caracteristicas, i.zona_id, coalesce(zb.nombre, i.barrio_texto) AS barrio, "
        f"CASE WHEN {es_cierre} THEN i.precio_cierre ELSE i.{columna} END AS precio, "
        f"({es_cierre}) AS es_cierre, "
        f"CASE WHEN {es_cierre} THEN i.cerrado_at ELSE coalesce(i.publicado_at, i.created_at) END AS fecha_ref, "
        f"{distancia} AS dist_m "
        "FROM pack_inmobiliario_inmuebles i "
        "LEFT JOIN pack_inmobiliario_zonas zb ON zb.tenant_id = i.tenant_id AND zb.id = i.zona_id AND zb.deleted_at IS NULL "
        f"WHERE {' AND '.join(donde)} ORDER BY dist_m NULLS LAST, i.codigo LIMIT :limite"
    )
    return sql, p


async def candidatos(s: Sujeto, operacion: str, config: InmobiliarioConfig, ahora: datetime | None = None) -> list[Candidato]:
    ahora = ahora or datetime.now(UTC)
    sql, params = construir_consulta(s, operacion, config, ahora)
    async with get_session() as session:
        filas = (await session.execute(text(sql), params)).all()
    return [
        Candidato(
            id=f.id,
            codigo=f.codigo,
            tipo=f.tipo,
            area_m2=Decimal(f.area),
            precio=Decimal(f.precio),
            es_cierre=bool(f.es_cierre),
            fecha_ref=f.fecha_ref,
            habitaciones=f.habitaciones,
            banos=f.banos,
            estrato=f.estrato,
            antiguedad_anios=f.antiguedad_anios,
            parqueaderos=f.parqueaderos,
            caracteristicas=tuple(f.caracteristicas or ()),
            zona_id=f.zona_id,
            barrio=f.barrio,
            distancia_m=float(f.dist_m) if f.dist_m is not None else None,
        )
        for f in filas
    ]


# ------------------------------------------------------------------------------------------------ sujeto
def sujeto_de_datos(datos: dict[str, Any], *, inmueble_id: uuid.UUID | None = None, zona_id: uuid.UUID | None = None) -> Sujeto:
    """El sujeto desde los datos de una captación (jsonb) o de un inmueble ya volcado a diccionario.

    Falta de `tipo` o de área privada (o construida) = `datos_incompletos`; sin coordenadas ni zona = `sujeto_sin_ubicacion`."""
    faltan = []
    if not datos.get("tipo"):
        faltan.append("tipo")
    area = datos.get("area_privada_m2") or datos.get("area_construida_m2")
    try:
        area_d = Decimal(str(area)) if area is not None else None
    except ArithmeticError:
        area_d = None
    if area_d is None or area_d <= 0:
        faltan.append("área")
    if faltan:
        raise CmaError("datos_incompletos", "Faltan datos para el precio sugerido: " + ", ".join(faltan) + ".")
    assert area_d is not None
    lat, lng = datos.get("lat"), datos.get("lng")
    con_coordenadas = lat is not None and lng is not None
    if not con_coordenadas and zona_id is None:
        raise CmaError("sujeto_sin_ubicacion", "Falta la ubicación confirmada del inmueble.")
    banos = datos.get("banos")
    return Sujeto(
        tipo=str(datos["tipo"]),
        area_m2=area_d,
        habitaciones=_entero(datos.get("habitaciones")),
        banos=Decimal(str(banos)) if banos is not None else None,
        estrato=_entero(datos.get("estrato")),
        antiguedad_anios=_entero(datos.get("antiguedad_anios")),
        parqueaderos=_entero(datos.get("parqueaderos")),
        caracteristicas=tuple(datos.get("caracteristicas") or ()),
        lat=float(lat) if lat is not None and lng is not None else None,
        lng=float(lng) if lat is not None and lng is not None else None,
        zona_id=zona_id,
        inmueble_id=inmueble_id,
    )


def _entero(valor: Any) -> int | None:
    try:
        return int(valor) if valor is not None else None
    except (TypeError, ValueError):
        return None


# ------------------------------------------------------------------------------------------------ cálculo y registro
async def calcular(
    s: Sujeto,
    operacion: str,
    config: InmobiliarioConfig,
    *,
    captacion_id: uuid.UUID | None = None,
    inmueble_id: uuid.UUID | None = None,
    registrar: bool = True,
) -> ResultadoCma:
    """Calcula el rango del sujeto para la operación y, con `registrar`, deja el cálculo y sus comparables en la base.

    El sujeto debe ser exactamente uno: una captación o un inmueble (lo exige un CHECK)."""
    if (captacion_id is None) == (inmueble_id is None):
        raise CmaError("sujeto_invalido", "El cálculo es de una captación o de un inmueble, no de los dos ni de ninguno.")
    # Solo el vocabulario del negocio entra a la foto guardada: un texto libre no se queda en una tabla append-only.
    s = replace(s, caracteristicas=tuple(c for c in s.caracteristicas if c in config.caracteristicas))
    if inmueble_id is not None and s.inmueble_id is None:
        s = replace(s, inmueble_id=inmueble_id)  # el propio inmueble nunca es su comparable
    ahora = datetime.now(UTC)
    inicio = time.perf_counter()
    lista = await candidatos(s, operacion, config, ahora)
    resultado = calcular_rango(lista, s, operacion, config, ahora)
    log.info(
        "cma_calculado",
        operacion=operacion,
        candidatos=len(lista),
        comparables=resultado.n_comparables,
        suficiente=resultado.suficiente,
        latencia_ms=int((time.perf_counter() - inicio) * 1000),
    )
    if registrar:
        resultado.cma_id = await _registrar(resultado, s, config, captacion_id=captacion_id, inmueble_id=inmueble_id)
    return resultado


def _parametros(config: InmobiliarioConfig) -> dict[str, Any]:
    """Los coeficientes con los que se calculó, para poder explicar (y repetir) un rango pasado."""
    return config.model_dump(mode="json", include={k for k in InmobiliarioConfig.model_fields if k.startswith("cma_")})


async def _registrar(
    r: ResultadoCma, s: Sujeto, config: InmobiliarioConfig, *, captacion_id: uuid.UUID | None, inmueble_id: uuid.UUID | None
) -> uuid.UUID:
    bajo, medio, alto = r.rango if r.rango else (None, None, None)
    async with get_session() as session:
        calculo = CmaCalculo(
            captacion_id=captacion_id,
            inmueble_id=inmueble_id,
            operacion=r.operacion,
            parametros=_parametros(config),
            atributos_usados=s.atributos(),
            rango_bajo=bajo,
            rango_medio=medio,
            rango_alto=alto,
            n_comparables=r.n_comparables,
            dispersion=Decimal(str(r.dispersion)) if r.dispersion is not None else None,
            confianza=r.confianza,
        )
        session.add(calculo)
        await session.flush()
        for e in r.comparables:
            session.add(
                CmaComparable(
                    cma_id=calculo.id,
                    inmueble_id=e.candidato.id,
                    puntaje=Decimal(str(e.puntaje)),
                    ajustes={
                        "desglose": e.desglose,
                        "ajustes_pct": e.ajustes,
                        "ajuste_total_pct": e.ajuste_total_pct,
                        "precio_m2": round(e.precio_m2),
                        "precio_m2_ajustado": round(e.precio_m2_ajustado),
                        "es_cierre": e.candidato.es_cierre,
                    },
                )
            )
        await session.flush()
        return calculo.id
