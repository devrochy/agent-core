"""Seguimiento post-visita y encuesta (HU-INMO-21): lo que no necesita base de datos."""

from __future__ import annotations

import pytest
from pack_inmobiliario import seguimiento
from pack_inmobiliario.config import InmobiliarioConfig
from pack_inmobiliario.module import AVISOS, InmobiliarioModule
from pack_inmobiliario.skills_visitas import TOOL_ENCUESTA, VisitasSkill


@pytest.mark.parametrize(
    ("valor", "esperado"),
    [(1, 1), (5, 5), ("3", 3), (0, None), (6, None), (-1, None), ("x", None), (None, None), (True, None), (2.5, 2)],
)
def test_la_calificacion_solo_acepta_enteros_de_1_a_5(valor: object, esperado: int | None) -> None:
    assert seguimiento._calificacion(valor) == esperado


@pytest.mark.parametrize(
    ("valor", "esperado"),
    [(True, "me_interesa"), (False, "no_me_interesa"), ("si", None), ("true", None), (1, None), (None, None)],
)
def test_el_interes_solo_acepta_un_booleano(valor: object, esperado: str | None) -> None:
    assert seguimiento._interes(valor) == esperado


def test_la_tool_de_la_encuesta_no_recibe_ids_y_no_pide_confirmacion() -> None:
    tool = next(t for t in VisitasSkill().get_tools() if t.name == TOOL_ENCUESTA)
    assert set(tool.parameters["properties"]) == {"calificacion", "interesa"}  # la visita sale del cliente
    assert not getattr(tool, "sensible", False) and tool.side_effect == "write"
    assert InmobiliarioModule.grupos_de_acciones[TOOL_ENCUESTA] == "visitas"


def test_reprogramar_tras_no_asistir_no_recibe_ids() -> None:
    tools = {t.name: t for t in VisitasSkill().get_tools()}
    for nombre in ("inmo_disponibilidad_visita", "inmo_agendar_visita"):
        props = tools[nombre].parameters["properties"]
        assert props["perdida"]["type"] == "boolean"
        assert not any("id" == p or p.endswith("_id") for p in props)
    assert tools["inmo_agendar_visita"].parameters["required"] == ["horario"]


def test_el_aviso_de_la_encuesta_esta_declarado_con_su_texto_de_respaldo() -> None:
    aviso = next(a for a in AVISOS if a.evento == "inmobiliario.visita_encuesta")
    config = InmobiliarioConfig()
    texto = getattr(config, aviso.texto_respaldo)
    for variable in aviso.variables:
        assert "{" + variable + "}" in texto, variable
    assert InmobiliarioConfig.model_fields[aviso.texto_respaldo].json_schema_extra["mensaje"] == "whatsapp"  # type: ignore[index]
    assert aviso.clave_idempotencia == "{visita_id}"


def test_la_espera_de_la_encuesta_es_de_dos_horas_por_defecto_y_acotada() -> None:
    assert InmobiliarioConfig().horas_encuesta_post_visita == 2
    for malo in (0, 73):
        with pytest.raises(ValueError):
            InmobiliarioConfig(horas_encuesta_post_visita=malo)
