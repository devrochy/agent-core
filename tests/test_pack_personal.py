"""HU-PERS-05 (ADR-0227): `pack_personal` y el tipo de agente «Asistente personal». Sin base de datos ni red."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

from core.agents.tipos_de_agente import tipos_de_agente
from core.kernel.procedures.catalogo import validar_catalogo
from core.kernel.procedures.de_pack import cargar
from core.plugin_manager import plugin_manager
from core.presets import load_plantilla
from core.releases.packs import es_de_plataforma

RAIZ = Path(__file__).resolve().parents[1]
PACK = RAIZ / "packages" / "pack-personal"
PLAYBOOK = PACK / "playbooks" / "personal.md"
PROCEDIMIENTO = "pack_personal.crear_recordatorio"


@pytest.fixture(scope="module")
def modulos() -> list:
    return [m for m in plugin_manager.scan() if es_de_plataforma(m)]


@pytest.fixture(scope="module")
def tipo(modulos):
    return tipos_de_agente(modulos)["personal"]


# --------------------------------------------------------------------------- pack y tipo
def test_el_tipo_personal_esta_en_el_catalogo_con_su_nombre(tipo) -> None:
    """Gherkin «Pack y tipo» y «Nombre»: se llama `personal` / «Asistente personal», nunca «general»."""
    assert tipo.nombre == "Asistente personal"
    textos = f"{tipo.key} {tipo.nombre} {tipo.descripcion}".lower()
    assert "general" not in textos


def test_el_pack_personal_es_de_especialidad_y_no_necesita_configuracion(modulos) -> None:
    modulo = next(m for m in modulos if m.id == "pack_personal")
    assert modulo.tipo == "especialidad"
    assert modulo.tipo_de_agente is not None and modulo.tipo_de_agente.key == "personal"
    # Sin esto el pack queda en `detected` y el panel lo marca «falta configurar» (precedente: pack_invoicing).
    assert modulo.requires_config is False


def test_el_manifiesto_compone_las_habilidades_por_id(tipo) -> None:
    """Gherkin «Manifiesto válido»: obligatoria pack_personal, opcional pack_calendar, transversal pack_knowledge."""
    assert tipo.habilidades_obligatorias == ["pack_personal"]
    assert tipo.habilidades_opcionales == ["pack_calendar"]
    assert tipo.habilidades_transversales == ["pack_knowledge"]
    assert tipo.procedimientos_por_defecto == [
        PROCEDIMIENTO,
        "pack_personal.cambiar_recordatorio",
        "pack_personal.cancelar_recordatorio",
    ]
    assert tipo.playbooks_por_defecto == ["personal"]


def test_la_persona_no_es_un_lead_y_ninguna_palabra_clave_la_enruta(tipo) -> None:
    """El Coordinador es uno para todas las conexiones: una regla por palabra clave mandaría clientes de una
    conexión pública a este agente (revisión del arquitecto, ADR-0228 §9)."""
    assert tipo.captar_leads is False
    assert tipo.reglas == []


def test_el_catalogo_valida_y_el_procedimiento_pasa_el_linter(modulos) -> None:
    errores = validar_catalogo(modulos)
    assert [e for e in errores if "personal" in str(e)] == []
    procedimiento = next(p for p in cargar("pack_personal") if p.id == PROCEDIMIENTO)
    # Versión 2.1.0 (HU-PERS-06: anota con confirmación; HU-PERS-07: hora del aviso). El agente lo declara con `^2.0`
    # (core/releases/procedimientos.py); las releases congeladas con 1.0.0 siguen con su copia.
    assert procedimiento.version == "2.1.0"


def test_la_accion_que_escribe_va_en_la_misma_etapa_que_la_confirmacion() -> None:
    """HU-PERS-06: una etapa «confirmar» sin acción no protege nada; el motor confirma la acción de la etapa."""
    datos = json.loads((PACK / "procedures" / "crear_recordatorio.json").read_text(encoding="utf-8"))
    anotar = next(e for e in datos["stages"] if "pers_crear_recordatorio" in e["actions"])
    assert anotar["confirmation"] == "interactive_button"
    assert all(e["actions"] == [] for e in datos["stages"] if e is not anotar)


def test_la_plantilla_trae_un_guion_corto_y_valido() -> None:
    plantilla = load_plantilla("personal")
    assert 1 <= len(plantilla.preguntas) <= 8
    assert len(plantilla.preguntas) + 4 <= 10
    assert plantilla.habilidades == ["pack_personal"]


# --------------------------------------------------------------------------- playbook
def test_el_playbook_sirve_a_una_persona_y_no_vende_ni_cobra() -> None:
    """Gherkin «Playbook»: vive en el pack (nunca en código), cabe en 8 KB y habla de una sola persona."""
    texto = PLAYBOOK.read_text(encoding="utf-8")
    assert len(texto.encode("utf-8")) <= 8 * 1024
    minuscula = texto.lower()
    assert "una sola persona" in minuscula
    assert re.search(r"no vend", minuscula) and re.search(r"no cobr", minuscula)


def test_no_hay_prompts_del_asistente_en_el_codigo_del_pack() -> None:
    codigo = "\n".join(p.read_text(encoding="utf-8") for p in (PACK / "pack_personal").glob("*.py"))
    assert "eres " not in codigo.lower() and "tu rol" not in codigo.lower()


# --------------------------------------------------------------------------- independencia y contratos
def test_el_pack_no_importa_de_otro_pack() -> None:
    """Invariante 5: solo depende del core."""
    for archivo in (PACK / "pack_personal").glob("*.py"):
        for linea in archivo.read_text(encoding="utf-8").splitlines():
            if linea.startswith(("import ", "from ")):
                assert not re.match(r"(?:from|import)\s+pack_(?!personal)", linea), (archivo.name, linea)


def test_pack_personal_esta_en_los_contratos_de_importlinter() -> None:
    texto = (RAIZ / ".importlinter").read_text(encoding="utf-8")
    assert texto.count("pack_personal") >= 2


def test_los_contratos_compartidos_no_cambian() -> None:
    """Gherkin «Sin contratos»: `agentspec/3` y `kernelspec/1` no saben de este pack. Su forma la congela
    `test_contracts_congelados.py`; comparar con `origin/develop` dependía del día en que corriera."""
    from agentcore_contracts import AgentSpecV3, KernelSpec

    assert AgentSpecV3.model_fields["contract"].default == "agentspec/3"
    assert KernelSpec.model_fields["contract"].default == "kernelspec/1"
    for archivo in (RAIZ / "packages" / "contracts").rglob("*.py"):
        assert "pack_personal" not in archivo.read_text(encoding="utf-8"), archivo.name


def test_el_modulo_se_registra_con_su_entry_point() -> None:
    texto = (PACK / "pyproject.toml").read_text(encoding="utf-8")
    assert 'pack_personal = "pack_personal.module:PersonalModule"' in texto
    assert sys.version_info >= (3, 12)
