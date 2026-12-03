"""Dirección y geocodificación del cliente de cobranza por la API admin (HU-COB-01, SPEC-56).

Requiere el stack local (Postgres + Redis).
"""

from __future__ import annotations

import os
import uuid
from datetime import date
from decimal import Decimal

import pytest

pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.aislamiento,
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

PW = "password123"
BASE = "/api/v1/pack/cobranza"


async def _tenant(email: str, slug: str) -> uuid.UUID:
    from _habilidades import onboard_tenant

    tid, _ = await onboard_tenant(
        name=f"Tenant {slug}",
        slug=slug,
        business_description="Negocio de prueba de direcciones de cobranza.",
        admin_email=email,
        admin_password=PW,
        packs=["pack_cobranza"],
    )
    return tid


async def _headers(app_client, email: str, tid: uuid.UUID) -> dict[str, str]:
    r = await app_client.post("/api/v1/auth/login", json={"identifier": email, "password": PW})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}", "X-Tenant-Id": str(tid)}


@pytest.fixture
def proveedor_falso(monkeypatch):
    from pack_cobranza import ubicacion

    from core.geocoding import GeocodingError, ResultadoGeocodificacion

    llamadas: list[str] = []

    async def cuota(_tenant):
        return None

    async def geo(direccion, *, pais=None):
        llamadas.append(direccion)
        if "inexistente" in direccion:
            raise GeocodingError(404, "geocoding_sin_resultado", "No se encontró")
        return ResultadoGeocodificacion(4.65, -74.05, direccion, "exacta", "locationiq")

    monkeypatch.setattr(ubicacion, "disponible", lambda: True)
    monkeypatch.setattr(ubicacion, "consumir_cuota", cuota)
    monkeypatch.setattr(ubicacion, "geocodificar", geo)
    return llamadas


async def _cartera(app_client, h) -> str:
    r = await app_client.post(f"{BASE}/portfolios", headers=h, json={"nombre": "Cartera A"})
    assert r.status_code in (200, 201), r.text
    return r.json()["id"]


async def test_alta_edicion_y_ruta_sin_ubicacion(app_client, proveedor_falso) -> None:
    slug = f"dir-cli-{uuid.uuid4().hex[:6]}"
    email = f"{slug}@test.local"
    tid = await _tenant(email, slug)
    h = await _headers(app_client, email, tid)
    cartera_id = await _cartera(app_client, h)

    # Alta con dirección: se geocodifica y queda ubicado.
    r = await app_client.post(
        f"{BASE}/clients",
        headers=h,
        json={"nombre": "Ana", "cartera_id": cartera_id, "direccion_negocio": "Cra 7 #10, Bogotá"},
    )
    assert r.status_code == 201, r.text
    ana = r.json()
    assert ana["geo_estado"] == "ubicado" and ana["latitud"] == 4.65
    assert ana["direccion_negocio"] == "Cra 7 #10, Bogotá"

    # Editar sin mandar dirección no la borra ni vuelve a geocodificar.
    llamadas = len(proveedor_falso)
    r = await app_client.put(
        f"{BASE}/clients/{ana['id']}",
        headers=h,
        json={"nombre": "Ana María", "cartera_id": cartera_id},
    )
    assert r.status_code == 200, r.text
    assert r.json()["direccion_negocio"] == "Cra 7 #10, Bogotá"
    assert len(proveedor_falso) == llamadas

    # Dirección que el proveedor no encuentra: se guarda sin inventar coordenadas.
    r = await app_client.post(
        f"{BASE}/clients",
        headers=h,
        json={"nombre": "Beto", "cartera_id": cartera_id, "direccion_negocio": "Calle inexistente 999"},
    )
    assert r.status_code == 201, r.text
    beto = r.json()
    assert beto["geo_estado"] == "sin_ubicar" and beto["latitud"] is None
    assert beto["geo_motivo"] == "geocoding_sin_resultado"

    # Sin dirección ni coordenadas.
    r = await app_client.post(
        f"{BASE}/clients", headers=h, json={"nombre": "Cleo", "cartera_id": cartera_id}
    )
    assert r.json()["geo_estado"] == "sin_direccion"


async def test_ruta_sin_clientes_ubicados_no_es_error(app_client) -> None:
    from pack_cobranza.models import Cartera, Cliente, Cuota, Prestamo

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    slug = f"ruta-sin-ub-{uuid.uuid4().hex[:6]}"
    email = f"{slug}@test.local"
    tid = await _tenant(email, slug)
    h = await _headers(app_client, email, tid)
    async with tenant_scope(tid):
        async with get_session() as s:
            cartera = Cartera(tenant_id=tid, nombre="Cartera B")
            s.add(cartera)
            await s.flush()
            cliente = Cliente(tenant_id=tid, cartera_id=cartera.id, nombre="Sin", apellido="Ubicar")
            s.add(cliente)
            await s.flush()
            prestamo = Prestamo(
                tenant_id=tid, cliente_id=cliente.id, cartera_id=cartera.id,
                valor=Decimal("100"), saldo=Decimal("100"), num_cuotas=2,
                tipo_interes=Decimal("10"), dias_entre_cuotas=1, fecha_otorgado=date.today(),
            )
            s.add(prestamo)
            await s.flush()
            s.add(
                Cuota(
                    tenant_id=tid, prestamo_id=prestamo.id, numero_cuota=1,
                    valor_esperado=Decimal("55"), fecha_vencimiento=date.today(),
                )
            )
            await s.commit()
            cartera_id, cliente_id = cartera.id, cliente.id

    r = await app_client.post(f"{BASE}/portfolios/{cartera_id}/route/optimize", headers=h)
    assert r.status_code == 201, r.text
    plan = r.json()
    assert plan["orden"] == []
    assert plan["sin_ubicar"] == [str(cliente_id)]
    assert plan["distancia_km"] == 0


async def test_importar_con_direccion_ubica_hasta_el_limite_y_el_resto_queda_pendiente(
    app_client, proveedor_falso, monkeypatch
) -> None:
    from pack_cobranza import importacion
    from pack_cobranza.importacion import ClienteImportado, importar
    from pack_cobranza.models import Cliente
    from sqlalchemy import select

    from core.db.session import get_session
    from core.qa.contrato_importacion import ContextoDeImportacion
    from core.shared.tenant import tenant_scope

    monkeypatch.setattr(importacion, "LIMITE_GEOCODIFICAR_AL_IMPORTAR", 2)
    slug = f"imp-dir-{uuid.uuid4().hex[:6]}"
    tid = await _tenant(f"{slug}@test.local", slug)
    filas = [
        ClienteImportado(cartera="Cartera I", numero_documento=f"20000000{i}", nombre=f"Cli{i}", direccion=f"Calle {i} #1")
        for i in range(4)
    ] + [ClienteImportado(cartera="Cartera I", numero_documento="300000000", nombre="SinDir")]
    res = await importar(tid, "clientes_y_prestamos", filas, ContextoDeImportacion(moneda="COP", zona_horaria="America/Bogota"), simular=False)
    assert len(res.nuevas) == 5

    async with tenant_scope(tid):
        async with get_session() as s:
            por_doc = {
                c.numero_documento: c
                for c in (await s.execute(select(Cliente).where(Cliente.tenant_id == tid))).scalars()
            }
    estados = [por_doc[f"20000000{i}"].geo_estado for i in range(4)]
    assert estados.count("ubicado") == 2 and estados.count("pendiente") == 2
    assert por_doc["300000000"].geo_estado == "sin_direccion"
    assert len(proveedor_falso) == 2  # solo se llamó al proveedor por el límite


async def test_geolocate_ubica_los_pendientes_de_la_cartera(app_client, proveedor_falso) -> None:
    from pack_cobranza.models import Cartera, Cliente

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    slug = f"geoloc-{uuid.uuid4().hex[:6]}"
    email = f"{slug}@test.local"
    tid = await _tenant(email, slug)
    h = await _headers(app_client, email, tid)
    async with tenant_scope(tid):
        async with get_session() as s:
            cartera = Cartera(tenant_id=tid, nombre="Cartera G")
            s.add(cartera)
            await s.flush()
            for i in range(3):
                s.add(Cliente(tenant_id=tid, cartera_id=cartera.id, nombre=f"P{i}", direccion_negocio=f"Calle {i}", geo_estado="pendiente"))
            await s.commit()
            cartera_id = cartera.id
    r = await app_client.post(f"{BASE}/portfolios/{cartera_id}/clients/geolocate", headers=h)
    assert r.status_code == 200, r.text
    assert r.json() == {"ubicados": 3, "sin_ubicar": 0, "pendientes": 0}
    # Una cartera de otro negocio no existe para este.
    r = await app_client.post(f"{BASE}/portfolios/{uuid.uuid4()}/clients/geolocate", headers=h)
    assert r.status_code == 404


async def test_datos_de_prueba_traen_ubicacion_sin_llamar_al_proveedor_y_la_ruta_funciona(
    app_client, monkeypatch
) -> None:
    from pack_cobranza import ubicacion
    from pack_cobranza.datos_de_prueba import CobranzaDePrueba, sembrar
    from pack_cobranza.models import Cliente
    from sqlalchemy import select

    from core.db.session import get_session
    from core.qa.contrato_datos import ContextoDeNegocio
    from core.shared.tenant import tenant_scope

    async def no_debe_llamarse(*_a, **_k):
        raise AssertionError("los datos de prueba no deben llamar al proveedor de mapas")

    monkeypatch.setattr(ubicacion, "geocodificar", no_debe_llamarse)
    monkeypatch.setattr(ubicacion, "consumir_cuota", no_debe_llamarse)

    slug = f"datos-ub-{uuid.uuid4().hex[:6]}"
    email = f"{slug}@test.local"
    tid = await _tenant(email, slug)
    h = await _headers(app_client, email, tid)
    prestamo = {"valor": 100000, "num_cuotas": 10, "tipo_interes": 10, "dias_entre_cuotas": 1, "hace_dias": 5, "cuotas_pagadas": 1}
    datos = CobranzaDePrueba.model_validate(
        {
            "carteras": [
                {
                    "nombre": "Cartera U",
                    "tipo_interes": 10,
                    "num_cuotas": 10,
                    "saldo_caja": 1000000,
                    "clientes": [
                        {"nombre": f"Cliente{i}", "numero_documento": f"90000000{i}", "prestamo": prestamo}
                        for i in range(10)
                    ],
                }
            ]
        }
    )
    registros = await sembrar(tid, "cartera", datos, ContextoDeNegocio(moneda="COP", zona_horaria="America/Bogota", sufijo="t1"))
    cartera_id = next(r.ref for r in registros if r.kind == "cartera")

    async with tenant_scope(tid):
        async with get_session() as s:
            clientes = list((await s.execute(select(Cliente).where(Cliente.tenant_id == tid))).scalars())
    estados = sorted(c.geo_estado for c in clientes)
    assert estados == ["sin_ubicar"] + ["ubicado"] * 9
    assert all(c.direccion_negocio for c in clientes)
    assert all(c.lat is not None for c in clientes if c.geo_estado == "ubicado")

    r = await app_client.post(f"{BASE}/portfolios/{cartera_id}/route/optimize", headers=h)
    assert r.status_code == 201, r.text
    plan = r.json()
    assert len(plan["orden"]) == 9 and len(plan["sin_ubicar"]) == 1
    assert plan["distancia_km"] > 0
