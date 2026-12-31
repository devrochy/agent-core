"""Eliminar un cliente desde el panel (ADR-0236): borrado lógico completo, permisos, frenos y aislamiento."""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from _api_helpers import api_headers, uniq
from sqlalchemy import select

pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.aislamiento,
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

URL = "/api/v1/admin/leads"
PASSWORD = "clave-de-prueba-123"


async def _negocio() -> uuid.UUID:
    from _habilidades import onboard_tenant

    slug = uniq("elim")
    tid, _ = await onboard_tenant(
        name=f"Eliminar {slug}",
        slug=slug,
        persona={"tone": "cercano"},
        admin_email="admin@local",
        packs=["pack_commerce", "pack_calendar"],
        sembrar_ejemplos=False,
    )
    return tid


async def _miembro(tid: uuid.UUID, rol: str) -> str:
    from core.admin.auth import hash_password
    from core.db.models import Admin, AdminPermission, TenantUser
    from core.db.session import get_session

    email = f"{uniq(rol)}@example.test"
    async with get_session() as session:
        admin = Admin(email=email, password_hash=hash_password(PASSWORD), role="colaborador")
        session.add(admin)
        await session.flush()
        session.add(TenantUser(tenant_id=tid, admin_id=admin.id, role=rol))
        session.add(AdminPermission(admin_id=admin.id, section="leads", access="write", tenant_id=tid))
    return email


async def _cliente(tid: uuid.UUID) -> tuple[uuid.UUID, str]:
    """Cliente de WhatsApp con lead, conversación y escalación pendiente."""
    from core.db.models import Conversation, Customer, Escalation, Lead
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    externo = f"whatsapp:{uniq('n')}"
    async with tenant_scope(tid), get_session() as session:
        c = Customer(tenant_id=tid, channel="whatsapp", external_id=externo, name="Ana")
        session.add(c)
        await session.flush()
        conv = Conversation(tenant_id=tid, customer_id=c.id)
        session.add_all([conv, Lead(tenant_id=tid, customer_id=c.id, name="Ana")])
        await session.flush()
        session.add(Escalation(tenant_id=tid, conversation_id=conv.id, reason="pidio_humano", summary="Ayuda"))
        return c.id, externo


async def _borrados(tid: uuid.UUID, cliente: uuid.UUID) -> list[bool]:
    from core.db.models import Conversation, Customer, Escalation, Lead
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid), get_session() as session:
        fechas = [
            (await session.execute(select(Customer.deleted_at).where(Customer.id == cliente))).scalar_one(),
            (await session.execute(select(Lead.deleted_at).where(Lead.customer_id == cliente))).scalar_one(),
            (await session.execute(select(Conversation.deleted_at).where(Conversation.customer_id == cliente))).scalar_one(),
            (
                await session.execute(
                    select(Escalation.deleted_at)
                    .join(Conversation, Conversation.id == Escalation.conversation_id)
                    .where(Conversation.customer_id == cliente)
                )
            ).scalar_one(),
        ]
    return [f is not None for f in fechas]


async def test_el_propietario_elimina_y_sale_de_todas_las_listas(app_client) -> None:
    from core.db.models import AuditLog, Customer
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    ana, externo = await _cliente(tid)
    beto, _ = await _cliente(tid)
    owner = await api_headers(app_client, tid, email=await _miembro(tid, "owner"), password=PASSWORD)
    master = await api_headers(app_client, tid)

    r = await app_client.delete(f"{URL}/{ana}", headers=owner)
    assert r.status_code == 204, r.text
    assert await _borrados(tid, ana) == [True] * 4
    assert await _borrados(tid, beto) == [False] * 4

    assert (await app_client.get(f"{URL}/{ana}", headers=master)).status_code == 404
    assert (await app_client.delete(f"{URL}/{ana}", headers=owner)).status_code == 404
    assert [c["id"] for c in (await app_client.get(URL, headers=master)).json()["items"]] == [str(beto)]
    for ruta in ("conversations", "escalations"):
        r = await app_client.get(f"/api/v1/admin/{ruta}", headers=master)
        assert r.status_code == 200, r.text
        assert r.json()["total"] == 1, ruta

    async with tenant_scope(tid), get_session() as session:
        registro = (
            await session.execute(
                select(AuditLog).where(AuditLog.tenant_id == tid, AuditLog.action == "cliente_eliminado")
            )
        ).scalar_one()
        assert registro.input == {"customer_id": str(ana)}
        # Si vuelve a escribir, el mismo identificador entra como un cliente nuevo.
        session.add(Customer(tenant_id=tid, channel="whatsapp", external_id=externo, name="Ana"))


async def test_un_colaborador_con_escritura_no_elimina(app_client) -> None:
    tid = await _negocio()
    ana, _ = await _cliente(tid)
    colab = await api_headers(app_client, tid, email=await _miembro(tid, "colaborador"), password=PASSWORD)

    assert (await app_client.delete(f"{URL}/{ana}", headers=colab)).status_code == 403
    assert await _borrados(tid, ana) == [False] * 4


async def test_no_elimina_al_cliente_de_otro_negocio(app_client) -> None:
    propio, ajeno = await _negocio(), await _negocio()
    ana, _ = await _cliente(ajeno)
    owner = await api_headers(app_client, propio, email=await _miembro(propio, "owner"), password=PASSWORD)

    assert (await app_client.delete(f"{URL}/{ana}", headers=owner)).status_code == 404
    assert await _borrados(ajeno, ana) == [False] * 4


async def test_una_cita_por_venir_frena_el_borrado(app_client) -> None:
    from pack_calendar.models import Appointment

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    ana, _ = await _cliente(tid)
    headers = await api_headers(app_client, tid)
    inicio = datetime.now(UTC) + timedelta(days=2)
    async with tenant_scope(tid), get_session() as session:
        cita = Appointment(tenant_id=tid, customer_id=ana, start_at=inicio, end_at=inicio + timedelta(hours=1))
        session.add(cita)
        await session.flush()
        cita_id = cita.id

    r = await app_client.delete(f"{URL}/{ana}", headers=headers)
    assert r.status_code == 409, r.text
    assert r.json()["error"]["code"] == "cliente_con_datos_activos"
    assert r.json()["error"]["details"]["motivos"] == ["tiene una cita agendada"]
    assert await _borrados(tid, ana) == [False] * 4

    async with tenant_scope(tid), get_session() as session:
        (await session.get(Appointment, cita_id)).status = "cancelled"
    assert (await app_client.delete(f"{URL}/{ana}", headers=headers)).status_code == 204


async def test_lo_vivo_de_ventas_y_suscripciones_frena(app_client) -> None:
    """Comprador de la tienda con el pedido vinculado a otro WhatsApp, y suscripción en prueba."""
    from pack_commerce.models import Order
    from pack_commerce.providers import _impide_eliminar as freno_ventas
    from pack_subscriptions.models import Plan, Subscription
    from pack_subscriptions.providers import _impide_eliminar as freno_suscripciones

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    ana, _ = await _cliente(tid)
    beto, _ = await _cliente(tid)
    async with tenant_scope(tid):
        async with get_session() as session:
            session.add(Order(tenant_id=tid, customer_id=beto, buyer_customer_id=ana, status="abierto", idempotency_key=uniq("k"), order_seq=9001, public_order_number="P-9001"))
        assert await freno_ventas(ana) == await freno_ventas(beto) == "tiene un pedido sin entregar"
        assert await freno_suscripciones(ana) is None
        async with get_session() as session:
            plan = Plan(tenant_id=tid, codigo="PLAN-FREE", nombre="Free", precio=0, periodicidad="mensual")
            session.add(plan)
            await session.flush()
            session.add(Subscription(tenant_id=tid, customer_id=ana, numero_publico="SUB-9001", concepto="Free", plazo_fijo=False, plan_id=plan.id))
        assert await freno_suscripciones(ana) == "tiene una suscripción sin cancelar"
        assert await freno_suscripciones(beto) is None


async def test_a_un_cliente_eliminado_no_se_le_escribe(app_client) -> None:
    from core.db.models import Conversation, Customer, Message
    from core.db.session import get_session
    from core.gateway.sender import send_to_conversation
    from core.kernel.ingress import conversacion_bloqueada
    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    ana, _ = await _cliente(tid)
    headers = await api_headers(app_client, tid)
    async with tenant_scope(tid), get_session() as session:
        conv = (await session.execute(select(Conversation.id).where(Conversation.customer_id == ana))).scalar_one()
        session.add(
            Message(tenant_id=tid, conversation_id=conv, direction="outbound", sender_type="agent", content="hola", status="queued")
        )
    assert (await app_client.delete(f"{URL}/{ana}", headers=headers)).status_code == 204

    async with tenant_scope(tid):
        async with get_session() as session:
            conversacion, cliente = await session.get(Conversation, conv), await session.get(Customer, ana)
            cola = (await session.execute(select(Message.status).where(Message.conversation_id == conv))).scalars().all()
        assert cola == ["failed"]
        assert await conversacion_bloqueada(conversacion, cliente) is True
        assert await send_to_conversation(conv, "¿Sigues ahí?") is False
    recientes = (await app_client.get("/api/v1/admin/dashboard", headers=headers)).json()
    assert str(conv) not in str(recientes)


async def test_cada_modulo_responde_por_un_cliente_sin_datos(app_client) -> None:
    """Los cinco frenos existen y sus consultas corren contra el esquema real."""
    import importlib

    from core.shared.lead_registry import lead_registry
    from core.shared.tenant import tenant_scope

    packs = {"pack_subscriptions", "pack_cobranza", "pack_calendar", "pack_commerce", "pack_inmobiliario"}
    for pack in packs:
        importlib.import_module(f"{pack}.providers")
    tid = await _negocio()
    ana, _ = await _cliente(tid)
    frenos = {p.plugin_id: p.impide_eliminar for p in lead_registry.providers_for(None) if p.impide_eliminar}
    assert packs <= frenos.keys()
    async with tenant_scope(tid):
        for pack in packs:
            assert await frenos[pack](ana) is None, pack
