"""HU-INMO-26 · partes puras de los KPIs de la vertical (sin base de datos)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest
from pack_inmobiliario import kpis
from pack_inmobiliario.kpis import DEFINICIONES, KpiError, embudo_desde_llegadas, pct, rango_del_mes

BOGOTA = ZoneInfo("America/Bogota")


def test_pct_redondea_a_un_decimal_y_sin_base_es_none() -> None:
    assert pct(1, 3) == 33.3
    assert pct(2, 3) == 66.7
    assert pct(0, 5) == 0.0
    assert pct(0, 0) is None


def test_el_mes_se_corta_a_medianoche_de_la_zona_del_negocio() -> None:
    desde, hasta = rango_del_mes("2026-10", BOGOTA)
    assert desde == datetime(2026, 10, 1, 5, tzinfo=UTC)
    assert hasta == datetime(2026, 11, 1, 5, tzinfo=UTC)
    # Diciembre cierra en enero del año siguiente.
    assert rango_del_mes("2026-12", BOGOTA)[1] == datetime(2027, 1, 1, 5, tzinfo=UTC)


@pytest.mark.parametrize("malo", ["2026-13", "2026-00", "26-10", "2026/10", "octubre", "", "2026-1"])
def test_un_mes_mal_escrito_se_rechaza(malo: str) -> None:
    with pytest.raises(KpiError) as exc:
        rango_del_mes(malo, BOGOTA)
    assert exc.value.codigo == "mes_invalido"


def _t(dia: int) -> datetime:
    return datetime(2026, 10, dia, tzinfo=UTC)


def test_el_embudo_cuenta_quien_llego_la_conversion_y_la_mediana() -> None:
    a, b, c = (uuid.uuid4() for _ in range(3))
    pasos = {
        p.etapa: p
        for p in embudo_desde_llegadas(
            {
                a: {"nuevo": _t(2), "contactado": _t(3), "visita": _t(5), "oferta": _t(9)},
                b: {"nuevo": _t(2), "contactado": _t(6)},
                c: {"nuevo": _t(2), "cerrado_perdido": _t(3)},  # perdida: no es un peldaño del embudo
            }
        )
    }
    assert "cerrado_perdido" not in pasos
    assert (pasos["nuevo"].entraron, pasos["nuevo"].conversion_pct, pasos["nuevo"].mediana_dias) == (3, None, None)
    assert (pasos["contactado"].entraron, pasos["contactado"].conversion_pct, pasos["contactado"].mediana_dias) == (2, 66.7, 2.5)
    assert (pasos["visita"].entraron, pasos["visita"].conversion_pct, pasos["visita"].mediana_dias) == (1, 50.0, 2.0)
    assert (pasos["oferta"].entraron, pasos["oferta"].conversion_pct, pasos["oferta"].mediana_dias) == (1, 100.0, 4.0)
    assert (pasos["separado"].entraron, pasos["separado"].conversion_pct, pasos["separado"].mediana_dias) == (0, 0.0, None)
    # Sin nadie en la etapa anterior no hay conversión que calcular.
    assert pasos["cerrado_ganado"].conversion_pct is None


def test_el_embudo_sin_oportunidades_no_inventa_cifras() -> None:
    assert all(p.entraron == 0 and p.conversion_pct is None for p in embudo_desde_llegadas({}))


def test_una_etapa_saltada_no_cuenta_para_quien_la_salto_y_no_da_tiempos_negativos() -> None:
    a = uuid.uuid4()
    pasos = {p.etapa: p for p in embudo_desde_llegadas({a: {"nuevo": _t(5), "oferta": _t(8), "visita": _t(9)}})}
    assert pasos["contactado"].entraron == 0
    assert pasos["visita"].mediana_dias is None  # sin llegada a la etapa anterior
    assert pasos["oferta"].mediana_dias is None  # `visita` llegó DESPUÉS de `oferta`: se descarta


def test_cada_indicador_del_tablero_tiene_su_definicion() -> None:
    assert set(DEFINICIONES) == {
        "consulta_visita",
        "busquedas_sin_resultado",
        "precision",
        "asistencia",
        "embudo",
        "recaudo_a_tiempo",
        "mora",
        "captaciones",
    }
    assert all(len(d) > 40 for d in DEFINICIONES.values())
    assert kpis.VENTANA_VISITA_DIAS == 30
