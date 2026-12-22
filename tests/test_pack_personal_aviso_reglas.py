"""Reglas puras del aviso de un recordatorio (HU-PERS-07): hora, límite del aviso previo y cuándo toca."""

from __future__ import annotations

from datetime import UTC, date, datetime, time
from zoneinfo import ZoneInfo

import pytest
from pack_personal import reglas

BOG = ZoneInfo("America/Bogota")


@pytest.mark.parametrize(("valor", "esperada"), [(None, time(8, 0)), ("", time(8, 0)), ("17:30", time(17, 30)), ("7:05", time(7, 5))])
def test_hora(valor: str | None, esperada: time) -> None:
    assert reglas.hora(valor) == esperada


@pytest.mark.parametrize("valor", ["25:00", "8", "a las 5", "08:00+05:00"])
def test_hora_invalida(valor: str) -> None:
    with pytest.raises(reglas.ReglaError):
        reglas.hora(valor)


@pytest.mark.parametrize(("recurrencia", "maximo"), [("semanal", 6), ("mensual", 27), ("anual", 60), ("ninguna", 60)])
def test_el_aviso_previo_es_menor_que_la_repeticion(recurrencia: str, maximo: int) -> None:
    reglas.cabe_aviso(maximo, recurrencia)
    if maximo < 60:
        with pytest.raises(reglas.ReglaError):
            reglas.cabe_aviso(maximo + 1, recurrencia)


def test_momento_del_aviso_en_la_zona_del_negocio() -> None:
    momento = reglas.momento(date(2027, 1, 10), time(8, 0), 3, BOG)
    assert momento == datetime(2027, 1, 7, 13, 0, tzinfo=UTC)


def test_toca_dentro_de_las_24_horas_y_una_sola_vez() -> None:
    m = datetime(2027, 1, 7, 13, 0, tzinfo=UTC)
    assert reglas.toca(m, avisado_para=None, ahora=m)
    assert reglas.toca(m, avisado_para=None, ahora=m.replace(hour=23))
    assert not reglas.toca(m, avisado_para=None, ahora=m.replace(hour=12))
    assert not reglas.toca(m, avisado_para=None, ahora=m.replace(day=8))
    assert not reglas.toca(m, avisado_para=m, ahora=m)


def test_avanza_solo_tras_avisar_o_vencer_el_plazo() -> None:
    # 23:50 de Bogotá: a la medianoche la fecha ya pasó, pero el aviso sigue pendiente.
    fecha, m = date(2027, 1, 10), reglas.momento(date(2027, 1, 10), time(23, 50), 0, BOG)
    ahora = datetime(2027, 1, 11, 5, 5, tzinfo=UTC)
    hoy = date(2027, 1, 11)
    assert reglas.avanzar(fecha, "semanal", 10, momento_=m, avisado_para=None, ahora=ahora, hoy=hoy) == fecha
    assert reglas.avanzar(fecha, "semanal", 10, momento_=m, avisado_para=m, ahora=ahora, hoy=hoy) == date(2027, 1, 17)


def test_avanzar_salta_las_ocurrencias_perdidas_sin_quedarse_en_el_pasado() -> None:
    fecha = date(2027, 1, 1)
    m = reglas.momento(fecha, time(8, 0), 0, BOG)
    nueva = reglas.avanzar(
        fecha, "mensual", 1, momento_=m, avisado_para=None,
        ahora=datetime(2027, 4, 15, tzinfo=UTC), hoy=date(2027, 4, 15),
    )
    assert nueva == date(2027, 5, 1)
    sin_repetir = reglas.avanzar(fecha, "ninguna", 1, momento_=m, avisado_para=m, ahora=datetime(2027, 4, 15, tzinfo=UTC), hoy=date(2027, 4, 15))
    assert sin_repetir == fecha
