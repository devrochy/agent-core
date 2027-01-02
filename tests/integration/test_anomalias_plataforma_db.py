"""Anomalías de servidor del ciclo de pruebas del 2027-01-01, contra la base real."""

from __future__ import annotations

import csv
import io
import json
import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from _api_helpers import api_headers, uniq
from sqlalchemy import select, text
from test_access_eventos_acc06 import _eventos
from test_access_eventos_acc06 import _negocio as _negocio_con_dueno
from test_subscription_inscripcion import _cliente, _inscribir, _negocio, _plan

pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.aislamiento,
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

SUBS = "/api/v1/pack/pack_subscriptions"


async def _en(tid: uuid.UUID, *filas) -> None:
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        async with get_session() as session:
            session.add_all(filas)


async def _sql(tid: uuid.UUID, consulta: str, **params):
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        async with get_session() as session:
            return (await session.execute(text(consulta), params)).all()


async def _tenant(prefijo: str, *, status: str = "active") -> uuid.UUID:
    from core.db.models import Tenant
    from core.db.session import get_session

    tid = uuid.uuid4()
    async with get_session() as session:
        session.add(Tenant(id=tid, name=f"Nombre de {prefijo}", slug=uniq(prefijo), status=status))
    return tid


# ------------------------------------------------------------------ A-35
async def test_la_conversacion_mas_costosa_trae_su_id_completo(app_client) -> None:
    from core.db.models import Conversation, UsageLedger

    tid = await _negocio()
    conv = uuid.uuid4()
    await _en(tid, Conversation(id=conv, tenant_id=tid, customer_id=await _cliente(tid), channel="whatsapp"))
    await _en(tid, UsageLedger(tenant_id=tid, conversation_id=conv, model="m", cost_usd=1))

    r = await app_client.get("/api/v1/admin/costs", headers=await api_headers(app_client, tid))

    assert [c["conversation_id"] for c in r.json()["by_conversation"]] == [str(conv)], r.text


# ------------------------------------------------------------------ A-15
async def test_el_coordinador_sin_borrador_responde_uno_vacio(app_client) -> None:
    from core.db.models import AgentRecord

    tid = await _negocio()
    h = await api_headers(app_client, tid)
    coordinador = AgentRecord(id=uuid.uuid4(), tenant_id=tid, key="coord_prueba", kind="core", name="Coordinador de prueba")
    especialista = AgentRecord(id=uuid.uuid4(), tenant_id=tid, key="esp_prueba", kind="specialist", name="Sin borrador")
    await _en(tid, coordinador, especialista)

    r = await app_client.get(f"/api/v1/admin/agents/{coordinador.id}/draft", headers=h)
    assert r.status_code == 200 and r.json()["content"] == {} and r.json()["lock_version"] == 0, r.text
    for ajeno in (especialista.id, uuid.uuid4()):
        assert (await app_client.get(f"/api/v1/admin/agents/{ajeno}/draft", headers=h)).status_code == 404


# ------------------------------------------------------------------ A-101
async def test_conexiones_incluye_el_chat_web_solo_si_se_pide(app_client) -> None:
    from core.db.models import ChannelConnection

    tid, otro = await _negocio(), await _negocio()
    h = await api_headers(app_client, tid)
    for negocio in (tid, otro):
        if not await _sql(negocio, "select 1 from channel_connections where tenant_id = :t and type_id = 'webchat'", t=negocio):
            await _en(negocio, ChannelConnection(
                tenant_id=negocio, type_id="webchat", channel="web", provider="webchat", external_id=f"webchat:{negocio}",
                label="Chat web", active=True,
            ))

    async def tipos(**params) -> list[str]:
        r = await app_client.get("/api/v1/admin/connections", headers=h, params=params)
        assert r.status_code == 200, r.text
        return [c["type_id"] for c in r.json()["items"]]

    assert "webchat" not in await tipos()
    con_chat = await tipos(include_webchat="true")
    assert con_chat.count("webchat") == 1 and "playground" not in con_chat


# ------------------------------------------------------------------ A-66
async def test_el_inicio_fallido_dice_si_fue_en_el_panel_o_en_la_app(app_client) -> None:
    for cabeceras, origen in (({}, "panel"), ({"X-Device-Id": "equipo-de-prueba"}, "app")):
        tid, correo, _ = await _negocio_con_dueno("origen")
        r = await app_client.post(
            "/api/v1/auth/login", json={"identifier": correo, "password": "mala-clave"}, headers=cabeceras
        )
        assert r.status_code == 401
        [evento] = await _eventos(tid, "login_fallido")
        assert evento.canal == "panel_apk" and evento.detalle == {"origen": origen}


# ------------------------------------------------------------------ A-71
async def test_el_csv_de_clientes_no_repite_columnas(app_client) -> None:
    from _habilidades import onboard_tenant

    slug = uniq("csv")
    tid, _ = await onboard_tenant(
        name=slug, slug=slug, admin_email="admin@local", packs=["pack_commerce", "pack_inmobiliario"], sembrar_ejemplos=False
    )
    await _cliente(tid)

    r = await app_client.get("/api/v1/admin/leads/export.csv", headers=await api_headers(app_client, tid))

    assert r.status_code == 200, r.text
    encabezado, fila = list(csv.reader(io.StringIO(r.text.lstrip("\ufeff"))))[:2]
    assert len(encabezado) == len(set(encabezado)) == len(fila), encabezado
    assert fila[encabezado.index("Clasificación")]


# ------------------------------------------------------------------ A-07, A-21, A-22
async def test_inscribir_sin_medio_de_pago_configurado_avisa(app_client) -> None:
    tid = await _negocio()
    await _plan(tid)
    h = await api_headers(app_client, tid)
    for metodo, parte in (("pago_en_linea", "pago en línea"), ("transferencia", "cuentas de transferencia")):
        cuerpo = {
            "customer_id": str(await _cliente(tid)), "plan_codigo": "BASIC", "metodo_pago": metodo,
            "datos_alta": {"email": f"{uniq('x')}@y.co", "nombre": "X"},
        }
        r = await app_client.post(f"{SUBS}/suscripciones", json=cuerpo, headers=h)
        assert r.status_code == 200 and r.json()["estado"] == "pendiente_pago", r.text
        assert parte in (r.json()["aviso"] or "") and not r.json()["link_pago"]


async def test_inscribir_con_transferencia_devuelve_las_cuentas(app_client) -> None:
    from core.payments import tipos_servicio
    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    await _plan(tid)
    async with tenant_scope(tid):
        await tipos_servicio.crear("transferencia", "Banco Uno", {"entity": "Banco Uno", "accountNumber": "123456"})
    cuerpo = {
        "customer_id": str(await _cliente(tid)), "plan_codigo": "BASIC", "metodo_pago": "transferencia",
        "datos_alta": {"email": "x@y.co", "nombre": "X"},
    }
    r = await app_client.post(f"{SUBS}/suscripciones", json=cuerpo, headers=await api_headers(app_client, tid))
    assert r.status_code == 200, r.text
    assert "Banco Uno" in r.json()["instrucciones_transferencia"] and "123456" in r.json()["instrucciones_transferencia"]
    assert r.json()["aviso"] is None


async def test_confirmar_el_pago_de_una_cancelada_dice_la_causa(app_client) -> None:
    tid = await _negocio()
    await _plan(tid)
    vista = await _inscribir(tid, await _cliente(tid), "BASIC")
    sid = vista["subscription_id"]
    h = await api_headers(app_client, tid)
    r = await app_client.post(f"{SUBS}/suscripciones/{sid}/cancelar", json={"motivo": "prueba"}, headers=h)
    assert r.status_code == 200, r.text

    r = await app_client.post(f"{SUBS}/suscripciones/{sid}/confirmar-pago", json={"referencia": "ABC123"}, headers=h)

    assert r.status_code == 409 and r.json()["error"]["code"] == "suscripcion_cancelada", r.text


# ------------------------------------------------------------------ A-74
async def test_el_seed_carga_los_modulos_si_nadie_lo_hizo(tmp_path, monkeypatch) -> None:
    from core import onboarding
    from core.plugin_manager import plugin_manager

    tid = await _negocio()
    (tmp_path / "s").mkdir()
    (tmp_path / "s" / "planes.json").write_text(
        json.dumps({"planes": [{"codigo": "BASIC", "nombre": "Básico", "precio": 1000, "periodicidad": "mensual"}]}),
        encoding="utf-8",
    )
    monkeypatch.setattr(onboarding, "tenant_dir", lambda s: tmp_path / s)
    monkeypatch.setattr(onboarding, "_validate_slug", lambda s: None)
    modulos = plugin_manager.list_modules()
    monkeypatch.setattr(plugin_manager, "list_modules", list)  # como en un comando recién abierto
    monkeypatch.setattr(plugin_manager, "scan", lambda: modulos)

    assert "planes.json importado" in await onboarding.sembrar_packs(tid, "s")


# ------------------------------------------------------------------ A-68
@pytest.fixture
def vendedor_configurado(monkeypatch: pytest.MonkeyPatch):
    from core.config import get_settings

    def fijar(vid: uuid.UUID) -> None:
        monkeypatch.setenv("PROVISIONING_SELLER_TENANTS", str(vid))
        get_settings.cache_clear()

    yield fijar
    monkeypatch.undo()
    get_settings.cache_clear()


async def test_la_purga_olvida_al_negocio_en_los_referidos_de_otros(vendedor_configurado) -> None:
    from core.db.models import Referral, ReferralAttribution
    from core.tenants import purge_tenant, purge_tenant_redis

    vendedor, referidor = await _tenant("vende"), await _tenant("refiere")
    purgado, vivo = await _tenant("purgado", status="suspended"), await _tenant("vivo")
    vendedor_configurado(vendedor)
    codigo = "ABCDEFGH"

    def referido(negocio: uuid.UUID, nombre: str) -> Referral:
        return Referral(
            tenant_id=referidor, referido_tenant_id=negocio, referido_nombre=nombre,
            alta_referencia=f"alta-{negocio}", via="manual", codigo=codigo,
        )

    def atribucion(de: uuid.UUID) -> ReferralAttribution:
        return ReferralAttribution(
            tenant_id=vendedor, customer_id=uuid.uuid4(), conversation_id=uuid.uuid4(), codigo=codigo,
            referidor_tenant_id=de, vence_en=datetime.now(UTC) + timedelta(days=30),
        )

    await _en(referidor, referido(purgado, "Nombre de purgado"), referido(vivo, "Nombre de vivo"))
    await _en(vendedor, atribucion(purgado), atribucion(vivo))
    [(slug,)] = await _sql(purgado, "select slug from tenants where id = :t", t=purgado)

    assert await purge_tenant(slug, f"ELIMINAR {slug}")

    async def nombres() -> dict:
        filas = await _sql(referidor, "select referido_tenant_id, referido_nombre, estado from referrals where tenant_id = :t", t=referidor)
        assert {f.estado for f in filas} == {"atribuido"}
        return {f.referido_tenant_id: f.referido_nombre for f in filas}

    async def atribuciones() -> dict:
        filas = await _sql(
            vendedor, "select referidor_tenant_id, estado from referral_attributions where tenant_id = :t", t=vendedor
        )
        return {f.referidor_tenant_id: f.estado for f in filas}

    assert await nombres() == {purgado: "Negocio eliminado", vivo: "Nombre de vivo"}
    assert await atribuciones() == {purgado: "descartada", vivo: "vigente"}
    await purge_tenant_redis(purgado)  # el reintento no cambia nada más
    assert await nombres() == {purgado: "Negocio eliminado", vivo: "Nombre de vivo"}
    assert await atribuciones() == {purgado: "descartada", vivo: "vigente"}


async def test_un_fallo_en_referidos_no_revierte_la_purga_y_se_avisa(monkeypatch) -> None:
    from core.db.models import Tenant
    from core.db.session import get_session
    from core.referrals import purga
    from core.tenants import purge_tenant

    tid = await _tenant("purga-falla", status="suspended")
    [(slug,)] = await _sql(tid, "select slug from tenants where id = :t", t=tid)
    avisos: list[str] = []

    async def _cae(_tid) -> None:
        raise RuntimeError("base caída")

    async def _alerta(titulo: str, cuerpo: str, **_kw) -> None:
        avisos.append(cuerpo)

    monkeypatch.setattr(purga, "olvidar_negocio_purgado", _cae)
    monkeypatch.setattr("core.shared.alerts.send_alert", _alerta)

    assert await purge_tenant(slug, f"ELIMINAR {slug}") is False
    assert any(f"purge-redis {tid}" in a for a in avisos)
    async with get_session() as session:
        assert (await session.execute(select(Tenant.id).where(Tenant.id == tid))).first() is None


async def test_el_reintento_olvida_el_nombre_aunque_redis_no_responda(monkeypatch) -> None:
    from core import tenants
    from core.referrals import purga

    pasos: list[str] = []

    async def _olvida(_tid) -> None:
        pasos.append("referidos")

    async def _redis_caido(*_a, **_kw) -> int:
        raise ConnectionError("redis caído")

    monkeypatch.setattr(purga, "olvidar_negocio_purgado", _olvida)
    monkeypatch.setattr(tenants, "_limpiar_redis", _redis_caido)
    with pytest.raises(ConnectionError):
        await tenants.purge_tenant_redis(uuid.uuid4())
    assert pasos == ["referidos"]
    with pytest.raises(ValueError, match="todavía existe"):  # con el negocio vivo no toca nada
        await tenants.purge_tenant_redis(await _tenant("sigue-vivo"))
    assert pasos == ["referidos"]


# ------------------------------------------------------------------ I-03
async def test_la_cola_vacia_no_avisa_de_un_atraso(monkeypatch) -> None:
    from core.memory.working import get_redis
    from core.shared import retencion_streams as mod

    avisos: list[str] = []
    monkeypatch.setattr(mod.log, "warning", lambda evento, **_kw: avisos.append(evento))
    r, stream = get_redis(), f"agent_core:test:retencion:{uuid.uuid4().hex[:8]}"
    await r.xgroup_create(stream, "g", id="0", mkstream=True)

    await mod.recortar_inbound(r, stream, 24)
    assert avisos == []
    await r.xadd(stream, {"a": "1"}, id="1000-0")  # un mensaje viejo sin leer sí es un atraso
    await mod.recortar_inbound(r, stream, 24)
    assert avisos == ["inbound_trim_blocked_by_pending"] and await r.xlen(stream) == 1
