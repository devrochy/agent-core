"""Lo que hace el pack con lo que le da la plataforma, sin core, base ni Redis (ADR-0238).

La consulta de cada tool (RLS, filtros, conflictos) se prueba contra Postgres en `tests/integration/test_pack_personal_*`.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, time
from decimal import Decimal
from pathlib import Path

import pytest
from agentcore_sdk import manifiesto, plataforma, tareas
from agentcore_sdk.pruebas import (
    NEGOCIO,
    PlataformaDePrueba,
    SandboxEnMemoria,
    SesionDePrueba,
    contexto,
)
from pack_personal import jobs, sandbox
from pack_personal.models import Recordatorio
from pack_personal.procedimientos import resumen_de_cambiar, resumen_de_cancelar
from pack_personal.skills import PersonalSkill

# 15 de diciembre, 8:05 en Bogotá.
AHORA = datetime(2026, 12, 15, 13, 5, tzinfo=UTC)
OTRO = uuid.UUID("00000000-0000-4000-8000-000000000002")


def _fila(**datos) -> Recordatorio:
    base = {
        "id": uuid.uuid4(), "tenant_id": NEGOCIO, "agent_id": uuid.uuid4(), "customer_id": uuid.uuid4(),
        "titulo": "la luz", "fecha": date(2026, 12, 15), "dia_ancla": 15, "monto": Decimal("120000"), "moneda": "COP",
        "recurrencia": "ninguna", "aviso_dias_antes": 0, "hora": time(8, 0), "avisado_para": None, "deleted_at": None,
    }
    return Recordatorio(**(base | datos))


# --------------------------------------------------------------------------- tarea programada
def test_la_tarea_del_manifiesto_es_la_que_declara_el_codigo() -> None:
    declarado = manifiesto.leer(Path(jobs.__file__).with_name(manifiesto.ARCHIVO))
    del_pack = {n for n, (pack, _) in tareas.declaradas().items() if pack == "pack_personal"}
    assert {f"{declarado.id}.{t.nombre}" for t in declarado.tareas_programadas} == del_pack == {jobs.CRON_AVISOS}


async def test_a_su_hora_emite_el_aviso_con_el_detalle_y_lo_marca() -> None:
    fila = _fila()
    with plataforma.usar(PlataformaDePrueba(sesiones=[SesionDePrueba([[fila]])])) as p:
        assert await jobs._avisos_de_recordatorios(AHORA) == 1
    (evento,) = p.eventos
    assert evento["topic"] == "personal.recordatorio" and evento["tenant_id"] == NEGOCIO
    assert evento["payload"]["recordatorio"]["detalle"] == "la luz (120.000 COP)"
    assert evento["payload"]["agent_id"] == str(fila.agent_id)
    assert fila.avisado_para == datetime(2026, 12, 15, 13, 0, tzinfo=UTC)
    assert p.corridas == [
        {"tenant_id": NEGOCIO, "tarea": jobs.CRON_AVISOS, "acciones": 1, "resumen": "1 avisos emitidos"}
    ]


async def test_antes_de_su_hora_o_ya_avisado_no_emite() -> None:
    filas = [_fila(hora=time(9, 0)), _fila(avisado_para=datetime(2026, 12, 15, 13, 0, tzinfo=UTC))]
    with plataforma.usar(PlataformaDePrueba(sesiones=[SesionDePrueba([filas])])) as p:
        assert await jobs._avisos_de_recordatorios(AHORA) == 0
    assert p.eventos == []


async def test_un_negocio_que_la_apago_no_se_lee_y_uno_que_falla_no_frena_a_los_demas() -> None:
    apagado, roto = uuid.uuid4(), OTRO
    sesiones = [SesionDePrueba(), SesionDePrueba([[_fila()]])]  # la primera no tiene respuesta: falla
    with plataforma.usar(
        PlataformaDePrueba(negocios=[apagado, roto, NEGOCIO], apagadas=[apagado], sesiones=sesiones)
    ) as p:
        assert await jobs._avisos_de_recordatorios(AHORA) == 1
    assert [f["tenant_id"] for f in p.fallos] == [roto]
    assert [c["tenant_id"] for c in p.corridas] == [NEGOCIO]


# --------------------------------------------------------------------------- tools
async def test_anotar_usa_la_moneda_del_negocio_y_no_la_del_modelo() -> None:
    fila = _fila(titulo="el arriendo", fecha=date(2999, 1, 5), moneda="USD")
    sesion = SesionDePrueba([None, fila.id, fila])  # no hay repetido; se inserta; se vuelve a leer
    with plataforma.usar(PlataformaDePrueba(moneda="USD", sesiones=[sesion])):
        salida = await PersonalSkill().crear(
            {"titulo": "el arriendo", "fecha": "2999-01-05", "monto": 120000, "moneda": "EUR"}, contexto()
        )
    assert salida["registrado"] and "ya_existe" not in salida
    assert sesion.consultas[1].compile().params["moneda"] == "USD"


async def test_sin_negocio_en_curso_no_abre_sesion() -> None:
    with plataforma.usar(PlataformaDePrueba(negocio=None)):
        assert "error" in await PersonalSkill().listar({}, contexto())


async def test_cancelar_marca_la_fila_y_repetirlo_no_falla() -> None:
    fila = _fila()
    sesiones = [SesionDePrueba([fila]), SesionDePrueba([fila])]
    with plataforma.usar(PlataformaDePrueba(sesiones=sesiones)):
        args = {"recordatorio_id": str(fila.id)}
        assert (await PersonalSkill().cancelar(args, contexto()))["cancelado"]
        assert fila.deleted_at is not None
        assert (await PersonalSkill().cancelar(args, contexto()))["ya_estaba_cancelado"]


# --------------------------------------------------------------------------- prueba del panel
@pytest.fixture
def prueba():
    """La plataforma no trae sesiones: si un simulador toca la base, la prueba falla."""
    with plataforma.usar(PlataformaDePrueba()):
        yield contexto(canal="test", sandbox=SandboxEnMemoria())


async def test_en_la_prueba_del_panel_se_anota_cambia_y_cancela_sin_tocar_la_base(prueba) -> None:
    alta = await sandbox.simular_crear({"titulo": "la luz", "fecha": "2999-01-05", "monto": 50000}, prueba)
    rid = {"recordatorio_id": alta["recordatorio_id"]}

    lineas = await resumen_de_cambiar({**rid, "fecha": "2999-01-09"}, prueba)
    assert lineas is not None
    assert [(x.nombre, x.valor) for x in lineas] == [("titulo", "la luz"), ("fecha", "2999-01-05 → 2999-01-09")]
    assert (await sandbox.simular_cambiar({**rid, "fecha": "2999-01-09"}, prueba))["fecha"] == "2999-01-09"

    lineas = await resumen_de_cancelar(rid, prueba)
    assert lineas is not None and lineas[1].valor == "2999-01-09"
    assert (await sandbox.simular_cancelar(rid, prueba))["cancelado"]
    assert (await sandbox.simular_listar({}, prueba))["total"] == 0
    assert await resumen_de_cancelar(rid, prueba) is None
