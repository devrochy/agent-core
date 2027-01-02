"""Centro de notificaciones (ADR-0167): emisión, feed por permiso, estado por admin, push
idempotente y retención. Requiere el stack local (Postgres + Redis).
"""

from __future__ import annotations

import os
import types
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from _api_helpers import api_headers, uniq
from sqlalchemy import select

pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

PW = "password123"
BASE = "/api/v1/me/notifications"


def _spec(clave: str, **kw):
    from core.notifications.spec import NotificationSpec

    base = {
        "event_key": "core.escalation",
        "category": "conversaciones",
        "severity": "critical",
        "title": "Nueva escalación",
        "body": "Un cliente pidió atención humana.",
        "dedupe_key": clave,
        "section": "conversations",
        "data": {"type": "core.escalation"},
        "target": {"entity": "conversacion", "id": clave, "section": "conversations"},
    }
    return NotificationSpec(**{**base, **kw})


async def _tenant_con_owner(slug: str) -> tuple[uuid.UUID, uuid.UUID, str]:
    from _habilidades import onboard_tenant

    from core.db.models import TenantUser
    from core.db.session import get_session

    email = f"{slug}@test.local"
    tid, _ = await onboard_tenant(
        name=f"Tenant {slug}",
        slug=slug,
        business_description="Negocio de prueba de notificaciones.",
        admin_email=email,
        admin_password=PW,
        packs=[],
    )
    async with get_session() as session:
        admin_id = (
            await session.execute(
                select(TenantUser.admin_id).where(TenantUser.tenant_id == tid, TenantUser.role == "owner")
            )
        ).scalar_one()
    return tid, admin_id, email


async def _colaborador(
    tid: uuid.UUID, *, con_acceso: tuple[str, ...] = (), negado: tuple[str, ...] = ()
) -> tuple[uuid.UUID, str]:
    from core.admin.auth import hash_password
    from core.db.models import Admin, AdminPermission, TenantUser
    from core.db.session import get_session

    email = f"{uniq('colab')}@test.local"
    async with get_session() as session:
        admin = Admin(email=email, password_hash=hash_password(PW), role="colaborador")
        session.add(admin)
        await session.flush()
        session.add(TenantUser(tenant_id=tid, admin_id=admin.id, role="colaborador"))
        for seccion in con_acceso:
            session.add(AdminPermission(admin_id=admin.id, tenant_id=tid, section=seccion, access="read"))
        for seccion in negado:
            session.add(AdminPermission(admin_id=admin.id, tenant_id=tid, section=seccion, access="none"))
        admin_id = admin.id
    return admin_id, email


async def _emitir(tid: uuid.UUID, clave: str, **kw) -> uuid.UUID | None:
    from core.notifications.service import notify_standalone

    return await notify_standalone(tid, _spec(clave, **kw))


async def _agregar_token(tid: uuid.UUID, admin_id: uuid.UUID) -> str:
    from core.db.models import PushToken
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    token = f"ExponentPushToken[{uuid.uuid4().hex}]"
    async with tenant_scope(tid):
        async with get_session() as session:
            session.add(PushToken(tenant_id=tid, admin_id=admin_id, token=token))
    return token


def _push_habilitado(monkeypatch) -> list[list[dict]]:
    from core.notifications import push

    monkeypatch.setattr(
        push,
        "get_settings",
        lambda: types.SimpleNamespace(
            expo_push_enabled=True, expo_push_url="https://expo.test/send", expo_push_access_token=""
        ),
    )
    posts: list[list[dict]] = []

    async def fake_post(payloads: list[dict]) -> list[dict]:
        posts.append(payloads)
        return [{"status": "ok", "id": f"t{i}"} for i in range(len(payloads))]

    monkeypatch.setattr(push, "_post_expo", fake_post)
    return posts


# ----------------------------------------------------------------------------- emisión


async def test_notify_inserta_emite_al_outbox_y_deduplica(app_client) -> None:
    from core.db.models import DomainEvent, Notification
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid, _admin, _email = await _tenant_con_owner(uniq("nt-emit"))
    primero = await _emitir(tid, "esc:1")
    repetido = await _emitir(tid, "esc:1")
    assert primero is not None
    assert repetido is None

    async with tenant_scope(tid):
        async with get_session() as session:
            filas = (await session.execute(select(Notification).where(Notification.tenant_id == tid))).scalars().all()
            eventos = (
                await session.execute(
                    select(DomainEvent).where(
                        DomainEvent.tenant_id == tid, DomainEvent.topic == "notification.created"
                    )
                )
            ).scalars().all()
    assert len(filas) == 1 and filas[0].category == "conversaciones"
    assert len(eventos) == 1 and eventos[0].payload["notification_id"] == str(primero)


async def test_notify_con_spec_invalida_no_propaga_ni_revierte_al_llamador(app_client) -> None:
    from core.db.models import Notification, PushToken
    from core.db.session import get_session
    from core.notifications.service import notify
    from core.shared.tenant import tenant_scope

    tid, admin_id, _email = await _tenant_con_owner(uniq("nt-safe"))
    token = f"ExponentPushToken[{uuid.uuid4().hex}]"
    async with tenant_scope(tid):
        async with get_session() as session:
            session.add(PushToken(tenant_id=tid, admin_id=admin_id, token=token))
            # El hecho del llamador (el token) debe sobrevivir a una notificación defectuosa.
            resultado = await notify(session, tid, _spec("mala", category="inventada"))
            assert resultado is None
    async with tenant_scope(tid):
        async with get_session() as session:
            tok = (await session.execute(select(PushToken).where(PushToken.token == token))).scalar_one_or_none()
            n = (await session.execute(select(Notification).where(Notification.tenant_id == tid))).scalars().all()
    assert tok is not None
    assert n == []


# ----------------------------------------------------------------------------- API del feed


async def test_feed_lista_cuenta_marca_y_archiva(app_client) -> None:
    tid, _admin, email = await _tenant_con_owner(uniq("nt-api"))
    ids = [await _emitir(tid, f"e:{i}") for i in range(3)]
    h = await api_headers(app_client, tid, email=email, password=PW)

    r = await app_client.get(BASE, headers=h)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["unread_count"] == 3 and len(body["items"]) == 3
    assert body["items"][0]["read"] is False
    assert body["items"][0]["target"]["entity"] == "conversacion"

    r = await app_client.post(f"{BASE}/read", headers=h, json={"ids": [str(ids[0])]})
    assert r.json()["unread_count"] == 2
    r = await app_client.get(f"{BASE}?unread=true", headers=h)
    assert len(r.json()["items"]) == 2

    r = await app_client.delete(f"{BASE}/{ids[1]}", headers=h)
    assert r.status_code == 204
    r = await app_client.get(f"{BASE}/unread-count", headers=h)
    assert r.json()["unread_count"] == 1
    r = await app_client.get(BASE, headers=h)
    assert str(ids[1]) not in {i["id"] for i in r.json()["items"]}

    r = await app_client.post(f"{BASE}/read", headers=h, json={"all": True})
    assert r.json()["unread_count"] == 0
    r = await app_client.get(BASE, headers=h)
    assert all(i["read"] for i in r.json()["items"])


async def test_feed_pagina_con_cursor_y_filtra_por_categoria(app_client) -> None:
    tid, _admin, email = await _tenant_con_owner(uniq("nt-pag"))
    for i in range(5):
        await _emitir(tid, f"p:{i}")
    await _emitir(tid, "venta:1", category="ventas", severity="info", event_key="commerce.lead")
    h = await api_headers(app_client, tid, email=email, password=PW)

    pag1 = (await app_client.get(f"{BASE}?limit=4", headers=h)).json()
    assert len(pag1["items"]) == 4 and pag1["next_cursor"]
    pag2 = (await app_client.get(f"{BASE}?limit=4&cursor={pag1['next_cursor']}", headers=h)).json()
    assert len(pag2["items"]) == 2 and pag2["next_cursor"] is None
    vistos = {i["id"] for i in pag1["items"]} | {i["id"] for i in pag2["items"]}
    assert len(vistos) == 6

    ventas = (await app_client.get(f"{BASE}?category=ventas", headers=h)).json()
    assert [i["category"] for i in ventas["items"]] == ["ventas"]
    r = await app_client.get(f"{BASE}?category=nada", headers=h)
    assert r.status_code == 422
    r = await app_client.get(f"{BASE}?cursor=no-es-un-cursor", headers=h)
    assert r.status_code == 400 and r.json()["error"]["code"] == "cursor_invalido"


@pytest.mark.aislamiento
async def test_un_negocio_no_ve_las_notificaciones_de_otro(app_client) -> None:
    tid_a, _a, email_a = await _tenant_con_owner(uniq("nt-iso-a"))
    tid_b, _b, email_b = await _tenant_con_owner(uniq("nt-iso-b"))
    nid = await _emitir(tid_a, "secreta:1")
    assert nid is not None

    ha = await api_headers(app_client, tid_a, email=email_a, password=PW)
    hb = await api_headers(app_client, tid_b, email=email_b, password=PW)
    assert (await app_client.get(f"{BASE}/unread-count", headers=ha)).json()["unread_count"] == 1
    assert (await app_client.get(f"{BASE}/unread-count", headers=hb)).json()["unread_count"] == 0
    assert (await app_client.get(BASE, headers=hb)).json()["items"] == []
    # Archivar por id ajeno: 404, no 403 (no se revela que existe).
    assert (await app_client.delete(f"{BASE}/{nid}", headers=hb)).status_code == 404
    # Marcar leída un id ajeno se ignora y no cambia el contador del dueño legítimo.
    await app_client.post(f"{BASE}/read", headers=hb, json={"ids": [str(nid)]})
    assert (await app_client.get(f"{BASE}/unread-count", headers=ha)).json()["unread_count"] == 1


@pytest.mark.aislamiento
async def test_colaborador_ve_solo_las_secciones_con_acceso_explicito(app_client) -> None:
    tid, _admin, _email = await _tenant_con_owner(uniq("nt-perm"))
    _sin, email_sin = await _colaborador(tid)
    _con, email_con = await _colaborador(tid, con_acceso=("conversations",))
    await _emitir(tid, "c:1")  # section conversations
    await _emitir(tid, "s:1", section="settings", category="sistema", severity="warning")
    await _emitir(tid, "n:1", section=None, category="sistema", severity="info")

    h_sin = await api_headers(app_client, tid, email=email_sin, password=PW)
    h_con = await api_headers(app_client, tid, email=email_con, password=PW)
    assert (await app_client.get(BASE, headers=h_sin)).json()["items"] == []
    assert (await app_client.get(f"{BASE}/unread-count", headers=h_sin)).json()["unread_count"] == 0
    con = (await app_client.get(BASE, headers=h_con)).json()
    assert [i["event_key"] for i in con["items"]] == ["core.escalation"]
    assert con["unread_count"] == 1


async def test_master_ve_las_del_negocio_seleccionado(app_client) -> None:
    tid, _admin, _email = await _tenant_con_owner(uniq("nt-master"))
    await _emitir(tid, "m:1")
    h = await api_headers(app_client, tid)  # admin@local (master)
    r = await app_client.get(BASE, headers=h)
    assert r.status_code == 200 and r.json()["unread_count"] == 1


async def test_preferencias_y_silencio(app_client) -> None:
    tid, _admin, email = await _tenant_con_owner(uniq("nt-pref"))
    h = await api_headers(app_client, tid, email=email, password=PW)

    p = (await app_client.get(f"{BASE}/preferences", headers=h)).json()
    assert p["push_off_categories"] == [] and p["muted_until"] is None
    r = await app_client.put(f"{BASE}/preferences", headers=h, json={"push_off_categories": ["ventas", "agenda"]})
    assert r.json()["push_off_categories"] == ["agenda", "ventas"]
    r = await app_client.put(f"{BASE}/preferences", headers=h, json={"push_off_categories": ["x"]})
    assert r.status_code == 422
    r = await app_client.put(f"{BASE}/mute", headers=h, json={"minutes": 60})
    assert r.json()["muted_until"] is not None
    r = await app_client.put(f"{BASE}/mute", headers=h, json={"minutes": 0})
    assert r.json()["muted_until"] is None


# ----------------------------------------------------------------------------- push


async def test_push_se_envia_una_sola_vez_aunque_el_outbox_reintente(app_client, monkeypatch) -> None:
    from core.db.models import Notification
    from core.db.session import get_session
    from core.notifications.service import enviar_push_de_notificacion
    from core.shared.tenant import tenant_scope

    tid, admin_id, _email = await _tenant_con_owner(uniq("nt-push"))
    await _agregar_token(tid, admin_id)
    posts = _push_habilitado(monkeypatch)
    nid = await _emitir(tid, "push:1")

    async with tenant_scope(tid):
        await enviar_push_de_notificacion(nid)
        await enviar_push_de_notificacion(nid)  # reintento del outbox

    assert len(posts) == 1 and len(posts[0]) == 1
    msg = posts[0][0]
    assert msg["channelId"] == "solvershub-conversaciones"
    assert msg["priority"] == "high" and msg["ttl"] > 0
    assert msg["badge"] == 1
    assert msg["data"]["notificationId"] == str(nid) and msg["data"]["type"] == "core.escalation"
    assert msg["data"]["target"]["entity"] == "conversacion"
    async with tenant_scope(tid):
        async with get_session() as session:
            n = (await session.execute(select(Notification).where(Notification.id == nid))).scalar_one()
    assert n.push_sent_at is not None


async def test_push_respeta_permiso_preferencias_y_silencio(app_client, monkeypatch) -> None:
    from core.db.models import NotificationState
    from core.db.session import get_session
    from core.notifications.service import enviar_push_de_notificacion
    from core.shared.tenant import tenant_scope

    tid, owner_id, _email = await _tenant_con_owner(uniq("nt-dest"))
    sin_id, _ = await _colaborador(tid)
    con_id, _ = await _colaborador(tid, con_acceso=("conversations",))
    apagado_id, _ = await _colaborador(tid, con_acceso=("conversations",))
    silenciado_id, _ = await _colaborador(tid, con_acceso=("conversations",))
    tokens = {}
    for nombre, aid in {"owner": owner_id, "sin": sin_id, "con": con_id, "apagado": apagado_id, "silenciado": silenciado_id}.items():
        tokens[nombre] = await _agregar_token(tid, aid)
    async with tenant_scope(tid):
        async with get_session() as session:
            session.add(NotificationState(tenant_id=tid, admin_id=apagado_id, push_off_categories=["conversaciones"]))
            session.add(
                NotificationState(
                    tenant_id=tid, admin_id=silenciado_id, muted_until=datetime.now(UTC) + timedelta(hours=1)
                )
            )
    posts = _push_habilitado(monkeypatch)
    nid = await _emitir(tid, "dest:1")
    async with tenant_scope(tid):
        await enviar_push_de_notificacion(nid)

    destinatarios = {m["to"] for lote in posts for m in lote}
    assert destinatarios == {tokens["owner"], tokens["con"]}


async def test_push_se_envia_en_lotes_de_100(app_client, monkeypatch) -> None:
    from core.notifications.push import enviar_push
    from core.shared.tenant import tenant_scope

    tid, admin_id, _email = await _tenant_con_owner(uniq("nt-lote"))
    for _ in range(230):
        await _agregar_token(tid, admin_id)
    posts = _push_habilitado(monkeypatch)
    async with tenant_scope(tid):
        await enviar_push(tid, [admin_id], "T", "B", {"type": "x"})
    assert [len(p) for p in posts] == [100, 100, 30]


async def test_baja_de_token_en_el_segundo_lote_se_aplica(app_client, monkeypatch) -> None:
    """El COMMIT del primer lote cierra la transacción (y el scope de RLS): el segundo lote debe
    poder dar de baja sus tokens muertos."""
    from core.db.models import PushToken
    from core.db.session import get_session
    from core.notifications import push
    from core.notifications.push import enviar_push
    from core.shared.tenant import tenant_scope

    tid, admin_id, _email = await _tenant_con_owner(uniq("nt-lote2"))
    tokens = [await _agregar_token(tid, admin_id) for _ in range(120)]
    _push_habilitado(monkeypatch)
    muerto = tokens[110]

    async def fake_post(payloads: list[dict]) -> list[dict]:
        return [
            {"status": "error", "details": {"error": "DeviceNotRegistered"}}
            if p["to"] == muerto
            else {"status": "ok", "id": "t"}
            for p in payloads
        ]

    monkeypatch.setattr(push, "_post_expo", fake_post)
    async with tenant_scope(tid):
        await enviar_push(tid, [admin_id], "T", "B", {"type": "x"})
        async with get_session() as session:
            activos = (
                await session.execute(
                    select(PushToken.token).where(PushToken.tenant_id == tid, PushToken.deleted_at.is_(None))
                )
            ).scalars().all()
    assert len(activos) == 119 and muerto not in activos


async def test_push_deshabilitado_marca_enviada_sin_llamar_a_expo(app_client, monkeypatch) -> None:
    from core.db.models import Notification
    from core.db.session import get_session
    from core.notifications import push
    from core.notifications.service import enviar_push_de_notificacion
    from core.shared.tenant import tenant_scope

    tid, admin_id, _email = await _tenant_con_owner(uniq("nt-off"))
    await _agregar_token(tid, admin_id)
    monkeypatch.setattr(push, "get_settings", lambda: types.SimpleNamespace(expo_push_enabled=False))
    nid = await _emitir(tid, "off:1")
    async with tenant_scope(tid):
        await enviar_push_de_notificacion(nid)
        async with get_session() as session:
            n = (await session.execute(select(Notification).where(Notification.id == nid))).scalar_one()
    assert n.push_sent_at is not None


# ----------------------------------------------------------------------------- retención


async def test_retencion_da_de_baja_las_viejas_leidas_o_no(app_client) -> None:
    from core.db.models import Notification
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope
    from core.tasks.notifications_retention import retener_notificaciones

    tid, _admin, _email = await _tenant_con_owner(uniq("nt-ret"))
    vieja = await _emitir(tid, "vieja")
    nueva = await _emitir(tid, "nueva")
    async with tenant_scope(tid):
        async with get_session() as session:
            n = (await session.execute(select(Notification).where(Notification.id == vieja))).scalar_one()
            n.created_at = datetime.now(UTC) - timedelta(days=181)
    resultado = await retener_notificaciones()
    assert resultado["dadas_de_baja"] >= 1
    async with tenant_scope(tid):
        async with get_session() as session:
            v = (await session.execute(select(Notification).where(Notification.id == vieja))).scalar_one()
            nv = (await session.execute(select(Notification).where(Notification.id == nueva))).scalar_one()
    assert v.deleted_at is not None and nv.deleted_at is None


async def test_notificacion_dirigida_a_una_persona_la_ve_sin_acceso_a_la_seccion(app_client, monkeypatch) -> None:
    from core.notifications.service import enviar_push_de_notificacion
    from core.shared.tenant import tenant_scope

    tid, owner_id, _email = await _tenant_con_owner(uniq("nt-dir"))
    asignado_id, email_asignado = await _colaborador(tid)  # sin acceso explícito a nada
    otro_id, email_otro = await _colaborador(tid)
    tokens = {n: await _agregar_token(tid, a) for n, a in {"asignado": asignado_id, "otro": otro_id, "owner": owner_id}.items()}
    posts = _push_habilitado(monkeypatch)
    nid = await _emitir(
        tid,
        "cita:1",
        section="pack_calendar:notificaciones",
        category="agenda",
        severity="info",
        audience_admin_id=asignado_id,
    )
    h_asignado = await api_headers(app_client, tid, email=email_asignado, password=PW)
    h_otro = await api_headers(app_client, tid, email=email_otro, password=PW)
    assert (await app_client.get(f"{BASE}/unread-count", headers=h_asignado)).json()["unread_count"] == 1
    assert (await app_client.get(f"{BASE}/unread-count", headers=h_otro)).json()["unread_count"] == 0
    async with tenant_scope(tid):
        await enviar_push_de_notificacion(nid)
    assert {m["to"] for lote in posts for m in lote} == {tokens["asignado"], tokens["owner"]}


async def test_lead_y_pedido_nuevos_aparecen_en_el_feed_por_su_seccion(app_client) -> None:
    """Los eventos que se crean en la transacción del negocio (lead, pedido) llegan al feed
    de quien tiene la sección y no al de quien no."""
    from pack_commerce.skills import _avisar_pedido_nuevo

    from core.db.session import get_session
    from core.leads.tools import avisar_lead_nuevo as _avisar_lead_nuevo  # del core desde ADR-0193
    from core.shared.tenant import tenant_scope

    tid, _owner, owner_email = await _tenant_con_owner(uniq("nt-ev"))
    _, por_rol = await _colaborador(tid)  # ve Clientes solo por su rol (A-83)
    _, sin_acceso = await _colaborador(tid, negado=("leads",))
    lead_id, order_id = uuid.uuid4(), uuid.uuid4()

    async with tenant_scope(tid):
        async with get_session() as session:
            await _avisar_lead_nuevo(session, lead_id)
            await _avisar_pedido_nuevo(session, types.SimpleNamespace(id=order_id, public_order_number="P-1", origin="agente"))
            # Reintento del mismo evento: no duplica.
            await _avisar_lead_nuevo(session, lead_id)

    async def claves(email: str) -> list[str]:
        h = await api_headers(app_client, tid, email=email, password=PW)
        r = await app_client.get(BASE, headers=h)
        assert r.status_code == 200, r.text
        return sorted(i["event_key"] for i in r.json()["items"])

    assert await claves(owner_email) == ["commerce.lead_nuevo", "commerce.pedido_nuevo"]
    assert await claves(por_rol) == ["commerce.lead_nuevo"]
    assert await claves(sin_acceso) == []


async def test_el_push_de_clientes_llega_a_quien_los_ve_por_su_rol(app_client, monkeypatch) -> None:
    """A-83: un recordatorio de seguimiento es de Clientes; «Sin acceso» lo apaga."""
    from core.notifications.service import enviar_push_de_notificacion
    from core.shared.tenant import tenant_scope

    tid, _owner, _ = await _tenant_con_owner(uniq("nt-rol"))
    por_rol, _ = await _colaborador(tid)
    negado, _ = await _colaborador(tid, negado=("leads",))
    token = await _agregar_token(tid, por_rol)
    await _agregar_token(tid, negado)
    posts = _push_habilitado(monkeypatch)
    nid = await _emitir(tid, uniq("seguimiento"), section="leads")
    async with tenant_scope(tid):
        await enviar_push_de_notificacion(nid)
    assert [m["to"] for lote in posts for m in lote] == [token]


async def test_lead_nuevo_apunta_al_cliente_para_abrir_su_ficha(app_client) -> None:
    """HU-CRM-20: el destino del aviso es el id del CLIENTE (la ficha se abre por cliente);
    el id del lead viaja en `data` y sin cliente el destino sigue siendo el lead."""
    from core.db.session import get_session
    from core.leads.tools import avisar_lead_nuevo as _avisar_lead_nuevo  # del core desde ADR-0193
    from core.shared.tenant import tenant_scope

    tid, _owner, owner_email = await _tenant_con_owner(uniq("nt-cli"))
    lead_id, cliente_id, lead_huerfano = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    async with tenant_scope(tid):
        async with get_session() as session:
            await _avisar_lead_nuevo(session, lead_id, cliente_id)
            await _avisar_lead_nuevo(session, lead_huerfano)

    h = await api_headers(app_client, tid, email=owner_email, password=PW)
    items = (await app_client.get(BASE, headers=h)).json()["items"]
    destinos = {i["data"]["lead_id"]: i["target"] for i in items}
    assert destinos[str(lead_id)] == {"entity": "cliente", "id": str(cliente_id), "section": "leads", "filtro": None}
    assert destinos[str(lead_huerfano)]["entity"] == "lead"


async def _cliente_con_conversacion(tid: uuid.UUID) -> tuple[uuid.UUID, uuid.UUID]:
    from core.db.models import Conversation, Customer
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        async with get_session() as session:
            cliente = Customer(tenant_id=tid, channel="web", external_id=f"web:{uniq('v')}", name="")
            session.add(cliente)
            await session.flush()
            conv = Conversation(tenant_id=tid, customer_id=cliente.id)
            session.add(conv)
            await session.flush()
            return cliente.id, conv.id


def _agente(tools: tuple[str, ...]) -> types.SimpleNamespace:
    """El agente en foco del turno, con lo que su versión declara (como un `AgenteCongelado`)."""
    return types.SimpleNamespace(tools=tools, declarativas=())


@pytest.mark.aislamiento
async def test_el_lead_que_asegura_el_turno_avisa_con_destino_al_cliente(app_client) -> None:
    """HU-CRM-20 y ADR-0193 §2 (reemplaza a `auto_create_lead`): el turno de un agente con Captar leads asegura el
    lead del cliente; luego `crear_lead` responde `actualizado`, así que el aviso «Lead nuevo» tiene que salir al
    asegurarlo, una sola vez, y su destino es el CLIENTE (la ficha se abre por id de cliente)."""
    from core.db.models import Conversation, Customer, Lead
    from core.db.session import get_session
    from core.leads.asegurar import asegurar_en_el_turno
    from core.shared.tenant import tenant_scope

    tid, _owner, owner_email = await _tenant_con_owner(uniq("nt-bor"))
    cliente_id, conv_id = await _cliente_con_conversacion(tid)
    agente = _agente(("crear_lead", "escalate_to_human"))

    async with tenant_scope(tid):
        async with get_session() as session:
            cliente = await session.get(Customer, cliente_id)
            conv = await session.get(Conversation, conv_id)
        assert await asegurar_en_el_turno(agente, cliente, conv) is True
        # Otro turno (u otra conversación) del mismo cliente: ya tiene lead, no se crea ni se avisa de nuevo.
        assert await asegurar_en_el_turno(agente, cliente, types.SimpleNamespace(id=uuid.uuid4(), channel="web")) is False
        async with get_session() as session:
            leads = (await session.execute(select(Lead).where(Lead.customer_id == cliente_id))).scalars().all()
    assert len(leads) == 1

    h = await api_headers(app_client, tid, email=owner_email, password=PW)
    items = [i for i in (await app_client.get(BASE, headers=h)).json()["items"] if i["event_key"] == "commerce.lead_nuevo"]
    assert len(items) == 1
    assert items[0]["target"] == {"entity": "cliente", "id": str(cliente_id), "section": "leads", "filtro": None}
    assert items[0]["data"]["lead_id"] == str(leads[0].id)


@pytest.mark.aislamiento
async def test_un_agente_sin_captar_leads_asegura_el_lead_base_sin_avisar(app_client) -> None:
    """ADR-0205 §7 y §9: la fila base se crea en toda conversación real, aunque el foco no tenga Captar leads (un
    cliente que escribe a Cobranza); el aviso «Lead nuevo» no sale."""
    from core.db.models import Conversation, Customer, Lead
    from core.db.session import get_session
    from core.leads.asegurar import asegurar_en_el_turno
    from core.shared.tenant import tenant_scope

    tid, _owner, owner_email = await _tenant_con_owner(uniq("nt-bor0"))
    cliente_id, conv_id = await _cliente_con_conversacion(tid)

    async with tenant_scope(tid):
        async with get_session() as session:
            cliente = await session.get(Customer, cliente_id)
            conv = await session.get(Conversation, conv_id)
        assert await asegurar_en_el_turno(_agente(("escalate_to_human",)), cliente, conv) is True
        assert await asegurar_en_el_turno(None, cliente, conv) is False  # ya existe: idempotente
        async with get_session() as session:
            leads = (await session.execute(select(Lead).where(Lead.customer_id == cliente_id))).scalars().all()
    assert len(leads) == 1

    h = await api_headers(app_client, tid, email=owner_email, password=PW)
    items = (await app_client.get(BASE, headers=h)).json()["items"]
    assert [i for i in items if i["event_key"] == "commerce.lead_nuevo"] == []


@pytest.mark.aislamiento
async def test_con_el_coordinador_en_foco_asegura_y_avisa(app_client) -> None:
    """ADR-0205 §9: la conexión la atiende solo el Coordinador; el lead base se crea y el dueño recibe el aviso."""
    from core.db.models import Conversation, Customer, Lead
    from core.db.session import get_session
    from core.leads.asegurar import asegurar_en_el_turno
    from core.shared.tenant import tenant_scope

    tid, _owner, owner_email = await _tenant_con_owner(uniq("nt-coord"))
    cliente_id, conv_id = await _cliente_con_conversacion(tid)
    coordinador = types.SimpleNamespace(role="core", tools=(), declarativas=())

    async with tenant_scope(tid):
        async with get_session() as session:
            cliente = await session.get(Customer, cliente_id)
            conv = await session.get(Conversation, conv_id)
        assert await asegurar_en_el_turno(coordinador, cliente, conv) is True
        async with get_session() as session:
            leads = (await session.execute(select(Lead).where(Lead.customer_id == cliente_id))).scalars().all()
    assert len(leads) == 1

    h = await api_headers(app_client, tid, email=owner_email, password=PW)
    items = [i for i in (await app_client.get(BASE, headers=h)).json()["items"] if i["event_key"] == "commerce.lead_nuevo"]
    assert len(items) == 1
