"""HU-INMO-07 · relevo al asesor del caso, contra el stack real.

- Asignación: la conversación de una persona con inmueble y asesor escala por `escalate()` y el handler del pack llena
  `assigned_admin_id` con ese asesor y le manda el push.
- Sin asesor: la escalación queda sin asignar (los dueños se avisan como hoy) y no hay push al asesor.
- Asesor de otro negocio: un `admin_id` que no está en `tenant_user` del negocio se rechaza.
- Aislamiento: el inmueble de otro negocio con la misma persona no cuenta.
- Una escalación que un humano ya tomó no se reasigna.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from decimal import Decimal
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


@asynccontextmanager
async def _scope(tid: uuid.UUID) -> AsyncIterator[Any]:
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        async with get_session() as session:
            yield session


async def _negocio() -> uuid.UUID:
    from core.db.session import get_session

    tid, slug = uuid.uuid4(), f"relevo-{uuid.uuid4().hex[:8]}"
    async with get_session() as session:
        await session.execute(
            text("insert into tenants (id, name, slug) values (:id, :n, :s)"), {"id": tid, "n": slug, "s": slug}
        )
        await session.commit()
    return tid


async def _administrador(*negocios: uuid.UUID) -> uuid.UUID:
    from core.db.session import get_session

    admin = uuid.uuid4()
    async with get_session() as session:
        await session.execute(
            text("insert into admins (id, email, password_hash) values (:id, :e, 'x')"),
            {"id": admin, "e": f"{admin}@relevo.test"},
        )
        for tid in negocios:
            await session.execute(
                text("insert into tenant_user (id, tenant_id, admin_id, role) values (:i, :t, :a, 'colaborador')"),
                {"i": uuid.uuid4(), "t": tid, "a": admin},
            )
        await session.commit()
    return admin


async def _conversacion(tid: uuid.UUID) -> tuple[uuid.UUID, uuid.UUID]:
    from core.db.models import Conversation, Customer

    async with _scope(tid) as s:
        cliente = Customer(tenant_id=tid, channel="whatsapp", external_id=f"whatsapp:{uuid.uuid4().hex[:10]}")
        s.add(cliente)
        await s.flush()
        conversacion = Conversation(tenant_id=tid, customer_id=cliente.id, channel="whatsapp")
        s.add(conversacion)
        await s.flush()
        return cliente.id, conversacion.id


async def _inmueble(tid: uuid.UUID, cliente: uuid.UUID, asesor: uuid.UUID | None) -> None:
    from pack_inmobiliario.models import Inmueble

    async with _scope(tid) as s:
        s.add(
            Inmueble(
                codigo=f"R-{uuid.uuid4().hex[:6]}",
                operacion="arriendo",
                tipo="apartamento",
                canon_mensual=Decimal("1500000"),
                propietario_customer_id=cliente,
                asesor_admin_id=asesor,
            )
        )


async def _escalar(tid: uuid.UUID, conversacion: uuid.UUID) -> uuid.UUID:
    from core.orchestrator.escalation import escalate
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        await escalate(conversacion, reason="keyword", summary="pidió un asesor")
    return await _escalacion(tid, conversacion)


async def _escalacion(tid: uuid.UUID, conversacion: uuid.UUID) -> uuid.UUID | None:
    async with _scope(tid) as s:
        return (
            await s.execute(
                text("select assigned_admin_id from escalations where conversation_id = :c"), {"c": conversacion}
            )
        ).scalar_one()


async def _estado(tid: uuid.UUID, conversacion: uuid.UUID) -> str:
    async with _scope(tid) as s:
        return (await s.execute(text("select status from escalations where conversation_id = :c"), {"c": conversacion})).scalar_one()


@pytest.fixture
def pushes(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[tuple[Any, ...]]]:
    """Captura `send_push_batch.delay` y suscribe el handler del pack al bus durante el test."""
    from pack_inmobiliario import relevo
    from pack_inmobiliario.relevo import al_escalar

    from core.shared.events import ON_ESCALATION_TRIGGERED, event_bus
    from core.tasks import push_tasks

    async def _habilitado(_: uuid.UUID) -> bool:
        return True

    monkeypatch.setattr(relevo, "_pack_habilitado", _habilitado)
    enviados: list[tuple[Any, ...]] = []
    monkeypatch.setattr(push_tasks.send_push_batch, "delay", lambda *a, **k: enviados.append(a))
    event_bus.subscribe(ON_ESCALATION_TRIGGERED, al_escalar)
    yield enviados
    event_bus.unsubscribe_all([al_escalar])


async def test_escalar_asigna_al_asesor_del_inmueble_y_le_avisa(pushes: list[tuple[Any, ...]]) -> None:
    tid = await _negocio()
    asesor = await _administrador(tid)
    cliente, conversacion = await _conversacion(tid)
    await _inmueble(tid, cliente, asesor)

    assert await _escalar(tid, conversacion) == asesor
    assert await _estado(tid, conversacion) == "asignada"
    avisos = [p for p in pushes if p[1] == [str(asesor)]]
    assert len(avisos) == 1
    assert avisos[0][0] == str(tid)
    assert avisos[0][4]["conversationId"] == str(conversacion)


async def test_sin_asesor_queda_sin_asignar_y_no_hay_push_al_asesor(pushes: list[tuple[Any, ...]]) -> None:
    tid = await _negocio()
    cliente, conversacion = await _conversacion(tid)
    await _inmueble(tid, cliente, None)

    assert await _escalar(tid, conversacion) is None
    assert pushes == []


async def test_un_asesor_de_otro_negocio_se_rechaza(pushes: list[tuple[Any, ...]]) -> None:
    tid, otro = await _negocio(), await _negocio()
    ajeno = await _administrador(otro)  # existe, pero NO está en `tenant_user` de `tid`
    cliente, conversacion = await _conversacion(tid)
    await _inmueble(tid, cliente, ajeno)

    assert await _escalar(tid, conversacion) is None
    assert pushes == []


async def test_el_inmueble_de_otro_negocio_no_cuenta(pushes: list[tuple[Any, ...]]) -> None:
    tid, otro = await _negocio(), await _negocio()
    asesor = await _administrador(tid, otro)
    cliente, conversacion = await _conversacion(tid)
    await _inmueble(otro, cliente, asesor)  # mismo customer_id, pero en el negocio `otro`

    assert await _escalar(tid, conversacion) is None
    assert pushes == []


async def test_no_pisa_una_escalacion_que_un_humano_ya_tomo(pushes: list[tuple[Any, ...]]) -> None:
    from pack_inmobiliario.relevo import asignar_asesor

    tid = await _negocio()
    asesor, otro_miembro = await _administrador(tid), await _administrador(tid)
    cliente, conversacion = await _conversacion(tid)
    await _inmueble(tid, cliente, asesor)
    async with _scope(tid) as s:
        await s.execute(
            text(
                "insert into escalations (id, tenant_id, conversation_id, reason, assigned_admin_id) "
                "values (:i, :t, :c, 'keyword', :a)"
            ),
            {"i": uuid.uuid4(), "t": tid, "c": conversacion, "a": otro_miembro},
        )
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        assert await asignar_asesor(conversacion) is None
    assert await _escalacion(tid, conversacion) == otro_miembro


async def test_una_cuenta_desactivada_no_recibe_el_caso(pushes: list[tuple[Any, ...]]) -> None:
    from core.db.session import get_session

    tid = await _negocio()
    asesor = await _administrador(tid)
    async with get_session() as session:
        await session.execute(text("update admins set active = false where id = :a"), {"a": asesor})
        await session.commit()
    cliente, conversacion = await _conversacion(tid)
    await _inmueble(tid, cliente, asesor)

    assert await _escalar(tid, conversacion) is None
    assert pushes == []


async def test_donde_el_pack_no_esta_habilitado_no_hace_nada(
    pushes: list[tuple[Any, ...]], monkeypatch: pytest.MonkeyPatch
) -> None:
    from pack_inmobiliario import relevo

    async def _apagado(_: uuid.UUID) -> bool:
        return False

    monkeypatch.setattr(relevo, "_pack_habilitado", _apagado)
    tid = await _negocio()
    asesor = await _administrador(tid)
    cliente, conversacion = await _conversacion(tid)
    await _inmueble(tid, cliente, asesor)

    assert await _escalar(tid, conversacion) is None
    assert pushes == []
