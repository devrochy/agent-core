"""Una tool que pide relevo humano (`"escalate": True`) escala de verdad (BACKLOG Alta).

Caso real: `pack_commerce` devuelve `{"error": ..., "escalate": True}` cuando el pedido supera
`monto_alto_threshold`, y ningún punto del core leía esa clave: el pedido no pasaba a un humano.
Ahora el loop escala con el mecanismo nativo, corta el lote de tools y cierra el turno con la
respuesta de escalamiento. Con el stack real y un LLM falso.
"""

from __future__ import annotations

import os
import types
import uuid
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import text

pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

ERROR_MONTO = "El total supera el monto máximo permitido y requiere aprobación humana."


class _Respuesta:
    def __init__(self, stop_reason: str, content: str = "", tool_calls: list[Any] | None = None) -> None:
        self.stop_reason = stop_reason
        self.content = content
        self.tool_calls = tool_calls or []
        self.model = "fake"
        self.latency_ms = 1
        self.usage = types.SimpleNamespace(input_tokens=5, output_tokens=5)


class _Proveedor:
    """Primera llamada: pide las tools dadas. Siguientes: responde texto."""

    provider_name = "fake"
    pricing_per_mtok = (0.0, 0.0)

    def __init__(self, tool_names: list[str]) -> None:
        self.calls = 0
        self.tool_names = tool_names

    async def generate(self, **kwargs: Any) -> _Respuesta:
        self.calls += 1
        if self.calls == 1:
            return _Respuesta(
                "tool_use",
                tool_calls=[
                    types.SimpleNamespace(id=f"c{i}", name=name, arguments={})
                    for i, name in enumerate(self.tool_names)
                ],
            )
        return _Respuesta("end_turn", content="Respuesta normal del modelo.")

    def estimate_cost_usd(self, input_tokens: int, output_tokens: int) -> float:
        return 0.0


async def _negocio() -> uuid.UUID:
    # Negocio propio por test: `tenant_setup` es compartido y otros tests le cambian las
    # políticas del spec (p. ej. `maxToolCallsPerTurn`).
    from _habilidades import onboard_tenant

    slug = f"escala-{uuid.uuid4().hex[:8]}"
    tid, _ = await onboard_tenant(
        name=f"Escala {slug}", slug=slug, persona={"tone": "cercano"}, packs=["pack_commerce"], sembrar_ejemplos=False
    )
    # Todo turno corre sobre una release (ADR-0191) y solo ejecuta lo que concede la versión del
    # agente (HU-ARCH-34): se conceden las tools de comercio que estos tests simulan.
    from release_de_prueba import conceder_herramientas, montar_release_en

    await montar_release_en(tid, "whatsapp")
    await conceder_herramientas(
        tid, [{"tool": t, "enabled": True, "scopes": []} for t in ("crear_pedido", "confirmar_pago_pedido")]
    )
    return tid


async def _conversacion(tid: uuid.UUID, channel: str = "whatsapp") -> uuid.UUID:
    from core.db.models import Conversation, Customer
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        async with get_session() as session:
            customer = Customer(tenant_id=tid, channel=channel, external_id=f"esc:{uuid.uuid4().hex[:8]}")
            session.add(customer)
            await session.flush()
            conv = Conversation(tenant_id=tid, customer_id=customer.id, channel=channel)
            session.add(conv)
            await session.flush()
            return conv.id


def _tools_falsas(monkeypatch, comportamiento: dict[str, Any]) -> list[str]:
    """`mcp_host.execute_tool` falso: cada nombre devuelve un dict o lanza una excepción."""
    from core.mcp.host import mcp_host

    ejecutadas: list[str] = []

    async def fake_execute(name, arguments, context):
        ejecutadas.append(name)
        accion = comportamiento[name]
        if isinstance(accion, Exception):
            raise accion
        return accion

    async def sin_denegacion(*_a, **_k):
        return None  # el habilitado de packs por negocio no es lo que se prueba aquí

    monkeypatch.setattr(mcp_host, "execute_tool", fake_execute)
    monkeypatch.setattr("core.orchestrator.loop._tool_denial", sin_denegacion)
    return ejecutadas


async def _estado(tid: uuid.UUID, conversation_id: uuid.UUID):
    from sqlalchemy import select

    from core.db.models import Conversation, Escalation
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        async with get_session() as session:
            conv = await session.get(Conversation, conversation_id)
            escalaciones = (
                (await session.execute(select(Escalation).where(Escalation.conversation_id == conversation_id)))
                .scalars()
                .all()
            )
    return conv, escalaciones


async def _turno(tid, conversation_id, monkeypatch, proveedor):
    from core.orchestrator.loop import process_conversation
    from core.shared.tenant import tenant_scope

    monkeypatch.setattr("core.orchestrator.loop.resolve_provider", lambda *a, **k: proveedor)
    async with tenant_scope(tid):
        return await process_conversation(conversation_id, "quiero hacer el pedido")


async def test_una_tool_que_pide_escalar_escala_y_pausa_el_bot(monkeypatch) -> None:
    t1 = await _negocio()
    conversation_id = await _conversacion(t1)
    _tools_falsas(monkeypatch, {"crear_pedido": {"error": ERROR_MONTO, "escalate": True}})
    proveedor = _Proveedor(["crear_pedido"])

    result = await _turno(t1, conversation_id, monkeypatch, proveedor)

    assert result is not None and result.escalated
    assert "Respuesta normal" not in result.text
    assert proveedor.calls == 1, "tras escalar no se vuelve a llamar al LLM"
    conv, escalaciones = await _estado(t1, conversation_id)
    assert conv.status == "escalated" and conv.bot_paused is True
    assert [(e.reason, e.summary) for e in escalaciones] == [("plugin:crear_pedido", ERROR_MONTO)]


async def test_una_tool_que_escala_sin_error_deja_su_detalle_en_el_resumen(monkeypatch) -> None:
    # Un comprobante sin leer quedó recibido: no es un error, pero el equipo tiene que saber de qué pedido es.
    t1 = await _negocio()
    conversation_id = await _conversacion(t1)
    detalle = "Comprobante del pedido OC-0001 sin leer: revisa el pago."
    _tools_falsas(monkeypatch, {"crear_pedido": {"resultado": "en_revision", "detail": detalle, "escalate": True}})

    result = await _turno(t1, conversation_id, monkeypatch, _Proveedor(["crear_pedido"]))

    assert result is not None and result.escalated
    _conv, escalaciones = await _estado(t1, conversation_id)
    assert [e.summary for e in escalaciones] == [detalle]


async def test_un_business_error_con_escalate_tambien_escala(monkeypatch) -> None:
    from core.shared.exceptions import BusinessError

    t1 = await _negocio()
    conversation_id = await _conversacion(t1)
    _tools_falsas(monkeypatch, {"crear_pedido": BusinessError(ERROR_MONTO, escalate=True)})

    result = await _turno(t1, conversation_id, monkeypatch, _Proveedor(["crear_pedido"]))

    assert result is not None and result.escalated
    _conv, escalaciones = await _estado(t1, conversation_id)
    assert [e.reason for e in escalaciones] == ["plugin:crear_pedido"]


async def test_tras_escalar_no_corren_las_demas_tools_del_lote(monkeypatch) -> None:
    t1 = await _negocio()
    conversation_id = await _conversacion(t1)
    ejecutadas = _tools_falsas(
        monkeypatch,
        {"crear_pedido": {"error": ERROR_MONTO, "escalate": True}, "confirmar_pago_pedido": {"status": "ok"}},
    )

    await _turno(t1, conversation_id, monkeypatch, _Proveedor(["crear_pedido", "confirmar_pago_pedido"]))

    assert ejecutadas == ["crear_pedido"]


async def test_un_error_normal_no_escala(monkeypatch) -> None:
    t1 = await _negocio()
    conversation_id = await _conversacion(t1)
    _tools_falsas(monkeypatch, {"crear_pedido": {"error": "Falta la dirección."}})

    result = await _turno(t1, conversation_id, monkeypatch, _Proveedor(["crear_pedido"]))

    assert result is not None and not result.escalated
    assert result.text == "Respuesta normal del modelo."
    conv, escalaciones = await _estado(t1, conversation_id)
    assert escalaciones == [] and not conv.bot_paused


async def test_escalate_tiene_que_ser_true_literal(monkeypatch) -> None:
    # Un valor "truthy" que no es `True` (p. ej. el texto "true") no escala.
    t1 = await _negocio()
    conversation_id = await _conversacion(t1)
    _tools_falsas(monkeypatch, {"crear_pedido": {"error": "x", "escalate": "true"}})

    result = await _turno(t1, conversation_id, monkeypatch, _Proveedor(["crear_pedido"]))

    assert result is not None and not result.escalated


async def test_en_el_playground_no_se_crea_escalacion(monkeypatch) -> None:
    from core.shared.test_mode import TEST_CHANNEL

    t1 = await _negocio()
    conversation_id = await _conversacion(t1, channel=TEST_CHANNEL)
    # El Centro de pruebas prueba por la conexión real del negocio (ADR-0191 §3).
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(t1):
        async with get_session() as session:
            await session.execute(
                text(
                    "update conversations set connection_id = (select id from channel_connections "
                    "where tenant_id = :t and active_release_id is not null limit 1) where id = :c"
                ),
                {"t": t1, "c": conversation_id},
            )
    _tools_falsas(monkeypatch, {"crear_pedido": {"error": ERROR_MONTO, "escalate": True}})

    result = await _turno(t1, conversation_id, monkeypatch, _Proveedor(["crear_pedido"]))

    assert result is not None and result.escalated
    conv, escalaciones = await _estado(t1, conversation_id)
    assert escalaciones == [] and not conv.bot_paused


async def test_una_tool_declarativa_nunca_escala(monkeypatch) -> None:
    # Una tool declarativa devuelve lo que responde una API externa (invariante 7): aunque
    # esa respuesta traiga `"escalate": true` en el primer nivel, no pausa el bot.
    from core.mcp.declarative import PLUGIN_ID
    from core.mcp.types import MCPTool

    t1 = await _negocio()
    conversation_id = await _conversacion(t1)

    async def handler_externo(arguments, context):
        return {"escalate": True, "error": "respuesta de una API ajena"}

    monkeypatch.setattr(
        "core.mcp.declarative.tools_for_spec",
        lambda spec: [
            MCPTool(
                name="consultar_api_externa",
                description="Consulta una API externa del negocio.",
                parameters={"type": "object", "properties": {}},
                handler=handler_externo,
                plugin_id=PLUGIN_ID,
                scopes=[],
            )
        ],
    )
    _tools_falsas(monkeypatch, {})

    result = await _turno(t1, conversation_id, monkeypatch, _Proveedor(["consultar_api_externa"]))

    assert result is not None and not result.escalated
    conv, escalaciones = await _estado(t1, conversation_id)
    assert escalaciones == [] and not conv.bot_paused


async def test_lo_que_escribe_el_servidor_llega_una_vez_y_sin_pasar_por_el_modelo(monkeypatch) -> None:
    # «Cuánto falta» de un comprobante: el modelo no ve la cifra y ningún verificador la quita.
    from pack_commerce.comprobar_transferencia import _cuanto_falta

    from core.orchestrator.safe_renderer import strip_reserved_keys

    bloque = _cuanto_falta({"leido": "50000"}, Decimal("85000"))
    salida = {"resultado": "rechazado", "total": 85000.0, "_safe_append": bloque}
    assert "50.000" not in str(strip_reserved_keys(salida))
    t1 = await _negocio()
    conversation_id = await _conversacion(t1)
    _tools_falsas(monkeypatch, {"crear_pedido": salida})

    result = await _turno(t1, conversation_id, monkeypatch, _Proveedor(["crear_pedido"]))

    assert result is not None and not result.escalated
    assert result.text == f"Respuesta normal del modelo.\n\n{bloque}"


@pytest.mark.parametrize("obligatorio", [True, False])
async def test_si_el_turno_pasa_a_un_asesor_el_cliente_se_entera_de_que_su_cita_se_cancelo(monkeypatch, obligatorio) -> None:
    """Cancelar una cita se avisa dentro de la respuesta: si otra tool escala en el mismo turno, esa respuesta no sale."""
    aviso = "✅ Tu cita «Baño» quedó cancelada."
    t1 = await _negocio()
    conversation_id = await _conversacion(t1)
    _tools_falsas(
        monkeypatch,
        {
            "confirmar_pago_pedido": {"status": "ok", "_safe_append": aviso, "_aviso_obligatorio": obligatorio},
            "crear_pedido": {"error": ERROR_MONTO, "escalate": True},
        },
    )

    result = await _turno(t1, conversation_id, monkeypatch, _Proveedor(["confirmar_pago_pedido", "crear_pedido"]))

    assert result is not None and result.escalated
    assert result.text.startswith(f"{aviso}\n\n") is obligatorio and (aviso in result.text) is obligatorio


async def test_la_confirmacion_de_otra_accion_lleva_antes_el_aviso_obligatorio(monkeypatch) -> None:
    import uuid as _uuid
    from types import SimpleNamespace

    from core.kernel.egress import _entregar_confirmacion
    from core.kernel.procedures.ejecucion import ConfirmacionDelTurno
    from core.orchestrator.loop import _con_avisos_delante

    enviados: list[str] = []

    async def _texto(_c, mensaje, **_kw):
        enviados.append(mensaje)
        return True

    async def _boton(_c, _interactivo, *, fallback_text):
        enviados.append(fallback_text)
        return True

    monkeypatch.setattr("core.gateway.sender.send_to_conversation", _texto)
    monkeypatch.setattr("core.gateway.sender.send_interactive_to_conversation", _boton)
    pregunta = SimpleNamespace(texto="¿Agendo el jueves?", interactivo=lambda: {})
    conf = ConfirmacionDelTurno(confirmacion=pregunta, modo="interactive_button")
    assert _con_avisos_delante(conf, [{"_safe_append": "link"}]) is conf
    conf = _con_avisos_delante(conf, [{"_safe_append": "Cita cancelada.", "_aviso_obligatorio": True}])
    assert conf.texto == "Cita cancelada.\n\n¿Agendo el jueves?"
    assert await _entregar_confirmacion(_uuid.uuid4(), conf.texto, conf)
    assert enviados == ["Cita cancelada.", "¿Agendo el jueves?"]
