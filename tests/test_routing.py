"""Ruteo como servicio de plataforma (HU-INMO-35, ADR-0163): redondeo, perfiles, producción y caída de OSRM."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from core.routing import (
    RoutingError,
    disponible,
    modos_disponibles,
    redondear_minutos,
    service,
    tiempo_de_viaje,
)
from core.routing.config import get_routing_settings

MANIZALES = (5.0689, -75.5174)
CERCA = (5.0700, -75.5000)


@pytest.fixture(autouse=True)
def _limpio(monkeypatch: pytest.MonkeyPatch):
    for nombre in (
        "ROUTING_PROVIDER",
        "ROUTING_BASE_URL",
        "ROUTING_BASE_URL_BICI",
        "ROUTING_BASE_URL_PIE",
    ):
        monkeypatch.delenv(nombre, raising=False)
    get_routing_settings.cache_clear()
    yield
    get_routing_settings.cache_clear()


def _config(monkeypatch: pytest.MonkeyPatch, **valores: str) -> None:
    for nombre, valor in valores.items():
        monkeypatch.setenv(nombre, valor)
    get_routing_settings.cache_clear()


def _osrm(monkeypatch: pytest.MonkeyPatch, manejador: Any) -> list[httpx.Request]:
    """Sustituye el cliente HTTP por un transporte simulado; devuelve las peticiones que llegaron."""
    vistas: list[httpx.Request] = []
    real = httpx.AsyncClient

    def atender(request: httpx.Request) -> httpx.Response:
        vistas.append(request)
        return manejador(request)

    monkeypatch.setattr(
        service.httpx,
        "AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(atender), **kw),
    )
    return vistas


@pytest.mark.parametrize(
    ("segundos", "esperado"),
    [
        (0, 5),
        (60, 5),
        (7 * 60, 5),
        (8 * 60, 10),
        (12 * 60 + 29, 10),
        (12.6 * 60, 15),
        (47 * 60, 45),
        (48 * 60, 50),
    ],
)
def test_los_minutos_se_redondean_a_5_y_nunca_son_cero(segundos: float, esperado: int) -> None:
    assert redondear_minutos(segundos) == esperado


def test_sin_proveedor_el_ruteo_no_esta_disponible() -> None:
    assert not disponible("carro") and modos_disponibles() == []


async def test_sin_proveedor_lanza_error_y_no_inventa(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(RoutingError) as e:
        await tiempo_de_viaje(MANIZALES, [CERCA], "carro")
    assert e.value.code == "routing_no_disponible"


async def test_el_fake_es_determinista_y_respeta_el_modo(monkeypatch: pytest.MonkeyPatch) -> None:
    _config(monkeypatch, ROUTING_PROVIDER="fake")
    carro = await tiempo_de_viaje(MANIZALES, [CERCA], "carro")
    assert carro == await tiempo_de_viaje(MANIZALES, [CERCA], "carro")
    pie = await tiempo_de_viaje(MANIZALES, [CERCA], "pie")
    assert pie[0] is not None and carro[0] is not None and pie[0] > carro[0]
    assert all(m % 5 == 0 for m in (*carro, *pie) if m is not None)
    assert modos_disponibles() == ["carro", "bici", "pie"]


async def test_el_fake_no_existe_en_produccion(monkeypatch: pytest.MonkeyPatch) -> None:
    from core.config import get_settings

    _config(monkeypatch, ROUTING_PROVIDER="fake")
    monkeypatch.setattr(get_settings(), "app_env", "production")
    assert not disponible("carro")
    with pytest.raises(RoutingError):
        await tiempo_de_viaje(MANIZALES, [CERCA], "carro")


async def test_osrm_arma_la_tabla_con_lng_lat_y_redondea(monkeypatch: pytest.MonkeyPatch) -> None:
    _config(monkeypatch, ROUTING_PROVIDER="osrm", ROUTING_BASE_URL="http://osrm:5000")
    vistas = _osrm(
        monkeypatch,
        lambda r: httpx.Response(200, json={"code": "Ok", "durations": [[0.0, 1000.0, None]]}),
    )
    r = await tiempo_de_viaje(MANIZALES, [CERCA, (5.1, -75.4), (5.2, -75.3)], "carro")
    assert r == [5, 15, None]
    (peticion,) = vistas
    assert peticion.url.path.startswith("/table/v1/driving/-75.517400,5.068900;")
    assert (
        peticion.url.params["sources"] == "0" and peticion.url.params["annotations"] == "duration"
    )


async def test_un_modo_sin_perfil_no_se_deriva_del_carro(monkeypatch: pytest.MonkeyPatch) -> None:
    _config(monkeypatch, ROUTING_PROVIDER="osrm", ROUTING_BASE_URL="http://osrm:5000")
    vistas = _osrm(
        monkeypatch, lambda r: httpx.Response(200, json={"code": "Ok", "durations": [[60.0]]})
    )
    assert modos_disponibles() == ["carro"]
    with pytest.raises(RoutingError) as e:
        await tiempo_de_viaje(MANIZALES, [CERCA], "pie")
    assert e.value.code == "routing_no_disponible" and vistas == []


async def test_cada_modo_usa_su_propio_servidor(monkeypatch: pytest.MonkeyPatch) -> None:
    _config(
        monkeypatch,
        ROUTING_PROVIDER="osrm",
        ROUTING_BASE_URL="http://osrm-carro:5000",
        ROUTING_BASE_URL_PIE="http://osrm-pie:5000",
    )
    vistas = _osrm(
        monkeypatch, lambda r: httpx.Response(200, json={"code": "Ok", "durations": [[600.0]]})
    )
    await tiempo_de_viaje(MANIZALES, [CERCA], "pie")
    assert vistas[0].url.host == "osrm-pie" and "/foot/" in vistas[0].url.path


@pytest.mark.parametrize(
    "respuesta",
    [
        httpx.Response(500),
        httpx.Response(200, json={"code": "NoTable"}),
        httpx.Response(
            200, json={"code": "Ok", "durations": [[1.0, 2.0]]}
        ),  # no coincide con los destinos
        httpx.Response(200, content=b"no es json"),
    ],
)
async def test_si_osrm_falla_o_responde_raro_hay_error_de_negocio(
    monkeypatch: pytest.MonkeyPatch, respuesta: httpx.Response
) -> None:
    _config(monkeypatch, ROUTING_PROVIDER="osrm", ROUTING_BASE_URL="http://osrm:5000")
    _osrm(monkeypatch, lambda r: respuesta)
    with pytest.raises(RoutingError) as e:
        await tiempo_de_viaje(MANIZALES, [CERCA], "carro")
    assert e.value.code == "routing_no_disponible"


async def test_un_timeout_es_error_de_negocio_sin_coordenadas(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _config(monkeypatch, ROUTING_PROVIDER="osrm", ROUTING_BASE_URL="http://osrm:5000")

    def tarda(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("lento", request=request)

    _osrm(monkeypatch, tarda)
    with pytest.raises(RoutingError) as e:
        await tiempo_de_viaje(MANIZALES, [CERCA], "carro")
    assert "5.06" not in e.value.message and "75.5" not in e.value.message


async def test_coordenadas_fuera_de_rango_y_modo_invalido(monkeypatch: pytest.MonkeyPatch) -> None:
    _config(monkeypatch, ROUTING_PROVIDER="fake")
    with pytest.raises(RoutingError) as e:
        await tiempo_de_viaje(MANIZALES, [(95.0, 10.0)], "carro")
    assert e.value.code == "routing_coordenadas_invalidas"
    with pytest.raises(RoutingError) as e2:
        await tiempo_de_viaje(MANIZALES, [CERCA], "avion")
    assert e2.value.code == "routing_modo_invalido"
    assert await tiempo_de_viaje(MANIZALES, [], "carro") == []
