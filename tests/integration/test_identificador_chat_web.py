"""El equipo ve recortado el identificador de los clientes del chat web, en toda la API y el panel clásico.

Se siembra un cliente del chat web SIN nombre (así cada pantalla cae al identificador) y se recorren las salidas. El
chat público sigue encontrando la conversación, y los identificadores de los demás canales salen completos.
"""

from __future__ import annotations

import os
import uuid
from typing import Any

import pytest
from _api_helpers import ADMIN_EMAIL, admin_password, api_headers, uniq
from sqlalchemy import text

pytestmark = [
    pytest.mark.aislamiento,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

ADMIN = "/api/v1/admin"
ORIGEN = "https://tienda.example"


async def _sql(tid: uuid.UUID, sql: str, **params: Any) -> list[Any]:
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        async with get_session() as session:
            r = await session.execute(text(sql), params)
            return list(r.all()) if r.returns_rows else []


async def _cliente(tid: uuid.UUID, canal: str, externo: str, conexion: uuid.UUID | None = None) -> dict[str, str]:
    """Cliente sin nombre con una conversación, un mensaje y una escalación."""
    ids = {k: uuid.uuid4() for k in ("cliente", "conv", "msg", "esc")}
    await _sql(
        tid, "insert into customers (id, tenant_id, channel, external_id) values (:i, :t, :c, :e)",
        i=ids["cliente"], t=tid, c=canal, e=externo,
    )
    await _sql(
        tid, "insert into conversations (id, tenant_id, customer_id, channel, connection_id) values (:i, :t, :c, :ch, :cc)",
        i=ids["conv"], t=tid, c=ids["cliente"], ch=canal, cc=conexion,
    )
    await _sql(
        tid,
        "insert into messages (id, tenant_id, conversation_id, direction, sender_type, content) "
        "values (:i, :t, :c, 'outbound', 'agent', 'hola desde el negocio')",
        i=ids["msg"], t=tid, c=ids["conv"],
    )
    await _sql(
        tid,
        "insert into escalations (id, tenant_id, conversation_id, reason, summary, status) "
        "values (:i, :t, :c, 'pidio_humano', 'pide una persona', 'open')",
        i=ids["esc"], t=tid, c=ids["conv"],
    )
    return {k: str(v) for k, v in ids.items()}


@pytest.fixture
async def negocio(app_client) -> dict[str, Any]:
    from _habilidades import onboard_tenant

    slug = uniq("idweb")
    tid, _ = await onboard_tenant(name=f"IDWEB {slug}", slug=slug, sembrar_ejemplos=False, plan="premium")
    h = await api_headers(app_client, tid)
    r = await app_client.put(
        f"{ADMIN}/settings/web-chat", headers=h, json={"enabled": True, "allowed_origins": [ORIGEN]}
    )
    assert r.status_code == 200, r.text
    ((conexion,),) = await _sql(
        tid, "select id from channel_connections where tenant_id = :t and type_id = 'webchat' and deleted_at is null", t=tid
    )
    visitante = uuid.uuid4().hex
    telefono = f"57300{uuid.uuid4().int % 10**7:07d}"
    correo = f"{uniq('ana')}@ejemplo.co"
    return {
        "tid": tid, "h": h, "key": r.json()["key"], "visitante": visitante, "telefono": telefono, "correo": correo,
        "web": await _cliente(tid, "web", f"web:{visitante}", conexion),
        "wa": await _cliente(tid, "whatsapp", f"whatsapp:+{telefono}"),
        # Cliente de un formulario: canal web, pero su identificador es el correo.
        "form": await _cliente(tid, "web", correo),
    }


def _recortado(texto: str, visitante: str) -> bool:
    """Ni el identificador completo ni un carácter más de los 4 que se muestran."""
    return visitante not in texto and f"web:{visitante[:5]}" not in texto


async def test_ninguna_respuesta_al_equipo_trae_el_identificador_completo(app_client, negocio) -> None:
    n = negocio
    visible = f"web:{n['visitante'][:4]}"
    con_identificador = [
        f"{ADMIN}/conversations",
        f"{ADMIN}/conversations/{n['web']['conv']}",
        f"{ADMIN}/conversations/export.csv",
        f"{ADMIN}/leads",
        f"{ADMIN}/leads/export.csv",
        f"{ADMIN}/leads/{n['web']['cliente']}",
        f"{ADMIN}/escalations",
        f"{ADMIN}/dashboard",
        "/api/v1/sync/clientes",
        f"/api/v1/search?q={visible}",
    ]
    otras = [
        f"{ADMIN}/conversations/{n['web']['conv']}/messages",
        f"{ADMIN}/leads/{n['web']['cliente']}/timeline",
        f"{ADMIN}/leads/{n['web']['cliente']}/notes",
    ]
    for ruta in con_identificador + otras:
        r = await app_client.get(ruta, headers=n["h"])
        assert r.status_code == 200, (ruta, r.text)
        assert _recortado(r.text, n["visitante"]), ruta
        assert ruta in otras or visible in r.text, (ruta, r.text[:2000])

    r = await app_client.patch(f"{ADMIN}/leads/{n['web']['cliente']}/perfil", headers=n["h"], json={"valores": {"municipio": "Manizales"}})
    assert r.status_code == 200 and _recortado(r.text, n["visitante"]) and visible in r.text, r.text


async def test_la_lista_de_clientes_de_comercio_lo_recorta(app_client, negocio) -> None:
    from pack_commerce.module import _leads_list

    from core.shared.tenant import tenant_scope

    async with tenant_scope(negocio["tid"]):
        nombres = {fila["_id"]: fila["name"] for fila in await _leads_list()}
    assert nombres[negocio["web"]["cliente"]] == f"web:{negocio['visitante'][:4]}"


async def test_los_demas_identificadores_salen_completos(app_client, negocio) -> None:
    n = negocio
    for clave, esperado in (("wa", f"whatsapp:+{n['telefono']}"), ("form", n["correo"])):
        r = await app_client.get(f"{ADMIN}/leads/{n[clave]['cliente']}", headers=n["h"])
        assert r.json()["identificador"] == esperado
        r = await app_client.get(f"{ADMIN}/conversations", headers=n["h"], params={"q": esperado[-9:]})
        assert [c["external_id"] for c in r.json()["items"]] == [esperado]


async def test_la_busqueda_solo_mira_la_parte_visible(app_client, negocio) -> None:
    n = negocio
    v = n["visitante"]

    async def halla(q: str) -> set[bool]:
        salida = set()
        for ruta in (f"{ADMIN}/conversations", f"{ADMIN}/leads", "/api/v1/search"):
            r = await app_client.get(ruta, headers=n["h"], params={"q": q})
            assert r.status_code == 200, r.text
            salida.add(n["web"]["conv"] in r.text or n["web"]["cliente"] in r.text)
        return salida

    assert await halla(f"web:{v[:4]}") == {True}
    comodines = (f"web:{v[:4]}_", f"web:{v[:4]}{v[4]}%", f"web:{v[:4]}%{v[-6:]}")
    for q in (f"web:{v[:5]}", v[:6], v[10:16], v[-6:], v, *comodines):
        assert await halla(q) == {False}, q


async def test_el_panel_clasico_tambien_lo_recorta(app_client, negocio) -> None:
    n = negocio
    r = await app_client.post("/admin/login", data={"email": ADMIN_EMAIL, "password": admin_password()})
    assert r.status_code == 303, r.text
    r = await app_client.post("/admin/switch-tenant", data={"tenant_id": str(n["tid"])})
    assert r.status_code == 303, r.text
    visible = f"web:{n['visitante'][:4]}"
    try:
        for ruta in ("/admin", "/admin/leads", "/admin/conversaciones", f"/admin/conversaciones/{n['web']['conv']}", "/admin/escalaciones"):
            r = await app_client.get(ruta)
            assert r.status_code == 200, (ruta, r.status_code)
            assert _recortado(r.text, n["visitante"]) and visible in r.text, ruta
    finally:
        app_client.cookies.clear()


async def test_el_visitante_sigue_leyendo_su_conversacion(app_client, negocio) -> None:
    n = negocio
    url = f"/api/v1/public/web-chat/{n['key']}/messages"
    r = await app_client.get(url, headers={"Origin": ORIGEN, "X-Visitor-Id": n["visitante"]})
    assert r.status_code == 200, r.text
    assert [m["content"] for m in r.json()["items"]] == ["hola desde el negocio"]


async def test_sin_agente_que_conteste_no_dice_que_esta_escribiendo(app_client, negocio) -> None:
    """A-62: con el chat en pausa o escalado el globo «escribiendo» duraba 90 segundos."""
    n = negocio
    tid, conv = n["tid"], n["web"]["conv"]
    await _sql(
        tid,
        "insert into messages (id, tenant_id, conversation_id, direction, sender_type, content) "
        "values (:i, :t, :c, 'inbound', 'customer', '¿siguen ahí?')",
        i=uuid.uuid4(), t=tid, c=conv,
    )

    async def estado() -> tuple[bool, bool]:
        r = await app_client.get(
            f"/api/v1/public/web-chat/{n['key']}/messages",
            headers={"Origin": ORIGEN, "X-Visitor-Id": n["visitante"]},
        )
        assert r.status_code == 200, r.text
        return r.json()["typing"], r.json()["waiting_for_person"]

    assert await estado() == (True, False)
    # Los tres frenos: la conversación en pausa, la conversación escalada y el cliente en pausa.
    for poner, quitar, fila in (
        ("update conversations set bot_paused = true", "update conversations set bot_paused = false", conv),
        ("update conversations set status = 'escalated'", "update conversations set status = 'open'", conv),
        ("update customers set bot_paused = true", "update customers set bot_paused = false", n["web"]["cliente"]),
    ):
        await _sql(tid, f"{poner} where id = :i and tenant_id = :t", i=uuid.UUID(fila), t=tid)
        assert await estado() == (False, True), poner
        await _sql(tid, f"{quitar} where id = :i and tenant_id = :t", i=uuid.UUID(fila), t=tid)
    assert await estado() == (True, False)
