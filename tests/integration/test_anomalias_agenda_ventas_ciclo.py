"""Anomalías de Agenda y Ventas del ciclo 2027-01-01. Requiere el stack local."""

from __future__ import annotations

import os
import uuid
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from _api_helpers import api_headers, uniq
from sqlalchemy import select
from test_calendar_interno import _tenant_calendario
from test_pack_commerce_pedido_de_mostrador import URL, _cuerpo, _h, _negocio, _variante

pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.aislamiento,
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]


@pytest.fixture(scope="module", autouse=True)
async def _packs_registrados() -> None:
    from core.plugin_manager import plugin_manager

    plugin_manager.scan()
    await plugin_manager.sync_registry()


async def _agregar(tid: uuid.UUID, *filas: Any) -> None:
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid), get_session() as session:
        for fila in filas:
            session.add(fila)
            await session.flush()


def _cliente(tid: uuid.UUID, canal: str = "manual"):
    from core.db.models import Customer

    return Customer(id=uuid.uuid4(), tenant_id=tid, channel=canal, external_id=uniq("cli"), name="Cliente")


def _cita(tid: uuid.UUID, inicio: datetime, **extra: Any):
    from pack_calendar.models import Appointment

    return Appointment(
        id=uuid.uuid4(), tenant_id=tid, title="Cita manual", start_at=inicio, end_at=inicio + timedelta(hours=1),
        timezone="America/Bogota", created_by="panel", **extra,
    )  # fmt: skip


# ------------------------------------------------------------------ A-27
async def test_las_citas_del_cliente_salen_en_la_hora_del_negocio() -> None:
    from pack_calendar.providers import _resolver

    from core.shared.tenant import tenant_scope

    tid = await _tenant_calendario()
    cliente = _cliente(tid)
    await _agregar(
        tid, cliente,
        _cita(tid, datetime(2031, 1, 5, 15, tzinfo=UTC), customer_id=cliente.id),
        _cita(tid, datetime(2026, 1, 6, 1, tzinfo=UTC), customer_id=cliente.id, status="completed"),
    )  # fmt: skip
    async with tenant_scope(tid):
        datos = (await _resolver([cliente.id]))[cliente.id]
    assert datos["proxima_cita"] == "2031-01-05 10:00 · agendada"
    assert datos["ultima_cita"] == "2026-01-05 20:00 · atendida"


# ------------------------------------------------------------------ A-44
async def test_los_datos_de_prueba_respetan_una_hora_ya_ocupada() -> None:
    from pack_calendar.models import Appointment
    from pack_calendar.seed import sembrar_agenda

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid = await _tenant_calendario()
    manana = datetime.combine(date.today() + timedelta(days=1), time(10), tzinfo=ZoneInfo("America/Bogota"))
    await _agregar(tid, _cita(tid, manana))
    creados: list[tuple[str, uuid.UUID]] = []
    data = {"citas": [{"en_dias": 1, "hora": "10:00", "title": "Choca"}, {"en_dias": 1, "hora": "14:00", "title": "Cabe"}]}
    pasos = await sembrar_agenda(tid, data, creados)
    async with tenant_scope(tid), get_session() as session:
        titulos = set((await session.execute(select(Appointment.title).where(Appointment.tenant_id == tid))).scalars())
    assert titulos == {"Cita manual", "Cabe"} and [k for k, _ in creados] == ["cita"]
    assert any("Choca omitida" in p for p in pasos)


# ------------------------------------------------------------------ A-51
@pytest.mark.parametrize("con_whatsapp", [True, False])
async def test_no_vino_dice_si_se_le_ofrece_reagendar(app_client, con_whatsapp) -> None:
    from core.db.models import Conversation

    tid = await _tenant_calendario()
    cliente = _cliente(tid, "whatsapp" if con_whatsapp else "manual")
    cita = _cita(tid, datetime.now(UTC) - timedelta(hours=3), customer_id=cliente.id)
    await _agregar(tid, cliente, cita)
    if con_whatsapp:
        await _agregar(tid, Conversation(tenant_id=tid, customer_id=cliente.id, channel="whatsapp", status="open"))
    url = f"/api/v1/pack/calendar/appointments/{cita.id}/asistencia"
    h = await api_headers(app_client, tid)
    r = await app_client.post(url, json={"asistio": False}, headers=h)
    assert r.status_code == 200 and r.json()["ofrece_reagendar"] is con_whatsapp, r.text
    r = await app_client.post(url, json={"asistio": True}, headers=h)
    assert r.status_code == 200 and r.json()["ofrece_reagendar"] is None, r.text


# ------------------------------------------------------------------ A-29
def _pedido(tid: uuid.UUID, cliente: uuid.UUID, n: int, total: int, **extra: Any):
    from pack_commerce.models import Order

    return Order(
        id=uuid.uuid4(), tenant_id=tid, customer_id=cliente, total=total, idempotency_key=uniq("k"), order_seq=n,
        public_order_number=f"OC-{n}", **extra,
    )  # fmt: skip


async def _ventas(tid: uuid.UUID, cliente: uuid.UUID) -> tuple[Any, ...]:
    from pack_commerce.providers import _facet_query, _resolver
    from pack_commerce.skills import classify_customer

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        d = (await _resolver([cliente]))[cliente]
        async with get_session() as session:
            facetas = dict((await session.execute(await _facet_query("clasificacion"))).tuples().all())
        segmento = await classify_customer(cliente)
    assert facetas[cliente] == segmento == d["clasificacion"].lower()
    return segmento, d["pedidos"], d["total_compras"]


async def test_los_cancelados_y_devueltos_no_cuentan_como_compra() -> None:
    from pack_commerce.models import OrderReturn

    tid = await _negocio()
    c = _cliente(tid)
    await _agregar(tid, c, *(_pedido(tid, c.id, n, 1000, status="cancelado") for n in range(1, 5)))
    assert await _ventas(tid, c.id) == ("nuevo", 0, 0.0)

    def devolucion(pedido, valor: int):
        return OrderReturn(tenant_id=tid, order_id=pedido.id, reason="otro", amount=valor, idempotency_key=uniq("d"), request_hash="x")

    parcial, completa = (_pedido(tid, c.id, n, 1000, status="entregado", payment_status="pagado") for n in (5, 6))
    await _agregar(
        tid, parcial, completa, devolucion(parcial, 300), devolucion(completa, 1000),
        _pedido(tid, c.id, 7, 1000, status="entregado", payment_status="devuelto"),
    )  # fmt: skip
    assert await _ventas(tid, c.id) == ("ocasional", 1, 700.0)


# ------------------------------------------------------------------ A-30
async def test_el_pedido_de_mostrador_conserva_telefono_y_correo(app_client) -> None:
    from pack_commerce.models import Order

    from core.db.models import Customer
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    v = await _variante(tid)
    h = await api_headers(app_client, tid)
    correo = f"{uniq('ana')}@test.local"

    async def vender(**cliente: str) -> Customer:
        r = await app_client.post(URL, json=_cuerpo(v, 1, customer=cliente), headers=_h(h))
        assert r.status_code == 201, r.text
        async with tenant_scope(tid), get_session() as session:
            return (await session.execute(select(Customer).join(Order, Order.customer_id == Customer.id).where(Order.id == uuid.UUID(r.json()["id"])))).scalar_one()

    ana = await vender(name="Ana", phone="+573001112233", email=correo)
    assert ana.attributes["phone"] == "+573001112233" and ana.attributes["email"] == correo and ana.name == "Ana"
    assert ana.contact_phone is None  # solo lo escribe un canal que verificó el número (ADR-0179 §7)
    otra = await vender(name="Ana P.", phone="+573009998877", email=correo)
    assert otra.id == ana.id and otra.attributes["phone"] == "+573001112233" and otra.name == "Ana"


async def test_el_contacto_de_otro_cliente_no_se_copia(app_client) -> None:
    from core.db.models import Customer
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    v = await _variante(tid)
    h = await api_headers(app_client, tid)
    correo = f"{uniq('bea')}@test.local"
    for cliente in ({"name": "Bea", "email": correo}, {"name": "Ana", "phone": "+573001112233"}, {"name": "Bea", "email": correo, "phone": "+573001112233"}):
        r = await app_client.post(URL, json=_cuerpo(v, 1, customer=cliente), headers=_h(h))
        assert r.status_code == 201, r.text
    async with tenant_scope(tid), get_session() as session:
        bea = (await session.execute(select(Customer).where(Customer.tenant_id == tid, Customer.external_id == correo))).scalar_one()
    assert bea.attributes["email"] == correo and not bea.attributes.get("phone")
