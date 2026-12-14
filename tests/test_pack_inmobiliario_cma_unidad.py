"""Precio sugerido por comparables (HU-INMO-33): las funciones puras, sin base de datos.

Cubre el puntaje de 100, cada ajuste con su tope y el tope total de ±30 %, los percentiles ponderados, la confianza y el caso
de datos insuficientes. Los coeficientes son los de `InmobiliarioConfig` por defecto (design.md «Precio sugerido»)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from pack_inmobiliario import cma
from pack_inmobiliario.config import InmobiliarioConfig

AHORA = datetime(2026, 12, 12, tzinfo=UTC)
ZONA = uuid.uuid4()


def _sujeto(**kw) -> cma.Sujeto:
    base = dict(
        tipo="apartamento", area_m2=Decimal("60"), habitaciones=2, banos=Decimal("2"), estrato=4,
        antiguedad_anios=10, parqueaderos=1, lat=5.0689, lng=-75.5174,
    )
    return cma.Sujeto(**{**base, **kw})


def _cand(**kw) -> cma.Candidato:
    base = dict(
        id=uuid.uuid4(), codigo=f"C-{uuid.uuid4().hex[:6]}", tipo="apartamento", area_m2=Decimal("60"),
        precio=Decimal("1800000"), es_cierre=True, fecha_ref=AHORA - timedelta(days=30), habitaciones=2,
        banos=Decimal("2"), estrato=4, antiguedad_anios=10, parqueaderos=1, distancia_m=100.0,
    )
    return cma.Candidato(**{**base, **kw})


def test_un_gemelo_exacto_puntua_100() -> None:
    puntaje, desglose = cma.puntuar(_cand(), _sujeto(), InmobiliarioConfig(), AHORA)
    assert puntaje == 100
    assert sum(desglose.values()) == 100


@pytest.mark.parametrize(
    ("distancia", "esperado"), [(250, 25), (800, 18), (1500, 10), (1900, 10), (2100, 5)]
)
def test_puntos_de_ubicacion_por_distancia(distancia: float, esperado: float) -> None:
    _, d = cma.puntuar(_cand(distancia_m=distancia), _sujeto(), InmobiliarioConfig(cma_radio_max_m=3000), AHORA)
    assert d["ubicacion"] == esperado


def test_misma_zona_sin_coordenadas_puntua_12() -> None:
    _, d = cma.puntuar(_cand(distancia_m=None, zona_id=ZONA), _sujeto(lat=None, lng=None, zona_id=ZONA), InmobiliarioConfig(), AHORA)
    assert d["ubicacion"] == 12


@pytest.mark.parametrize(("estrato", "esperado"), [(4, 15), (5, 7), (3, 7), (6, 0)])
def test_puntos_de_estrato(estrato: int, esperado: float) -> None:
    _, d = cma.puntuar(_cand(estrato=estrato), _sujeto(), InmobiliarioConfig(), AHORA)
    assert d["estrato"] == pytest.approx(esperado, abs=0.01)


@pytest.mark.parametrize(("area", "esperado"), [("63", 15), ("69", 10), ("77", 5), ("85", 0)])
def test_puntos_de_area_por_diferencia(area: str, esperado: float) -> None:
    _, d = cma.puntuar(_cand(area_m2=Decimal(area)), _sujeto(), InmobiliarioConfig(), AHORA)
    assert d["area"] == pytest.approx(esperado, abs=0.01)


def test_tipo_alternativo_puntua_la_mitad() -> None:
    _, d = cma.puntuar(_cand(tipo="casa"), _sujeto(), InmobiliarioConfig(), AHORA)
    assert d["tipo"] == 5


def test_habitaciones_banos_y_antiguedad() -> None:
    _, d = cma.puntuar(_cand(habitaciones=3, antiguedad_anios=22), _sujeto(), InmobiliarioConfig(), AHORA)
    assert d["habitaciones_banos"] == 5
    assert d["antiguedad"] == 5
    _, d = cma.puntuar(_cand(habitaciones=5, antiguedad_anios=40), _sujeto(), InmobiliarioConfig(), AHORA)
    assert d["habitaciones_banos"] == 0
    assert d["antiguedad"] == 0


def test_frescura_decae_y_distingue_cierres_de_publicados() -> None:
    cfg = InmobiliarioConfig()
    cierre_viejo = _cand(fecha_ref=AHORA - timedelta(days=300))  # entre 180 y 360 días
    publicado_viejo = _cand(es_cierre=False, fecha_ref=AHORA - timedelta(days=100))  # entre 90 y 180 días
    assert cma.puntuar(cierre_viejo, _sujeto(), cfg, AHORA)[1]["frescura"] == 5
    assert cma.puntuar(publicado_viejo, _sujeto(), cfg, AHORA)[1]["frescura"] == 5
    assert cma.puntuar(_cand(fecha_ref=AHORA - timedelta(days=500)), _sujeto(), cfg, AHORA)[1]["frescura"] == 0


def test_los_pesos_se_normalizan_a_100() -> None:
    cfg = InmobiliarioConfig(cma_pesos={"ubicacion": 50, "area": 50})
    puntaje, _ = cma.puntuar(_cand(), _sujeto(), cfg, AHORA)
    assert puntaje == 100


# ---------------------------------------------------------------------------------------------------- ajustes
def test_ajuste_de_area_con_su_tope() -> None:
    cfg = InmobiliarioConfig()
    ajustes, _ = cma.ajustar(_cand(area_m2=Decimal("66")), _sujeto(), cfg)  # +10 % de área → +3 %
    assert ajustes["area"] == 3
    ajustes, _ = cma.ajustar(_cand(area_m2=Decimal("90")), _sujeto(), cfg)  # +50 % → 15 % → tope 10
    assert ajustes["area"] == 10
    ajustes, _ = cma.ajustar(_cand(area_m2=Decimal("30")), _sujeto(), cfg)  # -50 % → -15 % → tope -10
    assert ajustes["area"] == -10


def test_ajuste_de_antiguedad_con_su_tope() -> None:
    cfg = InmobiliarioConfig()
    ajustes, _ = cma.ajustar(_cand(antiguedad_anios=20), _sujeto(), cfg)  # 10 años más viejo → +5 %
    assert ajustes["antiguedad"] == 5
    ajustes, _ = cma.ajustar(_cand(antiguedad_anios=70), _sujeto(), cfg)  # 60 años → 30 % → tope 15
    assert ajustes["antiguedad"] == 15
    ajustes, _ = cma.ajustar(_cand(antiguedad_anios=0), _sujeto(antiguedad_anios=60), cfg)
    assert ajustes["antiguedad"] == -15


def test_ajuste_de_estrato_sube_si_el_comparable_es_de_menor_estrato() -> None:
    cfg = InmobiliarioConfig()
    assert cma.ajustar(_cand(estrato=3), _sujeto(), cfg)[0]["estrato"] == 3
    assert cma.ajustar(_cand(estrato=5), _sujeto(), cfg)[0]["estrato"] == -3
    assert cma.ajustar(_cand(estrato=1), _sujeto(estrato=6), cfg)[0]["estrato"] == 10  # 15 % → tope 10


def test_ajuste_de_parqueaderos_y_caracteristicas_valoradas() -> None:
    cfg = InmobiliarioConfig(cma_ajuste_caracteristicas_pct={"piscina": 4})
    ajustes, _ = cma.ajustar(_cand(parqueaderos=2, caracteristicas=("piscina",)), _sujeto(), cfg)
    assert ajustes["parqueaderos_y_caracteristicas"] == -7  # +1 parqueadero (-3) y piscina que el sujeto no tiene (-4)


def test_los_publicados_llevan_descuento_de_negociacion_y_los_cierres_no() -> None:
    cfg = InmobiliarioConfig()
    assert cma.ajustar(_cand(es_cierre=False), _sujeto(), cfg)[0]["negociacion"] == -5
    assert "negociacion" not in cma.ajustar(_cand(es_cierre=True), _sujeto(), cfg)[0]


def test_el_total_por_comparable_tiene_tope_de_30() -> None:
    cfg = InmobiliarioConfig()
    # área +10, antigüedad +15, estrato +10, parqueadero +10 (4 menos), todo suma 45 → tope 30.
    c = _cand(area_m2=Decimal("90"), antiguedad_anios=70, estrato=1, parqueaderos=0)
    ajustes, total = cma.ajustar(c, _sujeto(estrato=6, parqueaderos=4), cfg)
    assert sum(ajustes.values()) > 30
    assert total == 30
    _, total = cma.ajustar(_cand(area_m2=Decimal("30"), antiguedad_anios=0, estrato=6, parqueaderos=8, es_cierre=False), _sujeto(antiguedad_anios=60, estrato=1, parqueaderos=0), cfg)
    assert total == -30


# ---------------------------------------------------------------------------------------------- estadísticos
def test_percentil_ponderado_con_pesos_iguales_es_el_percentil_clasico() -> None:
    valores, pesos = [10.0, 20.0, 30.0, 40.0, 50.0], [1.0] * 5
    assert cma.percentil_ponderado(valores, pesos, 0.5) == 30
    assert cma.percentil_ponderado(valores, pesos, 0.0) == 10
    assert cma.percentil_ponderado(valores, pesos, 1.0) == 50


def test_percentil_ponderado_se_inclina_hacia_el_de_mayor_peso() -> None:
    valores = [10.0, 20.0, 30.0]
    assert cma.percentil_ponderado(valores, [1, 1, 8], 0.5) > 25
    assert cma.percentil_ponderado(valores, [8, 1, 1], 0.5) < 15


def test_percentil_ponderado_rechaza_entradas_invalidas() -> None:
    with pytest.raises(ValueError, match="mismo tamaño"):
        cma.percentil_ponderado([1.0], [], 0.5)
    with pytest.raises(ValueError, match="positiva"):
        cma.percentil_ponderado([1.0], [0.0], 0.5)


def test_dispersion_es_cero_con_precios_iguales_y_crece_con_la_variacion() -> None:
    assert cma.dispersion_ponderada([100.0, 100.0, 100.0], [1, 1, 1]) == 0
    assert cma.dispersion_ponderada([80.0, 100.0, 120.0], [1, 1, 1]) > cma.dispersion_ponderada([95.0, 100.0, 105.0], [1, 1, 1])


@pytest.mark.parametrize(
    ("n", "cv", "esperado"),
    [(10, 0.10, "alta"), (10, 0.20, "media"), (6, 0.10, "media"), (4, 0.05, "baja"), (10, 0.40, "baja"), (3, 0.0, "baja")],
)
def test_confianza_segun_n_y_dispersion(n: int, cv: float, esperado: str) -> None:
    assert cma.confianza(n, cv, InmobiliarioConfig()) == esperado


# ---------------------------------------------------------------------------------------------- el cálculo
def test_datos_insuficientes_no_dan_rango() -> None:
    """Menos de `cma_min_comparables` con puntaje ≥ `cma_puntaje_min`: sin rango, y se dice cuántos hay."""
    r = cma.calcular_rango([_cand(), _cand()], _sujeto(), "arriendo", InmobiliarioConfig(), AHORA)
    assert not r.suficiente
    assert r.rango is None
    assert r.confianza is None
    assert r.n_comparables == 2


def test_los_de_puntaje_bajo_no_cuentan() -> None:
    lejos = [_cand(distancia_m=2500, estrato=1, area_m2=Decimal("85"), habitaciones=6, antiguedad_anios=60, parqueaderos=0, tipo="casa", fecha_ref=AHORA - timedelta(days=900)) for _ in range(5)]
    r = cma.calcular_rango([*lejos, _cand(), _cand()], _sujeto(), "arriendo", InmobiliarioConfig(cma_radio_max_m=3000), AHORA)
    assert r.n_comparables == 2
    assert not r.suficiente


def test_rango_con_comparables_suficientes_redondeado() -> None:
    cands = [_cand(precio=Decimal(p)) for p in ("1700000", "1800000", "1900000", "2000000")]
    r = cma.calcular_rango(cands, _sujeto(), "arriendo", InmobiliarioConfig(), AHORA)
    assert r.suficiente
    assert r.rango is not None
    bajo, medio, alto = r.rango
    assert bajo <= medio <= alto
    assert 1_700_000 <= bajo and alto <= 2_000_000
    assert all(v % 10_000 == 0 for v in r.rango)  # canon redondeado a 10 mil
    assert r.n_comparables == 4
    assert r.confianza == "baja"  # solo 4 comparables
    assert r.dispersion is not None and r.dispersion > 0


def test_un_precio_de_venta_se_redondea_al_millon() -> None:
    cands = [_cand(precio=Decimal(p)) for p in ("310000000", "320000000", "330000000")]
    r = cma.calcular_rango(cands, _sujeto(), "venta", InmobiliarioConfig(), AHORA)
    assert r.rango is not None
    assert all(v % 1_000_000 == 0 for v in r.rango)


def test_se_conservan_a_lo_sumo_los_de_mayor_puntaje() -> None:
    cands = [_cand(codigo=f"C-{n:02d}") for n in range(10)]
    r = cma.calcular_rango(cands, _sujeto(), "arriendo", InmobiliarioConfig(cma_max_comparables=4), AHORA)
    assert r.n_comparables == 4
    assert r.candidatos_evaluados == 10


def test_candidatos_sin_precio_o_area_se_ignoran() -> None:
    r = cma.calcular_rango([_cand(precio=Decimal("0")), _cand(area_m2=Decimal("0"))], _sujeto(), "venta", InmobiliarioConfig(), AHORA)
    assert r.candidatos_evaluados == 0


# ---------------------------------------------------------------------------------------------- el sujeto
def test_sujeto_de_datos_de_una_captacion() -> None:
    s = cma.sujeto_de_datos({"tipo": "casa", "area_privada_m2": "80.5", "estrato": 3, "lat": 5.0, "lng": -75.5, "banos": 2})
    assert s.tipo == "casa" and s.area_m2 == Decimal("80.5") and s.estrato == 3 and s.tiene_coordenadas


def test_el_sujeto_exige_tipo_area_y_ubicacion() -> None:
    with pytest.raises(cma.CmaError) as e:
        cma.sujeto_de_datos({"lat": 5.0, "lng": -75.5})
    assert e.value.codigo == "datos_incompletos"
    with pytest.raises(cma.CmaError) as e:
        cma.sujeto_de_datos({"tipo": "casa", "area_privada_m2": 70})
    assert e.value.codigo == "sujeto_sin_ubicacion"
    assert cma.sujeto_de_datos({"tipo": "casa", "area_privada_m2": 70}, zona_id=ZONA).zona_id == ZONA


def test_la_foto_del_sujeto_no_lleva_direccion_ni_coordenadas() -> None:
    foto = _sujeto().atributos()
    assert foto["con_coordenadas"] is True
    assert not ({"lat", "lng", "direccion", "propietario_customer_id"} & set(foto))


def test_la_consulta_exige_ubicacion_y_operacion_valida() -> None:
    with pytest.raises(cma.CmaError):
        cma.construir_consulta(_sujeto(), "permuta", InmobiliarioConfig(), AHORA)


def test_la_config_no_acepta_factores_desconocidos_ni_un_aviso_vacio_ni_menos_de_3_comparables() -> None:
    from pydantic import ValidationError

    for malo in ({"cma_pesos": {"ubicasion": 10}}, {"texto_cma_aviso": ""}, {"cma_min_comparables": 1}):
        with pytest.raises(ValidationError):
            InmobiliarioConfig(**malo)
