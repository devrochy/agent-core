"""Qué le falta a una dirección para poder entregar (`pack_commerce.direccion_entrega`). Direcciones inventadas."""

from __future__ import annotations

import pytest
from pack_commerce.direccion_entrega import que_le_falta, que_pedir


@pytest.mark.parametrize("direccion", [
    "Carrera 10 #20-30, edificio Mirador Real",  # el caso: se nombra el edificio y no el apartamento
    "Carrera 10 20 30 edificio Mirador Real, Manizales",
    "Edificio Mirador Real, carrera 10 # 20-30",
    "Calle 5 # 6-7 conjunto cerrado Los Pinos",
    "Calle 5 # 6-7 unidad residencial Los Pinos",
    "Calle 5 # 6-7, Unidad Los Pinos",
    "Cra 5 # 6-7 torre 2",
    "Cra 5 # 6-7 conjunto Los Pinos torre 2",
    "Cra 5 # 6-7 bloque B",
    "Cra 5 # 6-7 condominio El Lago casa",
    "Avenida Santander 45-10 edif. Mirador",
    "Avenida Santander 45 edificio Mirador",
    "Calle 5 # 6-7 edificio Mirador, frente al parque",
    "Calle 5 # 6-7 torres de Milán",
])
def test_un_edificio_o_conjunto_sin_apartamento_no_alcanza(direccion: str) -> None:
    assert que_le_falta(direccion) == ("unidad",)


@pytest.mark.parametrize("direccion", [
    "Carrera 10 #20-30, edificio Mirador Real, apartamento 1201",
    "Carrera 10 #20-30, edificio Mirador Real, 1201, Manizales",  # contestó solo el número
    "Carrera 10 #20-30 apto 1201 edificio Mirador",
    "Carrera 10 #20-30 ed. Mirador apto. 1201",
    "Cra 5 # 6-7 conjunto Los Pinos torre 2 apto 301",
    "Cra 5 # 6-7 conjunto Los Pinos torre 2, 301",
    "Cra 5 # 6-7 torre B int 4",
    "Calle 5 # 6-7 conjunto Los Pinos casa 12",
    "Calle 5 # 6-7 condominio El Lago casa B",
    "Calle 5 # 6-7 edificio Mirador piso 3",
    "Calle 5 # 6-7 edificio Mirador oficina #402",
    "Calle 5 # 6-7 edificio Mirador apartamento mil doscientos uno",
    "Calle 5 # 6-7 edificio Mirador, penthouse",
    # el cliente dice que no hay, o dónde dejarlo
    "Calle 5 # 6-7 edificio Mirador, no tiene apartamento",
    "Calle 5 # 6-7 edificio Mirador, sin apartamento",
    "Calle 5 # 6-7 edificio Mirador, es una casa",
    "Calle 5 # 6-7 edificio Mirador, no tiene",  # contestó solo eso
    "Avenida Santander, edificio Mirador, apto 301",  # el edificio ya ubica la casa
    "Calle 5 # 6-7 conjunto Los Pinos, dejar en portería",
    "Calle 5 # 6-7 edificio Mirador, me llaman al llegar",
    # un edificio como seña no es donde vive
    "Calle 5 # 6-7, frente al edificio Mirador",
    "Calle 5 # 6-7 al lado del conjunto Los Pinos",
    "Calle 5 # 6-7 diagonal a la unidad deportiva",
    "Carrera 5 # 6-7 barrio La Torre",
])
def test_con_apartamento_o_con_una_salida_alcanza(direccion: str) -> None:
    assert que_le_falta(direccion) == ()


@pytest.mark.parametrize("direccion", [
    "Calle 1 # 2-3", "Calle 1 # 2-3, Bogotá", "Cl. 68 # 29A-47", "calle 10 # 20-30 en Manizales", "Calle 9 # 8-7", "Cra 13 #93",
    "Calle Ficticia 123", "Carrera 10 20 30", "Cra 7 Bis #10-20 Sur", "Diagonal 15 # 4-20", "Tv 5 # 3-2", "Avenida Santander 45-10",
    "Calle 5 casa 12", "Calle 50 frente al parque", "carrera veinticuatro número 65-30",
    "Vereda La Cabaña, finca El Recreo", "Km 5 vía al Magdalena", "Manzana 4 lote 8", "Barrio Centro, casa azul al lado de la iglesia",
    "Conjunto Los Pinos casa 5, barrio La Enea", "La casa de la esquina", "", None,
])
def test_las_direcciones_que_ya_servian_siguen_sirviendo(direccion: str | None) -> None:
    assert que_le_falta(direccion) == ()


@pytest.mark.parametrize(("direccion", "faltan"), [
    ("Calle 50", ("numero",)),
    ("Carrera 24, Manizales", ("numero",)),
    ("Avenida Santander", ("numero",)),
    ("Calle 50 apto 201", ("numero",)),
    ("Calle 50 edificio Mirador", ("unidad",)),
    ("Edificio Mirador Real", ("via", "unidad")),
    ("Edificio Mirador Real apto 1201", ("via",)),
])
def test_sin_calle_o_sin_numero_tampoco_alcanza(direccion: str, faltan: tuple[str, ...]) -> None:
    assert que_le_falta(direccion) == faltan


def test_el_error_cabe_en_lo_que_el_motor_le_muestra_al_modelo() -> None:
    from pack_commerce.procedimientos import _COMO_COMPLETARLA

    from core.kernel.procedures.textos import error_de_resolver

    for faltan in (("via", "unidad"), ("numero",)):
        error = f"Falta {que_pedir(faltan)}. {_COMO_COMPLETARLA}"  # type: ignore[arg-type]
        assert error_de_resolver(error) == error
