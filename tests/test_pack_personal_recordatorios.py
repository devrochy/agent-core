"""HU-PERS-06 (ADR-0227 §4): recordatorios de pago propios. Sin base de datos ni red."""

from __future__ import annotations

import asyncio
import re
import uuid
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from pack_personal import reglas
from pack_personal.module import PersonalModule
from pack_personal.procedimientos import resumen_de_crear
from pack_personal.skills import PersonalSkill

from core.mcp.types import ToolContext
from core.plugin_manager import plugin_manager

RAIZ = Path(__file__).resolve().parents[1]
MIGRACION = RAIZ / "packages/pack-personal/alembic/versions/pack_personal_0001_recordatorios.py"
HOY = date(2026, 12, 15)


# --------------------------------------------------------------------------- reglas
def test_la_fecha_pasada_se_rechaza_y_la_de_hoy_vale() -> None:
    assert reglas.fecha("2026-12-15", hoy=HOY) == HOY
    with pytest.raises(reglas.ReglaError):
        reglas.fecha("2026-12-14", hoy=HOY)
    with pytest.raises(reglas.ReglaError):
        reglas.fecha("el 5", hoy=HOY)


@pytest.mark.parametrize("malo", ["NaN", "Infinity", "-Infinity", 0, -5, "abc", 10**15, "0.001"])
def test_un_monto_invalido_se_rechaza(malo) -> None:
    with pytest.raises(reglas.ReglaError):
        reglas.monto(malo)


def test_el_monto_se_cuantiza_a_dos_decimales_y_es_opcional() -> None:
    assert reglas.monto("120000.005") == Decimal("120000.01")
    assert reglas.monto(None) is None and reglas.monto("") is None


def test_recurrencia_y_aviso_tienen_rango() -> None:
    assert reglas.recurrencia(None) == "ninguna"
    with pytest.raises(reglas.ReglaError):
        reglas.recurrencia("diaria")
    assert reglas.aviso(None) == 0 and reglas.aviso("3") == 3
    for malo in (-1, 61, "x"):
        with pytest.raises(reglas.ReglaError):
            reglas.aviso(malo)


def test_el_titulo_se_limpia_y_tiene_tope() -> None:
    assert reglas.titulo("  pagar   la luz ") == "pagar la luz"
    for malo in ("", "   ", "x" * 121):
        with pytest.raises(reglas.ReglaError):
            reglas.titulo(malo)


def test_un_mensual_del_31_vuelve_al_31_cuando_el_mes_lo_tiene() -> None:
    feb = reglas.siguiente_fecha(date(2026, 1, 31), "mensual", 31)
    assert feb == date(2026, 2, 28)
    assert reglas.siguiente_fecha(feb, "mensual", 31) == date(2026, 3, 31)
    assert reglas.siguiente_fecha(date(2026, 12, 5), "mensual", 5) == date(2027, 1, 5)
    assert reglas.siguiente_fecha(date(2028, 2, 29), "anual", 29) == date(2029, 2, 28)
    assert reglas.siguiente_fecha(date(2026, 12, 15), "semanal", 15) == date(2026, 12, 22)
    assert reglas.siguiente_fecha(date(2026, 12, 15), "ninguna", 15) is None


# --------------------------------------------------------------------------- tools
@pytest.fixture(scope="module")
def tools() -> dict:
    return {t.name: t for t in PersonalSkill().get_tools()}


def test_hay_cuatro_tools_con_prefijo_pers_y_cada_una_en_un_grupo(tools) -> None:
    assert set(tools) == {
        "pers_crear_recordatorio",
        "pers_listar_recordatorios",
        "pers_cambiar_recordatorio",
        "pers_cancelar_recordatorio",
    }
    assert set(PersonalModule.grupos_de_acciones) == set(
        tools
    )  # sin grupo el arranque falla (ADR-0207 §4)


def test_las_tools_que_escriben_confirman_se_simulan_y_declaran_su_efecto(tools) -> None:
    for nombre in (
        "pers_crear_recordatorio",
        "pers_cambiar_recordatorio",
        "pers_cancelar_recordatorio",
    ):
        t = tools[nombre]
        assert t.side_effects and t.simular is not None and t.sensible, nombre
    assert tools["pers_crear_recordatorio"].side_effect == "write"
    assert tools["pers_cambiar_recordatorio"].side_effect == "write"
    assert tools["pers_cancelar_recordatorio"].side_effect == "irreversible"
    lista = tools["pers_listar_recordatorios"]
    assert lista.side_effect == "read" and lista.solo_lectura and not lista.side_effects


def _ctx(agent_id: uuid.UUID | None) -> ToolContext:
    return ToolContext(
        conversation_id=uuid.uuid4(),
        customer_id=uuid.uuid4(),
        idempotency_key="k",
        channel="whatsapp",
        agent_id=agent_id,
    )


@pytest.mark.parametrize("nombre", ["crear", "listar", "cambiar", "cancelar"])
def test_sin_agente_en_el_contexto_fallan_cerradas(nombre) -> None:
    """Sin `agent_id` no hay dueño del recordatorio: no se lee ni se escribe nada."""
    args = {"titulo": "luz", "fecha": "2999-01-01", "recordatorio_id": str(uuid.uuid4())}
    resultado = asyncio.run(getattr(PersonalSkill(), nombre)(args, _ctx(None)))
    assert "error" in resultado


def test_el_resumen_de_la_confirmacion_lo_arma_el_pack_con_el_monto_como_dinero() -> None:
    lineas = asyncio.run(
        resumen_de_crear(
            {"titulo": "la luz", "fecha": "2999-01-05", "monto": 120000, "recurrencia": "mensual"},
            _ctx(uuid.uuid4()),
        )
    )
    assert lineas is not None
    monto = next(x for x in lineas if x.nombre == "monto")
    assert monto.es_monto and monto.valor == 120000.0
    # Datos que no pasan las reglas no producen resumen: el kernel manda el texto fijo, sin botón.
    assert (
        asyncio.run(resumen_de_crear({"titulo": "luz", "fecha": "2000-01-01"}, _ctx(uuid.uuid4())))
        is None
    )


def test_el_modulo_registra_la_skill_y_su_version_sube() -> None:
    assert PersonalModule.version == "0.4.0"
    assert PersonalSkill in PersonalModule.declared_skills
    assert any(m.id == "pack_personal" for m in plugin_manager.scan())


# --------------------------------------------------------------------------- migración
def test_la_migracion_fuerza_rls_no_concede_delete_y_los_indices_empiezan_por_tenant() -> None:
    texto = MIGRACION.read_text(encoding="utf-8")
    assert "FORCE ROW LEVEL SECURITY" in texto and "CREATE POLICY tenant_isolation" in texto
    assert "WITH CHECK (tenant_id" in texto
    assert re.search(r"GRANT SELECT, INSERT, UPDATE ON", texto)
    assert not re.search(
        r"GRANT[^;\n]*DELETE", texto, re.IGNORECASE
    )  # invariante 8: el runtime no borra
    assert (
        '["tenant_id", "agent_id", "idempotency_key"]' in texto
        and '["tenant_id", "agent_id", "fecha"]' in texto
    )
    assert 'sa.PrimaryKeyConstraint("tenant_id", "id")' in texto
    # La idempotencia sobrevive a la cancelación: el único no filtra por `deleted_at`.
    unico = texto.split("uq_recordatorios_idempotencia")[1].split("op.create_index")[0]
    assert "deleted_at" not in unico
