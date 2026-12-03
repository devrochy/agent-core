"""Tipos de pago del negocio, esquema (migración 0168, ADR-0220) contra el stack real.

- `payment_types` y `agent_payment_selection`: RLS habilitada y FORZADA, aislamiento entre negocios.
- Un solo contra entrega vivo y un solo pago en línea predeterminado vivo por negocio.
- `is_default` solo existe en pago en línea; `kind` y `instructions` con CHECK.
- Sin DELETE para `app_runtime` (invariante 8): se borra con `deleted_at`.
- El backfill de contra entrega es idempotente y crea una fila por negocio.
"""

from __future__ import annotations

import importlib.util
import os
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

pytestmark = [
    pytest.mark.aislamiento,  # subconjunto de las PRs a develop (ADR-0120)
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

TABLAS = ("payment_types", "agent_payment_selection")
_MIGRACION = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "0168_payment_types.py"


@asynccontextmanager
async def _scope(tid: uuid.UUID | None) -> AsyncIterator[Any]:
    """Sesión del runtime (`app_runtime`, RLS) dentro del negocio `tid` (o sin negocio)."""
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        async with get_session() as session:
            yield session


async def _negocio() -> uuid.UUID:
    from core.db.session import get_session

    tid, slug = uuid.uuid4(), f"pt-{uuid.uuid4().hex[:8]}"
    async with get_session() as session:
        await session.execute(
            text("insert into tenants (id, name, slug) values (:id, :name, :slug)"),
            {"id": tid, "name": f"Tipos {slug}", "slug": slug},
        )
        await session.commit()
    return tid


async def _tipo(tid: uuid.UUID, kind: str, *, default: bool = False, nombre: str | None = None) -> uuid.UUID:
    tipo_id = uuid.uuid4()
    async with _scope(tid) as session:
        await session.execute(
            text(
                "insert into payment_types (id, tenant_id, kind, nombre, is_default) "
                "values (:id, :t, :k, :n, :d)"
            ),
            {"id": tipo_id, "t": tid, "k": kind, "n": nombre or f"{kind}-{tipo_id.hex[:6]}", "d": default},
        )
        await session.commit()
    return tipo_id


async def test_rls_habilitada_y_forzada() -> None:
    async with _scope(None) as session:
        filas = (
            await session.execute(
                text(
                    "select relname, relrowsecurity, relforcerowsecurity from pg_class "
                    "where relname = any(:t) and relkind = 'r'"
                ),
                {"t": list(TABLAS)},
            )
        ).all()
    assert {f[0] for f in filas} == set(TABLAS)
    assert all(f[1] and f[2] for f in filas)


async def test_otro_negocio_o_sin_negocio_ve_cero_filas() -> None:
    a, b = await _negocio(), await _negocio()
    await _tipo(a, "transferencia")
    async with _scope(a) as session:
        assert (await session.execute(text("select count(*) from payment_types"))).scalar_one() == 1
    for otro in (b, None):
        async with _scope(otro) as session:
            assert (await session.execute(text("select count(*) from payment_types"))).scalar_one() == 0


async def test_sin_negocio_no_inserta() -> None:
    async with _scope(None) as session:
        with pytest.raises(DBAPIError):
            await session.execute(
                text("insert into payment_types (tenant_id, kind, nombre) values (:t, 'transferencia', 'x')"),
                {"t": uuid.uuid4()},
            )


async def test_un_solo_contra_entrega_vivo_por_negocio() -> None:
    tid = await _negocio()
    await _tipo(tid, "contra_entrega")
    with pytest.raises(IntegrityError):
        await _tipo(tid, "contra_entrega")
    async with _scope(tid) as session:  # al borrarlo (deleted_at) vuelve a caber uno
        await session.execute(text("update payment_types set deleted_at = now() where kind = 'contra_entrega'"))
        await session.commit()
    await _tipo(tid, "contra_entrega")


async def test_un_solo_pago_en_linea_predeterminado_vivo_por_negocio() -> None:
    tid = await _negocio()
    await _tipo(tid, "pago_en_linea", default=True)
    await _tipo(tid, "pago_en_linea", default=False)  # otra cuenta no predeterminada cabe
    with pytest.raises(IntegrityError):
        await _tipo(tid, "pago_en_linea", default=True)


async def test_checks_de_kind_predeterminado_e_instrucciones() -> None:
    tid = await _negocio()
    with pytest.raises(IntegrityError):
        await _tipo(tid, "efectivo")  # kind inventado
    with pytest.raises(IntegrityError):
        await _tipo(tid, "transferencia", default=True)  # solo el pago en línea es predeterminado
    async with _scope(tid) as session:
        with pytest.raises(IntegrityError):
            await session.execute(
                text(
                    "insert into payment_types (tenant_id, kind, nombre, instructions) "
                    "values (:t, 'transferencia', 'x', :i)"
                ),
                {"t": tid, "i": "a" * 501},
            )


async def test_el_runtime_no_borra_fisicamente() -> None:
    tid = await _negocio()
    await _tipo(tid, "transferencia")
    async with _scope(tid) as session:
        with pytest.raises(DBAPIError, match="permission denied"):
            await session.execute(text("delete from payment_types"))


async def test_seleccion_una_fila_por_agente_con_baja_logica() -> None:
    from _tipos_de_pago import crear_agente

    tid = await _negocio()
    agente = await crear_agente(tid)
    async with _scope(tid) as session:
        await session.execute(
            text("insert into agent_payment_selection (tenant_id, agent_id, type_ids) values (:t, :a, '[]'::jsonb)"),
            {"t": tid, "a": agente},
        )
        await session.commit()
    async with _scope(tid) as session:
        with pytest.raises(IntegrityError):
            await session.execute(
                text("insert into agent_payment_selection (tenant_id, agent_id, type_ids) values (:t, :a, '[]'::jsonb)"),
                {"t": tid, "a": agente},
            )


def _backfill_sql() -> str:
    spec = importlib.util.spec_from_file_location("migracion_0168", _MIGRACION)
    assert spec and spec.loader
    modulo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(modulo)
    return modulo.BACKFILL_CONTRA_ENTREGA


async def test_backfill_de_contra_entrega_es_idempotente_y_una_por_negocio() -> None:
    tid = await _negocio()
    dueno = create_async_engine(os.environ["MIGRATIONS_DATABASE_URL"])  # BYPASSRLS: recorre todos los negocios
    try:
        for _ in range(2):
            async with dueno.begin() as conn:
                await conn.execute(text(_backfill_sql()))
    finally:
        await dueno.dispose()
    async with _scope(tid) as session:
        filas = (
            await session.execute(text("select kind, enabled, is_default from payment_types where deleted_at is null"))
        ).all()
    assert filas == [("contra_entrega", True, False)]
