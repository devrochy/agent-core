"""Anomalías de Cobranza del ciclo 2027-01-01: configuración, auditoría, cierre diario y baja del gestor.

Requiere el stack local.
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from _api_helpers import api_headers, uniq
from sqlalchemy import select
from test_pack_cobranza_permisos_gestor import PW, TODOS, Escenario, _escenario, _fijar_permisos

pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.aislamiento,
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

ADMIN = "/api/v1/pack/cobranza"


async def _listo(app_client, clave: str = "anomalias-cob") -> tuple[Escenario, dict[str, str]]:
    esc = await _escenario(app_client, clave)
    await _fijar_permisos(esc, set(TODOS))
    return esc, await api_headers(app_client, esc.tid, email=esc.owner_email, password=PW)


async def _agregar(esc: Escenario, *filas: Any) -> None:
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(esc.tid), get_session() as session:
        for fila in filas:
            session.add(fila)
            await session.flush()


# ------------------------------------------------------------------ A-31
async def test_guardar_un_ajuste_no_apaga_lo_que_viene_encendido(app_client) -> None:
    from pack_cobranza.models import Cartera

    esc, h = await _listo(app_client)
    cartera = Cartera(id=uuid.uuid4(), tenant_id=esc.tid, nombre="Cartera nueva")
    await _agregar(esc, cartera)
    url = f"{ADMIN}/portfolios/{cartera.id}/config"
    valores = (await app_client.get(url, headers=h)).json()["values"]
    assert valores["mostrar_prestamos"] is valores["mostrar_cobro_estimado"] is valores["mostrar_caja"] is True
    assert valores["eliminar_pagos_apk"] is False and valores["cuotas_minimas_prestamo"] == 1
    assert valores["dias_no_laborables"] == "solo_domingos" and valores["cupo_default"] == 0
    # El panel reenvía la ficha completa con el ajuste cambiado.
    r = await app_client.put(url, json={"values": {**valores, "ruta_habilitada": True}}, headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["values"] == {**valores, "ruta_habilitada": True}


# ------------------------------------------------------------------ A-46
async def test_la_auditoria_dice_quien_hizo_el_cambio(app_client) -> None:
    from pack_cobranza.models import Cliente

    from core.db.models import Admin, Customer
    from core.db.session import get_session

    esc, h = await _listo(app_client)
    async with get_session() as session:
        owner = (await session.execute(select(Admin).where(Admin.email == esc.owner_email))).scalar_one()
        owner.nombre = "Marta Dueña"
    soporte = await api_headers(app_client, esc.tid)
    r = await app_client.put(f"{ADMIN}/collectors/{esc.gestor_id}", json={"nombre": "Gestor Permisos"}, headers=soporte)
    assert r.status_code == 200, r.text
    customer = Customer(id=uuid.uuid4(), tenant_id=esc.tid, channel="manual", external_id=uniq("aud"), name="Auditada")
    cliente = Cliente(id=uuid.uuid4(), tenant_id=esc.tid, cartera_id=esc.cartera_id, customer_id=customer.id, nombre="Auditada")
    await _agregar(esc, customer, cliente)

    r = await app_client.put(f"{ADMIN}/portfolios/{esc.cartera_id}", json={"nombre": "Cartera P", "gestor_id": str(esc.gestor_id)}, headers=h)
    assert r.status_code == 200, r.text
    r = await app_client.patch(
        f"/api/v1/admin/leads/{customer.id}/pack/pack_cobranza", json={"valores": {"color_riesgo": "rojo"}}, headers=h
    )
    assert r.status_code == 200, r.text
    r = await app_client.post(
        f"{esc.ruta}/visitas/no-pago", json={"prestamoId": str(esc.prestamo_id), "clienteId": str(esc.cliente_id)}, headers=esc.h()
    )
    assert r.status_code == 201, r.text

    filas = (await app_client.get(f"{ADMIN}/audit", headers=h)).json()["filas"]
    quien = {(f["entidad"], f["entidad_id"]): f["actor"] for f in reversed(filas)}
    assert quien[("cartera", str(esc.cartera_id)[:8])] == "Marta Dueña"
    assert quien[("cliente", str(cliente.id)[:8])] == "Marta Dueña"
    assert quien[("gestor", str(esc.gestor_id)[:8])] == "Soporte de la plataforma"
    assert next(f["actor"] for f in filas if f["entidad"] == "visita") == esc.gestor_email


# ------------------------------------------------------------------ A-89
async def test_el_cierre_usa_el_dia_del_negocio(app_client) -> None:
    from pack_cobranza.jobs import snapshot_cartera
    from pack_cobranza.models import Abono, Cartera, Cliente, Prestamo, ReporteDiario

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    esc, _ = await _listo(app_client)
    t = esc.tid
    cartera = Cartera(id=uuid.uuid4(), tenant_id=t, nombre="Cierre")
    cliente = Cliente(id=uuid.uuid4(), tenant_id=t, cartera_id=cartera.id, nombre="Cierre")
    prestamo = Prestamo(
        id=uuid.uuid4(), tenant_id=t, cliente_id=cliente.id, cartera_id=cartera.id, valor=Decimal(9000), saldo=Decimal(9000),
        num_cuotas=1, dias_entre_cuotas=1, fecha_otorgado=date(2026, 12, 1),
    )  # fmt: skip

    def abono(valor: int, utc: datetime) -> Abono:
        return Abono(tenant_id=t, prestamo_id=prestamo.id, cliente_id=cliente.id, valor=Decimal(valor), metodo_pago="efectivo", registrado_por="gestor", fecha_hora=utc)

    await _agregar(
        esc, cartera, cliente, prestamo,
        abono(1, datetime(2026, 12, 15, 1, tzinfo=UTC)),  # 14 dic, 8 p. m. en Colombia
        abono(20, datetime(2026, 12, 15, 15, tzinfo=UTC)),  # 15 dic, 10 a. m.
        abono(300, datetime(2026, 12, 16, 1, tzinfo=UTC)),  # 15 dic, 8 p. m.
    )  # fmt: skip
    async with tenant_scope(t), get_session() as session:
        for dia in (14, 15, 16):
            await snapshot_cartera(session, t, cartera, date(2026, 12, dia))
    async with tenant_scope(t), get_session() as session:
        filas = await session.execute(select(ReporteDiario.fecha, ReporteDiario.cobrado).where(ReporteDiario.cartera_id == cartera.id))
        cobrado = {f.day: int(v) for f, v in filas.all()}
    assert cobrado == {14: 1, 15: 320, 16: 0}


# ------------------------------------------------------------------ A-93
async def _gestor_nuevo(app_client, h: dict[str, str]) -> tuple[str, str]:
    correo = f"{uniq('baja-gestor')}@test.local"
    r = await app_client.post(f"{ADMIN}/collectors", json={"nombre": "Ana", "correo": correo, "password": PW}, headers=h)
    assert r.status_code == 201, r.text
    return r.json()["collector"]["id"], correo


async def _cuenta(correo: str):
    from core.db.models import Admin
    from core.db.session import get_session

    async with get_session() as session:
        return (await session.execute(select(Admin).where(Admin.email == correo))).scalar_one()


async def test_eliminar_un_gestor_da_de_baja_su_cuenta(app_client) -> None:
    esc, h = await _listo(app_client)
    gid, correo = await _gestor_nuevo(app_client, h)
    assert (await app_client.delete(f"{ADMIN}/collectors/{gid}", headers=h)).status_code == 204
    cuenta = await _cuenta(correo)
    assert cuenta.active is False and cuenta.deleted_from_tenant_id == esc.tid
    r = await app_client.post("/api/v1/auth/login", json={"identifier": correo, "password": PW})
    assert r.status_code == 401, r.text
    # El mismo correo no crea otra cuenta: la dada de baja se restaura desde Equipo.
    r = await app_client.post(f"{ADMIN}/collectors", json={"nombre": "Ana", "correo": correo, "password": PW}, headers=h)
    assert r.status_code == 400, r.text


async def test_eliminar_un_gestor_conserva_una_cuenta_que_ya_existia(app_client) -> None:
    from core.db.models import Admin
    from core.db.session import get_session

    _, h = await _listo(app_client, "anomalias-cob-b")  # el plan admite dos colaboradores
    gid, correo = await _gestor_nuevo(app_client, h)
    async with get_session() as session:
        cuenta = (await session.execute(select(Admin).where(Admin.email == correo))).scalar_one()
        cuenta.created_at -= timedelta(days=30)
    assert (await app_client.delete(f"{ADMIN}/collectors/{gid}", headers=h)).status_code == 204
    assert (await _cuenta(correo)).active is True


async def test_eliminar_un_gestor_con_otros_permisos_conserva_su_cuenta(app_client) -> None:
    from core.db.models import AdminPermission
    from core.db.session import get_session

    esc, h = await _listo(app_client)
    gid, correo = await _gestor_nuevo(app_client, h)
    cuenta = await _cuenta(correo)
    async with get_session() as session:
        session.add(AdminPermission(admin_id=cuenta.id, section="conversations", access="write", tenant_id=esc.tid))
    assert (await app_client.delete(f"{ADMIN}/collectors/{gid}", headers=h)).status_code == 204
    cuenta = await _cuenta(correo)
    assert cuenta.active is True and cuenta.deleted_at is None


