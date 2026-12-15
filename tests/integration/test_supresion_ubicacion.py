"""HU-INMO-02/09 · la supresión del titular borra el pin de `messages.ubicacion` (dato personal del core).

El mensaje queda (registro del negocio); solo se pone en NULL el pin del titular, nunca el de otro cliente del mismo
negocio. Sin pack: la columna es del core y ningún pack la limpia.
"""

from __future__ import annotations

import os
import uuid
from typing import Any

import pytest
from sqlalchemy import text

pytestmark = [
    pytest.mark.aislamiento,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

_PIN = {"lat": 4.65, "lng": -74.05, "nombre": "Casa", "direccion": "Calle 1"}


@pytest.fixture(autouse=True)
def _sin_packs(monkeypatch: pytest.MonkeyPatch) -> None:
    from core.plugin_manager import plugin_manager

    monkeypatch.setattr(plugin_manager, "list_modules", lambda: [])


async def _negocio() -> uuid.UUID:
    from core.db.session import get_session

    tid, slug = uuid.uuid4(), f"ubic-{uuid.uuid4().hex[:8]}"
    async with get_session() as session:
        await session.execute(
            text("insert into tenants (id, name, slug) values (:id, :n, :s)"),
            {"id": tid, "n": slug, "s": slug},
        )
        await session.commit()
    return tid


async def _titular_con_pin(tid: uuid.UUID) -> tuple[uuid.UUID, uuid.UUID]:
    """Cliente, su conversación y un mensaje con pin. Devuelve (cliente, mensaje)."""
    from core.db.models import Conversation, Customer, Message
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        async with get_session() as s:
            cliente = Customer(
                tenant_id=tid, channel="whatsapp", external_id=f"whatsapp:{uuid.uuid4().hex[:10]}"
            )
            s.add(cliente)
            await s.flush()
            conv = Conversation(tenant_id=tid, customer_id=cliente.id, channel="whatsapp")
            s.add(conv)
            await s.flush()
            msg = Message(
                tenant_id=tid,
                conversation_id=conv.id,
                direction="inbound",
                sender_type="customer",
                content="mi ubicación",
                ubicacion=_PIN,
            )
            s.add(msg)
            await s.flush()
            return cliente.id, msg.id


async def _fila(tid: uuid.UUID, mensaje: uuid.UUID) -> Any:
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        async with get_session() as s:
            return (
                await s.execute(
                    text("select content, ubicacion from messages where id = :i"), {"i": mensaje}
                )
            ).one()


async def test_la_supresion_borra_el_pin_del_titular_y_no_el_de_otro_cliente() -> None:
    from core.memory.supresion import suprimir_titular_del_negocio

    tid = await _negocio()
    cliente, suyo = await _titular_con_pin(tid)
    _, de_otro = await _titular_con_pin(tid)

    informe = await suprimir_titular_del_negocio(tid, cliente, actor="admin:prueba")

    assert informe["ubicaciones"] == 1
    assert informe["fallidos"] == {}
    assert tuple(await _fila(tid, suyo)) == ("mi ubicación", None)  # el mensaje queda, sin el pin
    assert (await _fila(tid, de_otro))[1] == _PIN

    again = await suprimir_titular_del_negocio(tid, cliente, actor="admin:prueba")  # idempotente
    assert again["ubicaciones"] == 0


async def test_el_pin_de_otro_negocio_no_se_toca() -> None:
    from core.memory.supresion import suprimir_titular_del_negocio

    tid, otro = await _negocio(), await _negocio()
    cliente, _ = await _titular_con_pin(tid)
    _, ajeno = await _titular_con_pin(otro)

    await suprimir_titular_del_negocio(tid, cliente, actor="admin:prueba")

    assert (await _fila(otro, ajeno))[1] == _PIN
