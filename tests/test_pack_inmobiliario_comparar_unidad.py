"""Comparación de inmuebles (HU-INMO-36): piezas puras, sin base de datos ni Redis."""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

from pack_inmobiliario import comparar
from pack_inmobiliario.config import InmobiliarioConfig
from pack_inmobiliario.ficha import Ficha


def _ficha(titulo: str, *, precio: int | None = 400_000_000, canon: int | None = None, area: int | None = 80, **extra: Any) -> Ficha:
    datos: dict[str, Any] = {
        "id": uuid.uuid4(), "codigo": titulo[:3], "titulo": titulo, "tipo": "apartamento",
        "operacion": "venta" if canon is None else "arriendo",
        "precio_venta": Decimal(precio) if precio is not None else None,
        "canon_mensual": Decimal(canon) if canon is not None else None,
        "valor_administracion": Decimal(300_000), "habitaciones": 3, "banos": Decimal(2),
        "area_m2": Decimal(area) if area is not None else None, "estrato": 4, "parqueaderos": 1,
        "caracteristicas": (), "barrio": "Palermo", "ciudad": "Manizales", "descripcion": "Calle 10 # 5-20, piso 3",
        "direccion": "Calle 10 # 5-20", "portada_key": None,
    }
    return Ficha(**{**datos, **extra})


def _bloque(fichas: list[Ficha], **kw: Any) -> str:
    numeradas = list(enumerate(fichas, start=1))
    op = comparar.operacion_comparada(fichas, None)
    return comparar.bloque_comparacion(
        numeradas, kw.pop("cercanias", {}), kw.pop("categorias", []), op, kw.pop("tiempos", None),
        kw.pop("destino", ""), "carro", InmobiliarioConfig(), tabla=kw.pop("tabla", False), **kw,
    )


def test_las_diferencias_las_calcula_el_servidor_con_el_mejor_frente_al_peor() -> None:
    a = _ficha("Apto A", precio=500_000_000, area=70)
    b = _ficha("Apto B", precio=450_000_000, area=90)
    c = _ficha("Apto C", precio=470_000_000, area=80)
    tiempos = {a.id: 30, b.id: 20, c.id: 25}
    ds = comparar.diferencias(list(enumerate([a, b, c], start=1)), "venta", tiempos)
    assert [(d.tipo, d.n, d.otra, d.valor) for d in ds] == [
        ("precio", 2, 1, Decimal(50_000_000)), ("minutos", 2, 1, 10), ("area", 2, 1, Decimal(20)),
    ]


def test_la_frase_de_las_diferencias_sale_del_texto_del_negocio_y_no_repite_cifras_del_modelo() -> None:
    a, b = _ficha("A", precio=900_000_000), _ficha("B", precio=600_000_000)
    bloque = _bloque([a, b], tiempos={a.id: 30, b.id: 20}, destino="Calle 100")
    assert "La 2 cuesta $300.000.000 menos que la 1." in bloque
    assert "La 2 está 10 min más cerca de Calle 100 que la 1." in bloque
    assert "Tiempos estimados, sin tráfico en tiempo real." in bloque


def test_sin_diferencia_o_sin_dato_no_se_inventa_una() -> None:
    a, b = _ficha("A", area=None), _ficha("B", area=None)
    assert comparar.diferencias(list(enumerate([a, b], start=1)), "venta", {}) == []
    assert "Diferencias" not in _bloque([a, b])


def test_operaciones_mezcladas_no_se_restan_y_cada_una_muestra_la_suya() -> None:
    venta, arriendo = _ficha("V"), _ficha("R", precio=None, canon=2_000_000)
    assert comparar.operacion_comparada([venta, arriendo], None) is None
    bloque = _bloque([venta, arriendo])
    assert "Venta $400.000.000" in bloque and "Arriendo $2.000.000/mes" in bloque
    assert "Por m²" not in bloque and "cuesta" not in bloque


def test_precio_por_m2_y_datos_basicos_en_whatsapp() -> None:
    bloque = _bloque([_ficha("A", precio=400_000_000, area=80), _ficha("B", precio=300_000_000, area=60)])
    assert "*1. A · Palermo*" in bloque
    assert "• Por m²: $5.000.000" in bloque
    assert "• Administración: $300.000" in bloque and "• Estrato: 4" in bloque


def test_en_web_la_comparacion_es_una_tabla() -> None:
    bloque = _bloque([_ficha("A"), _ficha("B")], tabla=True)
    assert bloque.startswith("|  | 1. A · Palermo | 2. B · Palermo |")
    assert "| Habitaciones | 3 | 3 |" in bloque


def test_las_cercanias_salen_redondeadas_y_solo_las_pedidas() -> None:
    a, b = _ficha("A"), _ficha("B")
    cerca = {a.id: {"colegio": {"distancia_m": 320, "nombre": "Colegio Palermo", "conteo_radio": 2}}}
    bloque = _bloque([a, b], cercanias=cerca, categorias=["colegio"])
    assert "Colegio: Colegio Palermo, a 300 m" in bloque
    assert InmobiliarioConfig().texto_entorno_sin_datos in bloque  # B no tiene cercanías calculadas: no se afirma «ninguno»
    otra = {b.id: {"parque": {"distancia_m": 900, "nombre": "Parque", "conteo_radio": 1}}}
    assert "ninguno a menos de 2000 m" in _bloque([a, b], cercanias={**cerca, **otra}, categorias=["colegio"])
    assert "320" not in bloque and "OpenStreetMap" in bloque
    assert "Parque:" not in bloque and "Supermercado" not in _bloque([a, b])


def test_nunca_sale_la_direccion_ni_la_descripcion() -> None:
    bloque = _bloque([_ficha("A"), _ficha("B")])
    assert "Calle 10" not in bloque
    assert "Calle 10" not in _bloque([_ficha("A"), _ficha("B")], tabla=True)


def test_si_el_ruteo_cae_se_dice_y_no_hay_minutos() -> None:
    bloque = _bloque([_ficha("A"), _ficha("B")], ruteo_caido=True)
    assert InmobiliarioConfig().texto_ruteo_no_disponible in bloque and " min" not in bloque


def test_un_texto_del_negocio_con_huecos_raros_no_rompe_ni_agota_el_proceso() -> None:
    config = InmobiliarioConfig(texto_comparar_dif_precio="La {n.x} {n[a]} {valor:>999999999} {valor}")
    a, b = _ficha("A", precio=2), _ficha("B", precio=1)
    texto = comparar.bloque_comparacion(
        list(enumerate([a, b], start=1)), {}, [], "venta", None, "", "carro", config, tabla=False
    )
    assert "{n.x} {n[a]} {valor:>999999999} $1" in texto


def test_el_aviso_de_sin_trafico_solo_sale_si_hay_algun_tiempo() -> None:
    a, b = _ficha("A"), _ficha("B")
    assert "sin tráfico" not in _bloque([a, b], tiempos={a.id: None, b.id: None}, destino="X")
    assert "sin tráfico" in _bloque([a, b], tiempos={a.id: 10, b.id: None}, destino="X")
