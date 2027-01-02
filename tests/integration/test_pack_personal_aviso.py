"""Aviso de los recordatorios del asistente personal (HU-PERS-07, ADR-0233) contra el stack real.

Cron: un solo evento por ocurrencia, sin perder el de última hora, y sin cruzar negocios. Destino: solo la conexión
restringida que atiende el asistente, a un contacto autorizado; si no, no sale y queda el motivo.
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

import pytest
from pack_personal.aviso import PersonalConfig
from sqlalchemy import text
from test_pack_personal_recordatorios_aislamiento import _negocio, _scope
from test_referencias_retiradas import _negocio as _negocio_publicado
from test_referencias_retiradas import _packs_registrados  # noqa: F401

from core.db.models import ConnectionAuthorizedContact, Conversation, Customer

pytestmark = [
    pytest.mark.aislamiento,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

# 2027-01-10 08:00 de Bogotá.
AHORA = datetime(2027, 1, 10, 13, 0, tzinfo=UTC)


async def _fila(tid: uuid.UUID, **datos: Any) -> uuid.UUID:
    from pack_personal.models import Recordatorio

    rid = uuid.uuid4()
    base: dict[str, Any] = {
        "id": rid, "tenant_id": tid, "agent_id": uuid.uuid4(), "customer_id": uuid.uuid4(), "titulo": "la luz",
        "fecha": date(2027, 1, 10), "dia_ancla": 10, "recurrencia": "ninguna", "aviso_dias_antes": 0, "hora": time(8, 0),
    }
    async with _scope(tid) as s:
        s.add(Recordatorio(**{**base, **datos}))
    return rid


async def _correr(tid: uuid.UUID, ahora: datetime) -> int:
    from pack_personal import jobs

    from core.shared.tenant import tenant_scope
    from core.shared.tiempo_negocio import zona_del_negocio

    async with tenant_scope(tid):
        return await jobs._avisar_negocio(tid, ahora, await zona_del_negocio(tid))


async def _eventos(tid: uuid.UUID) -> list[dict[str, Any]]:
    async with _scope(tid) as s:
        return list(
            (
                await s.execute(
                    text("select payload from domain_events where tenant_id = :t and topic = 'personal.recordatorio'"),
                    {"t": tid},
                )
            ).scalars()
        )


async def test_dos_corridas_dejan_un_solo_evento() -> None:
    tid = await _negocio()
    rid = await _fila(tid)
    assert await _correr(tid, AHORA) == 1
    assert await _correr(tid, AHORA + timedelta(minutes=15)) == 0
    [evento] = await _eventos(tid)
    assert evento["recordatorio_id"] == str(rid)
    assert evento["recordatorio"] == {"titulo": "la luz", "fecha": "2027-01-10", "detalle": "la luz"}


async def test_el_de_ultima_hora_no_se_pierde_y_el_recurrente_avanza_despues() -> None:
    tid = await _negocio()
    rid = await _fila(tid, hora=time(23, 50), recurrencia="semanal")
    # 00:05 del día siguiente en Bogotá: la fecha ya pasó, el aviso todavía no salió.
    assert await _correr(tid, datetime(2027, 1, 11, 5, 5, tzinfo=UTC)) == 1
    assert await _correr(tid, datetime(2027, 1, 11, 5, 20, tzinfo=UTC)) == 0
    async with _scope(tid) as s:
        fecha = (
            await s.execute(text("select fecha from pack_personal_recordatorios where id = :i"), {"i": rid})
        ).scalar_one()
    assert fecha == date(2027, 1, 17)


async def test_un_negocio_no_avisa_lo_de_otro() -> None:
    a, b = await _negocio(), await _negocio()
    await _fila(a)
    assert await _correr(b, AHORA) == 0
    assert await _eventos(b) == []


async def _destino(
    *, acceso: str = "restringido", autorizado: bool = True, packs: list[str] | None = None
) -> dict[str, Any]:
    """Negocio con una conexión publicada, un agente de su release y un cliente con conversación en ella."""
    tid, _slug, cid = await _negocio_publicado(packs=packs)
    cliente, conversacion = uuid.uuid4(), uuid.uuid4()
    externo = f"whatsapp:+57300{uuid.uuid4().int % 10**7:07d}"
    async with _scope(tid) as s:
        agente = (
            await s.execute(
                text("select agent_id from release_components where tenant_id = :t and connection_id = :c limit 1"),
                {"t": tid, "c": cid},
            )
        ).scalar_one()
        await s.execute(
            text("update channel_connections set acceso = :a where tenant_id = :t and id = :c"),
            {"a": acceso, "t": tid, "c": cid},
        )
        s.add(Customer(id=cliente, tenant_id=tid, channel="whatsapp", external_id=externo))
        await s.flush()
        s.add(Conversation(id=conversacion, tenant_id=tid, customer_id=cliente, channel="whatsapp", connection_id=cid))
        if autorizado:
            s.add(ConnectionAuthorizedContact(tenant_id=tid, connection_id=cid, canal="whatsapp", external_id=externo))
    return {"tid": tid, "cid": cid, "agente": agente, "cliente": cliente, "conversacion": conversacion}


async def _resolver(d: dict[str, Any], agente: uuid.UUID | None = None) -> Any:
    from core.gateway.destino_restringido import destino_de
    from core.shared.tenant import tenant_scope

    async with tenant_scope(d["tid"]):
        return await destino_de(d["tid"], d["cliente"], agente or d["agente"])


async def test_sale_por_la_conexion_restringida_del_agente() -> None:
    d = await _destino()
    destino = await _resolver(d)
    assert destino.conversacion is not None and destino.conversacion.id == d["conversacion"]


@pytest.mark.parametrize(
    ("acceso", "autorizado", "motivo"),
    [("publico", True, "sin_conversacion_restringida"), ("restringido", False, "contacto_no_autorizado")],
)
async def test_nunca_sale_por_una_conexion_publica_ni_a_quien_no_esta_autorizado(
    acceso: str, autorizado: bool, motivo: str
) -> None:
    destino = await _resolver(await _destino(acceso=acceso, autorizado=autorizado))
    assert destino.conversacion is None and destino.motivo == motivo


async def test_ni_por_un_agente_que_no_atiende_esa_conexion_ni_pausado_ni_de_otro_negocio() -> None:
    d = await _destino()
    assert (await _resolver(d, agente=uuid.uuid4())).conversacion is None
    ajeno = await _destino()
    assert (await _resolver({**d, "tid": ajeno["tid"]})).conversacion is None
    async with _scope(d["tid"]) as s:
        await s.execute(
            text("update agents set paused_at = now() where tenant_id = :t and id = :a"),
            {"t": d["tid"], "a": d["agente"]},
        )
    assert (await _resolver(d)).motivo == "agente_pausado"


async def test_sin_destino_no_envia_y_deja_el_motivo() -> None:
    from pack_personal.aviso import AVISOS

    from core.composicion import avisos_de_pack
    from core.events.aviso_registry import aviso_registry
    from core.shared.tenant import tenant_scope

    d = await _destino(acceso="publico", packs=["pack_personal"])
    aviso_registry.registrar("pack_personal", AVISOS, PersonalConfig)
    payload = {
        "customer_id": str(d["cliente"]), "agent_id": str(d["agente"]), "recordatorio_id": str(uuid.uuid4()),
        "momento": "20270110T1300Z", "recordatorio": {"titulo": "la luz", "fecha": "2027-01-10", "detalle": "la luz"},
    }
    async with tenant_scope(d["tid"]):
        await avisos_de_pack.avisar("personal.recordatorio", payload)
    async with _scope(d["tid"]) as s:
        motivos = (
            await s.execute(
                text("select input->>'motivo' from audit_log where tenant_id = :t and action = 'aviso_sin_destino'"),
                {"t": d["tid"]},
            )
        ).scalars().all()
    assert motivos == ["sin_conversacion_restringida"]


@pytest.mark.parametrize(
    ("canal", "enviados"),
    [("telegram", 1), ("qr", 0)],  # el QR viene en «solo respuesta»: no se encola
)
async def test_el_aviso_sale_como_texto_por_telegram_y_respeta_el_modo_del_qr(canal: str, enviados: int) -> None:
    from pack_personal.aviso import AVISOS

    from core.composicion import avisos_de_pack
    from core.events.aviso_registry import aviso_registry
    from core.shared.tenant import tenant_scope

    d = await _destino(packs=["pack_personal"])
    tid, cid = d["tid"], d["cid"]
    async with _scope(tid) as s:
        if canal == "telegram":
            externo = f"telegram:{uuid.uuid4().int % 10**9}"
            cliente, conversacion = uuid.uuid4(), uuid.uuid4()
            s.add(Customer(id=cliente, tenant_id=tid, channel="telegram", external_id=externo))
            await s.flush()
            s.add(Conversation(id=conversacion, tenant_id=tid, customer_id=cliente, channel="telegram", connection_id=cid))
            s.add(ConnectionAuthorizedContact(tenant_id=tid, connection_id=cid, canal="telegram", external_id=externo))
            d = {**d, "cliente": cliente, "conversacion": conversacion}
        else:
            await s.execute(
                text("update channel_connections set channel = 'whatsapp', provider = 'waweb', type_id = 'whatsapp_qr' where id = :c"),
                {"c": cid},
            )
    aviso_registry.registrar("pack_personal", AVISOS, PersonalConfig)
    async with tenant_scope(tid):
        await avisos_de_pack.avisar(
            "personal.recordatorio",
            {
                "customer_id": str(d["cliente"]), "agent_id": str(d["agente"]), "recordatorio_id": str(uuid.uuid4()),
                "momento": "20270110T1300Z", "recordatorio": {"titulo": "la luz", "fecha": "2027-01-10", "detalle": "la luz"},
            },
        )
    async with _scope(tid) as s:
        textos = (
            await s.execute(
                text("select content from messages where tenant_id = :t and conversation_id = :c and direction = 'outbound'"),
                {"t": tid, "c": d["conversacion"]},
            )
        ).scalars().all()
    assert len(textos) == enviados
    assert all(t == "⏰ Recordatorio: la luz. Vence el 2027-01-10." for t in textos)
