"""Ruta del día: un solo módulo para el panel, la API del gestor y el agente (HU-COB-04, SPEC-56).

Antes la optimización vivía duplicada en `admin.py` y `admin_api.py` (vecino más cercano en línea
recta) y el gestor ordenaba un conjunto distinto de clientes. Aquí están la selección de clientes del
día, la segmentación en trayectos de hasta `MAX_PARADAS` paradas (K-means, portada de
`segmentacion-trayectos.ts` de la app original), el orden dentro de cada trayecto y las estimaciones.
Sin tráfico ni ventanas horarias. Todo es determinista: mismas paradas, mismo orden.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from itertools import pairwise
from math import asin, ceil, cos, radians, sin, sqrt
from typing import Any

from sqlalchemy import select

from pack_cobranza.models import (
    CarteraApertura,
    CarteraOptimizadaLog,
    Cliente,
    Cuota,
    Prestamo,
)

MAX_PARADAS = 9
VELOCIDAD_KMH = 20.0
MINUTOS_POR_PARADA = 5


@dataclass(frozen=True)
class Parada:
    id: str
    lat: float
    lng: float


@dataclass
class Trayecto:
    ids: list[str]
    km: float = 0.0
    minutos: int = 0


@dataclass
class PlanRuta:
    trayectos: list[Trayecto] = field(default_factory=list)
    km: float = 0.0
    minutos: int = 0

    @property
    def orden(self) -> list[str]:
        return [i for t in self.trayectos for i in t.ids]


def distancia_km(a: tuple[float, float], b: tuple[float, float]) -> float:
    dlat, dlng = radians(b[0] - a[0]), radians(b[1] - a[1])
    h = sin(dlat / 2) ** 2 + cos(radians(a[0])) * cos(radians(b[0])) * sin(dlng / 2) ** 2
    return 2 * 6371.0 * asin(sqrt(h))


def km_de_recorrido(puntos: list[tuple[float, float]]) -> float:
    """Kilómetros de un recorrido punto a punto (la trayectoria real del gestor)."""
    return sum(distancia_km(a, b) for a, b in pairwise(puntos))


def minutos_estimados(km: float, paradas: int) -> int:
    return int(km / VELOCIDAD_KMH * 60) + paradas * MINUTOS_POR_PARADA


def _pt(p: Parada) -> tuple[float, float]:
    return (p.lat, p.lng)


def _vecino_mas_cercano(paradas: list[Parada], inicio: tuple[float, float] | None) -> tuple[list[Parada], float]:
    """Orden greedy. Sin punto de inicio arranca por la parada de menor lat+lng (ancla determinista);
    los km no cuentan el tramo hasta la primera parada si no hay inicio."""
    if not paradas:
        return [], 0.0
    pendientes = sorted(paradas, key=lambda p: (p.lat + p.lng, p.id))
    km = 0.0
    if inicio is None:
        actual = pendientes.pop(0)
        orden = [actual]
        pos = _pt(actual)
    else:
        orden, pos = [], inicio
    while pendientes:
        sig = min(pendientes, key=lambda p: (distancia_km(pos, _pt(p)), p.id))
        km += distancia_km(pos, _pt(sig))
        orden.append(sig)
        pos = _pt(sig)
        pendientes.remove(sig)
    return orden, km


def _centroide(grupo: list[Parada]) -> tuple[float, float]:
    return (sum(p.lat for p in grupo) / len(grupo), sum(p.lng for p in grupo) / len(grupo))


def _k_means(paradas: list[Parada], k: int) -> list[list[Parada]]:
    """K-means con los primeros k puntos como centroides iniciales (determinista)."""
    centroides = [_pt(p) for p in paradas[: min(k, len(paradas))]]
    grupos: list[list[Parada]] = []
    for _ in range(100):
        grupos = [[] for _ in centroides]
        for p in paradas:
            idx = min(range(len(centroides)), key=lambda i: distancia_km(_pt(p), centroides[i]))
            grupos[idx].append(p)
        nuevos = [_centroide(g) for g in grupos if g]
        cambio = len(nuevos) != len(centroides) or any(
            abs(a[0] - b[0]) > 1e-9 or abs(a[1] - b[1]) > 1e-9 for a, b in zip(nuevos, centroides, strict=True)
        )
        centroides = nuevos
        if not cambio:
            break
    return [g for g in grupos if g]


def _subdividir(grupo: list[Parada], max_paradas: int) -> list[list[Parada]]:
    if len(grupo) <= max_paradas:
        return [grupo]
    subgrupos = _k_means(grupo, ceil(len(grupo) / max_paradas))
    if len(subgrupos) <= 1:  # puntos idénticos: k-means no los separa; se parte por orden
        return [grupo[i : i + max_paradas] for i in range(0, len(grupo), max_paradas)]
    return [s for sg in subgrupos for s in _subdividir(sg, max_paradas)]


def segmentar(paradas: list[Parada], max_paradas: int = MAX_PARADAS) -> list[list[Parada]]:
    """Grupos de hasta `max_paradas` paradas agrupadas por cercanía."""
    if not paradas or max_paradas <= 0:
        return []
    paradas = sorted(paradas, key=lambda p: p.id)
    if len(paradas) <= max_paradas:
        return [paradas]
    grupos = _k_means(paradas, ceil(len(paradas) / max_paradas))
    return [s for g in grupos for s in _subdividir(g, max_paradas)]


def planificar(paradas: list[Parada], inicio: tuple[float, float] | None = None, max_paradas: int = MAX_PARADAS) -> PlanRuta:
    """Plan del día: trayectos por cercanía, el más cercano al inicio primero, cada uno en vecino más cercano."""
    grupos = segmentar(paradas, max_paradas)
    if not grupos:
        return PlanRuta()
    pendientes = list(grupos)
    pos = inicio
    plan = PlanRuta()
    while pendientes:
        if pos is None:
            grupo = min(pendientes, key=lambda g: (_centroide(g)[0] + _centroide(g)[1], min(p.id for p in g)))
        else:
            grupo = min(pendientes, key=lambda g: (distancia_km(pos, _centroide(g)), min(p.id for p in g)))
        pendientes.remove(grupo)
        orden, km = _vecino_mas_cercano(grupo, pos)
        plan.trayectos.append(Trayecto([p.id for p in orden], round(km, 2), minutos_estimados(km, len(orden))))
        plan.km += km
        pos = _pt(orden[-1])
    plan.km = round(plan.km, 2)
    plan.minutos = minutos_estimados(plan.km, len(plan.orden))
    return plan


# ------------------------------------------------------------------ datos de la cartera
async def clientes_para_ruta(session: Any, tid: uuid.UUID, cartera_id: uuid.UUID) -> list[dict[str, Any]]:
    """Clientes con préstamo vigente y cuotas pendientes, de mayor a menor mora. Es el conjunto
    único que ordenan el panel y la API del gestor."""
    hoy = date.today()
    clientes = (
        await session.execute(
            select(Cliente).where(Cliente.tenant_id == tid, Cliente.cartera_id == cartera_id, Cliente.deleted_at.is_(None)).order_by(Cliente.id)
        )
    ).scalars().all()
    out: list[dict[str, Any]] = []
    for c in clientes:
        prestamos = (
            await session.execute(
                select(Prestamo.id).where(Prestamo.tenant_id == tid, Prestamo.cliente_id == c.id, Prestamo.estatus == "vigente", Prestamo.deleted_at.is_(None))
            )
        ).scalars().all()
        if not prestamos:
            continue
        cuotas = (
            await session.execute(
                select(Cuota).where(
                    Cuota.tenant_id == tid, Cuota.prestamo_id.in_(prestamos), Cuota.estatus.in_(("pendiente", "atrasada")), Cuota.deleted_at.is_(None)
                )
            )
        ).scalars().all()
        saldo = sum((q.valor_esperado for q in cuotas), Decimal(0))
        mora = max(((hoy - q.fecha_vencimiento).days for q in cuotas if q.fecha_vencimiento < hoy), default=0)
        out.append(
            {
                "id": str(c.id),
                "cliente": f"{c.nombre} {c.apellido or ''}".strip(),
                "telefono": c.telefono_whatsapp or "",
                "lat": c.lat,
                "lng": c.lng,
                "saldo": float(saldo),
                "mora": mora,
                "riesgo": c.color_riesgo,
            }
        )
    out.sort(key=lambda r: r["mora"], reverse=True)
    return out


def paradas_de(clientes: list[dict[str, Any]]) -> list[Parada]:
    return [Parada(str(c["id"]), float(c["lat"]), float(c["lng"])) for c in clientes if c.get("lat") is not None and c.get("lng") is not None]


def sin_ubicar_de(clientes: list[dict[str, Any]]) -> list[str]:
    return [str(c["id"]) for c in clientes if c.get("lat") is None or c.get("lng") is None]


async def inicio_de_cartera(session: Any, tid: uuid.UUID, cartera_id: uuid.UUID) -> tuple[float, float] | None:
    """Donde el gestor abrió la jornada, si lo registró."""
    ap = (
        await session.execute(
            select(CarteraApertura).where(CarteraApertura.tenant_id == tid, CarteraApertura.cartera_id == cartera_id).order_by(CarteraApertura.created_at.desc()).limit(1)
        )
    ).scalar_one_or_none()
    if ap is None or ap.lat is None or ap.lng is None:
        return None
    return (float(ap.lat), float(ap.lng))


async def planificar_cartera(session: Any, tid: uuid.UUID, cartera_id: uuid.UUID) -> tuple[PlanRuta, list[dict[str, Any]], list[str]]:
    """Plan de la cartera con la misma regla para todos: (plan, clientes del día, sin ubicar)."""
    clientes = await clientes_para_ruta(session, tid, cartera_id)
    plan = planificar(paradas_de(clientes), await inicio_de_cartera(session, tid, cartera_id))
    return plan, clientes, sin_ubicar_de(clientes)


def guardar_plan(session: Any, tid: uuid.UUID, cartera_id: uuid.UUID, plan: PlanRuta) -> CarteraOptimizadaLog:
    """`orden_clientes` queda plano (lo leen la APK y el panel); `trayectos` guarda los cortes."""
    log = CarteraOptimizadaLog(
        tenant_id=tid,
        cartera_id=cartera_id,
        fecha=date.today(),
        orden_clientes=plan.orden,
        trayectos=[t.ids for t in plan.trayectos],
        distancia_estimada_km=Decimal(str(plan.km)),
        tiempo_estimado_min=plan.minutos,
        tipo="planificada",
    )
    session.add(log)
    return log


def trayectos_de(log: CarteraOptimizadaLog) -> list[list[str]]:
    """Trayectos de un plan guardado; los anteriores a la segmentación son un solo trayecto."""
    if log.trayectos:
        return [[str(i) for i in t] for t in log.trayectos]
    ids = [str(i) for i in (log.orden_clientes or []) if isinstance(i, str)]
    return [ids] if ids else []
