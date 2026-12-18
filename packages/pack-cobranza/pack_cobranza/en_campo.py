"""Gestores en campo: última posición de hoy y su estado (HU-COB-11, SPEC-57).

La APK manda la posición cada 30 s mientras el gestor tiene la trayectoria activa y la app en
primer plano (`POST /gestor/carteras/{id}/posicion` → `PosicionGestor`). El servidor no guarda un
inicio ni un cierre de jornada explícitos, así que el estado se deduce:

- `en_linea`: reportó hace menos de `UMBRAL_SIN_SENAL`.
- `sin_senal`: reportó hoy, pero hace más del umbral, y no ha cerrado la jornada.
- `sin_jornada`: no reportó hoy, o ya mandó su trayectoria del día (`CarteraOptimizadaLog`
  tipo `real`) después del último reporte: eso es lo que hace la APK al detener.

«Hoy» es el día del negocio en su zona horaria (ADR-0202), no el del servidor en UTC. El cierre
vale por cartera (el log `real` no lleva gestor). Las posiciones sin `gestor_id` (el dueño con la
APK o el panel clásico) no son de un gestor y quedan fuera.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

from sqlalchemy import delete, func, select

from core.shared.tiempo_negocio import a_utc

from .models import Cartera, CarteraOptimizadaLog, Gestor, PosicionGestor

Estado = Literal["en_linea", "sin_senal", "sin_jornada"]

UMBRAL_SIN_SENAL = timedelta(minutes=5)
MAX_PUNTOS_RECORRIDO = 300
# Retención de las posiciones en vivo (decisión del dueño 2026-12-18, ADR-0232): borrado físico a los 30 días.
RETENCION_POSICIONES = timedelta(days=30)
LOTE_PURGA = 5_000


@dataclass(frozen=True)
class GestorEnCampo:
    gestor_id: uuid.UUID
    nombre: str
    cartera_id: uuid.UUID | None
    cartera_nombre: str | None
    lat: float | None
    lng: float | None
    reportado_en: datetime | None
    estado: Estado


# ------------------------------------------------------------------ reglas puras
def inicio_del_dia_utc(hoy: date, zona: ZoneInfo) -> datetime:
    """Medianoche del día del negocio, en UTC: desde ahí cuentan las posiciones de «hoy»."""
    return a_utc(datetime.combine(hoy, time.min), zona)


def estado_de(reportado_en: datetime | None, ahora: datetime, cerrado_en: datetime | None) -> Estado:
    """Estado del gestor según su último reporte de hoy y el cierre de jornada, si lo hubo."""
    if reportado_en is None:
        return "sin_jornada"
    if cerrado_en is not None and cerrado_en >= reportado_en:
        return "sin_jornada"
    return "en_linea" if ahora - reportado_en < UMBRAL_SIN_SENAL else "sin_senal"


def reducir(puntos: list[tuple[float, float]], maximo: int = MAX_PUNTOS_RECORRIDO) -> list[tuple[float, float]]:
    """Muestra uniforme de a lo sumo `maximo` puntos que conserva el primero y el último."""
    if len(puntos) <= maximo:
        return puntos
    paso = -(-len(puntos) // maximo)  # techo: así no se pasa del máximo
    visibles = puntos[::paso]
    if visibles[-1] != puntos[-1]:
        visibles[-1] = puntos[-1]
    return visibles


def nombre_completo(g: Gestor) -> str:
    return f"{g.nombre} {g.apellido or ''}".strip()


# ------------------------------------------------------------------ consultas
async def ultimas_posiciones(session: Any, tid: uuid.UUID, desde: datetime) -> dict[uuid.UUID, PosicionGestor]:
    """Última posición desde `desde` por gestor, en una sola consulta (`DISTINCT ON`)."""
    filas = (
        (
            await session.execute(
                select(PosicionGestor)
                .where(
                    PosicionGestor.tenant_id == tid,
                    PosicionGestor.registrada_en >= desde,
                    PosicionGestor.gestor_id.is_not(None),
                )
                .order_by(PosicionGestor.gestor_id, PosicionGestor.registrada_en.desc())
                .distinct(PosicionGestor.gestor_id)
            )
        )
        .scalars()
        .all()
    )
    return {p.gestor_id: p for p in filas}


async def cierres_de_hoy(session: Any, tid: uuid.UUID, cartera_ids: set[uuid.UUID], desde: datetime) -> dict[uuid.UUID, datetime]:
    """Por cartera, el último envío de la trayectoria del día (lo que la APK manda al detener)."""
    if not cartera_ids:
        return {}
    filas = (
        await session.execute(
            select(CarteraOptimizadaLog.cartera_id, func.max(CarteraOptimizadaLog.created_at))
            .where(
                CarteraOptimizadaLog.tenant_id == tid,
                CarteraOptimizadaLog.cartera_id.in_(cartera_ids),
                CarteraOptimizadaLog.tipo == "real",
                CarteraOptimizadaLog.created_at >= desde,
            )
            .group_by(CarteraOptimizadaLog.cartera_id)
        )
    ).all()
    return {cid: creado for cid, creado in filas}


async def gestores_en_campo(session: Any, tid: uuid.UUID, ahora: datetime, hoy: date, zona: ZoneInfo) -> list[GestorEnCampo]:
    """Todos los gestores activos del negocio con su última posición de hoy y su estado.

    Cuatro consultas fijas (gestores, posiciones, carteras, cierres), sin importar cuántos gestores haya.
    """
    gestores = (
        (
            await session.execute(
                select(Gestor)
                .where(Gestor.tenant_id == tid, Gestor.deleted_at.is_(None), Gestor.estatus == "activo")
                .order_by(Gestor.nombre, Gestor.id)
            )
        )
        .scalars()
        .all()
    )
    if not gestores:
        return []
    desde = inicio_del_dia_utc(hoy, zona)
    posiciones = await ultimas_posiciones(session, tid, desde)
    cartera_ids = {p.cartera_id for p in posiciones.values()}
    nombres: dict[uuid.UUID, str] = {}
    if cartera_ids:
        filas = await session.execute(
            select(Cartera.id, Cartera.nombre).where(Cartera.tenant_id == tid, Cartera.id.in_(cartera_ids))
        )
        nombres = {cid: nombre for cid, nombre in filas.all()}
    cierres = await cierres_de_hoy(session, tid, cartera_ids, desde)
    out: list[GestorEnCampo] = []
    for g in gestores:
        p = posiciones.get(g.id)
        if p is None:
            out.append(GestorEnCampo(g.id, nombre_completo(g), None, None, None, None, None, "sin_jornada"))
            continue
        out.append(
            GestorEnCampo(
                gestor_id=g.id,
                nombre=nombre_completo(g),
                cartera_id=p.cartera_id,
                cartera_nombre=nombres.get(p.cartera_id),
                lat=p.lat,
                lng=p.lng,
                reportado_en=p.registrada_en,
                estado=estado_de(p.registrada_en, ahora, cierres.get(p.cartera_id)),
            )
        )
    return out


async def posiciones_de_hoy(
    session: Any, tid: uuid.UUID, cartera_id: uuid.UUID, desde: datetime
) -> list[tuple[datetime, float, float]]:
    """Posiciones de gestor de hoy en la cartera, en orden: el recorrido con la jornada abierta."""
    filas = (
        await session.execute(
            select(PosicionGestor.registrada_en, PosicionGestor.lat, PosicionGestor.lng)
            .where(
                PosicionGestor.tenant_id == tid,
                PosicionGestor.cartera_id == cartera_id,
                PosicionGestor.registrada_en >= desde,
                PosicionGestor.gestor_id.is_not(None),
            )
            .order_by(PosicionGestor.registrada_en)
        )
    ).all()
    return [(en, float(lat), float(lng)) for en, lat, lng in filas]


async def purgar_posiciones_viejas(session: Any, tid: uuid.UUID, ahora: datetime, lote: int = LOTE_PURGA) -> int:
    """Borra (físico, ADR-0232) un lote de posiciones del negocio más viejas que la retención.

    Devuelve cuántas borró; quien llama repite mientras salga un lote lleno. Lotes cortos para no
    retener bloqueos mientras la APK sigue escribiendo.
    """
    limite = ahora - RETENCION_POSICIONES
    viejas = (
        select(PosicionGestor.id)
        .where(PosicionGestor.tenant_id == tid, PosicionGestor.registrada_en < limite)
        .limit(lote)
        .scalar_subquery()
    )
    resultado = await session.execute(
        delete(PosicionGestor).where(PosicionGestor.tenant_id == tid, PosicionGestor.id.in_(viejas))
    )
    return int(resultado.rowcount or 0)
