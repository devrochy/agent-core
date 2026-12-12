"""Perfil de búsqueda persistente y preferencias implícitas (ADR-0156, HU-INMO-16, design.md «Memoria y estado»).

El perfil es lo que el cliente busca, guardado POR EL SERVIDOR cada vez que busca con `inmo_buscar` (un perfil activo por cliente
y operación): así, cuando vuelve días después («¿tienes algo nuevo?»), se retoma sin que repita todo. El modelo no lo escribe.

- **Sin pin crudo.** Solo se guarda la zona o la celda gruesa de 2 decimales (~1 km) y el nombre del lugar cuando es PÚBLICO
  (zona o punto de interés, nunca una dirección que escribió el cliente). Igual que `busquedas.parametros`. El texto libre de la
  consulta tampoco se guarda. Al retomar, el lugar se re-siembra desde la celda: el modelo nunca recibe coordenadas.
- **Preferencias implícitas.** Del feedback (`recomendaciones`), el SERVIDOR aprende qué atributos del inmueble le importan:
  cuando el cliente descarta varios inmuebles diciendo que les falta algo («sin parqueadero»), ese atributo pesa más en el
  puntaje, hasta un tope por atributo (`implicitas_tope`). Solo atributos del inmueble (parqueadero o una característica del
  vocabulario), nunca rasgos de la persona. Se recalcula siempre desde el historial: idempotente y reversible.
- **Retención.** Un perfil sin búsquedas en `perfil_inactivo_meses` pasa a `cerrado` (al leerlo; sin cron).
- **Supresión.** `suprimir._perfiles` lo retira (borrado lógico) y anula lo personal.
"""

from __future__ import annotations

import json
import re
import unicodedata
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import text

from core.db.session import get_session
from core.shared.tenant import get_current_tenant_id
from pack_inmobiliario import ubicacion
from pack_inmobiliario.busqueda import CELDA_GRUESA_DECIMALES, Filtros, Punto
from pack_inmobiliario.config import InmobiliarioConfig
from pack_inmobiliario.recomendacion import ATRIBUTO_PARQUEADERO, moneda

FUENTES_PUBLICAS = ("zona", "poi")  # lugares públicos: se guarda su nombre; una dirección del cliente, nunca
CLAVE_RESUMEN_CLIENTE = "busqueda_inmuebles"


def _tenant() -> uuid.UUID:
    tenant_id = get_current_tenant_id()
    if tenant_id is None:
        raise RuntimeError("tenant_id requerido: usar dentro de tenant_scope()")
    return tenant_id


@dataclass(frozen=True)
class Perfil:
    id: uuid.UUID
    operacion: str
    tipos: tuple[str, ...] = ()
    precio_min: Decimal | None = None
    precio_max: Decimal | None = None
    habitaciones_min: int | None = None
    banos_min: Decimal | None = None
    area_min: Decimal | None = None
    area_max: Decimal | None = None
    caracteristicas_req: tuple[str, ...] = ()
    caracteristicas_des: tuple[str, ...] = ()
    indispensables: tuple[str, ...] = ()
    zonas: tuple[uuid.UUID, ...] = ()
    celda_lat: float | None = None
    celda_lng: float | None = None
    lugar_nombre: str | None = None
    lugar_fuente: str | None = None
    radio_m: int | None = None
    radio_min_m: int | None = None
    cercanias: dict[str, int] = field(default_factory=dict)
    implicitas: dict[str, float] = field(default_factory=dict)
    ultima_busqueda_at: datetime | None = None

    def dias_sin_buscar(self, ahora: datetime | None = None) -> int:
        if self.ultima_busqueda_at is None:
            return 0
        return max(0, ((ahora or datetime.now(UTC)) - self.ultima_busqueda_at).days)

    @property
    def tiene_lugar(self) -> bool:
        return bool(self.zonas) or self.celda_lat is not None


def _desde_fila(f: Any) -> Perfil:
    return Perfil(
        id=f.id,
        operacion=f.operacion,
        tipos=tuple(f.tipos or ()),
        precio_min=f.precio_min,
        precio_max=f.precio_max,
        habitaciones_min=f.habitaciones_min,
        banos_min=f.banos_min,
        area_min=f.area_min,
        area_max=f.area_max,
        caracteristicas_req=tuple(f.caracteristicas_req or ()),
        caracteristicas_des=tuple(f.caracteristicas_des or ()),
        indispensables=tuple(f.indispensables or ()),
        zonas=tuple(f.zonas or ()),
        celda_lat=float(f.celda_lat) if f.celda_lat is not None else None,
        celda_lng=float(f.celda_lng) if f.celda_lng is not None else None,
        lugar_nombre=f.lugar_nombre,
        lugar_fuente=f.lugar_fuente,
        radio_m=f.radio_m,
        radio_min_m=f.radio_min_m,
        cercanias={str(k): int(v) for k, v in (f.cercanias or {}).items()},
        implicitas={str(k): float(v) for k, v in (f.implicitas or {}).items()},
        ultima_busqueda_at=f.ultima_busqueda_at,
    )


# ------------------------------------------------------------------------------------------------ guardar
def _ubicacion_registrable(filtros: Filtros, punto: Punto | None) -> dict[str, Any]:
    """Lo único del lugar que se guarda: zona, o celda gruesa; el nombre solo si es un lugar público."""
    if punto is None:
        return {"zonas": [], "celda_lat": None, "celda_lng": None, "lugar_nombre": None, "lugar_fuente": None}
    publico = punto.fuente in FUENTES_PUBLICAS
    nombre = (punto.nombre if publico else None) or (punto.zona_nombre if publico else None)
    por_zona = filtros.por_zona and punto.zona_id is not None
    return {
        "zonas": [punto.zona_id] if por_zona else [],
        "celda_lat": round(punto.lat, CELDA_GRUESA_DECIMALES),
        "celda_lng": round(punto.lng, CELDA_GRUESA_DECIMALES),
        "lugar_nombre": nombre,
        "lugar_fuente": punto.fuente if publico else "pin",
    }


async def guardar_desde_busqueda(customer_id: uuid.UUID, filtros: Filtros, punto: Punto | None) -> uuid.UUID:
    """Crea o actualiza el perfil activo del cliente para esa operación con lo que acaba de buscar (lo que pidió, no lo
    relajado). Conserva `implicitas`, `alertas_activas` y `estado`. Idempotente y a prueba de dos búsquedas a la vez."""
    lugar = _ubicacion_registrable(filtros, punto)
    valores = {
        "id": uuid.uuid4(),
        "tenant_id": _tenant(),
        "customer_id": customer_id,
        "operacion": filtros.operacion,
        "tipos": list(filtros.tipos),
        "precio_min": filtros.precio_min,
        "precio_max": filtros.precio_max,
        "habitaciones_min": filtros.habitaciones_min,
        "banos_min": filtros.banos_min,
        "area_min": filtros.area_min,
        "area_max": filtros.area_max,
        "req": list(filtros.caracteristicas),
        "des": list(filtros.deseables),
        "indispensables": sorted(filtros.indispensables),
        "zonas": lugar["zonas"],
        "celda_lat": lugar["celda_lat"],
        "celda_lng": lugar["celda_lng"],
        "lugar_nombre": lugar["lugar_nombre"],
        "lugar_fuente": lugar["lugar_fuente"],
        "radio_m": filtros.radio_m,
        "radio_min_m": filtros.radio_min_m,
        "cercanias": json.dumps(filtros.cercanias),
    }
    async with get_session() as session:
        fila = (
            await session.execute(
                text(
                    "INSERT INTO pack_inmobiliario_perfiles_busqueda (id, tenant_id, customer_id, operacion, tipos, precio_min, "
                    "precio_max, habitaciones_min, banos_min, area_min, area_max, caracteristicas_req, caracteristicas_des, "
                    "indispensables, zonas, celda_lat, celda_lng, lugar_nombre, lugar_fuente, radio_m, radio_min_m, cercanias) "
                    "VALUES (:id, :tenant_id, :customer_id, :operacion, CAST(:tipos AS text[]), :precio_min, :precio_max, "
                    ":habitaciones_min, :banos_min, :area_min, :area_max, CAST(:req AS text[]), CAST(:des AS text[]), "
                    "CAST(:indispensables AS text[]), CAST(:zonas AS uuid[]), :celda_lat, :celda_lng, :lugar_nombre, "
                    ":lugar_fuente, :radio_m, :radio_min_m, CAST(:cercanias AS jsonb)) "
                    "ON CONFLICT (tenant_id, customer_id, operacion) WHERE estado = 'activo' AND deleted_at IS NULL "
                    "DO UPDATE SET tipos = EXCLUDED.tipos, precio_min = EXCLUDED.precio_min, precio_max = EXCLUDED.precio_max, "
                    "habitaciones_min = EXCLUDED.habitaciones_min, banos_min = EXCLUDED.banos_min, area_min = EXCLUDED.area_min, "
                    "area_max = EXCLUDED.area_max, caracteristicas_req = EXCLUDED.caracteristicas_req, "
                    "caracteristicas_des = EXCLUDED.caracteristicas_des, indispensables = EXCLUDED.indispensables, "
                    "zonas = EXCLUDED.zonas, celda_lat = EXCLUDED.celda_lat, celda_lng = EXCLUDED.celda_lng, "
                    "lugar_nombre = EXCLUDED.lugar_nombre, lugar_fuente = EXCLUDED.lugar_fuente, radio_m = EXCLUDED.radio_m, "
                    "radio_min_m = EXCLUDED.radio_min_m, cercanias = EXCLUDED.cercanias, ultima_busqueda_at = now(), "
                    "updated_at = now() RETURNING id"
                ),
                valores,
            )
        ).one()
    return fila.id


# ------------------------------------------------------------------------------------------------ leer
_COLUMNAS = (
    "id, operacion, tipos, precio_min, precio_max, habitaciones_min, banos_min, area_min, area_max, caracteristicas_req, "
    "caracteristicas_des, indispensables, zonas, celda_lat, celda_lng, lugar_nombre, lugar_fuente, radio_m, radio_min_m, "
    "cercanias, implicitas, ultima_busqueda_at"
)


async def activo(customer_id: uuid.UUID, config: InmobiliarioConfig, operacion: str | None = None) -> Perfil | None:
    """El perfil activo más reciente del cliente (de esa operación si se pide). Si lleva más de `perfil_inactivo_meses` sin
    buscar, lo cierra y devuelve `None`."""
    async with get_session() as session:
        fila = (
            await session.execute(
                text(
                    f"SELECT {_COLUMNAS}, ultima_busqueda_at < now() - make_interval(months => :meses) AS vencido "
                    "FROM pack_inmobiliario_perfiles_busqueda WHERE tenant_id = :tenant_id AND customer_id = :customer_id "
                    "AND estado = 'activo' AND deleted_at IS NULL AND (CAST(:operacion AS text) IS NULL OR operacion = :operacion) "
                    "ORDER BY ultima_busqueda_at DESC LIMIT 1"
                ),
                {
                    "tenant_id": _tenant(),
                    "customer_id": customer_id,
                    "operacion": operacion,
                    "meses": config.perfil_inactivo_meses,
                },
            )
        ).first()
        if fila is None:
            return None
        if fila.vencido:
            await session.execute(
                text(
                    "UPDATE pack_inmobiliario_perfiles_busqueda SET estado = 'cerrado', updated_at = now() "
                    "WHERE tenant_id = :tenant_id AND id = :id"
                ),
                {"tenant_id": _tenant(), "id": fila.id},
            )
            return None
    return _desde_fila(fila)


async def implicitas_de(customer_id: uuid.UUID, operacion: str) -> dict[str, float]:
    """Pesos aprendidos del cliente para esa operación (vacío si no hay perfil o no ha aprendido nada)."""
    async with get_session() as session:
        fila = (
            await session.execute(
                text(
                    "SELECT implicitas FROM pack_inmobiliario_perfiles_busqueda WHERE tenant_id = :tenant_id "
                    "AND customer_id = :customer_id AND operacion = :operacion AND estado = 'activo' AND deleted_at IS NULL"
                ),
                {"tenant_id": _tenant(), "customer_id": customer_id, "operacion": operacion},
            )
        ).first()
    return {str(k): float(v) for k, v in (fila.implicitas or {}).items()} if fila else {}


# ------------------------------------------------------------------------------------------------ presentar
def a_argumentos(p: Perfil) -> dict[str, Any]:
    """Los argumentos de `inmo_buscar` que reproducen este perfil. Los números salen del perfil del cliente, no de coordenadas."""

    def num(v: Decimal | None) -> int | float | None:
        return None if v is None else (int(v) if v == v.to_integral_value() else float(v))

    args: dict[str, Any] = {
        "operacion": p.operacion,
        "tipos": list(p.tipos),
        "precio_min": num(p.precio_min),
        "precio_max": num(p.precio_max),
        "habitaciones_min": p.habitaciones_min,
        "banos_min": num(p.banos_min),
        "area_min": num(p.area_min),
        "area_max": num(p.area_max),
        "caracteristicas": list(p.caracteristicas_req),
        "caracteristicas_deseables": list(p.caracteristicas_des),
        "indispensables": list(p.indispensables),
        "cercanias": dict(p.cercanias),
        "radio_m": p.radio_m,
        "radio_min_m": p.radio_min_m,
        "usar_ubicacion_confirmada": True if p.tiene_lugar else None,
    }
    return {k: v for k, v in args.items() if v not in (None, [], {})}


def resumen(p: Perfil) -> str:
    """Una línea con lo que busca el cliente, con cifras del perfil. Sin coordenadas ni texto libre."""
    tipo = " o ".join(p.tipos) if p.tipos else "inmueble"
    partes = [f"{tipo} en {p.operacion}"]
    if p.precio_max is not None:
        partes.append(f"hasta {moneda(p.precio_max)}")
    if p.habitaciones_min:
        partes.append(f"{p.habitaciones_min} hab. o más")
    if p.lugar_nombre:
        partes.append(f"{'en' if p.zonas else 'cerca de'} {p.lugar_nombre}")
    elif p.tiene_lugar:
        partes.append("en la zona que elegiste")
    extras = [c.replace("_", " ") for c in (*p.caracteristicas_req, *p.caracteristicas_des)]
    if extras:
        partes.append("con " + ", ".join(extras))
    return ", ".join(partes)


def candidato_de(p: Perfil) -> ubicacion.Candidato | None:
    """El lugar del perfil como un `Candidato` para re-sembrarlo como ubicación confirmada. Solo trae la zona (si la había) o
    el CENTRO de la celda gruesa, nunca el punto original; sin lugar público confiable, la fuente es `pin` (las razones no
    afirman «a X m de <lugar>» con un punto aproximado)."""
    if p.celda_lat is None or p.celda_lng is None:
        return None
    zona_id = p.zonas[0] if p.zonas else None
    return ubicacion.Candidato(
        fuente="zona" if zona_id is not None else "pin",
        nombre=p.lugar_nombre or "tu zona",
        lat=p.celda_lat,
        lng=p.celda_lng,
        zona_id=zona_id,
        zona_nombre=p.lugar_nombre if zona_id is not None else None,
    )


# ------------------------------------------------------------------------------------------------ preferencias implícitas
def _normalizar(texto: str) -> str:
    sin_tildes = unicodedata.normalize("NFD", texto.lower())
    return "".join(c for c in sin_tildes if unicodedata.category(c) != "Mn")


def _atributos_validos(config: InmobiliarioConfig) -> dict[str, list[str]]:
    """Atributo → palabras con las que el cliente lo nombra. Solo atributos reales del inmueble: el parqueadero o una
    característica del vocabulario del negocio."""
    vocabulario = {c.lower() for c in config.caracteristicas}
    validos: dict[str, list[str]] = {}
    for atributo, palabras in config.sinonimos_atributos.items():
        if atributo == ATRIBUTO_PARQUEADERO or atributo in vocabulario:
            validos[atributo] = [_normalizar(p) for p in palabras if p.strip()]
    for c in vocabulario:
        validos.setdefault(c, [_normalizar(c.replace("_", " "))])
    return validos


def contar_rechazos(
    filas: list[tuple[str, tuple[str, ...], int | None]], config: InmobiliarioConfig
) -> dict[str, int]:
    """Por atributo, en cuántos «no me interesa» el cliente lo nombró en su motivo Y el inmueble no lo tiene (si lo tiene, no
    fue por eso). `filas` = (motivo, características, parqueaderos) de cada inmueble descartado."""
    validos = _atributos_validos(config)
    cuenta: dict[str, int] = {}
    for motivo, caracteristicas, parqueaderos in filas:
        texto = _normalizar(motivo)
        for atributo, palabras in validos.items():
            if not any(re.search(rf"\b{re.escape(p)}\b", texto) for p in palabras):
                continue
            tiene = bool(parqueaderos) if atributo == ATRIBUTO_PARQUEADERO else atributo in caracteristicas
            if not tiene:
                cuenta[atributo] = cuenta.get(atributo, 0) + 1
    return cuenta


def pesos_desde_conteo(cuenta: dict[str, int], config: InmobiliarioConfig) -> dict[str, float]:
    """Peso de cada atributo: nada hasta `implicitas_umbral` rechazos, luego `implicitas_paso` por cada uno, con tope."""
    return {
        a: round(min(config.implicitas_tope, config.implicitas_paso * n), 4)
        for a, n in sorted(cuenta.items())
        if n >= config.implicitas_umbral
    }


async def aprender(customer_id: uuid.UUID, config: InmobiliarioConfig) -> dict[str, float]:
    """Recalcula las preferencias implícitas del cliente desde su historial de «no me interesa» (la última reacción de cada
    inmueble) y las guarda en sus perfiles activos. Devuelve los pesos."""
    async with get_session() as session:
        filas = (
            await session.execute(
                text(
                    "SELECT motivo, caracteristicas, parqueaderos FROM ("
                    " SELECT DISTINCT ON (r.inmueble_id) r.feedback, r.motivo, i.caracteristicas, i.parqueaderos"
                    "   FROM pack_inmobiliario_recomendaciones r"
                    "   JOIN pack_inmobiliario_busquedas b ON b.tenant_id = r.tenant_id AND b.id = r.busqueda_id"
                    "   JOIN pack_inmobiliario_inmuebles i ON i.tenant_id = r.tenant_id AND i.id = r.inmueble_id"
                    "  WHERE r.tenant_id = :tenant_id AND b.customer_id = :customer_id AND r.feedback IS NOT NULL"
                    "  ORDER BY r.inmueble_id, r.feedback_at DESC) ultimo "
                    "WHERE feedback = 'no_me_interesa' AND motivo IS NOT NULL"
                ),
                {"tenant_id": _tenant(), "customer_id": customer_id},
            )
        ).all()
        pesos = pesos_desde_conteo(
            contar_rechazos([(f.motivo, tuple(f.caracteristicas or ()), f.parqueaderos) for f in filas], config), config
        )
        await session.execute(
            text(
                "UPDATE pack_inmobiliario_perfiles_busqueda SET implicitas = CAST(:pesos AS jsonb), updated_at = now() "
                "WHERE tenant_id = :tenant_id AND customer_id = :customer_id AND estado = 'activo' AND deleted_at IS NULL"
            ),
            {"tenant_id": _tenant(), "customer_id": customer_id, "pesos": json.dumps(pesos)},
        )
    return pesos


__all__ = [
    "CLAVE_RESUMEN_CLIENTE",
    "Perfil",
    "a_argumentos",
    "activo",
    "aprender",
    "candidato_de",
    "contar_rechazos",
    "guardar_desde_busqueda",
    "implicitas_de",
    "pesos_desde_conteo",
    "resumen",
]
