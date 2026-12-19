"""Reglas puras de «gestores en campo» (HU-COB-11): día del negocio, estado y reducción del recorrido."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from pack_cobranza.en_campo import (
    UMBRAL_SIN_SENAL,
    estado_de,
    inicio_del_dia_utc,
    reducir,
)

BOGOTA = ZoneInfo("America/Bogota")
AHORA = datetime(2026, 12, 18, 18, 0, tzinfo=UTC)


def test_el_dia_empieza_a_medianoche_del_negocio() -> None:
    # Medianoche en Bogotá (UTC-5) son las 05:00 UTC.
    assert inicio_del_dia_utc(date(2026, 12, 18), BOGOTA) == datetime(2026, 12, 18, 5, 0, tzinfo=UTC)


def test_a_las_8_pm_de_colombia_sigue_siendo_el_mismo_dia() -> None:
    # 01:00 UTC del 19 = 8 p. m. del 18 en Bogotá: una posición de las 3 p. m. sigue siendo de «hoy».
    ahora = datetime(2026, 12, 19, 1, 0, tzinfo=UTC)
    hoy = ahora.astimezone(BOGOTA).date()
    assert hoy == date(2026, 12, 18)
    tarde = datetime(2026, 12, 18, 20, 0, tzinfo=UTC)  # 3 p. m. en Bogotá
    assert tarde >= inicio_del_dia_utc(hoy, BOGOTA)


def test_reporte_reciente_esta_en_linea() -> None:
    assert estado_de(AHORA - timedelta(seconds=30), AHORA, None) == "en_linea"


def test_sin_reportar_mas_del_umbral_queda_sin_senal() -> None:
    assert estado_de(AHORA - UMBRAL_SIN_SENAL - timedelta(seconds=1), AHORA, None) == "sin_senal"
    assert estado_de(AHORA - timedelta(hours=3), AHORA, None) == "sin_senal"


def test_sin_reporte_de_hoy_no_tiene_jornada() -> None:
    assert estado_de(None, AHORA, None) == "sin_jornada"


def test_cerrar_la_jornada_despues_del_ultimo_reporte() -> None:
    reporte = AHORA - timedelta(minutes=1)
    assert estado_de(reporte, AHORA, reporte + timedelta(seconds=5)) == "sin_jornada"


def test_un_cierre_anterior_no_apaga_una_jornada_nueva() -> None:
    # Cerró a mediodía y volvió a salir: el reporte nuevo manda.
    reporte = AHORA - timedelta(seconds=20)
    assert estado_de(reporte, AHORA, AHORA - timedelta(hours=5)) == "en_linea"



def test_reducir_conserva_extremos_y_respeta_el_maximo() -> None:
    puntos = [(float(i), 0.0) for i in range(1000)]
    visibles = reducir(puntos, 300)
    assert len(visibles) <= 300
    assert visibles[0] == puntos[0] and visibles[-1] == puntos[-1]
    assert reducir(puntos[:10], 300) == puntos[:10]


def test_otra_zona_horaria() -> None:
    # Madrid en invierno es UTC+1: la medianoche local son las 23:00 UTC del día anterior.
    assert inicio_del_dia_utc(date(2026, 12, 18), ZoneInfo("Europe/Madrid")) == datetime(2026, 12, 17, 23, 0, tzinfo=UTC)
