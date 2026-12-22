"""Un identificador inválido en un dato no puede dejar la tarea en bucle, contra el stack real.

Caso (golden de HU-PERS-07, 2026-12-21): en «cancelar un recordatorio» el modelo puso el título en
vez del uuid; el resumen del pack no se podía armar, salía el texto fijo y se repetía turno tras turno
porque el modelo nunca sabía que el valor no servía. Modelo guionado (sin LLM real).
"""

from __future__ import annotations

import os
import types
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest

pytestmark = [
    pytest.mark.aislamiento,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

PACK = "pack_prueba_bucle"
PROC_ID = f"{PACK}.cancelar"
BUENO = "3f2b6c1e-0000-4000-8000-000000000001"
MALO = "Pago de la luz — 4 de enero, 8:00"
LLAMADAS: list[tuple[str, dict[str, Any]]] = []

PROCEDIMIENTO = {
    "id": PROC_ID,
    "version": "1.0.0",
    "title": "Cancelar un recordatorio de prueba",
    "slots": {
        "item_id": {"type": "string", "required": True},
        "cancelado": {"type": "boolean", "setBy": "action:cancelar_b"},
    },
    "stages": [
        {"id": "elegir", "actions": ["listar_b"], "exitWhen": {"slots": ["item_id"]}},
        {"id": "cancelar", "actions": ["listar_b", "cancelar_b"], "confirmation": "interactive_button",
         "exitWhen": {"action": "cancelar_b", "ok": True, "slots": ["cancelado"]}},
    ],
}


@asynccontextmanager
async def _scope(tid: uuid.UUID | None) -> AsyncIterator[Any]:
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        async with get_session() as session:
            yield session


def _herramienta(nombre: str, propiedades: dict[str, Any], resultado: dict[str, Any]) -> Any:
    from core.mcp.types import MCPTool

    async def handler(args: dict[str, Any], ctx: Any) -> dict[str, Any]:
        LLAMADAS.append((nombre, dict(args)))
        return dict(resultado)

    return MCPTool(
        name=nombre, description=f"prueba {nombre}",
        parameters={"type": "object", "properties": propiedades}, handler=handler,
    )


async def _resumen(args: dict[str, Any], ctx: Any) -> Any:
    from core.mcp.types import DatoDeResumen

    return [DatoDeResumen("titulo", "Pago de la luz")] if args.get("item_id") == BUENO else None


@pytest.fixture(scope="module")
def pack_de_prueba() -> Any:
    from agentcore_contracts import Procedure

    from core.mcp.host import mcp_host
    from core.mcp.types import BaseSkill

    class _Skill(BaseSkill):
        name = "prueba_bucle"

        def get_tools(self) -> list[Any]:
            return [
                _herramienta("listar_b", {}, {"items": [{"item_id": BUENO, "titulo": "Pago de la luz"}]}),
                _herramienta("cancelar_b", {"item_id": {"type": "string"}}, {"cancelado": True}),
            ]

    mcp_host.begin_activation(PACK)
    mcp_host.register_skill(_Skill())
    mcp_host.register_resumen("cancelar_b", _resumen)
    mcp_host.register_procedures([Procedure.model_validate(PROCEDIMIENTO)])
    mcp_host.end_activation()
    yield
    mcp_host.remove_plugin(PACK)


@pytest.fixture(autouse=True)
def _habilitar(pack_de_prueba: Any, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from core.kernel.procedures import registro

    monkeypatch.setattr(registro, "_valido", lambda proc: True)
    monkeypatch.setattr("core.orchestrator.loop.enabled_packs", lambda spec: {"core", PACK})

    async def permitidos(tenant_id: uuid.UUID) -> set[str]:
        return {"core", PACK}

    monkeypatch.setattr(registro, "packs_permitidos", permitidos)

    from _turno_sin_release import instalar

    instalar(monkeypatch)
    LLAMADAS.clear()


@pytest.fixture(scope="module")
async def negocio() -> AsyncIterator[uuid.UUID]:
    from _habilidades import onboard_tenant

    from core.tenants import deactivate_tenant, purge_tenant

    slug = f"bucle-{uuid.uuid4().hex[:8]}"
    tid, _ = await onboard_tenant(name=f"Bucle {slug}", slug=slug, packs=[], sembrar_ejemplos=False)
    yield tid
    await deactivate_tenant(str(tid))
    await purge_tenant(str(tid), f"ELIMINAR {slug}")


async def _conversacion(tid: uuid.UUID) -> Any:
    from core.db.models import Conversation, Customer

    async with _scope(tid) as s:
        cliente = Customer(tenant_id=tid, channel="whatsapp", external_id=f"whatsapp:+57300{uuid.uuid4().int % 10**7:07d}")
        s.add(cliente)
        await s.flush()
        conv = Conversation(tenant_id=tid, customer_id=cliente.id, channel="whatsapp")
        s.add(conv)
        await s.flush()
        return types.SimpleNamespace(id=conv.id, tenant_id=tid, customer_id=cliente.id, channel="whatsapp")


async def _tarea(conv: Any) -> uuid.UUID:
    from core.kernel import state

    async with _scope(conv.tenant_id) as s:
        fila = await state.iniciar(
            s, tenant_id=conv.tenant_id, conversation_id=conv.id, procedure_id=PROC_ID, procedure_version="1.0.0",
            stage="elegir", actor="kernel",
        )
        return fila.id


async def _eventos(conv: Any, task: uuid.UUID) -> list[Any]:
    from core.kernel import state

    async with _scope(conv.tenant_id) as s:
        return list(await state.eventos_de_tarea(s, tenant_id=conv.tenant_id, conversation_id=conv.id, task_id=task))


class _Guion:
    """Modelo guionado: devuelve los pasos del turno en orden y guarda los resultados que leyó."""

    pricing_per_mtok = (0.0, 0.0)
    model, provider_name = "deepseek-flash", "deepseek"

    def __init__(self) -> None:
        self.pasos: list[Any] = []
        self.leido = ""

    def estimate_cost_usd(self, input_tokens: int, output_tokens: int) -> float:
        return 0.0

    async def generate(self, **kwargs: Any) -> Any:
        from core.llm.types import LLMResponse, LLMToolCall, LLMUsageInfo

        self.leido += repr(kwargs)
        paso = self.pasos.pop(0) if self.pasos else "¿Cuál quieres cancelar?"
        uso = LLMUsageInfo(input_tokens=5, output_tokens=5)
        if isinstance(paso, tuple):
            nombre, args = paso
            return LLMResponse(content="", stop_reason="tool_use", model=self.model, usage=uso,
                               tool_calls=[LLMToolCall(id=f"call-{uuid.uuid4().hex[:6]}", name=nombre, arguments=args)])
        return LLMResponse(content=paso, stop_reason="end_turn", model=self.model, usage=uso)


async def _turno(conv: Any, modelo: _Guion, monkeypatch, texto: str) -> Any:  # type: ignore[no-untyped-def]
    from core.db.models import Message
    from core.orchestrator.loop import process_conversation
    from core.shared.tenant import tenant_scope

    async with _scope(conv.tenant_id) as s:
        s.add(Message(tenant_id=conv.tenant_id, conversation_id=conv.id, direction="inbound", sender_type="customer",
                      content=texto))
    monkeypatch.setattr("core.orchestrator.loop.resolve_provider", lambda *a, **k: modelo)
    async with tenant_scope(conv.tenant_id):
        resultado = await process_conversation(conv.id, texto)
    # La respuesta enviada: sin ella, un «sí» escrito no contesta ninguna petición.
    async with _scope(conv.tenant_id) as s:
        s.add(Message(tenant_id=conv.tenant_id, conversation_id=conv.id, direction="outbound", sender_type="agent",
                      content=resultado.text if resultado else ""))
    return resultado


def _peticiones(eventos: list[Any]) -> list[Any]:
    return [e for e in eventos if e.type == "confirmation_requested"]


async def test_un_identificador_invalido_no_deja_la_tarea_en_bucle(negocio: uuid.UUID, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """El modelo insiste turno tras turno con el título: nunca sale el texto fijo ni se pide el sí."""
    from core.kernel import confirmacion

    conv = await _conversacion(negocio)
    task = await _tarea(conv)
    modelo = _Guion()
    for i in range(3):
        modelo.pasos = [("actualizar_tarea", {"slots": {"item_id": MALO}}), ("cancelar_b", {"item_id": MALO})]
        resultado = await _turno(conv, modelo, monkeypatch, "cancela el de la luz" if i == 0 else "sí, confirmo")
        assert resultado is not None and resultado.text != confirmacion.sin_resumen().texto
        assert resultado.confirmacion is None

    assert not _peticiones(await _eventos(conv, task))
    assert "No pude armar el resumen de cancelar_b" in modelo.leido
    assert not [n for n, _ in LLAMADAS if n == "cancelar_b"]


async def test_con_el_error_el_modelo_corrige_y_sale_el_resumen(negocio: uuid.UUID, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    conv = await _conversacion(negocio)
    task = await _tarea(conv)
    modelo = _Guion()
    modelo.pasos = [
        ("actualizar_tarea", {"slots": {"item_id": MALO}}), ("cancelar_b", {"item_id": MALO}),
        ("listar_b", {}), ("actualizar_tarea", {"slots": {"item_id": BUENO}}), ("cancelar_b", {"item_id": BUENO}),
    ]
    resultado = await _turno(conv, modelo, monkeypatch, "cancela el de la luz")

    assert resultado is not None and resultado.confirmacion is not None
    assert "Pago de la luz" in resultado.text
    assert len(_peticiones(await _eventos(conv, task))) == 1


async def test_una_tarea_que_ya_estaba_en_bucle_sale(negocio: uuid.UUID, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """Tarea como la dejaba el motor anterior: en `cancelar`, con el título y la petición anulada."""
    from core.kernel import state

    conv = await _conversacion(negocio)
    task = await _tarea(conv)
    async with _scope(negocio) as s:
        for tipo, data, actor in (
            ("slot_set", {"slot": "item_id", "value": MALO, "source": "llm", "data_class": "public"}, "llm"),
            ("stage_entered", {"from_stage": "elegir", "to_stage": "cancelar"}, "kernel"),
            ("confirmation_requested", {"target": {"kind": "action", "name": "cancelar_b"}, "args_hash": "anulada"},
             "kernel"),
        ):
            await state.registrar(
                s, tenant_id=conv.tenant_id, conversation_id=conv.id, task_id=task, tipo=tipo, data=data, actor=actor,
            )
    modelo = _Guion()
    modelo.pasos = [
        ("cancelar_b", {"item_id": MALO}),
        ("actualizar_tarea", {"slots": {"item_id": BUENO}}), ("cancelar_b", {"item_id": BUENO}),
    ]
    resultado = await _turno(conv, modelo, monkeypatch, "sí")

    assert resultado is not None and resultado.confirmacion is not None
    assert "Pago de la luz" in resultado.text


async def test_un_resumen_que_no_se_puede_leer_no_pide_confirmacion(negocio: uuid.UUID, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from core.mcp.host import mcp_host

    async def roto(args: dict[str, Any], ctx: Any) -> Any:
        raise RuntimeError("base caída")

    monkeypatch.setitem(mcp_host._resumenes, "cancelar_b", (roto, PACK))
    conv = await _conversacion(negocio)
    task = await _tarea(conv)
    modelo = _Guion()
    modelo.pasos = [("actualizar_tarea", {"slots": {"item_id": BUENO}}), ("cancelar_b", {"item_id": BUENO})]
    resultado = await _turno(conv, modelo, monkeypatch, "cancela el de la luz")

    assert resultado is not None and resultado.confirmacion is None
    eventos = await _eventos(conv, task)
    assert not _peticiones(eventos)
    assert not [e for e in eventos if e.type == "slot_cleared"]
    assert "No pude armar el resumen" not in modelo.leido
    assert not [n for n, _ in LLAMADAS if n == "cancelar_b"]


async def test_un_si_ya_dado_vale_si_el_resumen_vuelve_identico(negocio: uuid.UUID, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """La negación no registra nada: con el mismo resumen se ejecuta lo que el cliente vio (ADR-0113)."""
    from core.mcp.host import mcp_host

    async def vacio(args: dict[str, Any], ctx: Any) -> Any:
        return None

    conv = await _conversacion(negocio)
    await _tarea(conv)
    modelo = _Guion()
    modelo.pasos = [("actualizar_tarea", {"slots": {"item_id": BUENO}}), ("cancelar_b", {"item_id": BUENO})]
    await _turno(conv, modelo, monkeypatch, "cancela el de la luz")

    with monkeypatch.context() as sin:
        sin.setitem(mcp_host._resumenes, "cancelar_b", (vacio, PACK))
        modelo.pasos = [("confirmar_tarea", {}), ("cancelar_b", {"item_id": BUENO})]
        await _turno(conv, modelo, monkeypatch, "sí, confirmo")
    assert not [n for n, _ in LLAMADAS if n == "cancelar_b"]

    modelo.pasos = [("cancelar_b", {"item_id": BUENO})]
    await _turno(conv, modelo, monkeypatch, "¿ya?")
    assert [n for n, _ in LLAMADAS if n == "cancelar_b"] == ["cancelar_b"]


async def test_un_si_a_una_peticion_anulada_no_ejecuta(negocio: uuid.UUID, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from core.kernel import state

    conv = await _conversacion(negocio)
    task = await _tarea(conv)
    async with _scope(negocio) as s:
        for tipo, data, actor in (
            ("slot_set", {"slot": "item_id", "value": MALO, "source": "llm", "data_class": "public"}, "llm"),
            ("stage_entered", {"from_stage": "elegir", "to_stage": "cancelar"}, "kernel"),
            ("confirmation_requested", {"target": {"kind": "action", "name": "cancelar_b"}, "args_hash": "anulada"},
             "kernel"),
        ):
            await state.registrar(
                s, tenant_id=conv.tenant_id, conversation_id=conv.id, task_id=task, tipo=tipo, data=data, actor=actor,
            )
    modelo = _Guion()
    modelo.pasos = [("confirmar_tarea", {}), ("cancelar_b", {"item_id": MALO})]
    await _turno(conv, modelo, monkeypatch, "sí, confirmo")

    assert not [n for n, _ in LLAMADAS if n == "cancelar_b"]
