"""Recorrido de dos gestores del mismo negocio: cada uno ve lo suyo, en o fuera de zona y el dueño ve las alertas (HU-COB-07).

Requiere el stack local.
"""

from __future__ import annotations

import os
import uuid
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import pytest
from test_pack_cobranza_permisos_gestor import (
    BASE,
    PW,
    TODOS,
    Escenario,
    _escenario,
    _fijar_permisos,
    _login,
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
CLIENTE_A = (4.7110, -74.0721)
CLIENTE_B = (4.6097, -74.0817)
EN_ZONA_A = {"lat": 4.7111, "lng": -74.0721, "precisionM": 8, "capturadoEn": "2026-11-30T14:00:00Z"}
LEJOS_DE_B = {"lat": 4.6400, "lng": -74.0817, "precisionM": 8, "capturadoEn": "2026-11-30T14:05:00Z"}  # ~3,4 km

_SEGUNDO: dict[str, Segundo] = {}


class Segundo:
    """Segundo gestor del negocio del escenario, con su cartera, un cliente y un préstamo."""

    def __init__(self) -> None:
        self.email = ""
        self.gestor_id = uuid.uuid4()
        self.cartera_id = uuid.uuid4()
        self.cliente_id = uuid.uuid4()
        self.prestamo_id = uuid.uuid4()
        self.cuota_id = uuid.uuid4()
        self.token = ""

    def h(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"}


async def _dos_gestores(app_client) -> tuple[Escenario, Segundo]:
    from pack_cobranza.models import Cartera, Cliente, Cuota, Gestor, Prestamo

    from core.admin.auth import hash_password
    from core.db.models import Admin, TenantUser
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    esc = await _escenario(app_client, "dos-gestores")
    await _fijar_permisos(esc, set(TODOS))
    if esc.slug in _SEGUNDO:
        return esc, _SEGUNDO[esc.slug]
    b = Segundo()
    b.email = f"gestor-b-{esc.slug}@test.local"
    async with get_session() as session:
        admin = Admin(email=b.email, username=f"gb-{esc.slug}", password_hash=hash_password(PW), role="colaborador")
        session.add(admin)
        await session.flush()
        admin_id = admin.id
    async with tenant_scope(esc.tid):
        async with get_session() as session:
            session.add(TenantUser(tenant_id=esc.tid, admin_id=admin_id, role="colaborador"))
            session.add(Gestor(id=b.gestor_id, tenant_id=esc.tid, admin_id=admin_id, nombre="Gestor B"))
            await session.flush()
            session.add(Cartera(id=b.cartera_id, tenant_id=esc.tid, nombre="Cartera B", gestor_id=b.gestor_id))
            await session.flush()
            session.add(Cliente(id=b.cliente_id, tenant_id=esc.tid, cartera_id=b.cartera_id, nombre="Cliente B", lat=CLIENTE_B[0], lng=CLIENTE_B[1]))
            await session.flush()
            session.add(Prestamo(id=b.prestamo_id, tenant_id=esc.tid, cliente_id=b.cliente_id, cartera_id=b.cartera_id, valor=Decimal(100000), saldo=Decimal(100000), num_cuotas=10, dias_entre_cuotas=1, fecha_otorgado=date.today()))
            await session.flush()
            session.add(Cuota(id=b.cuota_id, tenant_id=esc.tid, prestamo_id=b.prestamo_id, numero_cuota=1, valor_esperado=Decimal(10000), fecha_vencimiento=date.today() + timedelta(days=1)))
            # El gestor A: su cliente queda ubicado para medir la zona.
            from pack_cobranza.models import Cliente as C

            a = await session.get(C, esc.cliente_id)
            a.lat, a.lng = CLIENTE_A  # type: ignore[union-attr]
    async with tenant_scope(esc.tid):
        async with get_session() as session:
            from pack_cobranza.models import GestorPermiso

            for p in TODOS:
                session.add(GestorPermiso(tenant_id=esc.tid, gestor_id=b.gestor_id, permiso=p, habilitado=True))
    b.token = await _login(app_client, b.email, esc.slug)
    _SEGUNDO[esc.slug] = b
    return esc, b


def _cuerpo(prestamo: Any, cliente: Any, cuota: Any, **extra: Any) -> dict[str, Any]:
    return {
        "resultado": "pago", "tipoPago": "cuota", "valor": 10000, "metodoPago": "efectivo",
        "prestamoId": str(prestamo), "clienteId": str(cliente), "cuotaId": str(cuota), **extra,
    }  # fmt: skip


async def _owner(app_client, esc: Escenario) -> dict[str, str]:
    login = await app_client.post("/api/v1/auth/login", json={"identifier": esc.owner_email, "password": PW})
    assert login.status_code == 200, login.text
    return {"Authorization": f"Bearer {login.json()['token']}", "X-Tenant-Id": str(esc.tid)}


async def test_cada_gestor_ve_solo_su_cartera(app_client) -> None:
    esc, b = await _dos_gestores(app_client)
    mias_a = await app_client.get(f"{BASE}/gestor/mis-carteras", headers=esc.h())
    mias_b = await app_client.get(f"{BASE}/gestor/mis-carteras", headers=b.h())
    assert mias_a.status_code == 200 and mias_b.status_code == 200, (mias_a.text, mias_b.text)
    assert str(esc.cartera_id) in mias_a.text and str(b.cartera_id) not in mias_a.text
    assert str(b.cartera_id) in mias_b.text and str(esc.cartera_id) not in mias_b.text

    # Y la cartera ajena no se abre ni por id directo.
    ajena = await app_client.get(f"{BASE}/gestor/carteras/{b.cartera_id}/clientes", headers=esc.h())
    assert ajena.status_code in (403, 404), ajena.text
    cobro_ajeno = await app_client.post(
        f"{BASE}/gestor/carteras/{b.cartera_id}/visitas/pago",
        json=_cuerpo(b.prestamo_id, b.cliente_id, b.cuota_id, ubicacion=EN_ZONA_A), headers=esc.h(),
    )
    assert cobro_ajeno.status_code in (403, 404), cobro_ajeno.text


async def test_en_zona_y_fuera_de_zona_y_el_dueno_ve_la_alerta(app_client) -> None:
    esc, b = await _dos_gestores(app_client)

    a_ok = await app_client.post(
        f"{esc.ruta}/visitas/pago",
        json=_cuerpo(esc.prestamo_id, esc.cliente_id, esc.cuota_ids[0], ubicacion=EN_ZONA_A), headers=esc.h(),
    )
    assert a_ok.status_code == 201, a_ok.text
    assert a_ok.json()["zonaEstado"] == "en_zona"

    b_lejos = await app_client.post(
        f"{BASE}/gestor/carteras/{b.cartera_id}/visitas/pago",
        json=_cuerpo(b.prestamo_id, b.cliente_id, b.cuota_id, ubicacion=LEJOS_DE_B), headers=b.h(),
    )
    assert b_lejos.status_code == 201, b_lejos.text  # fuera de zona no bloquea el cobro
    assert b_lejos.json()["zonaEstado"] == "fuera_de_zona" and b_lejos.json()["distanciaM"] > 3000

    h = await _owner(app_client, esc)
    fuera_b = await app_client.get(f"{ADMIN}/portfolios/{b.cartera_id}/checkins?solo_fuera_de_zona=true", headers=h)
    assert fuera_b.status_code == 200, fuera_b.text
    assert fuera_b.json()["fuera_de_zona"] >= 1 and all(i["zona_estado"] == "fuera_de_zona" for i in fuera_b.json()["items"])
    fuera_a = await app_client.get(f"{ADMIN}/portfolios/{esc.cartera_id}/checkins?solo_fuera_de_zona=true", headers=h)
    assert fuera_a.json()["items"] == []  # el gestor A estuvo en zona: su cartera no tiene alertas

    # La alerta del propietario llega al centro de notificaciones sin coordenadas.
    from pack_cobranza.models import Visita  # noqa: F401
    from sqlalchemy import select

    from core.db.models import Notification
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(esc.tid):
        async with get_session() as session:
            avisos = (await session.execute(select(Notification).where(Notification.tenant_id == esc.tid, Notification.event_key == "cobranza.visita_fuera_de_zona"))).scalars().all()
    assert avisos, "el propietario debe tener la alerta de visita fuera de zona"
    assert not any("4.64" in str(a.data) or "-74.08" in str(a.data) for a in avisos)


async def test_la_ruta_de_cada_gestor_es_solo_de_su_cartera(app_client) -> None:
    esc, b = await _dos_gestores(app_client)
    r = await app_client.post(f"{BASE}/gestor/carteras/{b.cartera_id}/trayecto", headers=b.h())
    assert r.status_code == 201, r.text
    ids_b = {p["clienteId"] for t in r.json()["ordenClientes"] for p in t}
    assert ids_b == {str(b.cliente_id)}

    ajena = await app_client.post(f"{BASE}/gestor/carteras/{b.cartera_id}/trayecto", headers=esc.h())
    assert ajena.status_code in (403, 404), ajena.text
