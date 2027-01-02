"""Lo que se preguntó y cuánto va gastado, para el equipo de SolversHub (HU-AYU-07, ADR-0240 §8 y §10).

Entre negocios: las funciones `SECURITY DEFINER` de la 0175 solo dan ids y conteos, y el texto se lee bajo el
`tenant_scope` de cada negocio. Quien llama ya comprobó que es el master. No se devuelve quién preguntó: para mejorar la
guía basta el negocio, el nivel y la pantalla.
"""

from __future__ import annotations

import re
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime

from sqlalchemy import select, text

from core.ayuda import contenido as publicado
from core.ayuda.consultas import SIN_TERMINAR
from core.ayuda.gasto import costo_usd
from core.config import get_settings
from core.db.models import AyudaConsulta, Tenant
from core.db.session import get_session
from core.shared.tenant import tenant_scope

Cursor = tuple[datetime, uuid.UUID]


@dataclass(frozen=True)
class FuenteCitada:
    slug: str
    ancla: str
    titulo: str | None  # `None`: esa sección ya no está en la guía vigente


@dataclass(frozen=True)
class ConsultaRecibida:
    id: uuid.UUID
    tenant_id: uuid.UUID
    tenant_name: str
    created_at: datetime
    pregunta: str | None = field(repr=False)  # texto de clientes: nunca a un log ni a Sentry
    respuesta: str | None = field(repr=False)
    resultado: str
    nivel: str
    superficie: str
    ruta: str | None
    util: bool | None
    motivo_no_util: str | None
    fuentes: list[FuenteCitada]
    contenido_version: int | None


@dataclass(frozen=True)
class Resumen:
    mes: date
    preguntas: int
    respondidas: int
    sin_respuesta: int
    no_sirvieron: int
    fallidas: int
    porcentaje_respondidas: float | None
    gasto_usd: float
    tope_usd: float
    usd_por_mil: float | None


async def listar(
    *, resultado: str | None, util: bool | None, antes: Cursor | None, limite: int
) -> tuple[list[ConsultaRecibida], Cursor | None]:
    """De la más nueva a la más vieja, y desde dónde sigue (`None` si no hay más)."""
    ts, cid = antes or (None, None)
    async with tenant_scope(None), get_session() as session:
        ids = (
            await session.execute(
                text("SELECT id, tenant_id, created_at FROM ayuda_bandeja(:r, :u, :ts, :cid, :lim)"),
                {"r": resultado, "u": util, "ts": ts, "cid": cid, "lim": limite + 1},
            )
        ).all()
        hay_mas, ids = len(ids) > limite, ids[:limite]
        negocios = {f.tenant_id for f in ids}
        filas = await session.execute(select(Tenant.id, Tenant.name).where(Tenant.id.in_(negocios)))
        nombres = {f.id: f.name for f in filas}
    por_negocio: dict[uuid.UUID, list[uuid.UUID]] = defaultdict(list)
    for f in ids:
        por_negocio[f.tenant_id].append(f.id)
    completas: dict[uuid.UUID, AyudaConsulta] = {}
    for tenant_id, suyas in por_negocio.items():
        async with tenant_scope(tenant_id), get_session() as session:
            consultas = await session.scalars(
                select(AyudaConsulta).where(AyudaConsulta.tenant_id == tenant_id, AyudaConsulta.id.in_(suyas))
            )
            completas.update({c.id: c for c in consultas})
    actual = await publicado.vigente()
    titulos = {i: s.titulo for i, s in actual.por_id.items()} if actual else {}
    items = [_armar(completas[f.id], nombres.get(f.tenant_id, ""), titulos) for f in ids if f.id in completas]
    return items, (ids[-1].created_at, ids[-1].id) if hay_mas else None


_PARTE = re.compile(r"~\d+$")


def _armar(c: AyudaConsulta, negocio: str, titulos: dict[str, str]) -> ConsultaRecibida:
    fuentes: dict[tuple[str, str], FuenteCitada] = {}
    for seccion in c.secciones:
        # El id es `slug#ancla`, con `~2` en la segunda parte de una sección larga.
        slug, _, ancla = _PARTE.sub("", seccion).partition("#")
        fuentes.setdefault((slug, ancla), FuenteCitada(slug, ancla, titulos.get(seccion)))
    return ConsultaRecibida(
        id=c.id,
        tenant_id=c.tenant_id,
        tenant_name=negocio,
        created_at=c.created_at,
        pregunta=c.pregunta,
        respuesta=c.respuesta,
        resultado=c.resultado,
        nivel=c.nivel,
        superficie=c.superficie,
        ruta=c.ruta,
        util=c.util,
        motivo_no_util=c.motivo_no_util,
        fuentes=list(fuentes.values()),
        contenido_version=c.contenido_version,
    )


async def resumen(mes: date | None = None) -> Resumen:
    """Cifras de un mes (UTC, como el tope); por defecto, el que va corriendo. Los fallos cuestan pero no son preguntas."""
    desde = datetime.combine((mes or datetime.now(UTC).date()).replace(day=1), datetime.min.time(), tzinfo=UTC)
    hasta = desde.replace(year=desde.year + desde.month // 12, month=desde.month % 12 + 1)
    async with tenant_scope(None), get_session() as session:
        filas = (
            await session.execute(
                text(
                    "SELECT resultado, util, preguntas, tokens_entrada, tokens_cache, tokens_salida "
                    "FROM ayuda_resumen(:desde, :hasta)"
                ),
                {"desde": desde, "hasta": hasta},
            )
        ).all()
    contestadas = [f for f in filas if f.resultado not in SIN_TERMINAR]
    preguntas = sum(f.preguntas for f in contestadas)
    respondidas = sum(f.preguntas for f in contestadas if f.resultado == "respondida")
    gasto = costo_usd(
        sum(f.tokens_entrada for f in filas), sum(f.tokens_cache for f in filas), sum(f.tokens_salida for f in filas)
    )
    return Resumen(
        mes=desde.date(),
        preguntas=preguntas,
        respondidas=respondidas,
        sin_respuesta=sum(f.preguntas for f in contestadas if f.resultado == "sin_respuesta"),
        no_sirvieron=sum(f.preguntas for f in contestadas if f.util is False),
        fallidas=sum(f.preguntas for f in filas if f.resultado == "error"),
        porcentaje_respondidas=round(respondidas / preguntas * 100, 1) if preguntas else None,
        gasto_usd=round(gasto, 6),
        tope_usd=get_settings().ayuda_tope_usd_mensual,
        usd_por_mil=round(gasto / preguntas * 1000, 4) if preguntas else None,
    )
