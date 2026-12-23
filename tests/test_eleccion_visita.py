"""¿Qué horario eligió el cliente? (segunda adenda 2026-12-22 de ADR-0050)."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from pack_inmobiliario.eleccion_visita import horario_elegido
from pack_inmobiliario.visitas import etiqueta, titulo_fila

BOGOTA = ZoneInfo("America/Bogota")
HORARIOS = [
    datetime(2026, 12, 23, 11, 0, tzinfo=BOGOTA),  # miércoles
    datetime(2026, 12, 23, 15, 0, tzinfo=BOGOTA),
    datetime(2026, 12, 24, 11, 0, tzinfo=BOGOTA),  # jueves
    datetime(2026, 12, 24, 16, 30, tzinfo=BOGOTA),
]
LISTA = "Estos son los horarios:\n" + "\n".join(f"{n}. {etiqueta(h)}" for n, h in enumerate(HORARIOS, start=1))
FILAS = "Estos son los horarios:\n" + "\n".join(f"{n}. {titulo_fila(h)}" for n, h in enumerate(HORARIOS, start=1))


@pytest.mark.parametrize("ofrecido", [LISTA, FILAS])
@pytest.mark.parametrize(
    ("respuesta", "numero"),
    [
        ("El primer horario", 1),  # lo que escribió el cliente en la prueba real
        ("1", 1),
        ("la opción 2, por favor", 2),
        ("El tercero 😊", 3),
        ("miércoles a las 11", 1),
        ("el jueves 24 de diciembre a las 11:00 a. m.", 3),
        ("jueves 24 a las 4:30", 4),
        ("a las 3 de la tarde me queda bien", 2),
        ("Perfecto, a las 4:30 pm", 4),
        (titulo_fila(HORARIOS[1]), 2),  # el toque de la fila llega con su título
    ],
)
def test_una_eleccion_clara(ofrecido: str, respuesta: str, numero: int) -> None:
    assert horario_elegido(respuesta, ofrecido, HORARIOS) == numero


@pytest.mark.parametrize(
    "respuesta",
    [
        "", "Sí", "gracias", "5", "0", "23", "1 o 2", "a las 11", "el miércoles", "el jueves a las 3 pm", "a las 11 pm",
        "el segundo del jueves", "¿el primero?", "el primero no", "mañana a las 11", "el primero, ¿aceptan mascotas?",
        "el primero pero más tarde", "el primer apartamento", "no me sirve el 1", "cancela el 1", "1 " + "por favor " * 20,
    ],
)  # fmt: skip
def test_ante_la_duda_sigue_el_agente(respuesta: str) -> None:
    assert horario_elegido(respuesta, LISTA, HORARIOS) is None


def test_un_numero_que_tambien_es_un_dia_ofrecido_no_se_adivina() -> None:
    horarios = [datetime(2027, 1, d, 10, 0, tzinfo=BOGOTA) for d in (4, 2)]
    lista = "\n".join(f"{n}. {etiqueta(h)}" for n, h in enumerate(horarios, start=1))
    assert horario_elegido("el 2", lista, horarios) is None
    assert horario_elegido("el 1", lista, horarios) == 1
    for posicion in ("2", "opción 2", "el segundo", "el segundo horario"):
        assert horario_elegido(posicion, lista, horarios) == 2


def test_a_principio_de_mes_el_primer_horario_sigue_siendo_el_primero() -> None:
    horarios = [datetime(2027, 1, d, 10, 0, tzinfo=BOGOTA) for d in (4, 1)]
    lista = "\n".join(f"{n}. {etiqueta(h)}" for n, h in enumerate(horarios, start=1))
    assert horario_elegido("El primer horario", lista, horarios) == horario_elegido("1", lista, horarios) == 1
    assert horario_elegido("el primero", lista, horarios) is None  # ¿el horario 1 o el 1 de enero?


def test_solo_cuenta_si_lo_ultimo_que_leyo_fue_esa_lista() -> None:
    assert horario_elegido("1", "¿Quieres ver fotos?", HORARIOS) is None
    assert horario_elegido("1", "1. Apartamento en Palermo\n2. Casa en Chipre", HORARIOS) is None
    # Dos listas en el mismo mensaje: «1» no dice cuál.
    assert horario_elegido("1", LISTA + "\n1. Apartamento en Palermo", HORARIOS) is None
    assert horario_elegido("miércoles a las 11", LISTA + "\n1. Apartamento en Palermo", HORARIOS) == 1
    # Sin numerar no se sabe el orden, pero la hora sí se entiende.
    sin_numeros = "Tengo el miércoles 23 de diciembre a las 11:00 a. m."
    assert horario_elegido("1", sin_numeros, HORARIOS) is None
    assert horario_elegido("miércoles a las 11", sin_numeros, HORARIOS) == 1


@pytest.mark.parametrize("campo", ["texto_preguntar_visita", "texto_preguntar_cambio_visita"])
def test_la_pregunta_configurada_nombra_lo_que_se_confirma(campo: str) -> None:
    from pack_inmobiliario.config import InmobiliarioConfig

    with pytest.raises(ValueError, match="fecha"):
        InmobiliarioConfig(**{campo: "¿Confirmas la visita a {inmueble} a las {hora}?"})
