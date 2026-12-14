"""HU-GTM-02 / ADR-0229 adenda: horario legal de contacto del marketing (lógica pura, sin base de datos)."""

from __future__ import annotations

from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import pytest

from core import horario_contacto as hc

BOGOTA = ZoneInfo("America/Bogota")


def _bogota(y, m, d, hh, mm=0) -> datetime:
    return datetime(y, m, d, hh, mm, tzinfo=BOGOTA)


@pytest.mark.parametrize(
    ("instante", "esperado"),
    [
        (_bogota(2026, 12, 15, 6, 59), False),  # martes, un minuto antes de abrir
        (_bogota(2026, 12, 15, 7, 0), True),  # abre a las 7:00
        (_bogota(2026, 12, 15, 18, 59), True),
        (_bogota(2026, 12, 15, 19, 0), False),  # el `to` está excluido
        (_bogota(2026, 12, 14, 12, 0), True),  # lunes
        (_bogota(2026, 12, 19, 7, 59), False),  # sábado: abre a las 8
        (_bogota(2026, 12, 19, 8, 0), True),
        (_bogota(2026, 12, 19, 14, 59), True),
        (_bogota(2026, 12, 19, 15, 0), False),  # sábado cierra a las 15
        (_bogota(2026, 12, 20, 10, 0), False),  # domingo
    ],
)
def test_ventana_semanal(instante, esperado) -> None:
    assert hc.en_horario_de_contacto(instante, "America/Bogota") is esperado


def test_festivos_de_colombia_2026() -> None:
    f = hc.festivos_co(2026)
    # fijos
    assert {date(2026, 1, 1), date(2026, 5, 1), date(2026, 7, 20), date(2026, 8, 7), date(2026, 12, 8), date(2026, 12, 25)} <= f
    # trasladados al lunes siguiente (Ley 51 de 1983)
    assert date(2026, 1, 12) in f and date(2026, 1, 6) not in f  # Reyes (martes 6 → lunes 12)
    assert date(2026, 3, 23) in f  # San José (jueves 19 → lunes 23)
    assert date(2026, 6, 29) in f  # San Pedro y San Pablo (ya es lunes)
    assert date(2026, 10, 12) in f
    # Semana Santa y los que dependen de la Pascua (Pascua 2026: 5 de abril)
    assert {date(2026, 4, 2), date(2026, 4, 3)} <= f
    assert date(2026, 5, 18) in f  # Ascensión
    assert date(2026, 6, 8) in f  # Corpus Christi
    assert date(2026, 6, 15) in f  # Sagrado Corazón
    assert date(2026, 12, 9) not in f


def test_un_festivo_entre_semana_no_abre() -> None:
    assert not hc.en_horario_de_contacto(_bogota(2026, 12, 8, 10), "America/Bogota")  # martes festivo
    assert not hc.en_horario_de_contacto(_bogota(2026, 12, 25, 10), "America/Bogota")  # viernes festivo
    assert hc.en_horario_de_contacto(_bogota(2026, 12, 9, 10), "America/Bogota")  # el día siguiente sí


def test_la_ventana_se_evalua_en_la_zona_del_negocio() -> None:
    # 13:00 UTC del martes 15 de diciembre: 8:00 en Bogotá (abierto) y 14:00 en Madrid, pero con zona de Tokio es 22:00.
    utc = datetime(2026, 12, 15, 13, 0, tzinfo=UTC)
    assert hc.en_horario_de_contacto(utc, "America/Bogota")
    assert not hc.en_horario_de_contacto(utc, "Asia/Tokyo")
    # 03:00 UTC del martes = lunes 22:00 en Bogotá: cerrado aunque en UTC sea martes de madrugada
    assert not hc.en_horario_de_contacto(datetime(2026, 12, 15, 3, 0, tzinfo=UTC), "America/Bogota")
    # 00:30 UTC del domingo = sábado 19:30 en Bogotá (cerrado), y 12:00 UTC del domingo = domingo en Bogotá
    assert not hc.en_horario_de_contacto(datetime(2026, 12, 20, 12, 0, tzinfo=UTC), "America/Bogota")


def test_zona_invalida_o_vacia_cae_a_bogota() -> None:
    utc = datetime(2026, 12, 15, 15, 0, tzinfo=UTC)  # 10:00 en Bogotá
    assert hc.en_horario_de_contacto(utc, None)
    assert hc.en_horario_de_contacto(utc, "No/Existe")
    assert hc.en_horario_de_contacto(utc, "")


def test_otro_pais_no_conoce_festivos() -> None:
    assert not hc.es_festivo(date(2026, 12, 8), "MX")
    assert hc.es_festivo(date(2026, 12, 8))


@pytest.mark.parametrize(
    ("ahora", "apertura"),
    [
        (_bogota(2026, 12, 15, 10), _bogota(2026, 12, 15, 10)),  # ya abierto: el mismo instante
        (_bogota(2026, 12, 15, 5), _bogota(2026, 12, 15, 7)),  # madrugada: hoy a las 7
        (_bogota(2026, 12, 15, 20), _bogota(2026, 12, 16, 7)),  # noche: mañana a las 7
        (_bogota(2026, 12, 18, 20), _bogota(2026, 12, 19, 8)),  # viernes noche: sábado a las 8
        (_bogota(2026, 12, 19, 16), _bogota(2026, 12, 21, 7)),  # sábado tarde: lunes a las 7 (domingo cerrado)
        (_bogota(2026, 12, 20, 11), _bogota(2026, 12, 21, 7)),  # domingo
        (_bogota(2026, 12, 7, 20), _bogota(2026, 12, 9, 7)),  # lunes 7 noche: el martes 8 es festivo
        (_bogota(2026, 12, 24, 20), _bogota(2026, 12, 26, 8)),  # jueves noche: viernes 25 festivo → sábado 8:00
    ],
)
def test_proxima_apertura(ahora, apertura) -> None:
    resultado = hc.proxima_apertura(ahora, "America/Bogota")
    assert resultado == apertura
    assert resultado.utcoffset().total_seconds() == 0  # siempre UTC
    assert hc.en_horario_de_contacto(resultado, "America/Bogota")


def test_proxima_apertura_respeta_la_zona() -> None:
    # 02:00 UTC del miércoles = martes 21:00 en Bogotá → abre el miércoles 7:00 Bogotá = 12:00 UTC
    r = hc.proxima_apertura(datetime(2026, 12, 16, 2, 0, tzinfo=UTC), "America/Bogota")
    assert r == datetime(2026, 12, 16, 12, 0, tzinfo=UTC)


@pytest.mark.asyncio
async def test_diferir_hasta_usa_el_reloj_y_la_zona_del_negocio(monkeypatch) -> None:
    async def _zona(_tid=None):
        return BOGOTA

    monkeypatch.setattr(hc, "zona_del_negocio", _zona)
    monkeypatch.setattr(hc, "ahora_utc", lambda: datetime(2026, 12, 15, 15, 0, tzinfo=UTC))  # 10:00 Bogotá
    assert await hc.diferir_hasta() is None
    monkeypatch.setattr(hc, "ahora_utc", lambda: datetime(2026, 12, 16, 2, 0, tzinfo=UTC))  # martes 21:00
    assert await hc.diferir_hasta() == datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
