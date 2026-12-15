"""HU-CFG-15 (ADR-0223): Cerebro son valores de los agentes nuevos, sin modelos y con nivel de IA por defecto."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from core.agents.base import contenido_base
from core.agents.defaults_negocio import (
    POR_DEFECTO,
    DefaultsDelNegocio,
    a_guardar,
    desde_dict,
    fusionar,
)
from core.api.routers.settings import BrainUpdate, _brain_out, _cerebro_del_payload
from core.config_registro import POR_CLAVE
from core.llm import niveles


def test_el_nivel_por_defecto_es_estandar_y_un_dato_viejo_sigue_valiendo() -> None:
    assert POR_DEFECTO.nivel_ia == "estandar"
    # Un negocio con `agent_defaults` anterior a esta HU no trae el campo.
    assert desde_dict({"persona": {"tone": "formal"}}).nivel_ia == "estandar"
    assert desde_dict(a_guardar(DefaultsDelNegocio(nivel_ia="avanzado"))).nivel_ia == "avanzado"


def test_un_nivel_que_no_existe_no_se_guarda() -> None:
    with pytest.raises(ValidationError):
        fusionar({}, {"nivel_ia": "supremo"})


def test_guardar_el_nivel_no_pisa_lo_demas() -> None:
    guardados = a_guardar(DefaultsDelNegocio(policies={"maxToolCallsPerTurn": 7}))
    nuevo = fusionar(guardados, {"nivel_ia": "avanzado"})
    assert nuevo.nivel_ia == "avanzado" and nuevo.policies.maxToolCallsPerTurn == 7


def test_el_agente_nuevo_nace_con_el_modelo_de_la_plataforma_aunque_haya_uno_guardado() -> None:
    # Un `agent_defaults` viejo con modelos a mano: ya no siembran nada; el nivel de IA fija el modelo al publicar.
    viejo = DefaultsDelNegocio(
        model={"primary": "otro-modelo", "fallback": "respaldo", "router": "razonador", "temperature": 0.7},
        nivel_ia="avanzado",
    )
    modelo = contenido_base(viejo)["model"]
    assert (modelo["primary"], modelo["fallback"], modelo["router"]) == (POR_DEFECTO.model.primary, None, None)
    # La temperatura sí se siembra.
    assert modelo["temperature"] == pytest.approx(0.7)


def test_la_api_no_muestra_modelos_a_nadie_y_trae_el_nivel() -> None:
    viejo = DefaultsDelNegocio(model={"primary": "otro-modelo", "fallback": "x", "router": "y"}, nivel_ia="avanzado")
    salida = _brain_out(viejo)
    assert (salida.model_primary, salida.model_fallback, salida.model_router) == ("", None, None)
    assert salida.nivel_ia == "avanzado"


def test_guardar_ignora_los_modelos_y_el_nivel_solo_si_vino() -> None:
    sin_nivel = BrainUpdate(model_primary="deepseek-v4-pro", model_router="x", model_fallback="y", model_temperature=0.4)
    cambios = _cerebro_del_payload(sin_nivel)
    assert cambios == {"model": {"temperature": 0.4}, "policies": {}}
    con_nivel = BrainUpdate(model_primary="", nivel_ia="avanzado")
    assert _cerebro_del_payload(con_nivel)["nivel_ia"] == "avanzado"


def test_el_nivel_de_la_api_solo_acepta_los_del_mapa() -> None:
    with pytest.raises(ValidationError):
        BrainUpdate(model_primary="", nivel_ia="supremo")  # type: ignore[arg-type]


def test_el_registro_ofrece_el_nivel_y_ningun_modelo() -> None:
    assert {"model_primary", "model_router", "model_fallback"}.isdisjoint(POR_CLAVE)
    opcion = POR_CLAVE["default_nivel_ia"]
    assert [v.valor for v in opcion.valores] == list(niveles.NIVELES)
    assert opcion.por_defecto == POR_DEFECTO.nivel_ia
    assert "deepseek" not in " ".join([opcion.etiqueta, opcion.explicacion, *(v.nota for v in opcion.valores)]).lower()
