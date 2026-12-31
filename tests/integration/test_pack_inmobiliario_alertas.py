"""Pack inmobiliario, alertas de coincidencias y reenganche de leads (HU-INMO-22) contra el stack real.

Criterios de aceptación de la HU:
- Alerta: un perfil con alertas y consentimiento recibe, cuando se publica un inmueble que cumple sus filtros duros, UN aviso de
  marketing con el inmueble, sin superar `alertas_max_por_semana`.
- Sin consentimiento: no se emite ni se envía nada (con un control positivo con el MISMO montaje).
- Reenganche: una oportunidad sin actividad en 14 días recibe un mensaje con consentimiento, una vez por enfriamiento; la baja se respeta.
Más: horario legal, perfiles que ya no cumplen, aislamiento entre negocios y la ruta real hasta la plantilla (`avisar`).
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select, text

pytestmark = [
    pytest.mark.aislamiento,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

BOGOTA = ZoneInfo("America/Bogota")
# Lunes 14 de diciembre de 2026, 11:00 en Bogotá: dentro de la ventana legal de contacto.
AHORA = datetime(2026, 12, 14, 11, 0, tzinfo=BOGOTA).astimezone(UTC)
DOMINGO = datetime(2026, 12, 13, 11, 0, tzinfo=BOGOTA).astimezone(UTC)
ALERTA, REENGANCHE = "inmobiliario.alerta_coincidencia", "inmobiliario.reenganche_lead"


# ------------------------------------------------------------------------------------------------ montaje
@pytest.fixture(autouse=True)
def _pack_cargado() -> None:
    """Los negocios de estos tests se crean sin alta: la config del pack se lee del registro de plugins, que hay que poblar."""
    from core.plugin_manager import plugin_manager

    if "pack_inmobiliario" not in {m.id for m in plugin_manager.list_modules()}:
        plugin_manager.scan()


async def _negocio() -> uuid.UUID:
    from core.db.session import get_session

    tid, slug = uuid.uuid4(), f"ale-{uuid.uuid4().hex[:8]}"
    async with get_session() as session:
        await session.execute(
            text("insert into tenants (id, name, slug) values (:id, :name, :slug)"),
            {"id": tid, "name": f"Inmobiliaria {slug}", "slug": slug},
        )
        await session.commit()
    return tid


async def _cliente(tid: uuid.UUID, consentimiento: tuple[str, ...] | None = ("otorgado",), nombre: str = "Ana") -> uuid.UUID:
    """Un cliente de WhatsApp y su historial de consentimiento `promociones` en orden (la última fila manda)."""
    from core.db.models import Customer, CustomerConsent
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid), get_session() as s:
        c = Customer(tenant_id=tid, channel="whatsapp", external_id=f"whatsapp:{uuid.uuid4().hex}", name=nombre)
        s.add(c)
        await s.flush()
        for estado in consentimiento or ():
            # «datos»: aceptó el aviso de tratamiento de datos (otro propósito, con versión); NO es consentimiento de promociones.
            extra = {"proposito": "tratamiento_datos", "version_aviso": "v1"} if estado == "datos" else {}
            s.add(CustomerConsent(tenant_id=tid, customer_id=c.id, estado="otorgado" if estado == "datos" else estado, origen="ficha", **extra))
            await s.flush()
        return c.id


async def _perfil(tid: uuid.UUID, cliente: uuid.UUID, *, revisado: datetime | None = AHORA - timedelta(days=1), **kw: Any) -> uuid.UUID:
    from pack_inmobiliario.models import PerfilBusqueda

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    campos: dict[str, Any] = {
        "customer_id": cliente,
        "operacion": "arriendo",
        "tipos": ["apartamento"],
        "precio_max": Decimal("2000000"),
        "alertas_activas": True,
        "alertas_revisadas_at": revisado,
        **kw,
    }
    async with tenant_scope(tid), get_session() as s:
        p = PerfilBusqueda(tenant_id=tid, **campos)
        s.add(p)
        await s.flush()
        return p.id


async def _inmueble(tid: uuid.UUID, *, publicado: datetime = AHORA - timedelta(hours=1), **kw: Any) -> uuid.UUID:
    from pack_inmobiliario.models import Inmueble

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    campos: dict[str, Any] = {
        "codigo": f"A-{uuid.uuid4().hex[:8]}",
        "operacion": "arriendo",
        "tipo": "apartamento",
        "canon_mensual": Decimal("1500000"),
        "estado_comercial": "publicado",
        "ciudad": "Manizales",
        "titulo": "Apartamento luminoso",
        "direccion": "Calle 23 # 21-45 apto 502",
        "publicado_at": publicado,
        **kw,
    }
    async with tenant_scope(tid), get_session() as s:
        i = Inmueble(tenant_id=tid, **campos)
        s.add(i)
        await s.flush()
        return i.id


async def _oportunidad(tid: uuid.UUID, cliente: uuid.UUID, *, hace_dias: int = 15, **kw: Any) -> uuid.UUID:
    from pack_inmobiliario.models import Oportunidad

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    campos: dict[str, Any] = {
        "customer_id": cliente,
        "tipo": "compra",
        "etapa": "contactado",
        "ultima_actividad_at": AHORA - timedelta(days=hace_dias),
        **kw,
    }
    async with tenant_scope(tid), get_session() as s:
        o = Oportunidad(tenant_id=tid, **campos)
        s.add(o)
        await s.flush()
        return o.id


async def _alertas(tid: uuid.UUID, ahora: datetime = AHORA) -> int:
    from pack_inmobiliario import alertas

    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        return await alertas.enviar_alertas(ahora)


async def _reenganchar(tid: uuid.UUID, ahora: datetime = AHORA) -> int:
    from pack_inmobiliario import alertas

    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        return await alertas.reenganchar_leads(ahora)


async def _eventos(tid: uuid.UUID, topic: str) -> list[Any]:
    from core.db.models import DomainEvent
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid), get_session() as s:
        return list(
            (await s.execute(select(DomainEvent).where(DomainEvent.tenant_id == tid, DomainEvent.topic == topic))).scalars()
        )


async def _fila(tid: uuid.UUID, tabla: str, id_: uuid.UUID) -> Any:
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid), get_session() as s:
        return (await s.execute(text(f"select * from {tabla} where id = :id"), {"id": id_})).mappings().one()


PERFILES = "pack_inmobiliario_perfiles_busqueda"
OPORTUNIDADES = "pack_inmobiliario_oportunidades"


# ------------------------------------------------------------------------------------------------ alertas
async def test_un_inmueble_nuevo_que_cumple_los_filtros_genera_una_alerta_con_consentimiento() -> None:
    tid = await _negocio()
    cliente = await _cliente(tid)
    perfil = await _perfil(tid, cliente)
    inmueble = await _inmueble(tid)
    assert await _alertas(tid) == 1
    (evento,) = await _eventos(tid, ALERTA)
    p = evento.payload
    assert p["customer_id"] == str(cliente) and p["perfil_id"] == str(perfil) and p["inmueble_id"] == str(inmueble)
    assert p["inmueble"] == {"titulo": "Apartamento luminoso", "barrio": "una zona que te interesa", "precio": "$1.500.000 al mes"}
    assert "Calle 23" not in str(p) and "direccion" not in str(p)  # nunca la dirección exacta
    assert (await _fila(tid, PERFILES, perfil))["alertas_revisadas_at"] > AHORA - timedelta(days=1)  # la marca avanzó


async def test_la_misma_coincidencia_no_se_avisa_dos_veces() -> None:
    tid = await _negocio()
    cliente = await _cliente(tid)
    await _perfil(tid, cliente)
    await _inmueble(tid)
    assert await _alertas(tid) == 1
    assert await _alertas(tid, AHORA + timedelta(hours=1)) == 0
    assert len(await _eventos(tid, ALERTA)) == 1


async def test_sin_consentimiento_no_sale_nada_y_con_consentimiento_el_mismo_montaje_si() -> None:
    """Control positivo: cada caso tiene el MISMO perfil e inmueble; solo cambia el historial de consentimiento."""
    casos = {
        "con consentimiento": (("otorgado",), 1),
        "sin fila": ((), 0),
        "revocado": (("otorgado", "revocado"), 0),  # la baja manda sobre lo anterior
        "solo datos": (("datos",), 0),  # aceptó el tratamiento de datos: no es consentimiento de promociones
    }
    for nombre, (historial, esperadas) in casos.items():
        tid = await _negocio()
        cliente = await _cliente(tid, historial)
        perfil = await _perfil(tid, cliente)
        await _inmueble(tid)
        assert await _alertas(tid) == esperadas, nombre
        assert len(await _eventos(tid, ALERTA)) == esperadas, nombre
        if not esperadas:  # y la autorización no vale hacia atrás: la marca avanza igual
            assert (await _fila(tid, PERFILES, perfil))["alertas_revisadas_at"] > AHORA - timedelta(hours=1), nombre


async def test_una_alerta_por_cliente_y_corrida_aunque_haya_varias_coincidencias_y_perfiles() -> None:
    tid = await _negocio()
    cliente = await _cliente(tid)
    await _perfil(tid, cliente)
    await _perfil(tid, cliente, operacion="venta", tipos=["apartamento"], precio_max=None)
    for _ in range(3):
        await _inmueble(tid)
    assert await _alertas(tid) == 1
    assert len(await _eventos(tid, ALERTA)) == 1


async def test_solo_cuenta_lo_que_cumple_los_filtros_duros_y_se_publico_despues_de_la_marca() -> None:
    tid = await _negocio()
    cliente = await _cliente(tid)
    await _perfil(tid, cliente, habitaciones_min=3)
    await _inmueble(tid, habitaciones=2)  # no cumple habitaciones
    await _inmueble(tid, canon_mensual=Decimal("9000000"))  # fuera de presupuesto (aun con la tolerancia)
    await _inmueble(tid, tipo="local", habitaciones=3)  # otro tipo
    await _inmueble(tid, operacion="venta", precio_venta=Decimal("300000000"), canon_mensual=None, habitaciones=3)  # otra operación
    await _inmueble(tid, estado_comercial="borrador", habitaciones=3)  # no publicado
    await _inmueble(tid, publicado=AHORA - timedelta(days=3), habitaciones=3)  # anterior a la marca
    assert await _alertas(tid) == 0
    assert await _eventos(tid, ALERTA) == []
    bueno = await _inmueble(tid, habitaciones=3, publicado=AHORA + timedelta(minutes=30))
    assert await _alertas(tid, AHORA + timedelta(hours=1)) == 1
    assert (await _eventos(tid, ALERTA))[0].payload["inmueble_id"] == str(bueno)


async def test_un_perfil_con_alertas_apagadas_o_cerrado_no_recibe_nada() -> None:
    tid = await _negocio()
    apagado = await _cliente(tid)
    cerrado = await _cliente(tid)
    await _perfil(tid, apagado, alertas_activas=False)
    await _perfil(tid, cerrado, estado="cerrado")
    await _inmueble(tid)
    assert await _alertas(tid) == 0 and await _eventos(tid, ALERTA) == []


async def test_fuera_del_horario_legal_no_emite_y_la_marca_no_se_mueve() -> None:
    tid = await _negocio()
    cliente = await _cliente(tid)
    perfil = await _perfil(tid, cliente)
    await _inmueble(tid)
    marca = (await _fila(tid, PERFILES, perfil))["alertas_revisadas_at"]
    assert await _alertas(tid, DOMINGO) == 0
    assert await _eventos(tid, ALERTA) == []
    assert (await _fila(tid, PERFILES, perfil))["alertas_revisadas_at"] == marca
    assert await _alertas(tid, AHORA) == 1  # el lunes dentro del horario sí sale


async def test_el_horario_se_evalua_en_la_zona_horaria_del_negocio() -> None:
    from core.db.models import AppSettings
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    async with tenant_scope(tid), get_session() as s:
        s.add(AppSettings(tenant_id=tid, timezone="Europe/Madrid"))
    await _perfil(tid, await _cliente(tid))
    await _inmueble(tid)
    # 11:00 en Bogotá = 17:00 en Madrid (dentro): sale. 17:00 en Bogotá = 23:00 en Madrid (fuera): no sale.
    assert await _alertas(tid, datetime(2026, 12, 14, 17, 0, tzinfo=BOGOTA).astimezone(UTC)) == 0
    assert await _alertas(tid, AHORA) == 1


async def test_al_tope_semanal_no_sale_y_la_marca_se_queda_hasta_que_haya_cupo(monkeypatch: pytest.MonkeyPatch) -> None:
    import core.marketing as marketing

    tid = await _negocio()
    cliente = await _cliente(tid)
    perfil = await _perfil(tid, cliente)
    inmueble = await _inmueble(tid)
    marca = (await _fila(tid, PERFILES, perfil))["alertas_revisadas_at"]

    async def recibidas(*_: Any, **__: Any) -> int:
        return 2  # el tope por defecto de `alertas_max_por_semana`

    monkeypatch.setattr(marketing, "plantillas_de_marketing_recibidas", recibidas)
    assert await _alertas(tid) == 0 and await _eventos(tid, ALERTA) == []
    assert (await _fila(tid, PERFILES, perfil))["alertas_revisadas_at"] == marca
    monkeypatch.undo()
    assert await _alertas(tid, AHORA + timedelta(hours=2)) == 1  # con cupo, sale la coincidencia que esperaba
    assert (await _eventos(tid, ALERTA))[0].payload["inmueble_id"] == str(inmueble)


async def test_el_tope_lo_cuenta_el_core_con_las_plantillas_de_marketing_ya_enviadas() -> None:
    """Sin simular nada: dos plantillas MARKETING recibidas en la semana llenan el cupo de 2 y no sale la alerta."""
    from core.db.models import Conversation, Message, MessageTemplate, MetaConnection, WabaAccount
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    cliente = await _cliente(tid)
    await _perfil(tid, cliente)
    await _inmueble(tid)
    async with tenant_scope(tid), get_session() as s:
        cuenta = MetaConnection(
            tenant_id=tid, channel="whatsapp", environment="sandbox", origin="byok", meta_app_id=uuid.uuid4().hex, status="connected"
        )
        s.add(cuenta)
        await s.flush()
        waba = WabaAccount(tenant_id=tid, connection_id=cuenta.id, waba_id=uuid.uuid4().hex, subscribed=True)
        s.add(waba)
        await s.flush()
        s.add(
            MessageTemplate(
                tenant_id=tid, waba_account_id=waba.id, name="promo", language="es", status="APPROVED", category="MARKETING",
                components=[{"type": "BODY", "text": "Hola"}],
            )
        )
        conv = Conversation(tenant_id=tid, customer_id=cliente, channel="whatsapp")
        s.add(conv)
        await s.flush()
        for _ in range(2):
            s.add(
                Message(
                    tenant_id=tid, conversation_id=conv.id, direction="outbound", sender_type="agent", content="promo",
                    status="sent", template_name="promo", template_language="es",
                )
            )
    assert await _alertas(tid) == 0  # la ventana de 7 días del core es la de ahora; el horario es el de AHORA
    assert await _eventos(tid, ALERTA) == []


async def test_un_perfil_cuyo_vocabulario_ya_no_existe_no_tumba_a_los_demas() -> None:
    tid = await _negocio()
    roto = await _cliente(tid)
    sano = await _cliente(tid, nombre="Beto")
    await _perfil(tid, roto, tipos=["tipo_que_el_negocio_ya_no_maneja"])
    await _perfil(tid, sano)
    await _inmueble(tid)
    assert await _alertas(tid) == 1
    assert [e.payload["customer_id"] for e in await _eventos(tid, ALERTA)] == [str(sano)]


async def test_las_alertas_de_un_negocio_no_cruzan_ni_alcanzan_a_otro() -> None:
    a, b = await _negocio(), await _negocio()
    cliente_a, cliente_b = await _cliente(a), await _cliente(b)
    await _perfil(a, cliente_a)
    perfil_b = await _perfil(b, cliente_b)
    await _inmueble(a)  # solo A publicó
    assert await _alertas(a) == 1
    assert await _alertas(b) == 0
    assert await _eventos(b, ALERTA) == []
    assert (await _eventos(a, ALERTA))[0].payload["customer_id"] == str(cliente_a)
    assert (await _fila(b, PERFILES, perfil_b))["alertas_revisadas_at"] > AHORA - timedelta(days=1)  # B corrió, sin tocar A


async def test_los_perfiles_inactivos_se_cierran_y_dejan_de_alertar() -> None:
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    perfil = await _perfil(tid, await _cliente(tid))
    await _inmueble(tid)
    async with tenant_scope(tid), get_session() as s:
        await s.execute(
            text("update pack_inmobiliario_perfiles_busqueda set ultima_busqueda_at = now() - interval '13 months' where id = :id"),
            {"id": perfil},
        )
    assert await _alertas(tid) == 0
    fila = await _fila(tid, PERFILES, perfil)
    assert fila["estado"] == "cerrado" and fila["alertas_activas"] is False


# ------------------------------------------------------------------------------------------------ la tool del cliente
async def _activar(tid: uuid.UUID, cliente: uuid.UUID, activar: bool) -> dict[str, Any]:
    from pack_inmobiliario import skills

    from core.mcp.types import ToolContext
    from core.shared.tenant import tenant_scope

    ctx = ToolContext(conversation_id=uuid.uuid4(), customer_id=cliente, idempotency_key=uuid.uuid4().hex, channel="whatsapp")
    async with tenant_scope(tid):
        return await skills.activar_alertas({"activar": activar}, ctx)


async def test_activar_las_alertas_exige_una_busqueda_guardada_y_solo_toca_al_cliente() -> None:
    tid = await _negocio()
    ana, beto = await _cliente(tid), await _cliente(tid, None, "Beto")
    assert (await _activar(tid, ana, True))["estado"] == "sin_perfil"
    p_ana = await _perfil(tid, ana, alertas_activas=False, revisado=None)
    p_beto = await _perfil(tid, beto, alertas_activas=False, revisado=None)
    r = await _activar(tid, ana, True)
    assert r["estado"] == "activadas" and r["autorizado"] is True
    fila = await _fila(tid, PERFILES, p_ana)
    assert fila["alertas_activas"] is True and fila["alertas_revisadas_at"] is not None  # solo recibe lo que se publique desde ahora
    assert (await _fila(tid, PERFILES, p_beto))["alertas_activas"] is False  # el otro cliente, intacto
    marca = fila["alertas_revisadas_at"]
    await _activar(tid, ana, True)
    assert (await _fila(tid, PERFILES, p_ana))["alertas_revisadas_at"] == marca  # activar de nuevo no mueve la marca
    r = await _activar(tid, ana, False)
    assert r["estado"] == "desactivadas"
    fila = await _fila(tid, PERFILES, p_ana)
    assert fila["alertas_activas"] is False and fila["alertas_revisadas_at"] is None


async def test_activar_sin_autorizacion_lo_dice_y_no_promete_envios() -> None:
    tid = await _negocio()
    cliente = await _cliente(tid, None)
    await _perfil(tid, cliente, alertas_activas=False, revisado=None)
    r = await _activar(tid, cliente, True)
    assert r["estado"] == "activadas_sin_autorizacion" and r["autorizado"] is False
    assert "autorización" in r["confirmacion"]


# ------------------------------------------------------------------------------------------------ reenganche
async def test_una_oportunidad_sin_actividad_en_14_dias_recibe_un_mensaje_con_consentimiento() -> None:
    tid = await _negocio()
    cliente = await _cliente(tid)
    oportunidad = await _oportunidad(tid, cliente, hace_dias=15)
    assert await _reenganchar(tid) == 1
    (evento,) = await _eventos(tid, REENGANCHE)
    assert evento.payload["customer_id"] == str(cliente) and evento.payload["oportunidad_id"] == str(oportunidad)
    assert (await _fila(tid, OPORTUNIDADES, oportunidad))["reenganche_at"] is not None
    assert await _reenganchar(tid, AHORA + timedelta(days=1)) == 0  # una sola vez por enfriamiento
    assert len(await _eventos(tid, REENGANCHE)) == 1


async def test_el_reenganche_respeta_los_14_dias_y_las_oportunidades_cerradas() -> None:
    tid = await _negocio()
    cliente = await _cliente(tid)
    await _oportunidad(tid, cliente, hace_dias=13)
    await _oportunidad(tid, cliente, hace_dias=30, etapa="cerrado_perdido", cerrada_at=AHORA - timedelta(days=30))
    await _oportunidad(tid, cliente, hace_dias=30, deleted_at=AHORA - timedelta(days=1))
    assert await _reenganchar(tid) == 0 and await _eventos(tid, REENGANCHE) == []


async def test_los_dias_de_reenganche_los_configura_el_negocio() -> None:
    from core.plugin_manager import plugin_manager
    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    cliente = await _cliente(tid)
    await _oportunidad(tid, cliente, hace_dias=10)
    # La FK de plugin_configs pide la fila en `plugins`: no depender de que otro test la haya creado.
    await plugin_manager.sync_registry()
    async with tenant_scope(tid):
        await plugin_manager.save_config("pack_inmobiliario", {"dias_reenganche": 7})
    assert await _reenganchar(tid) == 1


async def test_el_reenganche_sin_consentimiento_o_con_baja_no_sale_y_con_consentimiento_el_mismo_montaje_si() -> None:
    casos = {
        "con consentimiento": (("otorgado",), 1),
        "sin fila": ((), 0),
        "baja": (("otorgado", "revocado"), 0),
    }
    for nombre, (historial, esperadas) in casos.items():
        tid = await _negocio()
        cliente = await _cliente(tid, historial)
        oportunidad = await _oportunidad(tid, cliente)
        assert await _reenganchar(tid) == esperadas, nombre
        assert len(await _eventos(tid, REENGANCHE)) == esperadas, nombre
        if not esperadas:  # sin marcar: si después da su consentimiento, el lead sigue siendo candidato
            assert (await _fila(tid, OPORTUNIDADES, oportunidad))["reenganche_at"] is None, nombre


async def test_quien_acaba_de_escribir_no_es_un_lead_frio() -> None:
    from core.db.models import Conversation, Message
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    cliente = await _cliente(tid)
    await _oportunidad(tid, cliente)
    async with tenant_scope(tid), get_session() as s:
        conv = Conversation(tenant_id=tid, customer_id=cliente, channel="whatsapp")
        s.add(conv)
        await s.flush()
        s.add(
            Message(
                tenant_id=tid, conversation_id=conv.id, direction="inbound", sender_type="customer", content="hola",
                status="delivered", created_at=AHORA - timedelta(days=3),
            )
        )
    assert await _reenganchar(tid) == 0 and await _eventos(tid, REENGANCHE) == []


async def test_un_nuevo_enfriamiento_se_reengancha_otra_vez_con_su_propia_clave() -> None:
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    cliente = await _cliente(tid)
    oportunidad = await _oportunidad(tid, cliente)
    assert await _reenganchar(tid) == 1
    nueva_actividad = AHORA + timedelta(days=2)  # el lead se mueve y luego se enfría de nuevo
    async with tenant_scope(tid), get_session() as s:
        await s.execute(
            text("update pack_inmobiliario_oportunidades set ultima_actividad_at = :t where id = :id"),
            {"t": nueva_actividad, "id": oportunidad},
        )
    assert await _reenganchar(tid, nueva_actividad + timedelta(days=15)) == 1
    claves = {e.payload["ciclo"] for e in await _eventos(tid, REENGANCHE)}
    assert len(claves) == 2


async def test_fuera_del_horario_legal_el_reenganche_no_sale() -> None:
    tid = await _negocio()
    await _oportunidad(tid, await _cliente(tid))
    assert await _reenganchar(tid, DOMINGO) == 0 and await _eventos(tid, REENGANCHE) == []
    assert await _reenganchar(tid, AHORA) == 1


async def test_el_reenganche_de_un_negocio_no_alcanza_a_otro() -> None:
    a, b = await _negocio(), await _negocio()
    await _oportunidad(a, await _cliente(a))
    oportunidad_b = await _oportunidad(b, await _cliente(b), hace_dias=1)
    assert await _reenganchar(a) == 1 and await _reenganchar(b) == 0
    assert await _eventos(b, REENGANCHE) == []
    assert (await _fila(b, OPORTUNIDADES, oportunidad_b))["reenganche_at"] is None


# ------------------------------------------------------------------------------------------------ ruta real hasta la plantilla
async def test_de_punta_a_punta_el_cron_emite_y_el_core_manda_la_plantilla_de_marketing_solo_con_consentimiento(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cron real (`enviar_alertas_todos`) → evento del outbox → `avisar` del core → plantilla MARKETING aprobada."""
    from _habilidades import onboard_tenant
    from pack_inmobiliario import alertas
    from pack_inmobiliario.config import InmobiliarioConfig
    from pack_inmobiliario.module import AVISOS
    from test_aviso_marketing_db import _escenario, _falso_sender

    from core.composicion.avisos_de_pack import avisar
    from core.db.models import AppSettings
    from core.db.session import get_session
    from core.events.aviso_registry import aviso_registry
    from core.shared.tenant import tenant_scope

    monkeypatch.setattr("core.marketing.lista_permitida", lambda: None)
    aviso_registry.registrar("pack_inmobiliario", AVISOS, InmobiliarioConfig)
    slug = f"ale-{uuid.uuid4().hex[:8]}"
    tid, _ = await onboard_tenant(
        name=f"Alertas {slug}", slug=slug, admin_email="admin@local", packs=["pack_inmobiliario"], sembrar_ejemplos=False, plan="premium"
    )
    ids = await _escenario(tid, plantilla="nuevo_inmueble_para_ti")  # ana y dani con consentimiento; beto sin él; caro de baja
    async with tenant_scope(tid), get_session() as s:
        ajustes = (await s.execute(select(AppSettings).where(AppSettings.tenant_id == tid))).scalar_one()
        ajustes.message_templates_map = {
            **(ajustes.message_templates_map or {}),
            ALERTA: {
                "template": "nuevo_inmueble_para_ti",
                "language": "es",
                "variables": ["cliente.nombre"],
                "fallback_text": "texto libre",
            },
        }
    for nombre in ("ana", "beto", "caro"):
        await _perfil(tid, ids[nombre])
    await _inmueble(tid)
    salidas = await _falso_sender(monkeypatch)

    assert await alertas.enviar_alertas_todos(AHORA) >= 1
    eventos = [e for e in await _eventos(tid, ALERTA)]
    assert {e.payload["customer_id"] for e in eventos} == {str(ids["ana"])}  # beto y caro no llegan ni al outbox
    for evento in eventos:
        async with tenant_scope(tid):
            await avisar(evento.topic, {k: v for k, v in evento.payload.items() if k not in ("tenant_id", "occurred_at")})
    assert len(salidas["plantillas"]) == 1 and salidas["textos"] == []  # plantilla MARKETING, nunca texto libre
    async with tenant_scope(tid):
        await avisar(eventos[0].topic, {k: v for k, v in eventos[0].payload.items() if k not in ("tenant_id", "occurred_at")})
    assert len(salidas["plantillas"]) == 1  # reintentar el mismo aviso no duplica
