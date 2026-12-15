"""HU-INMO-43: `pack_inmobiliario` declara el tipo de agente `inmobiliaria`."""

from __future__ import annotations

import json
from pathlib import Path

from core.agents import tipos_de_agente as tipos
from core.presets import load_plantilla

PACK = Path(__file__).resolve().parent.parent / "packages" / "pack-inmobiliario"


def test_el_pack_declara_su_tipo() -> None:
    manifiesto = tipos.tipos_de_agente()["inmobiliaria"]
    assert manifiesto.seccion == "Inmobiliaria"
    assert manifiesto.habilidades_obligatorias == ["pack_inmobiliario"]
    assert manifiesto.captar_leads


def test_los_playbooks_y_el_flujo_existen_en_el_pack() -> None:
    manifiesto = tipos.tipos_de_agente()["inmobiliaria"]
    for playbook in manifiesto.playbooks_por_defecto:
        assert (PACK / "playbooks" / f"{playbook}.md").is_file(), playbook
    flujo = json.loads((PACK / "flow.json").read_text(encoding="utf-8"))
    secciones = {s["id"] for s in (flujo if isinstance(flujo, list) else flujo["sections"])}
    assert set(manifiesto.flujo_por_defecto) <= secciones


def test_el_asistente_lo_traduce_a_plantilla() -> None:
    plantilla = load_plantilla("inmobiliaria")
    assert plantilla.habilidades == ["pack_inmobiliario"]
    assert plantilla.procedimientos == ["pack_inmobiliario.atender_consulta"]


def test_no_cambia_los_otros_tipos() -> None:
    claves = set(tipos.tipos_de_agente())
    assert {"agenda", "cobranza", "suscripciones", "ventas"} <= claves
