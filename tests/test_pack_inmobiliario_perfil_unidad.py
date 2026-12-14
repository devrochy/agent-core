"""HU-INMO-16 · perfil de búsqueda y preferencias implícitas, sin base de datos.

Lo que decide el servidor: qué se guarda del lugar (nunca la coordenada cruda), cuándo un «no me interesa» enseña una
preferencia (varios, por un atributo que el inmueble NO tiene, con tope) y cómo pesa esa preferencia en el puntaje.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from pack_inmobiliario import perfil, recomendacion
from pack_inmobiliario.busqueda import Filtros, Inmueble, Punto
from pack_inmobiliario.config import InmobiliarioConfig

CONFIG = InmobiliarioConfig()
AHORA = datetime(2026, 12, 12, tzinfo=UTC)
LAT, LNG = 5.068912, -75.517431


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
        "caracteristicas": (),
        "barrio": "Chipre",
        "distancia_m": 400.0,
        "publicado_at": AHORA - timedelta(days=3),
        "largo_descripcion": 120,
        "parqueaderos": None,
    }
    base.update(kw)
    return Inmueble(**base)  # type: ignore[arg-type]


def _perfil(**kw: object) -> perfil.Perfil:
    base: dict[str, object] = {"id": uuid.uuid4(), "operacion": "arriendo"}
    base.update(kw)
    return perfil.Perfil(**base)  # type: ignore[arg-type]


# ------------------------------------------------------------------------------------------------ sin pin crudo
def test_un_pin_del_cliente_se_guarda_como_celda_gruesa_y_sin_nombre() -> None:
    filtros = Filtros("arriendo", radio_m=1000)
    lugar = perfil._ubicacion_registrable(filtros, Punto(LAT, LNG, fuente="pin", nombre="Calle 63 # 21-40"))

    assert (lugar["celda_lat"], lugar["celda_lng"]) == (5.07, -75.52)  # ~1 km: no la coordenada
    assert lugar["lugar_nombre"] is None  # la dirección que escribió el cliente no se guarda
    assert lugar["zonas"] == []
    assert str(LAT) not in repr(lugar) and str(LNG) not in repr(lugar)


def test_un_lugar_publico_guarda_su_nombre_y_una_zona_su_id() -> None:
    zona = uuid.uuid4()
    por_zona = perfil._ubicacion_registrable(
        Filtros("arriendo", por_zona=True), Punto(LAT, LNG, zona_id=zona, zona_nombre="Chipre", fuente="zona", nombre="Chipre")
    )
    assert por_zona["zonas"] == [zona] and por_zona["lugar_nombre"] == "Chipre" and por_zona["lugar_fuente"] == "zona"

    poi = perfil._ubicacion_registrable(Filtros("arriendo", radio_m=500), Punto(LAT, LNG, fuente="poi", nombre="Unicentro"))
    assert poi["lugar_nombre"] == "Unicentro" and poi["zonas"] == []
    assert perfil._ubicacion_registrable(Filtros("arriendo"), None)["celda_lat"] is None


# ------------------------------------------------------------------------------------------------ retomar
def test_el_perfil_se_resume_en_una_linea_sin_coordenadas() -> None:
    p = _perfil(
        tipos=("apartamento",),
        precio_max=Decimal("3000000"),
        habitaciones_min=2,
        celda_lat=5.07,
        celda_lng=-75.52,
        lugar_nombre="Unicentro",
        caracteristicas_des=("mascotas",),
    )
    linea = perfil.resumen(p)
    assert linea == "apartamento en arriendo, hasta $3.000.000, 2 hab. o más, cerca de Unicentro, con mascotas"
    assert "5.07" not in linea


def test_los_argumentos_reproducen_la_busqueda_y_la_ubicacion_va_confirmada() -> None:
    p = _perfil(
        tipos=("apartamento",),
        precio_max=Decimal("3000000"),
        habitaciones_min=2,
        caracteristicas_req=("mascotas",),
        cercanias={"colegio": 500},
        radio_m=1000,
        celda_lat=5.07,
        celda_lng=-75.52,
    )
    args = perfil.a_argumentos(p)
    assert args == {
        "operacion": "arriendo",
        "tipos": ["apartamento"],
        "precio_max": 3000000,
        "habitaciones_min": 2,
        "caracteristicas": ["mascotas"],
        "cercanias": {"colegio": 500},
        "radio_m": 1000,
        "usar_ubicacion_confirmada": True,
    }
    assert "lat" not in repr(args) and "celda" not in repr(args)


def test_al_retomar_el_lugar_vuelve_como_el_centro_de_la_celda_y_nunca_como_un_poi_exacto() -> None:
    sin_lugar = _perfil()
    assert perfil.candidato_de(sin_lugar) is None and "usar_ubicacion_confirmada" not in perfil.a_argumentos(sin_lugar)

    cerca = perfil.candidato_de(_perfil(celda_lat=5.07, celda_lng=-75.52, lugar_nombre="Unicentro", lugar_fuente="poi"))
    assert cerca is not None and cerca.fuente == "pin" and (cerca.lat, cerca.lng) == (5.07, -75.52)  # no afirma «a X m de Unicentro»
    zona = uuid.uuid4()
    en_zona = perfil.candidato_de(_perfil(zonas=(zona,), celda_lat=5.07, celda_lng=-75.52, lugar_nombre="Chipre"))
    assert en_zona is not None and en_zona.fuente == "zona" and en_zona.zona_id == zona


def test_los_dias_sin_buscar_salen_de_la_ultima_busqueda() -> None:
    assert _perfil(ultima_busqueda_at=AHORA - timedelta(days=10)).dias_sin_buscar(AHORA) == 10
    assert _perfil().dias_sin_buscar(AHORA) == 0


# ------------------------------------------------------------------------------------------------ preferencias implícitas
def _sin(motivo: str, **kw: object) -> tuple[str, tuple[str, ...], int | None]:
    return motivo, tuple(kw.get("caracteristicas", ())), kw.get("parqueaderos")  # type: ignore[arg-type,return-value]


def test_varios_no_me_interesa_por_falta_de_parqueadero_enseñan_la_preferencia_con_tope() -> None:
    una = perfil.pesos_desde_conteo(perfil.contar_rechazos([_sin("Sin parqueadero")], CONFIG), CONFIG)
    assert una == {}  # uno solo no es una preferencia: el umbral es 2

    dos = perfil.pesos_desde_conteo(
        perfil.contar_rechazos([_sin("sin parqueadero"), _sin("no tiene GARAJE")], CONFIG), CONFIG
    )
    assert dos == {"parqueadero": 0.4}

    muchas = perfil.pesos_desde_conteo(perfil.contar_rechazos([_sin("sin parqueadero")] * 9, CONFIG), CONFIG)
    assert muchas == {"parqueadero": CONFIG.implicitas_tope}  # el tope por factor


def test_solo_cuenta_si_el_inmueble_no_tiene_lo_que_el_cliente_echo_de_menos() -> None:
    filas = [_sin("sin parqueadero", parqueaderos=1), _sin("sin parqueadero", parqueaderos=2), _sin("sin parqueadero")]
    assert perfil.contar_rechazos(filas, CONFIG) == {"parqueadero": 1}  # los otros dos sí tenían: no fue por eso


def test_se_aprenden_caracteristicas_del_vocabulario_pero_no_rasgos_de_la_persona() -> None:
    filas = [_sin("no tiene balcón"), _sin("sin balcon"), _sin("tengo dos niños pequeños y soy soltera")]
    cuenta = perfil.contar_rechazos(filas, CONFIG)
    assert cuenta == {"balcon": 2}  # solo atributos del inmueble: nada de lo que el cliente dice de sí mismo


def test_una_palabra_dentro_de_otra_no_cuenta() -> None:
    assert perfil.contar_rechazos([_sin("el parqueadero era chiquito pero sin ascensores")], CONFIG) == {"parqueadero": 1}
    assert perfil.contar_rechazos([_sin("quedaba lejos")], CONFIG) == {}


# ------------------------------------------------------------------------------------------------ puntaje
def test_el_parqueadero_aprendido_sube_el_puntaje_de_lo_que_lo_tiene_dentro_del_tope() -> None:
    filtros = Filtros("arriendo", precio_max=Decimal("2800000"), radio_m=500)
    punto = Punto(LAT, LNG, nombre="Estación Calle 63", fuente="poi")
    con, sin = _inmueble(parqueaderos=1), _inmueble(parqueaderos=None)

    def score(i: Inmueble, implicitas: dict[str, float] | None) -> float:
        return recomendacion.puntuar(i, filtros, punto, CONFIG, fotos=6, ahora=AHORA, implicitas=implicitas).score

    assert score(con, None) == score(sin, None)  # sin aprendizaje, el parqueadero no cambia nada
    base = score(sin, {"parqueadero": 0.4})
    assert score(con, {"parqueadero": 0.4}) > base  # con la preferencia aprendida, el que lo tiene sube
    # El tope: un peso desbordado (dato viejo o manipulado) no da más que el tope configurado.
    assert score(con, {"parqueadero": 5.0}) == score(con, {"parqueadero": CONFIG.implicitas_tope})
    # Más rechazos pesan más, hasta el tope.
    assert score(con, {"parqueadero": 0.2}) < score(con, {"parqueadero": 0.4}) < score(con, {"parqueadero": 0.6})
    assert score(con, {"parqueadero": 0.6}) <= 1.0


def test_la_razon_de_una_preferencia_aprendida_dice_lo_que_el_inmueble_tiene() -> None:
    filtros = Filtros("arriendo", radio_m=500)
    r = recomendacion.puntuar(
        _inmueble(parqueaderos=1), filtros, Punto(LAT, LNG, fuente="pin"), CONFIG, fotos=0, ahora=AHORA, implicitas={"parqueadero": 0.6}
    )
    assert any(x.factor == "implicitas" and x.texto == "tiene parqueadero" for x in r.razones)
    sin = recomendacion.puntuar(_inmueble(), filtros, Punto(LAT, LNG, fuente="pin"), CONFIG, fotos=0, ahora=AHORA, implicitas={"parqueadero": 0.6})
    assert all(x.factor != "implicitas" for x in sin.razones)  # no se afirma lo que el inmueble no tiene
