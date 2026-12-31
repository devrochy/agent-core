"""La tarea de avisos completa, con la plataforma real (ADR-0238): quién tiene el pack, si el negocio la dejó encendida,
el evento y el registro de la corrida. Las pruebas del pack usan una plataforma en memoria y no ven este enlace.
"""

from __future__ import annotations

import os
import uuid

import pytest
from sqlalchemy import text
from test_pack_personal_aviso import AHORA, _eventos, _fila
from test_pack_personal_recordatorios_aislamiento import _scope
from test_referencias_retiradas import _negocio as _negocio_publicado
from test_referencias_retiradas import _packs_registrados  # noqa: F401

from core.db.models import TenantCronConfig

pytestmark = [
    pytest.mark.aislamiento,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]


async def _corridas(tid: uuid.UUID) -> list[tuple[str, int]]:
    async with _scope(tid) as s:
        filas = await s.execute(
            text("select status, acciones from tenant_cron_runs where tenant_id = :t and cron_name = :c"),
            {"t": tid, "c": "pack_personal.avisos_de_recordatorios"},
        )
        return [(f.status, f.acciones) for f in filas]


async def test_la_tarea_avisa_donde_esta_encendida_y_respeta_a_quien_la_apago() -> None:
    from pack_personal import jobs

    encendido, _, _ = await _negocio_publicado(packs=["pack_personal"])
    apagado, _, _ = await _negocio_publicado(packs=["pack_personal"])
    sin_pack, _, _ = await _negocio_publicado()
    for tid in (encendido, apagado, sin_pack):
        await _fila(tid)
    async with _scope(apagado) as s:
        s.add(TenantCronConfig(tenant_id=apagado, cron_name=jobs.CRON_AVISOS, habilitada=False))

    # Otros archivos pueden haber dejado negocios con el pack en esta base: se mira cada negocio, no el total.
    assert await jobs._avisos_de_recordatorios(AHORA) >= 1

    assert len(await _eventos(encendido)) == 1
    assert await _corridas(encendido) == [("success", 1)]
    for tid in (apagado, sin_pack):
        assert await _eventos(tid) == []
        assert await _corridas(tid) == []
