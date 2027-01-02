"""HU-CHAN-03 · avisos de categoría `marketing` contra Postgres y Redis reales (ADR-0229).

Un aviso de marketing sale solo con consentimiento `promociones` vigente, siempre como plantilla `MARKETING`
aprobada (aunque la ventana esté abierta), dentro del tope por cliente y del plan con campañas completas.
Sin consentimiento o pasado el tope no sale ni deja un `failed`. Nada cruza negocios.
"""

from __future__ import annotations

import os
import uuid
from datetime import timedelta

import pytest
from _api_helpers import uniq

pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.aislamiento,
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

EVENTO = "appointment.reminder"


@pytest.fixture(autouse=True)
def _sin_guarda_de_test(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("core.marketing.lista_permitida", lambda: None)


async def _negocio(plan: str = "premium") -> uuid.UUID:
    from _habilidades import onboard_tenant

    slug = uniq("mkt")
    tid, _ = await onboard_tenant(
        name=f"Marketing {slug}", slug=slug, admin_email="admin@local", packs=["pack_commerce"],
        sembrar_ejemplos=False, plan=plan,
    )
    return tid


async def _escenario(tid: uuid.UUID, plantilla: str = "alerta_inmueble", categoria: str = "MARKETING") -> dict[str, uuid.UUID]:
    """Conexión de WhatsApp Cloud con una plantilla aprobada mapeada al evento, y cuatro clientes con la
    ventana de 24 h abierta: ana (consentimiento), beto (sin), caro (otorgó y se dio de baja), dani (consentimiento)."""
    from sqlalchemy import select

    from core.db.models import (
        AppSettings,
        ChannelConnection,
        Conversation,
        Customer,
        CustomerConsent,
        MessageTemplate,
        MetaConnection,
        WabaAccount,
        utcnow,
    )
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    ids: dict[str, uuid.UUID] = {}
    async with tenant_scope(tid):
        async with get_session() as session:
            cuenta = MetaConnection(
                tenant_id=tid, channel="whatsapp", environment="sandbox", origin="byok",
                meta_app_id=uniq("app"), status="connected",
            )
            session.add(cuenta)
            await session.flush()
            waba = WabaAccount(tenant_id=tid, connection_id=cuenta.id, waba_id=uniq("waba"), subscribed=True)
            session.add(waba)
            await session.flush()
            session.add(
                MessageTemplate(
                    tenant_id=tid, waba_account_id=waba.id, name=plantilla, language="es", status="APPROVED",
                    category=categoria, components=[{"type": "BODY", "text": "Hola {{1}}, hay un inmueble para ti."}],
                )
            )
            conexion = ChannelConnection(
                tenant_id=tid, channel="whatsapp", provider="meta", external_id=uniq("pnid"),
                label="Ventas", meta_connection_id=cuenta.id,
            )
            session.add(conexion)
            await session.flush()
            for nombre in ("ana", "beto", "caro", "dani"):
                c = Customer(tenant_id=tid, channel="whatsapp", external_id=f"whatsapp:{uniq(nombre)}", name=nombre.title())
                session.add(c)
                await session.flush()
                conv = Conversation(
                    tenant_id=tid, customer_id=c.id, channel="whatsapp", connection_id=conexion.id,
                    service_window_expires_at=utcnow() + timedelta(hours=5),  # ventana ABIERTA: igual sale plantilla
                )
                session.add(conv)
                await session.flush()
                ids[nombre], ids[f"conv_{nombre}"] = c.id, conv.id
            for nombre, estado in (("ana", "otorgado"), ("dani", "otorgado"), ("caro", "otorgado"), ("caro", "revocado")):
                session.add(CustomerConsent(tenant_id=tid, customer_id=ids[nombre], estado=estado, origen="ficha"))
                await session.flush()
            ajustes = (await session.execute(select(AppSettings).where(AppSettings.tenant_id == tid))).scalar_one_or_none()
            mapa = {EVENTO: {"template": plantilla, "language": "es", "variables": ["cliente.nombre"], "fallback_text": "texto libre"}}
            if ajustes is None:
                session.add(AppSettings(tenant_id=tid, message_templates_map=mapa))
            else:
                ajustes.message_templates_map = mapa
    return ids


async def _falso_sender(monkeypatch: pytest.MonkeyPatch) -> dict[str, list]:
    """Sender sin Meta ni Celery: crea el `Message` como lo haría, y anota si salió texto libre."""
    from core.db.models import Message
    from core.db.session import get_session
    from core.gateway import sender
    from core.shared.tenant import get_current_tenant_id

    salidas: dict[str, list] = {"plantillas": [], "textos": []}

    async def plantilla(conversation_id, *, template_name, language, components, preview_text, sender_type="agent", client_message_id=None):
        salidas["plantillas"].append(client_message_id)
        async with get_session() as session:
            session.add(
                Message(
                    tenant_id=get_current_tenant_id(), conversation_id=conversation_id, direction="outbound",
                    sender_type=sender_type, content=preview_text, status="queued", client_message_id=client_message_id,
                    template_name=template_name, template_language=language, template_components=components,
                )
            )
        return True

    async def texto(conversation_id, *args, **kwargs):
        salidas["textos"].append(conversation_id)
        return True

    monkeypatch.setattr(sender, "send_template_to_conversation", plantilla)
    monkeypatch.setattr(sender, "send_to_conversation", texto)
    return salidas


async def _avisar(tid: uuid.UUID, conv: uuid.UUID, clave: str, *, tope: int | None = 1):
    from core.gateway.event_notices import send_event_notice
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        return await send_event_notice(
            conv, EVENTO, {"cliente": {"nombre": "Ana"}}, notice_key=f"alerta:{clave}", marketing=True, tope_semanal=tope
        )


async def _fallidos(tid: uuid.UUID, conv: uuid.UUID) -> int:
    from sqlalchemy import func, select

    from core.db.models import Message
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        async with get_session() as session:
            return int(
                (
                    await session.execute(
                        select(func.count(Message.id)).where(Message.conversation_id == conv, Message.status == "failed")
                    )
                ).scalar_one()
            )


async def test_con_consentimiento_sale_la_plantilla_aunque_la_ventana_este_abierta(monkeypatch) -> None:
    tid = await _negocio()
    ids = await _escenario(tid)
    salidas = await _falso_sender(monkeypatch)
    r = await _avisar(tid, ids["conv_ana"], uuid.uuid4().hex)
    assert r.modo == "plantilla"
    assert len(salidas["plantillas"]) == 1 and salidas["textos"] == []


async def test_sin_consentimiento_no_sale_nada_ni_deja_un_fallido(monkeypatch) -> None:
    tid = await _negocio()
    ids = await _escenario(tid)
    salidas = await _falso_sender(monkeypatch)
    r = await _avisar(tid, ids["conv_beto"], uuid.uuid4().hex)
    assert r.modo == "sin_consentimiento_marketing"
    assert salidas == {"plantillas": [], "textos": []}
    assert await _fallidos(tid, ids["conv_beto"]) == 0


async def test_la_baja_manda_sobre_el_consentimiento_anterior(monkeypatch) -> None:
    tid = await _negocio()
    ids = await _escenario(tid)
    salidas = await _falso_sender(monkeypatch)
    r = await _avisar(tid, ids["conv_caro"], uuid.uuid4().hex)
    assert r.modo == "sin_consentimiento_marketing" and salidas["plantillas"] == []


async def test_el_tope_semanal_es_por_cliente_y_cuenta_cualquier_marketing(monkeypatch) -> None:
    tid = await _negocio()
    ids = await _escenario(tid)
    salidas = await _falso_sender(monkeypatch)
    assert (await _avisar(tid, ids["conv_ana"], "a1", tope=2)).modo == "plantilla"
    assert (await _avisar(tid, ids["conv_ana"], "a2", tope=2)).modo == "plantilla"
    r = await _avisar(tid, ids["conv_ana"], "a3", tope=2)
    assert r.modo == "tope_de_marketing" and len(salidas["plantillas"]) == 2
    assert await _fallidos(tid, ids["conv_ana"]) == 0
    # otro cliente con consentimiento no comparte el tope
    assert (await _avisar(tid, ids["conv_dani"], "d1", tope=2)).modo == "plantilla"
    # el mismo aviso reintentado no duplica
    assert (await _avisar(tid, ids["conv_dani"], "d1", tope=2)).modo == "duplicado"


async def test_una_plantilla_que_no_es_de_marketing_no_sale(monkeypatch) -> None:
    tid = await _negocio()
    ids = await _escenario(tid, categoria="UTILITY")
    salidas = await _falso_sender(monkeypatch)
    r = await _avisar(tid, ids["conv_ana"], uuid.uuid4().hex)
    assert r.modo == "sin_plantilla" and salidas["plantillas"] == [] and salidas["textos"] == []


async def test_un_plan_sin_campanas_completas_lo_frena(monkeypatch) -> None:
    tid = await _negocio(plan="basic")
    ids = await _escenario(tid)
    salidas = await _falso_sender(monkeypatch)
    r = await _avisar(tid, ids["conv_ana"], uuid.uuid4().hex)
    assert r.modo == "plan_feature_not_included" and salidas["plantillas"] == []


async def test_el_aviso_de_utilidad_sigue_mandando_texto_con_la_ventana_abierta(monkeypatch) -> None:
    from core.gateway.event_notices import send_event_notice
    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    ids = await _escenario(tid)
    salidas = await _falso_sender(monkeypatch)
    async with tenant_scope(tid):
        r = await send_event_notice(ids["conv_beto"], EVENTO, {"cliente": {"nombre": "Beto"}}, notice_key=f"u:{uuid.uuid4().hex}")
    assert r.modo == "texto" and len(salidas["textos"]) == 1  # sin cambios: no exige consentimiento ni plantilla


async def test_el_consentimiento_de_un_negocio_no_vale_en_otro(monkeypatch) -> None:
    a, b = await _negocio(), await _negocio()
    ids_a, ids_b = await _escenario(a), await _escenario(b)
    salidas = await _falso_sender(monkeypatch)
    # los clientes de B con el mismo nombre no heredan el consentimiento de A: cada uno vale por su negocio
    assert (await _avisar(a, ids_a["conv_ana"], "x")).modo == "plantilla"
    assert (await _avisar(b, ids_b["conv_beto"], "x")).modo == "sin_consentimiento_marketing"
    assert len(salidas["plantillas"]) == 1


async def test_un_aviso_de_marketing_reciente_deja_al_cliente_fuera_del_envio_a_segmento(monkeypatch) -> None:
    from core.db.session import get_session
    from core.marketing import clientes_con_marketing_reciente
    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    ids = await _escenario(tid)
    await _falso_sender(monkeypatch)
    assert (await _avisar(tid, ids["conv_ana"], uuid.uuid4().hex)).modo == "plantilla"
    async with tenant_scope(tid):
        async with get_session() as session:
            recientes = await clientes_con_marketing_reciente(session, tid, [ids["ana"], ids["dani"]])
    assert recientes == {ids["ana"]}


# ---- Horario legal de contacto (HU-GTM-02, ADR-0229 adenda) ---------------------------------------------------
def _reloj(monkeypatch: pytest.MonkeyPatch, instante) -> None:
    from core import horario_contacto

    monkeypatch.setattr(horario_contacto, "ahora_utc", lambda: instante)


async def test_marketing_fuera_de_horario_no_sale_ni_falla_y_dentro_si_sale(monkeypatch) -> None:
    from datetime import UTC, datetime

    tid = await _negocio()
    ids = await _escenario(tid)
    salidas = await _falso_sender(monkeypatch)

    _reloj(monkeypatch, datetime(2026, 12, 16, 2, 0, tzinfo=UTC))  # martes 21:00 en Bogotá (zona por defecto)
    r = await _avisar(tid, ids["conv_ana"], "h1")
    assert r.modo == "fuera_de_horario"
    assert r.detalle == datetime(2026, 12, 16, 12, 0, tzinfo=UTC).isoformat()  # abre el miércoles a las 7:00
    assert salidas == {"plantillas": [], "textos": []}
    assert await _fallidos(tid, ids["conv_ana"]) == 0  # no es un fallo: solo espera

    # control positivo: el mismo aviso, ya abierta la ventana, sale (no quedó marcado como enviado ni como fallido)
    _reloj(monkeypatch, datetime(2026, 12, 16, 12, 0, tzinfo=UTC))
    assert (await _avisar(tid, ids["conv_ana"], "h1")).modo == "plantilla"
    assert len(salidas["plantillas"]) == 1


async def test_domingo_y_festivo_tampoco_salen(monkeypatch) -> None:
    from datetime import UTC, datetime

    tid = await _negocio()
    ids = await _escenario(tid)
    salidas = await _falso_sender(monkeypatch)
    _reloj(monkeypatch, datetime(2026, 12, 20, 16, 0, tzinfo=UTC))  # domingo 11:00
    assert (await _avisar(tid, ids["conv_ana"], "d")).modo == "fuera_de_horario"
    _reloj(monkeypatch, datetime(2026, 12, 8, 16, 0, tzinfo=UTC))  # martes 8 de diciembre, festivo
    assert (await _avisar(tid, ids["conv_ana"], "f")).modo == "fuera_de_horario"
    assert salidas["plantillas"] == []


async def test_la_zona_del_negocio_decide_la_ventana(monkeypatch) -> None:
    from datetime import UTC, datetime

    from sqlalchemy import update

    from core.db.models import AppSettings
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    ids = await _escenario(tid)
    salidas = await _falso_sender(monkeypatch)
    _reloj(monkeypatch, datetime(2026, 12, 15, 15, 0, tzinfo=UTC))  # 10:00 Bogotá = 00:00 del miércoles en Tokio
    assert (await _avisar(tid, ids["conv_ana"], "z1")).modo == "plantilla"
    async with tenant_scope(tid):
        async with get_session() as session:
            await session.execute(update(AppSettings).where(AppSettings.tenant_id == tid).values(timezone="Asia/Tokyo"))
    assert (await _avisar(tid, ids["conv_dani"], "z2")).modo == "fuera_de_horario"
    assert len(salidas["plantillas"]) == 1


async def test_sin_consentimiento_manda_el_motivo_aunque_este_fuera_de_horario(monkeypatch) -> None:
    """Lo que no va a salir nunca (sin consentimiento) no se difiere: el horario se mira después de los frenos."""
    from datetime import UTC, datetime

    tid = await _negocio()
    ids = await _escenario(tid)
    await _falso_sender(monkeypatch)
    _reloj(monkeypatch, datetime(2026, 12, 20, 16, 0, tzinfo=UTC))
    assert (await _avisar(tid, ids["conv_beto"], "n")).modo == "sin_consentimiento_marketing"


async def test_el_aviso_de_utilidad_no_cambia_fuera_de_horario(monkeypatch) -> None:
    from datetime import UTC, datetime

    from core.gateway.event_notices import send_event_notice
    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    ids = await _escenario(tid)
    salidas = await _falso_sender(monkeypatch)
    _reloj(monkeypatch, datetime(2026, 12, 20, 16, 0, tzinfo=UTC))  # domingo
    async with tenant_scope(tid):
        r = await send_event_notice(ids["conv_beto"], EVENTO, {"cliente": {"nombre": "Beto"}}, notice_key=f"u:{uuid.uuid4().hex}")
    assert r.modo == "texto" and len(salidas["textos"]) == 1


async def test_el_aviso_diferido_vuelve_al_outbox_para_la_apertura_y_no_se_duplica() -> None:
    from datetime import UTC, datetime

    from sqlalchemy import select

    from core.composicion.avisos_de_pack import _diferir_a_la_apertura
    from core.db.models import DomainEvent
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    apertura = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
    payload = {"customer_id": str(uuid.uuid4()), "inmueble_id": str(uuid.uuid4())}
    async with tenant_scope(tid):
        for _ in range(2):  # at-least-once: el mismo evento entregado dos veces
            await _diferir_a_la_apertura(EVENTO, payload, "evento:abc", apertura.isoformat(), tid)
        async with get_session() as session:
            filas = (await session.execute(select(DomainEvent).where(DomainEvent.tenant_id == tid, DomainEvent.topic == EVENTO))).scalars().all()
    assert len(filas) == 1
    (evento,) = filas
    assert evento.status == "pendiente" and evento.next_attempt_at == apertura
    assert evento.payload["inmueble_id"] == payload["inmueble_id"] and evento.payload["tenant_id"] == str(tid)
