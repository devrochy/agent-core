"""KPIs de la vertical para el gerente (HU-INMO-26, REQ-INMO-12).

Solo lectura. Cada cifra sale de tablas del pack (el recaudo, del espejo de cargos de `contratos`): nunca se lee una tabla de
otro pack. Todas las consultas filtran por `tenant_id` además de la RLS. El mes se corta en la zona horaria del negocio
(`app_settings.timezone`, la misma de la agenda). Las definiciones son las de `DEFINICIONES` y las consultas son las de este módulo
(cada una lleva su SQL a la vista); el test de integración compara cada cifra con una cuenta hecha a mano sobre filas sembradas.

Las proporciones valen `None` (no cero) cuando no hay base: el panel muestra «—», no un 0 % engañoso.
"""

from __future__ import annotations

import re
import statistics
import uuid
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select, text

from core.db.models import AppSettings
from core.db.session import get_session
from core.shared.tenant import get_current_tenant_id
from pack_inmobiliario.models import ETAPAS_OPORTUNIDAD

_MES = re.compile(r"^(\d{4})-(0[1-9]|1[0-2])$")
VENTANA_VISITA_DIAS = 30
# Embudo lineal: lo que se mide entre etapas. `cerrado_perdido` es una salida, no un peldaño.
ETAPAS_EMBUDO = tuple(e for e in ETAPAS_OPORTUNIDAD if e != "cerrado_perdido")

DEFINICIONES: dict[str, str] = {
    "consulta_visita": (
        "Perfiles de búsqueda creados en el mes cuyo cliente agendó al menos una visita dentro de los 30 días siguientes a "
        "crearse el perfil, sobre los perfiles creados en el mes."
    ),
    "busquedas_sin_resultado": (
        "Búsquedas del mes que terminaron con 0 inmuebles (después de relajar filtros) sobre las búsquedas del mes. En el "
        "detalle, cuántas se rescataron al relajar."
    ),
    "precision": (
        "Recomendaciones mostradas en el mes donde el cliente respondió «me interesa» o pidió visita, sobre las mostradas. "
        "En el detalle, las visitas del mes calificadas con 4 o 5 sobre las calificadas."
    ),
    "asistencia": (
        "Visitas del mes (por fecha de la visita, ya ocurrida y no canceladas) que se realizaron, sobre las agendadas. En el "
        "detalle, el porcentaje de no-show."
    ),
    "embudo": (
        "Oportunidades creadas en el mes que llegaron a cada etapa, la conversión respecto a la etapa anterior y la mediana "
        "de días que tardaron en llegar desde la etapa anterior."
    ),
    "recaudo_a_tiempo": (
        "Cargos del canon con vencimiento en el mes, ya exigibles (vencimiento hasta hoy), que se pagaron a más tardar el día "
        "del vencimiento, sobre esos cargos."
    ),
    "mora": (
        "Contratos vigentes con el cobro en mora hoy: cuántos, desde hace cuántos días (promedio y máximo) y el monto de sus "
        "cargos vencidos. Es una foto de hoy, no del mes."
    ),
    "captaciones": (
        "Captaciones aprobadas en el mes. En el detalle, las recibidas (enviadas a validar) y las rechazadas en el mes, y la "
        "mediana de horas desde que se crearon hasta que se revisaron."
    ),
}


class KpiError(Exception):
    def __init__(self, codigo: str, mensaje: str) -> None:
        super().__init__(mensaje)
        self.codigo = codigo


@dataclass(frozen=True)
class Kpi:
    id: str
    nombre: str
    valor: float | None
    unidad: str  # pct | count | money
    definicion: str
    detalle: dict[str, float | int | None] = field(default_factory=dict)


@dataclass(frozen=True)
class PasoEmbudo:
    etapa: str
    entraron: int
    conversion_pct: float | None  # respecto a la etapa anterior; None en la primera
    mediana_dias: float | None  # desde la etapa anterior; None en la primera


@dataclass(frozen=True)
class TableroKpis:
    mes: str
    desde: datetime
    hasta: datetime
    zona: str
    kpis: list[Kpi]
    embudo: list[PasoEmbudo]


def pct(parte: float, total: float) -> float | None:
    """Porcentaje con un decimal; `None` si no hay base."""
    return round(parte / total * 100, 1) if total else None


def rango_del_mes(mes: str, zona: ZoneInfo) -> tuple[datetime, datetime]:
    """`[desde, hasta)` del mes `AAAA-MM` a medianoche de la zona del negocio, en UTC."""
    m = _MES.match(mes)
    if m is None:
        raise KpiError("mes_invalido", "El mes debe tener la forma AAAA-MM.")
    anio, num = int(m.group(1)), int(m.group(2))
    desde = datetime(anio, num, 1, tzinfo=zona)
    hasta = datetime(anio + (num == 12), num % 12 + 1, 1, tzinfo=zona)
    return desde.astimezone(UTC), hasta.astimezone(UTC)


def mes_actual(zona: ZoneInfo) -> str:
    ahora = datetime.now(zona)
    return f"{ahora.year:04d}-{ahora.month:02d}"


def embudo_desde_llegadas(llegadas: dict[uuid.UUID, dict[str, datetime]]) -> list[PasoEmbudo]:
    """Embudo a partir de la PRIMERA llegada de cada oportunidad a cada etapa (`{oportunidad: {etapa: instante}}`).

    Una etapa cuenta a quien llegó a ella; si saltó una intermedia, esa no le cuenta. La mediana de días de una etapa se
    calcula sobre las oportunidades que tienen la llegada a esa etapa y a la anterior (sin tiempos negativos)."""
    pasos: list[PasoEmbudo] = []
    anterior: str | None = None
    for etapa in ETAPAS_EMBUDO:
        entraron = sum(1 for v in llegadas.values() if etapa in v)
        conversion: float | None = None
        mediana: float | None = None
        if anterior is not None:
            entraron_antes = sum(1 for v in llegadas.values() if anterior in v)
            conversion = pct(entraron, entraron_antes)
            dias = [
                (v[etapa] - v[anterior]).total_seconds() / 86400
                for v in llegadas.values()
                if etapa in v and anterior in v and v[etapa] >= v[anterior]
            ]
            mediana = round(statistics.median(dias), 1) if dias else None
        pasos.append(PasoEmbudo(etapa, entraron, conversion, mediana))
        anterior = etapa
    return pasos


def _tenant() -> uuid.UUID:
    tenant_id = get_current_tenant_id()
    if tenant_id is None:
        raise RuntimeError("tenant_id requerido: usar dentro de tenant_scope()")
    return tenant_id


async def _zona(session: Any, tenant_id: uuid.UUID) -> ZoneInfo:
    tz = (await session.execute(select(AppSettings.timezone).where(AppSettings.tenant_id == tenant_id))).scalar_one_or_none()
    try:
        return ZoneInfo(tz or "America/Bogota")
    except Exception:  # una zona inválida no puede tumbar el tablero
        return ZoneInfo("America/Bogota")


async def _fila(session: Any, sql: str, **params: Any) -> Any:
    return (await session.execute(text(sql), params)).one()


async def _consulta_visita(session: Any, p: dict[str, Any]) -> Kpi:
    f = await _fila(
        session,
        f"""
        SELECT count(*) AS perfiles,
               count(*) FILTER (WHERE EXISTS (
                   SELECT 1 FROM pack_inmobiliario_visitas v
                   WHERE v.tenant_id = p.tenant_id AND v.customer_id = p.customer_id AND v.deleted_at IS NULL
                     AND v.created_at >= p.created_at
                     AND v.created_at < p.created_at + interval '{VENTANA_VISITA_DIAS} days')) AS con_visita,
               count(*) FILTER (WHERE p.created_at > CAST(:ahora AS timestamptz) - interval '{VENTANA_VISITA_DIAS} days') AS ventana_abierta
        FROM pack_inmobiliario_perfiles_busqueda p
        WHERE p.tenant_id = :t AND p.deleted_at IS NULL AND p.customer_id IS NOT NULL
          AND p.created_at >= :desde AND p.created_at < :hasta
        """,
        **p,
    )
    return Kpi(
        "consulta_visita",
        "Consulta → visita agendada",
        pct(f.con_visita, f.perfiles),
        "pct",
        DEFINICIONES["consulta_visita"],
        {"perfiles": f.perfiles, "con_visita": f.con_visita, "ventana_abierta": f.ventana_abierta},
    )


async def _busquedas_sin_resultado(session: Any, p: dict[str, Any]) -> Kpi:
    f = await _fila(
        session,
        """
        SELECT count(*) AS total,
               count(*) FILTER (WHERE total_resultados = 0) AS sin_resultado,
               count(*) FILTER (WHERE jsonb_array_length(relajaciones) > 0) AS relajadas,
               count(*) FILTER (WHERE jsonb_array_length(relajaciones) > 0 AND total_resultados > 0) AS rescatadas
        FROM pack_inmobiliario_busquedas
        WHERE tenant_id = :t AND created_at >= :desde AND created_at < :hasta
        """,
        **p,
    )
    return Kpi(
        "busquedas_sin_resultado",
        "Búsquedas sin resultado",
        pct(f.sin_resultado, f.total),
        "pct",
        DEFINICIONES["busquedas_sin_resultado"],
        {"busquedas": f.total, "sin_resultado": f.sin_resultado, "relajadas": f.relajadas, "rescatadas": f.rescatadas},
    )


async def _precision(session: Any, p: dict[str, Any]) -> Kpi:
    r = await _fila(
        session,
        """
        SELECT count(*) AS mostradas,
               count(*) FILTER (WHERE feedback IN ('me_interesa', 'visita')) AS positivas,
               count(*) FILTER (WHERE feedback IS NOT NULL) AS con_respuesta
        FROM pack_inmobiliario_recomendaciones
        WHERE tenant_id = :t AND created_at >= :desde AND created_at < :hasta
        """,
        **p,
    )
    v = await _fila(
        session,
        """
        SELECT count(*) AS calificadas, count(*) FILTER (WHERE calificacion >= 4) AS buenas
        FROM pack_inmobiliario_visitas
        WHERE tenant_id = :t AND deleted_at IS NULL AND calificacion IS NOT NULL
          AND inicio >= :desde AND inicio < :hasta
        """,
        **p,
    )
    return Kpi(
        "precision",
        "Precisión de las recomendaciones",
        pct(r.positivas, r.mostradas),
        "pct",
        DEFINICIONES["precision"],
        {
            "mostradas": r.mostradas,
            "positivas": r.positivas,
            "con_respuesta": r.con_respuesta,
            "visitas_calificadas": v.calificadas,
            "visitas_4_o_5": v.buenas,
            "visitas_4_o_5_pct": pct(v.buenas, v.calificadas),
        },
    )


async def _asistencia(session: Any, p: dict[str, Any]) -> Kpi:
    f = await _fila(
        session,
        """
        SELECT count(*) AS agendadas,
               count(*) FILTER (WHERE estado = 'realizada') AS realizadas,
               count(*) FILTER (WHERE estado = 'no_asistio') AS no_asistio
        FROM pack_inmobiliario_visitas
        WHERE tenant_id = :t AND deleted_at IS NULL AND estado <> 'cancelada'
          AND inicio >= :desde AND inicio < LEAST(:hasta, CAST(:ahora AS timestamptz))
        """,
        **p,
    )
    return Kpi(
        "asistencia",
        "Asistencia a visitas",
        pct(f.realizadas, f.agendadas),
        "pct",
        DEFINICIONES["asistencia"],
        {
            "agendadas": f.agendadas,
            "realizadas": f.realizadas,
            "no_asistio": f.no_asistio,
            "no_show_pct": pct(f.no_asistio, f.agendadas),
        },
    )


async def _embudo(session: Any, p: dict[str, Any]) -> list[PasoEmbudo]:
    filas = (
        await session.execute(
            text(
                """
                SELECT e.oportunidad_id, e.etapa_despues AS etapa, min(e.created_at) AS llego
                FROM pack_inmobiliario_oportunidad_eventos e
                JOIN pack_inmobiliario_oportunidades o ON o.tenant_id = e.tenant_id AND o.id = e.oportunidad_id
                WHERE e.tenant_id = :t AND o.deleted_at IS NULL AND e.etapa_despues IS NOT NULL
                  AND o.created_at >= :desde AND o.created_at < :hasta
                GROUP BY e.oportunidad_id, e.etapa_despues
                """
            ),
            {"t": p["t"], "desde": p["desde"], "hasta": p["hasta"]},
        )
    ).all()
    llegadas: dict[uuid.UUID, dict[str, datetime]] = {}
    for f in filas:
        llegadas.setdefault(f.oportunidad_id, {})[f.etapa] = f.llego
    return embudo_desde_llegadas(llegadas)


async def _recaudo(session: Any, p: dict[str, Any]) -> Kpi:
    f = await _fila(
        session,
        """
        SELECT count(*) AS cargos,
               count(*) FILTER (WHERE estado = 'pagado'
                                  AND (pagado_at AT TIME ZONE CAST(:zona AS text))::date <= vencimiento) AS a_tiempo,
               count(*) FILTER (WHERE estado = 'pagado'
                                  AND (pagado_at AT TIME ZONE CAST(:zona AS text))::date > vencimiento) AS tarde,
               count(*) FILTER (WHERE estado <> 'pagado') AS sin_pagar
        FROM pack_inmobiliario_contrato_cargos
        WHERE tenant_id = :t AND vencimiento >= :dia_desde AND vencimiento < :dia_hasta AND vencimiento <= :hoy
        """,
        **p,
    )
    return Kpi(
        "recaudo_a_tiempo",
        "Recaudo a tiempo",
        pct(f.a_tiempo, f.cargos),
        "pct",
        DEFINICIONES["recaudo_a_tiempo"],
        {"cargos": f.cargos, "a_tiempo": f.a_tiempo, "tarde": f.tarde, "sin_pagar": f.sin_pagar},
    )


async def _mora(session: Any, p: dict[str, Any]) -> Kpi:
    f = await _fila(
        session,
        """
        SELECT (SELECT count(*) FROM pack_inmobiliario_contratos
                WHERE tenant_id = :t AND deleted_at IS NULL AND estado = 'vigente') AS vigentes,
               count(*) AS en_mora,
               avg(EXTRACT(EPOCH FROM (CAST(:ahora AS timestamptz) - c.en_mora_desde)) / 86400) AS dias_prom,
               max(EXTRACT(EPOCH FROM (CAST(:ahora AS timestamptz) - c.en_mora_desde)) / 86400) AS dias_max,
               coalesce(sum((SELECT sum(g.monto) FROM pack_inmobiliario_contrato_cargos g
                             WHERE g.tenant_id = c.tenant_id AND g.contrato_id = c.id AND g.estado = 'vencido')), 0) AS monto
        FROM pack_inmobiliario_contratos c
        WHERE c.tenant_id = :t AND c.deleted_at IS NULL AND c.estado = 'vigente' AND c.en_mora_desde IS NOT NULL
        """,
        **p,
    )
    return Kpi(
        "mora",
        "Cartera en mora",
        float(f.monto),
        "money",
        DEFINICIONES["mora"],
        {
            "contratos_en_mora": f.en_mora,
            "contratos_vigentes": f.vigentes,
            "en_mora_pct": pct(f.en_mora, f.vigentes),
            "dias_promedio": round(float(f.dias_prom), 1) if f.dias_prom is not None else None,
            "dias_maximo": int(f.dias_max) if f.dias_max is not None else None,
        },
    )


async def _captaciones(session: Any, p: dict[str, Any]) -> Kpi:
    f = await _fila(
        session,
        """
        SELECT count(*) FILTER (WHERE estado <> 'borrador' AND created_at >= :desde AND created_at < :hasta) AS recibidas,
               count(*) FILTER (WHERE estado = 'aprobada' AND revisada_at >= :desde AND revisada_at < :hasta) AS aprobadas,
               count(*) FILTER (WHERE estado = 'rechazada' AND revisada_at >= :desde AND revisada_at < :hasta) AS rechazadas,
               percentile_cont(0.5) WITHIN GROUP (ORDER BY EXTRACT(EPOCH FROM (revisada_at - created_at)) / 3600)
                   FILTER (WHERE revisada_at >= :desde AND revisada_at < :hasta) AS mediana_horas
        FROM pack_inmobiliario_captaciones
        WHERE tenant_id = :t AND deleted_at IS NULL
        """,
        **p,
    )
    return Kpi(
        "captaciones",
        "Captaciones aprobadas",
        float(f.aprobadas),
        "count",
        DEFINICIONES["captaciones"],
        {
            "recibidas": f.recibidas,
            "aprobadas": f.aprobadas,
            "rechazadas": f.rechazadas,
            "mediana_horas_validacion": round(float(f.mediana_horas), 1) if f.mediana_horas is not None else None,
        },
    )


async def tablero(mes: str | None = None) -> TableroKpis:
    """Los KPIs del mes `AAAA-MM` (por defecto el actual en la zona del negocio) del negocio del contexto."""
    tenant_id = _tenant()
    async with get_session() as session:
        zona = await _zona(session, tenant_id)
        mes = mes or mes_actual(zona)
        desde, hasta = rango_del_mes(mes, zona)
        ahora = datetime.now(UTC)
        hoy: date = ahora.astimezone(zona).date()
        p: dict[str, Any] = {
            "t": tenant_id,
            "desde": desde,
            "hasta": hasta,
            "ahora": ahora,
            "zona": str(zona),
            "dia_desde": desde.astimezone(zona).date(),
            "dia_hasta": hasta.astimezone(zona).date(),
            "hoy": hoy,
        }
        # Cada consulta usa solo los parámetros que nombra; asyncpg rechaza los que sobran, así que se filtran por consulta.
        kpis = [
            await _consulta_visita(session, _usa(p, "t", "desde", "hasta", "ahora")),
            await _busquedas_sin_resultado(session, _usa(p, "t", "desde", "hasta")),
            await _precision(session, _usa(p, "t", "desde", "hasta")),
            await _asistencia(session, _usa(p, "t", "desde", "hasta", "ahora")),
            await _recaudo(session, _usa(p, "t", "zona", "dia_desde", "dia_hasta", "hoy")),
            await _mora(session, _usa(p, "t", "ahora")),
            await _captaciones(session, _usa(p, "t", "desde", "hasta")),
        ]
        embudo = await _embudo(session, p)
        return TableroKpis(mes, desde, hasta, str(zona), kpis, embudo)


def _usa(p: dict[str, Any], *claves: str) -> dict[str, Any]:
    return {k: p[k] for k in claves}


__all__ = ["DEFINICIONES", "KpiError", "TableroKpis", "tablero"]
