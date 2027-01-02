"""`ck_credit_grants_vence_en` exige `vence_en` en el abono `acumulado` (ADR-0209 §1, migración 0177).

- el acumulado sin `vence_en` se rechaza (antes `NULL > ciclo` daba NULL y el CHECK lo dejaba pasar);
- el resto de la regla no cambia: acumulado con `vence_en > ciclo`, recarga y bonificación sin él;
- la migración 0177 baja y sube, y no sube si ya hay acumulados sin `vence_en`.

Sin LLM ni red: las filas del ledger se insertan directo.
"""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

pytestmark = [
    pytest.mark.aislamiento,  # abonos por negocio (ADR-0209)
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

D = Decimal
RAIZ = Path(__file__).resolve().parents[2]
INICIO = datetime(2026, 9, 10, 12, 0, tzinfo=UTC)
OCT = datetime(2026, 10, 10, 12, 0, tzinfo=UTC)
DIC = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)


@asynccontextmanager
async def _scope(tid: uuid.UUID) -> AsyncIterator[Any]:
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        async with get_session() as session:
            yield session


@asynccontextmanager
async def _owner() -> AsyncIterator[Any]:
    """Conexión del rol dueño (migraciones)."""
    from sqlalchemy.ext.asyncio import create_async_engine

    from core.config import get_settings

    settings = get_settings()
    engine = create_async_engine(settings.migrations_database_url or settings.database_url)
    try:
        async with engine.begin() as conn:
            yield conn
    finally:
        await engine.dispose()


async def _negocio() -> uuid.UUID:
    from _habilidades import onboard_tenant

    slug = f"av-{uuid.uuid4().hex[:8]}"
    tid, _ = await onboard_tenant(name=f"Vence {slug}", slug=slug, sembrar_ejemplos=False, plan="free")
    return tid


async def _abono(tid: uuid.UUID, tipo: str, *, origen: str | None = None, vence_en: datetime | None = None) -> str:
    from core.db.models import CreditGrant

    origen = origen or str(uuid.uuid4())
    async with _scope(tid) as s:
        s.add(CreditGrant(tenant_id=tid, ciclo=OCT, tipo=tipo, creditos=D("10"), origen=origen, vence_en=vence_en))
    return origen


async def _tipos(tid: uuid.UUID) -> list[str]:
    async with _scope(tid) as s:
        filas = (
            await s.execute(text("select tipo from credit_grants where tenant_id = :t order by tipo"), {"t": tid})
        ).all()
    return [f[0] for f in filas]


# ------------------------------------------------------------------ CHECK de 0177
async def test_el_acumulado_sin_vencimiento_se_rechaza() -> None:
    tid = await _negocio()
    with pytest.raises(DBAPIError, match="ck_credit_grants_vence_en"):
        await _abono(tid, "acumulado")
    assert await _tipos(tid) == []


async def test_el_resto_de_la_regla_no_cambia() -> None:
    tid = await _negocio()
    await _abono(tid, "acumulado", vence_en=DIC)
    await _abono(tid, "recarga")
    await _abono(tid, "bonificacion", origen="feedback:vence")
    with pytest.raises(DBAPIError, match="ck_credit_grants_vence_en"):
        await _abono(tid, "acumulado", vence_en=OCT)  # vence_en > ciclo, estricto
    with pytest.raises(DBAPIError, match="ck_credit_grants_vence_en"):
        await _abono(tid, "recarga", vence_en=DIC)
    assert await _tipos(tid) == ["acumulado", "bonificacion", "recarga"]


# ------------------------------------------------------------------ migración 0177 abajo y arriba
def _alembic(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args], cwd=RAIZ, capture_output=True, text=True, timeout=300, check=False
    )


async def _definicion() -> str:
    async with _owner() as conn:
        return (
            await conn.execute(
                text(
                    "select pg_get_constraintdef(oid) from pg_constraint "
                    "where conrelid = 'credit_grants'::regclass and conname = 'ck_credit_grants_vence_en'"
                )
            )
        ).scalar_one()


async def _borrar_acumulados_sin_vencimiento() -> None:
    """Como dueño y con el trigger de solo inserción apagado un instante."""
    async with _owner() as conn:
        await conn.execute(text("ALTER TABLE credit_grants DISABLE TRIGGER credit_grants_inmutable"))
        await conn.execute(text("DELETE FROM credit_grants WHERE tipo = 'acumulado' AND vence_en IS NULL"))
        await conn.execute(text("ALTER TABLE credit_grants ENABLE TRIGGER credit_grants_inmutable"))


async def test_la_migracion_0177_baja_y_sube() -> None:
    antes = await _definicion()
    assert "IS NOT NULL" in antes, antes
    try:
        bajada = _alembic("downgrade", "0176")
        assert bajada.returncode == 0, bajada.stderr[-2000:]
        assert "IS NOT NULL" not in await _definicion()
        # Con el CHECK de la 0161 el hueco existe: el acumulado sin vence_en entra.
        tid = await _negocio()
        await _abono(tid, "acumulado")
        # Y entonces la 0177 no sube: falla con un mensaje claro y no cambia nada.
        subida = _alembic("upgrade", "0177")
        assert subida.returncode != 0
        assert "acumulado sin vence_en" in subida.stderr
        assert "IS NOT NULL" not in await _definicion()
    finally:
        # Sin esto la subida a head fallaría también aquí y dejaría la base en 0176 para el resto de la suite.
        await _borrar_acumulados_sin_vencimiento()
        subida = _alembic("upgrade", "head")
        assert subida.returncode == 0, subida.stderr[-2000:]
    assert await _definicion() == antes
