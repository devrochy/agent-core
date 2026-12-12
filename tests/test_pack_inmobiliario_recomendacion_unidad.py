"""HU-INMO-15 · puntaje, razones y ajustes de la recomendación, sin base de datos.

Lo que hace el servidor con los candidatos: el puntaje sale de los pesos del negocio, las razones llevan valores del servidor
(precio, distancia redondeada a 100 m), lo que no se pidió no puntúa, y los ajustes de la escalera respetan lo indispensable.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from pack_inmobiliario import recomendacion
from pack_inmobiliario.busqueda import Filtros, Inmueble, Punto
from pack_inmobiliario.config import InmobiliarioConfig

AHORA = datetime(2026, 12, 12, tzinfo=UTC)


def _inmueble(**kw: object) -> Inmueble:
    base: dict[str, object] = {
        "id": uuid.uuid4(),
        "codigo": "A-1",
        "titulo": None,
        "tipo": "apartamento",
        "operacion": "arriendo",
        "precio": Decimal("2000000"),
        "habitaciones": 3,
        "banos": Decimal("2"),
        "area_m2": Decimal("80"),
        "caracteristicas": ("mascotas", "balcon"),
        "barrio": "Chipre",
        "distancia_m": 437.0,
        "publicado_at": AHORA - timedelta(days=3),
        "largo_descripcion": 120,
    }
    base.update(kw)
    return Inmueble(**base)  # type: ignore[arg-type]


def _punto(**kw: object) -> Punto:
    return Punto(5.0689, -75.5174, nombre="Estación Calle 63", fuente="poi", **kw)  # type: ignore[arg-type]


CONFIG = InmobiliarioConfig()


def test_las_razones_traen_valores_del_servidor_y_la_distancia_va_redondeada() -> None:
    filtros = Filtros("arriendo", precio_max=Decimal("2800000"), radio_m=500, habitaciones_min=3, deseables=("mascotas",))
    r = recomendacion.puntuar(_inmueble(), filtros, _punto(), CONFIG, fotos=6, ahora=AHORA)

    textos = [x.texto for x in r.razones]
    assert 2 <= len(textos) <= 3
    assert "$2.000.000, dentro de tu presupuesto" in textos
    assert "a unos 400 m de Estación Calle 63" in textos  # 437 m exactos → 400
    assert not any("437" in t for t in textos)
    assert 0 < r.score <= 1 and not r.sobre_presupuesto


def test_lo_que_no_se_pidio_no_puntua_ni_se_inventa_una_razon() -> None:
    # Sin presupuesto, sin lugar, sin requisitos: solo cuenta la calidad del aviso y las razones son hechos del inmueble.
    r = recomendacion.puntuar(_inmueble(distancia_m=None), Filtros("arriendo"), None, CONFIG, fotos=6, ahora=AHORA)
    assert r.score == 1.0  # el único factor aplicable (calidad) se cumple completo
    assert len(r.razones) >= 2 and all(x.texto for x in r.razones)
    assert "Apartamento en Chipre" in [x.texto for x in r.razones]
    vacio = recomendacion.puntuar(_inmueble(distancia_m=None, largo_descripcion=0, publicado_at=None), Filtros("arriendo"), None, CONFIG, fotos=0, ahora=AHORA)
    assert vacio.score == 0.0 and 2 <= len(vacio.razones) <= 3  # el relleno nunca deja menos de dos razones


def test_precio_sobre_el_presupuesto_baja_el_puntaje_y_se_marca() -> None:
    filtros = Filtros("arriendo", precio_max=Decimal("2000000"))
    dentro = recomendacion.puntuar(_inmueble(precio=Decimal("2000000")), filtros, None, CONFIG, fotos=6, ahora=AHORA)
    tolerancia = recomendacion.puntuar(_inmueble(precio=Decimal("2100000")), filtros, None, CONFIG, fotos=6, ahora=AHORA)
    mas_alla = recomendacion.puntuar(_inmueble(precio=Decimal("2500000")), filtros, None, CONFIG, fotos=6, ahora=AHORA)

    assert dentro.score > tolerancia.score > mas_alla.score
    assert tolerancia.sobre_presupuesto and "un poco sobre tu presupuesto" in tolerancia.razones[0].texto
    assert not dentro.sobre_presupuesto


def test_una_habitacion_menos_puntua_la_mitad_del_factor_de_tamano() -> None:
    filtros = Filtros("arriendo", habitaciones_min=3)
    cumple = recomendacion.puntuar(_inmueble(habitaciones=3), filtros, None, CONFIG, fotos=6, ahora=AHORA)
    una_menos = recomendacion.puntuar(_inmueble(habitaciones=2), filtros, None, CONFIG, fotos=6, ahora=AHORA)
    dos_menos = recomendacion.puntuar(_inmueble(habitaciones=1), filtros, None, CONFIG, fotos=6, ahora=AHORA)
    assert cumple.score > una_menos.score > dos_menos.score


def test_el_radio_original_decae_hasta_cero_en_uno_y_medio_veces() -> None:
    filtros = Filtros("arriendo", radio_m=1000)
    en_el_radio = recomendacion.puntuar(_inmueble(distancia_m=900.0), filtros, _punto(), CONFIG, fotos=6, ahora=AHORA)
    a_mitad = recomendacion.puntuar(_inmueble(distancia_m=1250.0), filtros, _punto(), CONFIG, fotos=6, ahora=AHORA)
    al_limite = recomendacion.puntuar(_inmueble(distancia_m=1500.0), filtros, _punto(), CONFIG, fotos=6, ahora=AHORA)
    assert en_el_radio.score > a_mitad.score > al_limite.score
    assert [x for x in al_limite.razones if x.factor == "ubicacion"] == []  # puntaje 0: no es una razón


def test_cercanias_pedidas_puntuan_y_se_redondean() -> None:
    filtros = Filtros("arriendo", cercanias={"transporte_masivo": 500})
    cerca = recomendacion.puntuar(
        _inmueble(), filtros, None, CONFIG, cercanas={"transporte_masivo": {"distancia_m": 437}}, fotos=6, ahora=AHORA
    )
    lejos = recomendacion.puntuar(
        _inmueble(), filtros, None, CONFIG, cercanas={"transporte_masivo": {"distancia_m": 900}}, fotos=6, ahora=AHORA
    )
    sin_dato = recomendacion.puntuar(_inmueble(), filtros, None, CONFIG, cercanas={}, fotos=6, ahora=AHORA)
    assert cerca.score > lejos.score > sin_dato.score
    assert cerca.cercanias == {"transporte_masivo": 400}
    assert "transporte masivo a unos 400 m" in [x.texto for x in cerca.razones]


def test_los_pesos_son_del_negocio() -> None:
    filtros = Filtros("arriendo", precio_max=Decimal("2000000"), habitaciones_min=3)
    sin_precio = InmobiliarioConfig(peso_precio=0.0, peso_calidad=0.0)
    r = recomendacion.puntuar(_inmueble(habitaciones=1), filtros, None, sin_precio, fotos=6, ahora=AHORA)
    assert r.score == 0.0  # solo contaba el tamaño y no lo cumple
    assert recomendacion.pesos(sin_precio)["precio"] == 0.0


def test_el_orden_es_por_puntaje_luego_distancia_redondeada_y_codigo() -> None:
    def rec(codigo: str, score: float, d: float | None) -> recomendacion.Recomendado:
        return recomendacion.Recomendado(_inmueble(codigo=codigo, distancia_m=d), score, [], False)

    orden = recomendacion.ordenar([rec("C", 0.7, 150.0), rec("B", 0.9, 800.0), rec("A", 0.7, 100.0), rec("D", 0.7, 130.0)])
    # A, D y C empatan en puntaje; 100 y 130 m se muestran los dos como 100 m: desempata el código.
    assert [r.inmueble.codigo for r in orden] == ["B", "A", "D", "C"]


async def test_los_pasos_respetan_lo_indispensable_y_no_inventan_cambios() -> None:
    f = Filtros("arriendo", tipos=("apartamento",), precio_max=Decimal("1000000"), habitaciones_min=3, radio_m=500, cercanias={"colegio": 300})
    p = _punto()

    presupuesto = await recomendacion._ajuste("presupuesto", f, p, CONFIG)
    assert presupuesto is not None and presupuesto.filtros.precio_max == Decimal("1100000") and presupuesto.valor == "$1.210.000"
    radio = await recomendacion._ajuste("radio", f, p, CONFIG)
    assert radio is not None and radio.filtros.radio_m == 800 and radio.valor == "800 m"  # 750 → múltiplo de 100 m
    habitaciones = await recomendacion._ajuste("habitaciones", f, p, CONFIG)
    assert habitaciones is not None and habitaciones.filtros.habitaciones_min == 2
    deseables = await recomendacion._ajuste("deseables", f, p, CONFIG)
    assert deseables is not None and deseables.filtros.cercanias == {}
    tipo = await recomendacion._ajuste("tipo", f, p, CONFIG)
    assert tipo is not None and tipo.filtros.tipos == ("apartamento", "apartaestudio")

    for paso in recomendacion.PASOS:  # lo indispensable no se ofrece, sea cual sea el paso
        firme = Filtros(**{**f.__dict__, "indispensables": frozenset({paso if paso != "deseables" else "cercanias"})})
        assert await recomendacion._ajuste(paso, firme, p, CONFIG) is None, paso

    sin_nada = Filtros("arriendo")  # nada que relajar
    for paso in recomendacion.PASOS:
        assert await recomendacion._ajuste(paso, sin_nada, None, CONFIG) is None, paso
    una_hab = Filtros("arriendo", habitaciones_min=1)
    assert await recomendacion._ajuste("habitaciones", una_hab, None, CONFIG) is None  # no se baja a cero habitaciones


async def test_el_radio_relajado_no_pasa_del_maximo_del_negocio() -> None:
    f = Filtros("arriendo", radio_m=9000)
    ajuste = await recomendacion._ajuste("radio", f, _punto(), InmobiliarioConfig(radio_max_m=10_000))
    assert ajuste is not None and ajuste.filtros.radio_m == 10_000
    tope = Filtros("arriendo", radio_m=10_000)
    assert await recomendacion._ajuste("radio", tope, _punto(), InmobiliarioConfig(radio_max_m=10_000)) is None


def test_los_textos_son_de_la_configuracion_y_un_hueco_roto_no_tumba_la_respuesta() -> None:
    config = InmobiliarioConfig(texto_razon_precio_dentro="Solo {valor} al mes", rotulo_rel_presupuesto="Hasta {mal}")
    r = recomendacion.puntuar(_inmueble(), Filtros("arriendo", precio_max=Decimal("2500000")), None, config, fotos=6, ahora=AHORA)
    assert "Solo $2.000.000 al mes" in [x.texto for x in r.razones]
    assert recomendacion._rotulo("presupuesto", "$1", config) == "Hasta {mal}"  # texto mal escrito: sale tal cual, sin error


def test_el_feedback_solo_acepta_las_dos_reacciones_del_cliente() -> None:
    assert recomendacion.FEEDBACKS_CLIENTE == ("me_interesa", "no_me_interesa")


def test_filtros_validan_lo_deseable_y_lo_indispensable() -> None:
    from pack_inmobiliario import busqueda

    ok = busqueda.filtros_desde_argumentos(
        {"operacion": "arriendo", "caracteristicas": ["mascotas"], "caracteristicas_deseables": ["mascotas", "balcon"], "indispensables": ["habitaciones"]},
        CONFIG,
        None,
    )
    assert ok.deseables == ("balcon",)  # lo indispensable ya filtra: no se repite como deseable
    assert ok.indispensables == frozenset({"habitaciones"})
    for malos in ({"indispensables": ["operacion"]}, {"caracteristicas_deseables": ["castillo"]}):
        with pytest.raises(busqueda.FiltroInvalido):
            busqueda.filtros_desde_argumentos({"operacion": "arriendo", **malos}, CONFIG, None)
