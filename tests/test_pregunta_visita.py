"""¿El mensaje del agente ya le preguntó al cliente por esta visita? (adenda 2026-12-22 de ADR-0050)."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from pack_inmobiliario.pregunta_visita import Inmuebles, reconoce

BOGOTA = ZoneInfo("America/Bogota")
TITULO = "Apartamento con balcón y vista a la ciudad en Palermo"
MARTES_6 = datetime(2026, 12, 22, 18, 0, tzinfo=BOGOTA)
MIERCOLES_11 = datetime(2026, 12, 23, 11, 0, tzinfo=BOGOTA)
UNICO = Inmuebles(TITULO, 1, [])
VARIOS = Inmuebles(TITULO, 1, ["Casa en Chipre", "Apartamento en Milán"])
# El mensaje real de la prueba del chat web (2026-12-22): el cliente dijo «Sí» y se le volvió a preguntar.
REAL = "Perfecto, el martes 22 de diciembre a las 6:00 p. m.\n\n¿Confirmas la visita al apartamento 1 ese día a esa hora?"


@pytest.mark.parametrize(
    ("texto", "inmuebles"),
    [
        (REAL, UNICO),
        (REAL, VARIOS),
        ("La visita al apartamento 1 sería el martes 22 de diciembre a las 6:00 p. m. ¿La agendo así?", UNICO),
        (f"Visita a *{TITULO}*: martes 22 de diciembre, 6 pm. ¿Confirmas?", VARIOS),
        (f"¿Te agendo la visita a {TITULO} el martes 22 de diciembre a las 6:00 p.m.? 😊", VARIOS),
    ],
)
def test_reconoce_la_pregunta_por_agendar(texto: str, inmuebles: Inmuebles) -> None:
    assert reconoce(texto, "agendar", inmuebles, debe=[MARTES_6])


@pytest.mark.parametrize(
    "texto",
    [
        REAL.replace("6:00 p. m.", "7:00 p. m."),
        REAL.replace("6:00 p. m.", "6:00 a. m."),
        REAL.replace("22 de diciembre", "23 de diciembre"),
        REAL.replace("martes", "miércoles"),
        REAL.replace("apartamento 1", "apartamento 2"),
        REAL.replace("al apartamento 1", "a la Casa en Chipre"),
        REAL.replace("al apartamento 1 ", ""),  # con varios mostrados no dice cuál
        REAL.replace("6:00 p. m.", "6 de la tarde"),  # no se lee: pregunta el sistema
        REAL.replace(" a las 6:00 p. m.", ""),
        REAL.replace("ese día a esa hora?", "o prefieres otra hora?"),
        REAL.replace("¿Confirmas", "¿Te queda bien o no? ¿Confirmas"),
        REAL.replace("¿Confirmas la visita al apartamento 1 ese día a esa hora?", "Visita al apartamento 1. ¿Me confirmas tu teléfono?"),
        REAL.replace("¿Confirmas la visita", "¿Cancelo la visita"),
        REAL.replace("¿Confirmas la visita", "¿Confirmas el cambio de la visita"),
        REAL + " También a las 7:00 p. m. hay espacio.",
        "El apartamento 1 tiene 3 habitaciones. ¿Te gustaría visitarlo?",
        REAL.replace("?", "."),
        "",
    ],
)
def test_ante_la_duda_no_la_reconoce(texto: str) -> None:
    assert not reconoce(texto, "agendar", VARIOS, debe=[MARTES_6])


@pytest.mark.parametrize(
    "pregunta",
    ["¿Quieres ver fotos antes de agendar?", "¿Ya tienes agendado algo ese día?", "¿Prefieres que agendemos después?",
     "¿Te gustaría que agende la visita?", "¿Confirmas si tienes mascotas para la visita?", "¿La visita la agendo a tu nombre?"],
)
def test_otra_pregunta_que_menciona_agendar_no_cuenta(pregunta: str) -> None:
    texto = f"Tengo libre el martes 22 de diciembre a las 6:00 p. m. para el apartamento 1. {pregunta}"
    assert not reconoce(texto, "agendar", UNICO, debe=[MARTES_6])


def test_un_titulo_dentro_de_otro_no_confirma_el_corto() -> None:
    corto, largo = "Apartamento en Palermo", "Apartamento en Palermo Grande"
    texto = f"¿Confirmas la visita al {largo} el martes 22 de diciembre a las 6:00 p. m.?"
    assert not reconoce(texto, "agendar", Inmuebles(corto, 1, [largo]), debe=[MARTES_6])
    assert reconoce(texto, "agendar", Inmuebles(largo, 2, [corto]), debe=[MARTES_6])
    # Aunque el largo no esté entre los mostrados: sobra una palabra en la pregunta.
    assert not reconoce(texto, "agendar", Inmuebles(corto, 1, []), debe=[MARTES_6])


def test_con_uno_solo_mostrado_tambien_tiene_que_decir_cual() -> None:
    for texto in (
        "La visita sería el martes 22 de diciembre a las 6:00 p. m. ¿La agendo así?",
        "Opción 1: martes 22 de diciembre a las 6:00 p. m. ¿Confirmas la visita?",
        "¿Confirmas la visita a la Casa en Laureles el martes 22 de diciembre a las 6:00 p. m.?",
    ):
        assert not reconoce(texto, "agendar", UNICO, debe=[MARTES_6])


def test_la_lista_de_horarios_no_es_una_confirmacion() -> None:
    lista = "1. Martes 22 de diciembre, 6:00 p. m.\n2. Miércoles 23 de diciembre, 11:00 a. m.\n\n¿Agendo la visita?"
    assert not reconoce(lista, "agendar", UNICO, debe=[MARTES_6])


def test_reprogramar_dice_la_hora_nueva_y_puede_decir_la_vieja() -> None:
    texto = "Paso tu visita del martes 22 de diciembre a las 6:00 p. m. al miércoles 23 de diciembre a las 11:00 a. m. ¿Confirmas el cambio?"
    por_fecha = Inmuebles(TITULO, None, [], por_la_fecha=True)
    assert reconoce(texto, "reprogramar", por_fecha, debe=[MARTES_6, MIERCOLES_11])
    assert not reconoce(texto, "reprogramar", Inmuebles(TITULO, None, []), debe=[MIERCOLES_11], puede=[MARTES_6])
    texto = texto.replace("tu visita", f"tu visita a {TITULO}")
    assert reconoce(texto, "reprogramar", UNICO, debe=[MIERCOLES_11], puede=[MARTES_6])
    solo_vieja = "Cambio tu visita del martes 22 de diciembre a las 6:00 p. m. ¿Confirmas el cambio?"
    assert not reconoce(solo_vieja, "reprogramar", UNICO, debe=[MIERCOLES_11], puede=[MARTES_6])
    assert not reconoce(texto, "agendar", UNICO, debe=[MIERCOLES_11], puede=[MARTES_6])


def test_un_titulo_con_numero_no_se_confunde_con_la_lista() -> None:
    # «Apartamento 1» es el título del segundo: el cliente pudo entender el primero de la lista.
    texto = REAL.replace("al apartamento 1", "al Apartamento 1")
    assert not reconoce(texto, "agendar", Inmuebles("Apartamento 1", 2, ["Casa en Chipre"]), debe=[MARTES_6])
    assert not reconoce(texto, "agendar", Inmuebles("Casa en Chipre", 1, ["Apartamento 1"]), debe=[MARTES_6])


def test_cancelar_siempre_pregunta_el_sistema() -> None:
    from pack_inmobiliario.skills_visitas import VisitasSkill

    con = {t.name for t in VisitasSkill().get_tools() if t.ya_preguntada is not None}
    assert con == {"inmo_agendar_visita", "inmo_reprogramar_visita"}
    assert all(t.sensible for t in VisitasSkill().get_tools() if t.name in con)
