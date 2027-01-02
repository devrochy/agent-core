"""Qué controles aplican al agente del turno cuando comparte la conexión con otros (hallazgo F70)."""

from __future__ import annotations

from core.agents.turno import pack_de_la_tool, packs_que_gobiernan

CONEXION = {"pack_commerce", "pack_cobranza", "pack_calendar", "plugin_propio"}


def test_solo_los_del_agente_y_los_de_sus_tools() -> None:
    assert packs_que_gobiernan(CONEXION, frozenset({"pack_calendar"})) == {"core", "pack_calendar"}
    assert packs_que_gobiernan(CONEXION, frozenset({"pack_calendar"}), ["pack_commerce", "plugin_propio"]) == {
        "core", "pack_calendar", "pack_commerce", "plugin_propio",
    }


def test_nada_fuera_de_lo_habilitado_en_la_conexion() -> None:
    assert packs_que_gobiernan(CONEXION, frozenset({"pack_calendar", "pack_ajeno"}), ["otro"]) == {"core", "pack_calendar"}


def test_sin_instalaciones_congeladas_rige_la_conexion() -> None:
    assert packs_que_gobiernan(CONEXION, None) == CONEXION


def test_una_recepcion_sin_habilidades_no_hereda_controles_de_otros() -> None:
    assert packs_que_gobiernan(CONEXION, frozenset()) == {"core"}


def test_las_tools_de_suscripciones_del_core_traen_los_controles_de_su_pack() -> None:
    assert pack_de_la_tool("sub_cancelar", "core") == "pack_subscriptions"
    assert pack_de_la_tool("escalate_to_human", "core") == "core"
    assert pack_de_la_tool("crear_pedido", "pack_commerce") == "pack_commerce"
