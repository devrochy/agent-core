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
