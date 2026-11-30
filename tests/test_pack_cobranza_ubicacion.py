"""Dirección y geocodificación de clientes de cobranza (HU-COB-01, SPEC-56)."""
from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from pack_cobranza import ubicacion

from core.geocoding import GeocodingError, ResultadoGeocodificacion

TENANT = uuid.uuid4()


def _cliente(**kw):
    base = {
        "direccion_negocio": None,
        "direccion_domicilio": None,
        "lat": None,
        "lng": None,
        "lat_domicilio": None,
        "lng_domicilio": None,
        "geo_estado": None,
        "geo_motivo": None,
        "geo_precision": None,
        "geo_proveedor": None,
        "geo_en": None,
    }
    base.update(kw)
    return SimpleNamespace(**base)


@pytest.fixture
def proveedor(monkeypatch):
    llamadas: list[str] = []

    async def cuota(_tenant):
        llamadas.append("cuota")

    async def geo(direccion, *, pais=None):
        llamadas.append(direccion)
        return ResultadoGeocodificacion(4.65, -74.05, "Cra 7 #10, Bogotá", "exacta", "locationiq")

    monkeypatch.setattr(ubicacion, "disponible", lambda: True)
    monkeypatch.setattr(ubicacion, "consumir_cuota", cuota)
    monkeypatch.setattr(ubicacion, "geocodificar", geo)
    return llamadas


def test_limpiar_direccion():
    assert ubicacion.limpiar_direccion("  Cra 7   #10 ") == "Cra 7 #10"
    assert ubicacion.limpiar_direccion("   ") is None
    assert ubicacion.limpiar_direccion(None) is None


@pytest.mark.asyncio
async def test_alta_con_direccion_geocodifica(proveedor):
    c = _cliente(direccion_negocio="Cra 7 #10")
    estado = await ubicacion.geolocalizar_cliente(TENANT, c, direccion_cambio=True)
    assert estado == "ubicado"
    assert (c.lat, c.lng) == (4.65, -74.05)
    assert c.geo_proveedor == "locationiq" and c.geo_precision == "exacta"
    assert c.geo_en is not None


@pytest.mark.asyncio
async def test_sin_direccion_ni_coordenadas(proveedor):
    c = _cliente()
    assert await ubicacion.geolocalizar_cliente(TENANT, c, direccion_cambio=True) == "sin_direccion"
    assert proveedor == []


@pytest.mark.asyncio
async def test_direccion_sin_cambio_no_vuelve_a_llamar(proveedor):
    c = _cliente(direccion_negocio="Cra 7 #10", lat=1.0, lng=2.0, geo_estado="ubicado")
    await ubicacion.geolocalizar_cliente(TENANT, c, direccion_cambio=False)
    assert proveedor == []
    assert (c.lat, c.lng) == (1.0, 2.0)


@pytest.mark.asyncio
async def test_coordenadas_manuales_ganan(proveedor):
    c = _cliente(direccion_negocio="Cra 7 #10", lat=1.0, lng=2.0)
    estado = await ubicacion.geolocalizar_cliente(
        TENANT, c, direccion_cambio=True, coordenadas_manuales=True
    )
    assert estado == "manual"
    assert proveedor == []
    assert c.geo_proveedor == "manual"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "esperado"),
    [(404, "sin_ubicar"), (422, "sin_ubicar"), (429, "pendiente"), (504, "pendiente")],
)
async def test_fallo_del_proveedor_no_inventa_coordenadas(monkeypatch, status, esperado):
    async def cuota(_tenant):
        return None

    async def geo(direccion, *, pais=None):
        raise GeocodingError(status, "geocoding_x", "falló")

    monkeypatch.setattr(ubicacion, "disponible", lambda: True)
    monkeypatch.setattr(ubicacion, "consumir_cuota", cuota)
    monkeypatch.setattr(ubicacion, "geocodificar", geo)
    c = _cliente(direccion_negocio="Calle inexistente 999")
    assert await ubicacion.geolocalizar_cliente(TENANT, c, direccion_cambio=True) == esperado
    assert c.lat is None and c.lng is None
    assert c.geo_motivo == "geocoding_x"


@pytest.mark.asyncio
async def test_proveedor_no_configurado_deja_pendiente(monkeypatch):
    monkeypatch.setattr(ubicacion, "disponible", lambda: False)
    c = _cliente(direccion_negocio="Cra 7 #10")
    assert await ubicacion.geolocalizar_cliente(TENANT, c, direccion_cambio=True) == "pendiente"
    assert c.geo_motivo == "geocoding_no_configurado"


@pytest.mark.asyncio
async def test_domicilio_distinto_se_geocodifica_aparte(proveedor):
    c = _cliente(direccion_negocio="Cra 7 #10", direccion_domicilio="Calle 1 #2")
    await ubicacion.geolocalizar_cliente(TENANT, c, direccion_cambio=True)
    assert proveedor.count("cuota") == 2
    assert c.lat_domicilio == 4.65


@pytest.mark.asyncio
async def test_coordenadas_previas_sin_direccion_quedan_manual(proveedor):
    c = _cliente(lat=1.0, lng=2.0)
    assert await ubicacion.geolocalizar_cliente(TENANT, c, direccion_cambio=False) == "manual"


@pytest.mark.asyncio
async def test_borrar_la_direccion_limpia_las_coordenadas_geocodificadas(proveedor):
    c = _cliente(lat=4.65, lng=-74.05, geo_estado="ubicado", geo_proveedor="locationiq")
    estado = await ubicacion.geolocalizar_cliente(TENANT, c, direccion_cambio=True)
    assert estado == "sin_direccion"
    assert c.lat is None and c.lng is None and c.geo_proveedor is None
