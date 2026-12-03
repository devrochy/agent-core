"""Ruta del día: panel y API del gestor ordenan igual, en trayectos, y se compara con lo real (HU-COB-04).

Requiere el stack local.
"""

from __future__ import annotations

import os
import random
import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest
from test_pack_cobranza_permisos_gestor import (
    PW,
    TODOS,
    Escenario,
    _escenario,
    _fijar_permisos,
)

pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.aislamiento,
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

ADMIN = "/api/v1/pack/cobranza"
_CREADO: set[uuid.UUID] = set()


async def _con_clientes(app_client) -> Escenario:
    """12 clientes con préstamo en dos barrios (~35 km), uno sin ubicación y uno ya existente del escenario."""
    from pack_cobranza.models import Cliente, Cuota, Prestamo

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    esc = await _escenario(app_client, "ruta")
    await _fijar_permisos(esc, set(TODOS))
    if esc.cartera_id in _CREADO:
        return esc
    _CREADO.add(esc.cartera_id)
    r = random.Random(7)
    async with tenant_scope(esc.tid):
        async with get_session() as session:
            cli = await session.get(Cliente, esc.cliente_id)
            cli.lat, cli.lng = 4.80, -74.05  # type: ignore[union-attr]
            puntos = [(4.80 + r.uniform(-0.002, 0.002), -74.05 + r.uniform(-0.002, 0.002)) for _ in range(5)]
            puntos += [(4.50 + r.uniform(-0.002, 0.002), -74.10 + r.uniform(-0.002, 0.002)) for _ in range(6)]
            puntos += [(None, None)]  # type: ignore[list-item]
            for i, (lat, lng) in enumerate(puntos):
                c = Cliente(tenant_id=esc.tid, cartera_id=esc.cartera_id, nombre=f"Ruta {i:02d}", lat=lat, lng=lng)
                session.add(c)
                await session.flush()
                p = Prestamo(tenant_id=esc.tid, cliente_id=c.id, cartera_id=esc.cartera_id, valor=Decimal(50000), saldo=Decimal(50000), num_cuotas=1, dias_entre_cuotas=1, fecha_otorgado=date.today())
                session.add(p)
                await session.flush()
                session.add(Cuota(tenant_id=esc.tid, prestamo_id=p.id, numero_cuota=1, valor_esperado=Decimal(50000), fecha_vencimiento=date.today() + timedelta(days=1)))
    return esc


async def _owner(app_client, esc: Escenario) -> dict[str, str]:
    login = await app_client.post("/api/v1/auth/login", json={"identifier": esc.owner_email, "password": PW})
    assert login.status_code == 200, login.text
    return {"Authorization": f"Bearer {login.json()['token']}", "X-Tenant-Id": str(esc.tid)}


async def test_panel_y_gestor_devuelven_el_mismo_orden_en_trayectos(app_client) -> None:
    esc = await _con_clientes(app_client)
    h = await _owner(app_client, esc)

    r = await app_client.post(f"{ADMIN}/portfolios/{esc.cartera_id}/route/optimize", headers=h)
    assert r.status_code == 201, r.text
    panel = r.json()
    assert len(panel["orden"]) == 12 and len(panel["sin_ubicar"]) == 1  # 12 con ubicación (11 + el original) y 1 sin
    assert len(panel["trayectos"]) == 2 and all(len(t) <= 9 for t in panel["trayectos"])
    assert [i for t in panel["trayectos"] for i in t] == panel["orden"]

    g = await app_client.post(f"{esc.ruta}/trayecto", headers=esc.h())
    assert g.status_code == 201, g.text
    gestor = g.json()
    assert [p["clienteId"] for t in gestor["ordenClientes"] for p in t] == panel["orden"]
    assert len(gestor["ordenClientes"]) == 2
    assert gestor["distanciaEstimadaKm"] == panel["distancia_km"] and gestor["tiempoEstimadoMin"] == panel["tiempo_min"]
    assert gestor["sinUbicar"] == panel["sin_ubicar"]


async def test_el_gestor_lee_el_plan_guardado_por_trayectos(app_client) -> None:
    esc = await _con_clientes(app_client)
    h = await _owner(app_client, esc)
    await app_client.post(f"{ADMIN}/portfolios/{esc.cartera_id}/route/optimize", headers=h)
    r = await app_client.get(f"{esc.ruta}/trayecto-diario", headers=esc.h())
    assert r.status_code == 200, r.text
    assert len(r.json()["trayectos"]["ordenClientes"]) == 2


async def test_plan_contra_recorrido_real(app_client) -> None:
    esc = await _con_clientes(app_client)
    h = await _owner(app_client, esc)
    await app_client.post(f"{ADMIN}/portfolios/{esc.cartera_id}/route/optimize", headers=h)
    puntos = [{"latitud": 4.600 + i * 0.001, "longitud": -74.08} for i in range(21)]  # ≈ 2,2 km
    r = await app_client.post(f"{esc.ruta}/trayectoria-real", json={"puntos": puntos}, headers=esc.h())
    assert r.status_code == 201, r.text

    ruta = await app_client.get(f"{ADMIN}/portfolios/{esc.cartera_id}/route", headers=h)
    assert ruta.status_code == 200, ruta.text  # la trayectoria real no rompe la lectura del plan
    body = ruta.json()
    assert len(body["plan"]["trayectos"]) == 2 and body["plan"]["distancia_km"] > 0
    assert 2.1 < body["real"]["km"] < 2.3
    assert len(body["real"]["puntos"]) >= 2
