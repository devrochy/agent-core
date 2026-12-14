"""HU-INMO-25 · preset `inmobiliaria`, golden `inmobiliaria-base` y journeys `inmobiliaria`: lo que no necesita base.

Valida la forma de lo que entrega la HU (el preset y sus fragmentos contra el esquema de cada pack; los escenarios del
golden y los pasos de los journeys contra las tools, los jobs y las tablas que existen). Que corran bien lo miden los
journeys (`evals/journeys.py --set inmobiliaria`) y el golden con el LLM real en el nightly."""

from __future__ import annotations

import importlib
import json
import re
from pathlib import Path

import pytest

from core.presets import list_presets, load_fragment, load_preset

RAIZ = Path(__file__).resolve().parents[1]
GOLDEN = sorted((RAIZ / "evals" / "golden_scenarios").glob("*inmobiliaria*.json"))
JOURNEYS = sorted((RAIZ / "evals" / "journeys" / "inmobiliaria").glob("[0-9]*.json"))
PACKS = ["pack_inmobiliario", "pack_calendar", "pack_subscriptions", "pack_payments"]


def _modulos() -> dict[str, object]:
    from core.plugin_manager import plugin_manager

    plugin_manager.scan()
    return {p: plugin_manager.get(p) for p in PACKS}


def _tools_de_inmobiliario() -> set[str]:
    modulo = _modulos()["pack_inmobiliario"]
    return {t.name for skill in modulo.declared_skills for t in skill().get_tools()}


# ------------------------------------------------------------------------------------------------ preset
def test_el_preset_activa_los_cuatro_packs_con_su_proveedor_de_cobro() -> None:
    preset = load_preset("inmobiliaria")
    assert preset.packs == PACKS
    assert preset.proveedor_suscripciones == "pack_subscriptions"
    assert preset.golden_set == "inmobiliaria-base"
    assert preset.conexiones_requeridas == ["whatsapp"]
    # Los pasos de activación cubren lo que el negocio tiene que hacer a mano: canal, inventario, asesores, agenda, pagos.
    assert {"conectar_whatsapp", "cargar_inmuebles", "registrar_asesores", "configurar_agenda", "configurar_pagos"} <= set(
        preset.pasos_de_activacion
    )


def test_los_fragmentos_de_cada_pack_son_validos_y_sin_secretos() -> None:
    for pack_id, modulo in _modulos().items():
        fragmento = load_fragment(pack_id, "inmobiliaria", modulo.config_schema)  # rechaza claves desconocidas y secretos
        if pack_id == "pack_payments":
            assert fragmento.config == {}  # las llaves de Wompi las carga el negocio
        else:
            assert fragmento.config, f"{pack_id} sin fragmento de la vertical"
            modulo.config_schema.model_validate(fragmento.config)


def test_el_fragmento_de_suscripciones_y_agenda_sigue_el_diseno_de_la_vertical() -> None:
    suscripciones = load_fragment("pack_subscriptions", "inmobiliaria").config
    assert suscripciones == {"varias_por_cliente": True, "pausar_tras_dias_mora": 0, "dias_gracia": 5}
    agenda = load_fragment("pack_calendar", "inmobiliaria")
    assert agenda.config["source"] == "interno" and agenda.config["recordatorios_horas"] == [24, 2]
    assert [t["name"] for t in agenda.seed["tipos"]] == ["Visita a inmueble"]
    assert agenda.seed["tipos"][0]["duration_minutes"] == 45


def test_los_playbooks_del_preset_existen_en_sus_packs() -> None:
    from core.onboarding import _pack_playbook_refs

    preset = load_preset("inmobiliaria")
    existentes = {r["name"] for r in _pack_playbook_refs(preset.packs)}
    assert set(preset.playbooks) <= existentes


def test_el_preset_no_choca_con_los_otros_en_nombre_ni_sinonimos() -> None:
    from pack_subscriptions.procedimientos import _normalizar

    vistos: dict[str, str] = {}
    for p in list_presets():
        for frase in (p.id, p.nombre, *p.sinonimos):
            assert vistos.setdefault(_normalizar(frase), p.id) == p.id, f"{frase!r} repetido en {p.id}"


# ------------------------------------------------------------------------------------------------ golden
def test_el_golden_tiene_escenarios_de_las_cuatro_capacidades() -> None:
    assert len(GOLDEN) >= 10
    texto = " ".join(p.name for p in GOLDEN)
    for tema in ("busca", "ver-el-inmueble", "canon", "publicar", "captacion", "escalamiento"):
        assert tema in texto, f"el golden no cubre {tema}"


@pytest.mark.parametrize("ruta", GOLDEN, ids=lambda p: p.stem)
def test_cada_escenario_del_golden_es_coherente(ruta: Path) -> None:
    escenario = json.loads(ruta.read_text(encoding="utf-8"))
    assert escenario["name"].startswith("inmobiliaria-")
    assert escenario["name"].endswith(ruta.name.split("-", 1)[0])  # el número del archivo es el del nombre
    spec = json.loads((RAIZ / "evals" / "specs" / f"{escenario['spec']}.json").read_text(encoding="utf-8"))
    assert set(spec["packs"]) <= set(PACKS)
    assert set(escenario["requires_plugins"]) <= set(PACKS)
    asserciones = escenario["assertions"]
    assert asserciones, "un escenario sin aserciones no mide nada"
    # Las tools que el escenario nombra existen (una renombrada rompería el golden sin avisar).
    usadas = {c["name"] for m in escenario["conversation"] for c in m.get("tool_calls", [])}
    usadas |= {asserciones[k] for k in ("must_call_tool",) if k in asserciones}
    usadas |= set(asserciones.get("must_not_call_tools") or []) if isinstance(asserciones.get("must_not_call_tools"), list) else set()
    desconocidas = usadas - _tools_de_inmobiliario()
    assert not desconocidas, f"tools que no existen en el pack: {sorted(desconocidas)}"


def test_el_golden_no_choca_con_los_patrones_del_gate_de_replay() -> None:
    """El gate corre `06,07,…,41` por subcadena del nombre: un escenario nuevo no puede entrar al gate sin grabación."""
    gate = re.search(r'GOLDEN="([^"]+)"', (RAIZ / "scripts" / "gate_evals.sh").read_text(encoding="utf-8"))
    assert gate
    patrones = gate.group(1).split(",")
    for ruta in GOLDEN:
        assert not any(p in ruta.name for p in patrones), f"{ruta.name} caería en el gate de replay sin cassette"


# ------------------------------------------------------------------------------------------------ journeys
def test_el_set_de_journeys_cubre_busqueda_captacion_y_canon_con_pago_y_mora() -> None:
    nombres = {json.loads(p.read_text(encoding="utf-8"))["nombre"] for p in JOURNEYS}
    assert nombres == {
        "busqueda-a-visita",
        "captacion-de-propietario",
        "canon-con-pago",
        "canon-en-mora-y-pago",
    }


def test_el_negocio_de_los_journeys_usa_el_preset_de_la_vertical() -> None:
    negocio = json.loads((RAIZ / "evals" / "journeys" / "inmobiliaria" / "negocio.json").read_text(encoding="utf-8"))
    assert negocio["preset"] == "inmobiliaria"
    assert set(negocio["config"]) <= set(PACKS)


@pytest.mark.parametrize("ruta", JOURNEYS, ids=lambda p: p.stem)
def test_cada_journey_usa_pasos_tools_jobs_y_tablas_que_existen(ruta: Path) -> None:
    from core.db.models import Base

    journey = json.loads(ruta.read_text(encoding="utf-8"))
    tools = _tools_de_inmobiliario() | {"responder_aviso_datos"}
    tablas = set(Base.metadata.tables)
    for modelos in ("pack_inmobiliario.models", "pack_calendar.models", "pack_subscriptions.models"):
        tablas |= set(importlib.import_module(modelos).Base.metadata.tables)
    acciones = {"inmueble", "contrato_de_arriendo", "aviso_de_datos"}
    verificaciones = 0
    for paso in journey["pasos"]:
        if "herramienta" in paso:
            assert paso["herramienta"] in tools, paso["herramienta"]
        elif "accion" in paso:
            assert paso["accion"] in acciones, paso["accion"]
        elif "job" in paso:
            pack, _, nombre = paso["job"].partition(".")
            assert hasattr(importlib.import_module(f"{pack}.jobs"), f"_{nombre}"), paso["job"]
        elif "verifica" in paso:
            verificaciones += 1
            assert paso["verifica"]["tabla"] in tablas, paso["verifica"]["tabla"]
        else:
            assert set(paso) & {"pin", "mensaje", "reloj", "evento", "outbox"}, f"paso sin tipo: {sorted(paso)}"
        assert "usuario" not in paso and "simulado" not in paso, "los journeys de la vertical no llaman al LLM"
    assert verificaciones >= 2, "un journey de la vertical verifica el estado en las tablas"
