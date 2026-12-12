"""Visitas con el asesor del inmueble (HU-INMO-19): lo que no necesita base de datos.

Formato de fechas, reparto de horarios, elección por número de entre los OFRECIDOS y el contrato de las cuatro tools
(ningún id como argumento, las que escriben piden confirmación)."""

from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest
from pack_inmobiliario import visitas
from pack_inmobiliario.config import InmobiliarioConfig
from pack_inmobiliario.skills_visitas import VisitasSkill

BOGOTA = ZoneInfo("America/Bogota")


def _h(dia: int, hora: int, minuto: int = 0) -> datetime:
    return datetime(2026, 12, dia, hora, minuto, tzinfo=BOGOTA)


# ------------------------------------------------------------------------------------------------ texto
def test_la_fecha_y_la_hora_salen_en_espanol_de_colombia() -> None:
    sabado = _h(12, 10)
    assert visitas.fecha_texto(sabado) == "sábado 12 de diciembre"
    assert visitas.hora_texto(sabado) == "10:00 a. m."
    assert visitas.hora_texto(_h(12, 15, 30)) == "3:30 p. m."
    assert visitas.hora_texto(_h(12, 12)) == "12:00 p. m." and visitas.hora_texto(_h(12, 0)) == "12:00 a. m."
    assert visitas.etiqueta(sabado) == "sábado 12 de diciembre a las 10:00 a. m."


@pytest.mark.parametrize("hora", [0, 9, 10, 12, 15, 23])
def test_el_titulo_de_la_fila_cabe_en_whatsapp(hora: int) -> None:
    assert len(visitas.titulo_fila(_h(28, hora, 30))) <= 24
    assert visitas.titulo_fila(_h(12, 10)) == "Sáb 12 dic · 10:00 a. m."


# ------------------------------------------------------------------------------------------------ horarios
def test_repartir_limita_por_dia_y_en_total_y_conserva_el_orden() -> None:
    libres = [_h(14, h) for h in (15, 9, 10, 11, 12)] + [_h(15, 9), _h(15, 10), _h(16, 9)]
    elegidos = visitas.repartir(libres, 6)
    assert elegidos == [_h(14, 9), _h(14, 10), _h(14, 11), _h(15, 9), _h(15, 10), _h(16, 9)]
    assert visitas.repartir(libres, 2) == [_h(14, 9), _h(14, 10)]
    assert visitas.repartir([], 5) == []


def test_elegir_horario_solo_acepta_el_numero_de_uno_ofrecido() -> None:
    ofrecidos = [_h(14, 9), _h(14, 10), _h(15, 9)]
    assert visitas.elegir_horario(ofrecidos, 1) == _h(14, 9)
    assert visitas.elegir_horario(ofrecidos, "3") == _h(15, 9)
    for malo in (0, 4, -1, "10:00", "2026-12-14T09:00", None, True, 1.5e9, [1]):
        assert visitas.elegir_horario(ofrecidos, malo) is None, malo
    assert visitas.elegir_horario([], 1) is None


def test_las_alternativas_de_un_choque_pasan_a_ser_lo_ofrecido() -> None:
    ahora = datetime(2026, 12, 14, 8, 0, tzinfo=UTC)  # 03:00 en Bogotá
    alternativas = {
        "fecha": "2026-12-14",
        "horarios_libres": ["09:00", "11:00", "basura"],
        "proximos_dias": [{"fecha": "2026-12-15", "horarios_libres": ["10:00"]}, {"fecha": "no-es-fecha", "horarios_libres": ["10:00"]}],
    }
    assert visitas.desde_alternativas(alternativas, BOGOTA, ahora) == [_h(14, 9), _h(14, 11), _h(15, 10)]
    # Lo que ya pasó no se ofrece.
    tarde = datetime(2026, 12, 14, 17, 0, tzinfo=UTC)  # 12:00 en Bogotá
    assert visitas.desde_alternativas(alternativas, BOGOTA, tarde) == [_h(15, 10)]
    assert visitas.desde_alternativas({}, BOGOTA, ahora) == []


def test_el_rango_se_recorta_a_la_ventana_configurada() -> None:
    config = InmobiliarioConfig(dias_ventana_visitas=7)
    desde, hasta = visitas._rango(config, "2000-01-01", "2999-01-01")
    assert desde <= hasta and (hasta - desde).days <= 7
    desde2, hasta2 = visitas._rango(config, "basura", None)
    assert desde2 <= hasta2


# ------------------------------------------------------------------------------------------------ contrato de las tools
def _tools() -> dict[str, object]:
    return {t.name: t for t in VisitasSkill().get_tools()}


def test_las_cuatro_tools_de_visitas() -> None:
    assert sorted(_tools()) == [
        "inmo_agendar_visita",
        "inmo_cancelar_visita",
        "inmo_disponibilidad_visita",
        "inmo_reprogramar_visita",
    ]


def test_ninguna_tool_recibe_ids_del_contexto_ni_de_un_inmueble() -> None:
    for tool in _tools().values():
        props = set(tool.parameters["properties"])  # type: ignore[attr-defined]
        assert not props & {"customer_id", "conversation_id", "tenant_id", "inmueble_id", "visita_id", "asesor_admin_id", "inicio", "referencia"}


def test_agendar_reprogramar_y_cancelar_piden_confirmacion_y_la_consulta_no() -> None:
    tools = _tools()
    for nombre in ("inmo_agendar_visita", "inmo_reprogramar_visita", "inmo_cancelar_visita"):
        assert tools[nombre].sensible is True and tools[nombre].side_effects is True  # type: ignore[attr-defined]
    assert tools["inmo_disponibilidad_visita"].sensible is False  # type: ignore[attr-defined]
    # La que cancela una cita del asesor no se deshace desde el chat (ADR-0207 §2).
    assert tools["inmo_cancelar_visita"].side_effect == "irreversible"  # type: ignore[attr-defined]


def test_el_horario_es_un_numero_nunca_una_hora() -> None:
    for nombre in ("inmo_agendar_visita", "inmo_reprogramar_visita"):
        assert _tools()[nombre].parameters["properties"]["horario"]["type"] == "integer"  # type: ignore[attr-defined]


def test_los_textos_al_cliente_declaran_sus_variables_y_son_de_whatsapp() -> None:
    campos = InmobiliarioConfig.model_fields
    esperadas = {
        "texto_visita_confirmada": {"{inmueble}", "{fecha}", "{hora}", "{direccion}"},
        "texto_visita_confirmada_sin_direccion": {"{inmueble}", "{fecha}", "{hora}"},
        "texto_visita_reprogramada": {"{inmueble}", "{fecha}", "{hora}"},
        "texto_visita_cancelada": {"{inmueble}", "{fecha}", "{hora}"},
    }
    for nombre, variables in esperadas.items():
        texto = campos[nombre].default
        assert all(v in texto for v in variables), nombre
        assert (campos[nombre].json_schema_extra or {}).get("mensaje") == "whatsapp", nombre  # type: ignore[union-attr]
    assert "{direccion}" not in InmobiliarioConfig().texto_visita_confirmada_sin_direccion


def test_la_confirmacion_pone_la_fecha_la_hora_y_la_direccion_en_la_zona_del_negocio() -> None:
    config = InmobiliarioConfig()
    utc = datetime(2026, 12, 12, 15, 0, tzinfo=UTC)  # 10:00 en Bogotá
    texto = visitas._confirmacion(config, config.texto_visita_confirmada, "Apto 2H", utc, direccion="Cl. 72 #10-34")
    assert "sábado 12 de diciembre a las 10:00 a. m." in texto and "Cl. 72 #10-34" in texto and "{" not in texto
