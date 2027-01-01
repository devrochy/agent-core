"""Cuánto lleva gastado la ayuda en el mes, entre todos los negocios (HU-AYU-04, ADR-0240 §8).

Se suma desde los tokens de `ayuda_consultas` y con su propia tarifa, no desde `usage_ledger`. Es un techo aproximado:
las preguntas que están en curso todavía no tienen sus tokens.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date

from sqlalchemy import text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from core.config import get_settings
from core.db.models import AyudaAviso


def costo_usd(entrada: int, cache: int, salida: int) -> float:
    """`cache` es la parte de `entrada` que el proveedor cobró como caché."""
    s = get_settings()
    return ((entrada - cache) * s.ayuda_usd_entrada + cache * s.ayuda_usd_cache + salida * s.ayuda_usd_salida) / 1e6


async def gastado_en_el_mes(session: AsyncSession) -> float:
    fila = (await session.execute(text("SELECT entrada, cache, salida FROM ayuda_tokens_del_mes()"))).one()
    return costo_usd(fila.entrada, fila.cache, fila.salida)


async def tope_alcanzado(session: AsyncSession) -> bool:
    return await gastado_en_el_mes(session) >= get_settings().ayuda_tope_usd_mensual


async def marcar_avisos(session: AsyncSession, mes: date, umbrales: Sequence[int]) -> set[int]:
    """Anota estos avisos del mes y devuelve los que no estaban: así cada uno se manda una sola vez."""
    nuevos = await session.execute(
        insert(AyudaAviso)
        .values([{"mes": mes, "umbral": u} for u in umbrales])
        .on_conflict_do_nothing()
        .returning(AyudaAviso.umbral)
    )
    return set(nuevos.scalars())
