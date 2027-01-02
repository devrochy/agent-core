"""Recordatorios del asistente personal (HU-PERS-06, ADR-0227 §4) contra el stack real.

- RLS habilitada y FORZADA; sin DELETE para el runtime; los índices empiezan por `tenant_id`.
- Dos negocios no se ven; dos asistentes del MISMO negocio tampoco (el dueño es el agente).
- Reintento con la misma clave de idempotencia = un solo recordatorio, también tras cancelar.
- Cancelar es `deleted_at`: la fila sigue en la base.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError

pytestmark = [
    pytest.mark.aislamiento,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

TABLA = "pack_personal_recordatorios"
FUTURO = "2999-01-05"


@asynccontextmanager
async def _scope(tid: uuid.UUID | None) -> AsyncIterator[Any]:
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        async with get_session() as session:
            yield session


async def _negocio() -> uuid.UUID:
    from core.db.session import get_session

    tid, slug = uuid.uuid4(), f"pers-{uuid.uuid4().hex[:8]}"
    async with get_session() as session:
        await session.execute(
            text("insert into tenants (id, name, slug) values (:id, :name, :slug)"),
            {"id": tid, "name": f"Personal {slug}", "slug": slug},
        )
        await session.commit()
    return tid


def _ctx(agent: uuid.UUID | None, clave: str | None = None) -> Any:
    from core.mcp.types import ToolContext

    return ToolContext(
        conversation_id=uuid.uuid4(),
        customer_id=uuid.uuid4(),
        idempotency_key=clave or uuid.uuid4().hex,
        channel="whatsapp",
        agent_id=agent,
    )


async def _crear(
    tid: uuid.UUID, agent: uuid.UUID, clave: str | None = None, **datos: Any
) -> dict[str, Any]:
    from pack_personal.skills import PersonalSkill

    from core.shared.tenant import tenant_scope

    args = {"titulo": "la luz", "fecha": FUTURO, **datos}
    async with tenant_scope(tid):
        return await PersonalSkill().crear(args, _ctx(agent, clave))


async def _listar(tid: uuid.UUID, agent: uuid.UUID) -> list[dict[str, Any]]:
    from pack_personal.skills import PersonalSkill

    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        return (await PersonalSkill().listar({}, _ctx(agent)))["recordatorios"]


async def test_la_tabla_fuerza_rls_y_sus_indices_empiezan_por_tenant() -> None:
    async with _scope(None) as s:
        rls = (
            await s.execute(
                text("select relrowsecurity, relforcerowsecurity from pg_class where relname = :t"),
                {"t": TABLA},
            )
        ).one()
        assert tuple(rls) == (True, True)
        indices = (
            (
                await s.execute(
                    text("select indexdef from pg_indexes where tablename = :t"), {"t": TABLA}
                )
            )
            .scalars()
            .all()
        )
    assert indices and all("(tenant_id" in d for d in indices), indices


async def test_el_runtime_no_puede_borrar_fisicamente() -> None:
    tid = await _negocio()
    await _crear(tid, uuid.uuid4())
    async with _scope(tid) as s:
        with pytest.raises(DBAPIError):
            await s.execute(text(f"delete from {TABLA}"))


async def test_otro_negocio_o_sin_negocio_ve_cero_filas() -> None:
    a, b = await _negocio(), await _negocio()
    agente = uuid.uuid4()
    await _crear(a, agente)
    async with _scope(b) as s:
        assert (await s.execute(text(f"select count(*) from {TABLA}"))).scalar_one() == 0
    async with _scope(None) as s:
        assert (await s.execute(text(f"select count(*) from {TABLA}"))).scalar_one() == 0
    assert await _listar(b, agente) == []


async def test_dos_asistentes_del_mismo_negocio_no_se_ven_ni_se_cancelan() -> None:
    from pack_personal.skills import PersonalSkill

    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    yo, socio = uuid.uuid4(), uuid.uuid4()
    mio = await _crear(tid, yo, titulo="mi arriendo")
    ajeno = await _crear(tid, socio, titulo="su seguro")
    assert [r["titulo"] for r in await _listar(tid, yo)] == ["mi arriendo"]
    assert [r["titulo"] for r in await _listar(tid, socio)] == ["su seguro"]
    async with tenant_scope(tid):
        skill = PersonalSkill()
        assert "error" in await skill.cancelar(
            {"recordatorio_id": ajeno["recordatorio_id"]}, _ctx(yo)
        )
        assert "error" in await skill.cambiar(
            {"recordatorio_id": ajeno["recordatorio_id"], "titulo": "x"}, _ctx(yo)
        )
    assert [r["titulo"] for r in await _listar(tid, socio)] == ["su seguro"]
    assert mio["registrado"] is True


async def test_el_mismo_pedido_repetido_deja_un_solo_recordatorio() -> None:
    tid, agente = await _negocio(), uuid.uuid4()
    primero = await _crear(tid, agente, clave="reintento-1")
    segundo = await _crear(tid, agente, clave="reintento-1")
    assert (
        primero["recordatorio_id"] == segundo["recordatorio_id"]
        and segundo.get("ya_existe") is True
    )
    assert len(await _listar(tid, agente)) == 1


async def test_cancelar_marca_deleted_at_no_borra_y_un_reintento_no_lo_recrea() -> None:
    from pack_personal.skills import PersonalSkill

    from core.shared.tenant import tenant_scope

    tid, agente = await _negocio(), uuid.uuid4()
    creado = await _crear(tid, agente, clave="para-cancelar")
    async with tenant_scope(tid):
        cancelado = await PersonalSkill().cancelar(
            {"recordatorio_id": creado["recordatorio_id"]}, _ctx(agente)
        )
        otra_vez = await PersonalSkill().cancelar(
            {"recordatorio_id": creado["recordatorio_id"]}, _ctx(agente)
        )
    assert cancelado["cancelado"] is True and otra_vez["ya_estaba_cancelado"] is True
    assert await _listar(tid, agente) == []
    reintento = await _crear(tid, agente, clave="para-cancelar")
    assert reintento["registrado"] is False and reintento["cancelado"] is True
    async with _scope(tid) as s:
        filas = (await s.execute(text(f"select count(*), count(deleted_at) from {TABLA}"))).one()
    assert tuple(filas) == (1, 1)


async def test_el_monto_va_con_la_moneda_del_negocio_y_el_cambio_valida() -> None:
    from pack_personal.skills import PersonalSkill

    from core.shared.tenant import tenant_scope

    tid, agente = await _negocio(), uuid.uuid4()
    creado = await _crear(tid, agente, monto=120000, recurrencia="mensual", aviso_dias_antes=2)
    assert creado["monto"] == 120000.0 and creado["moneda"] and creado["recurrencia"] == "mensual"
    async with tenant_scope(tid):
        skill = PersonalSkill()
        mal = await skill.cambiar(
            {"recordatorio_id": creado["recordatorio_id"], "fecha": "2000-01-01"}, _ctx(agente)
        )
        bien = await skill.cambiar(
            {"recordatorio_id": creado["recordatorio_id"], "monto": 150000}, _ctx(agente)
        )
    assert "error" in mal and bien["cambiado"] is True and bien["monto"] == 150000.0
    assert "error" in await _crear(tid, agente, fecha="2000-01-01")
    assert "error" in await _crear(tid, agente, monto="NaN")
    async with _scope(tid) as s:
        assert (await s.execute(select(func.count()).select_from(text(TABLA)))).scalar_one() == 1


async def test_la_misma_clave_en_dos_asistentes_no_pierde_ninguno_de_los_altos() -> None:
    tid, uno, otro = await _negocio(), uuid.uuid4(), uuid.uuid4()
    a = await _crear(tid, uno, clave="clave-compartida", titulo="de uno")
    b = await _crear(tid, otro, clave="clave-compartida", titulo="de otro")
    assert a["registrado"] and b["registrado"] and a["recordatorio_id"] != b["recordatorio_id"]
    assert [r["titulo"] for r in await _listar(tid, uno)] == ["de uno"]
    assert [r["titulo"] for r in await _listar(tid, otro)] == ["de otro"]


async def test_una_moneda_mal_escrita_en_la_configuracion_no_rompe_el_alta() -> None:
    tid, agente = await _negocio(), uuid.uuid4()
    async with _scope(tid) as s:
        await s.execute(
            text("insert into app_settings (id, tenant_id, currency) values (gen_random_uuid(), :t, 'peso colombiano')"),
            {"t": tid},
        )
        await s.commit()
    creado = await _crear(tid, agente, monto=5000)
    assert creado["registrado"] is True and creado["moneda"] == "COP"


async def test_el_mismo_pago_en_la_misma_fecha_con_otra_clave_no_se_duplica() -> None:
    tid, agente = await _negocio(), uuid.uuid4()
    primero = await _crear(tid, agente, clave="turno-1")
    reintento = await _crear(tid, agente, clave="turno-2", titulo="LA LUZ")
    otro_dia = await _crear(tid, agente, clave="turno-3", fecha="2999-02-05")
    assert reintento["recordatorio_id"] == primero["recordatorio_id"] and reintento["ya_existe"] is True
    assert otro_dia["registrado"] is True
    assert len(await _listar(tid, agente)) == 2


async def test_el_resumen_de_cancelar_sale_de_la_base_y_solo_del_propio_asistente() -> None:
    from pack_personal.procedimientos import resumen_de_cancelar

    from core.shared.tenant import tenant_scope

    tid, agente, otro = await _negocio(), uuid.uuid4(), uuid.uuid4()
    creado = await _crear(tid, agente, monto=120000)
    args = {"recordatorio_id": creado["recordatorio_id"]}
    async with tenant_scope(tid):
        propio = await resumen_de_cancelar(args, _ctx(agente))
        ajeno = await resumen_de_cancelar(args, _ctx(otro))
        titulo = await resumen_de_cancelar({"recordatorio_id": "la luz"}, _ctx(agente))
    assert [d.nombre for d in propio] == ["titulo", "fecha", "monto"] and propio[2].es_monto is True
    assert ajeno is None and titulo is None


async def test_en_la_prueba_del_panel_el_resumen_de_cambiar_y_cancelar_lee_el_sandbox() -> None:
    """En «Probar» el recordatorio vive en el sandbox: el resumen se arma con él, no con la tabla real."""
    from dataclasses import replace

    from pack_personal import sandbox
    from pack_personal.procedimientos import resumen_de_cambiar, resumen_de_cancelar

    from core.mcp.sandbox import SandboxPrueba
    from core.shared.tenant import tenant_scope

    tid, agente = await _negocio(), uuid.uuid4()
    real = await _crear(tid, agente, titulo="el arriendo")
    async with tenant_scope(tid):
        base = _ctx(agente)
        prueba = replace(base, channel="test", sandbox=SandboxPrueba(tid, base.conversation_id))
        creado = await sandbox.simular_crear(
            {"titulo": "la luz", "fecha": FUTURO, "monto": 120000, "hora": "09:00"}, prueba
        )
        args = {"recordatorio_id": creado["recordatorio_id"]}
        cancelar = await resumen_de_cancelar(args, prueba)
        cambiar = await resumen_de_cambiar(
            {**args, "fecha": "2999-02-10", "hora": "15:00", "monto": 130000}, prueba
        )
        # El de la tabla real no existe en la prueba, igual que para los simuladores.
        ajeno = await resumen_de_cancelar({"recordatorio_id": real["recordatorio_id"]}, prueba)
        await sandbox.simular_cancelar(args, prueba)
        ya_cancelado = await resumen_de_cancelar(args, prueba)
        await prueba.sandbox.limpiar()

    assert cancelar is not None and cambiar is not None
    assert {x.nombre: x.valor for x in cancelar} == {"titulo": "la luz", "fecha": FUTURO, "monto": 120000.0}
    assert {x.nombre: x.valor for x in cambiar} == {
        "titulo": "la luz",
        "fecha": f"{FUTURO} → 2999-02-10",
        "hora": "09:00 → 15:00",
        "monto": 130000.0,
    }
    assert ajeno is None and ya_cancelado is None
