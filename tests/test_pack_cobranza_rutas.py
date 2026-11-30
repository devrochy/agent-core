"""Ruta del día: segmentación en trayectos, determinismo y kilómetros (HU-COB-04)."""
from __future__ import annotations

import random

from pack_cobranza import rutas
from pack_cobranza.rutas import MAX_PARADAS, Parada


def _barrio(prefijo: str, lat: float, lng: float, n: int, semilla: int) -> list[Parada]:
    r = random.Random(semilla)
    return [Parada(f"{prefijo}{i:02d}", lat + r.uniform(-0.002, 0.002), lng + r.uniform(-0.002, 0.002)) for i in range(n)]


def test_hasta_nueve_paradas_es_un_solo_trayecto() -> None:
    plan = rutas.planificar(_barrio("a", 4.60, -74.08, 9, 1))
    assert len(plan.trayectos) == 1 and len(plan.orden) == 9


def test_mas_de_nueve_se_parte_en_trayectos_de_hasta_nueve() -> None:
    paradas = _barrio("a", 4.60, -74.08, 14, 1)
    plan = rutas.planificar(paradas)
    assert len(plan.trayectos) >= 2
    assert all(0 < len(t.ids) <= MAX_PARADAS for t in plan.trayectos)
    assert sorted(plan.orden) == sorted(p.id for p in paradas)  # ninguna parada se pierde ni se repite


def test_los_trayectos_agrupan_por_cercania() -> None:
    norte = _barrio("n", 4.80, -74.05, 9, 2)
    sur = _barrio("s", 4.50, -74.10, 9, 3)  # ~35 km al sur
    plan = rutas.planificar(norte + sur)
    grupos = [{i[0] for i in t.ids} for t in plan.trayectos]
    assert len(grupos) == 2 and all(len(g) == 1 for g in grupos)  # cada trayecto es de un solo barrio


def test_el_trayecto_mas_cercano_al_inicio_va_primero() -> None:
    norte = _barrio("n", 4.80, -74.05, 9, 2)
    sur = _barrio("s", 4.50, -74.10, 9, 3)
    plan = rutas.planificar(norte + sur, inicio=(4.50, -74.10))
    assert plan.trayectos[0].ids[0][0] == "s"


def test_es_determinista_y_no_depende_del_orden_de_entrada() -> None:
    paradas = _barrio("a", 4.60, -74.08, 20, 5)
    barajadas = list(reversed(paradas))
    assert rutas.planificar(paradas).orden == rutas.planificar(barajadas).orden


def test_puntos_identicos_no_se_cuelgan() -> None:
    iguales = [Parada(f"p{i:02d}", 4.6, -74.08) for i in range(23)]
    plan = rutas.planificar(iguales)
    assert len(plan.orden) == 23 and all(len(t.ids) <= MAX_PARADAS for t in plan.trayectos)


def test_sin_paradas_el_plan_esta_vacio() -> None:
    plan = rutas.planificar([])
    assert plan.orden == [] and plan.km == 0 and plan.minutos == 0


def test_tiempo_suma_desplazamiento_y_cinco_minutos_por_parada() -> None:
    assert rutas.minutos_estimados(10, 4) == 30 + 20
    plan = rutas.planificar(_barrio("a", 4.60, -74.08, 5, 1))
    assert plan.minutos == rutas.minutos_estimados(plan.km, 5)


def test_km_de_recorrido() -> None:
    assert rutas.km_de_recorrido([]) == 0 and rutas.km_de_recorrido([(4.6, -74.08)]) == 0
    km = rutas.km_de_recorrido([(4.60, -74.08), (4.61, -74.08), (4.62, -74.08)])
    assert 2.1 < km < 2.3  # 0,02° de latitud ≈ 2,22 km


def test_paradas_y_sin_ubicar() -> None:
    clientes = [{"id": "1", "lat": 4.6, "lng": -74.0}, {"id": "2", "lat": None, "lng": None}, {"id": "3", "lat": 4.7, "lng": None}]
    assert [p.id for p in rutas.paradas_de(clientes)] == ["1"]
    assert rutas.sin_ubicar_de(clientes) == ["2", "3"]


def test_planes_anteriores_son_un_solo_trayecto() -> None:
    from types import SimpleNamespace

    viejo = SimpleNamespace(trayectos=None, orden_clientes=["a", "b"])
    nuevo = SimpleNamespace(trayectos=[["a"], ["b"]], orden_clientes=["a", "b"])
    real = SimpleNamespace(trayectos=None, orden_clientes=[{"latitud": 1, "longitud": 2}])
    assert rutas.trayectos_de(viejo) == [["a", "b"]]  # type: ignore[arg-type]
    assert rutas.trayectos_de(nuevo) == [["a"], ["b"]]  # type: ignore[arg-type]
    assert rutas.trayectos_de(real) == []  # type: ignore[arg-type]
