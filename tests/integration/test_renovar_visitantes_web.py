"""`tenant renovar-visitantes-web`: identificadores nuevos para los clientes del chat web, sin tocar lo demás."""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from _api_helpers import api_headers, uniq
from sqlalchemy import text

pytestmark = [
    pytest.mark.aislamiento,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

ORIGEN = "https://tienda.example"
AHORA = datetime.now(UTC)
CORTE = AHORA - timedelta(hours=1)


async def _sql(tid: uuid.UUID, sql: str, **params: Any) -> list[Any]:
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        async with get_session() as session:
            r = await session.execute(text(sql), params)
            return list(r.all()) if r.returns_rows else []


async def _negocio(app_client, viejo: str | None = None) -> dict[str, Any]:
    from _habilidades import onboard_tenant

    slug = uniq("renovar")
    tid, _ = await onboard_tenant(name=slug, slug=slug, sembrar_ejemplos=False)
    r = await app_client.put(
        "/api/v1/admin/settings/web-chat",
        headers=await api_headers(app_client, tid),
        json={"enabled": True, "allowed_origins": [ORIGEN]},
    )
    assert r.status_code == 200, r.text
    n: dict[str, Any] = {"tid": tid, "key": r.json()["key"], "correo": f"{uniq('ana')}@ejemplo.co"}
    for nombre, externo, canal, creado in (
        ("viejo", viejo or f"web:{uuid.uuid4().hex}", "web", CORTE - timedelta(days=1)),
        ("nuevo", f"web:{uuid.uuid4().hex}", "web", CORTE + timedelta(minutes=1)),
        ("qa", f"web:qa-dlq-{uuid.uuid4().hex[:6]}", "web", CORTE - timedelta(days=1)),
        ("form", n["correo"], "web", CORTE - timedelta(days=1)),
        ("wa", f"whatsapp:+57{uuid.uuid4().int % 10**10:010d}", "whatsapp", CORTE - timedelta(days=1)),
    ):
        cid, conv = uuid.uuid4(), uuid.uuid4()
        await _sql(
            tid,
            "insert into customers (id, tenant_id, channel, external_id, created_at) values (:i, :t, :c, :e, :f)",
            i=cid, t=tid, c=canal, e=externo, f=creado,
        )
        await _sql(
            tid, "insert into conversations (id, tenant_id, customer_id, channel) values (:i, :t, :c, :ch)",
            i=conv, t=tid, c=cid, ch=canal,
        )
        await _sql(
            tid,
            "insert into messages (id, tenant_id, conversation_id, direction, sender_type, content) "
            "values (:i, :t, :c, 'outbound', 'agent', 'hola')",
            i=uuid.uuid4(), t=tid, c=conv,
        )
        n[nombre] = {"id": cid, "ext": externo, "conv": conv}
    return n


async def _externo(n: dict[str, Any], quien: str) -> str:
    ((ext,),) = await _sql(n["tid"], "select external_id from customers where id = :i", i=n[quien]["id"])
    return ext


async def _lee(app_client, n: dict[str, Any], quien: str) -> int:
    r = await app_client.get(
        f"/api/v1/public/web-chat/{n['key']}/messages",
        headers={"Origin": ORIGEN, "X-Visitor-Id": n[quien]["ext"].removeprefix("web:")},
    )
    assert r.status_code == 200, r.text
    return len(r.json()["items"])


async def test_renueva_solo_los_del_chat_web_anteriores_y_conserva_el_historial(app_client) -> None:
    from core.gateway.chat_web_visitantes import ACCION, Renovados, renovar_visitantes

    n = await _negocio(app_client)
    otro = await _negocio(app_client, viejo=n["viejo"]["ext"])  # el mismo visitante en otro negocio
    tid = n["tid"]
    await _sql(tid, "update conversations set status = 'escalated' where id = :i", i=n["viejo"]["conv"])
    esperado = {tid: Renovados(clientes=1, con_persona=1)}

    assert await renovar_visitantes(antes_de=CORTE, dry_run=True, tenant_id=tid) == esperado
    assert await _externo(n, "viejo") == n["viejo"]["ext"]
    assert await _lee(app_client, n, "viejo") == 1

    assert await renovar_visitantes(antes_de=CORTE, dry_run=False, tenant_id=tid) == esperado
    cambiado = await _externo(n, "viejo")
    assert cambiado != n["viejo"]["ext"] and len(cambiado) == 36 and cambiado.startswith("web:")
    assert await _lee(app_client, n, "viejo") == 0
    assert await _lee(app_client, n, "nuevo") == 1
    for quien in ("nuevo", "qa", "form", "wa"):
        assert await _externo(n, quien) == n[quien]["ext"]
    # Otro negocio no se toca, y el historial sigue colgando del mismo cliente.
    assert await _externo(otro, "viejo") == otro["viejo"]["ext"]
    ((mensajes,),) = await _sql(
        tid,
        "select count(*) from messages m join conversations c on c.id = m.conversation_id where c.customer_id = :i",
        i=n["viejo"]["id"],
    )
    assert mensajes == 1
    ((rastro,),) = await _sql(tid, "select input from audit_log where tenant_id = :t and action = :a", t=tid, a=ACCION)
    assert rastro["clientes"] == 1 and rastro["con_persona"] == 1 and n["viejo"]["ext"] not in str(rastro)


async def test_sin_negocio_recorre_todos(app_client) -> None:
    from core.gateway.chat_web_visitantes import Renovados, renovar_visitantes

    uno, dos = await _negocio(app_client), await _negocio(app_client)
    renovados = await renovar_visitantes(antes_de=CORTE, dry_run=True)
    assert renovados[uno["tid"]] == renovados[dos["tid"]] == Renovados(clientes=1, con_persona=0)


@pytest.mark.parametrize("fecha", [datetime(2026, 1, 1), AHORA + timedelta(days=1)])
async def test_rechaza_una_fecha_sin_zona_o_futura(fecha: datetime) -> None:
    from core.gateway.chat_web_visitantes import renovar_visitantes

    with pytest.raises(ValueError):
        await renovar_visitantes(antes_de=fecha, dry_run=True)
