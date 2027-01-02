"""La visita se confirma con un solo «Sí» (segunda adenda 2026-12-22 de ADR-0050): el bucle entero con LLM falso, las
acciones reales del pack y la agenda real. Reproduce la conversación del chat web en la que se pidieron dos.

Requiere el stack local (Postgres + Redis) y `AGENT_CORE_INTEGRATION=1`.
"""

from __future__ import annotations

import asyncio
import json
import os
import types
import uuid
from datetime import UTC, datetime, timedelta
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

HORAS = json.dumps({d: "09:00-18:00" for d in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")})
TITULO = "Apartamento con balcón y vista a la ciudad en Palermo"
DISPONIBILIDAD, AGENDAR = "inmo_disponibilidad_visita", "inmo_agendar_visita"


class _Guion:
    """El modelo: cada vuelta es una llamada `(tool, args)` o el texto final. Falla si se le llama de más."""

    provider_name = "fake"
    pricing_per_mtok = (0.0, 0.0)

    def __init__(self, *vueltas: tuple[str, dict[str, Any]] | str) -> None:
        self.vueltas = list(vueltas)
        self.prompts: list[str] = []

    async def generate(self, **k: Any) -> Any:
        self.prompts.append("\n".join(str(b) for b in k["system_blocks"]))
        assert self.vueltas, "no se esperaba otra llamada al modelo"
        vuelta = self.vueltas.pop(0)
        fijo = {"model": "fake", "latency_ms": 1, "usage": types.SimpleNamespace(input_tokens=5, output_tokens=5)}
        if isinstance(vuelta, str):
            return types.SimpleNamespace(stop_reason="end_turn", content=vuelta, tool_calls=[], **fijo)
        llamada = types.SimpleNamespace(id=f"c{uuid.uuid4().hex[:6]}", name=vuelta[0], arguments=dict(vuelta[1]))
        return types.SimpleNamespace(stop_reason="tool_use", content="", tool_calls=[llamada], **fijo)

    def estimate_cost_usd(self, *_a: Any) -> float:
        return 0.0


class Chat:
    def __init__(self, tid: uuid.UUID, conv: uuid.UUID, cliente: uuid.UUID, mp: pytest.MonkeyPatch) -> None:
        self.tid, self.conv, self.cliente, self.mp = tid, conv, cliente, mp
        self.reloj = datetime.now(UTC)

    async def guardar(self, direccion: str, contenido: str, autor: str, interactivo: Any = None) -> None:
        from core.db.session import get_session
        from core.shared.tenant import tenant_scope

        self.reloj += timedelta(seconds=1)
        async with tenant_scope(self.tid), get_session() as s:
            await s.execute(
                text("insert into messages (id, tenant_id, conversation_id, direction, sender_type, content, interactive,"
                     " status, created_at) values (:i, :t, :c, :d, :s, :x, cast(:n as jsonb), 'sent', :w)"),
                {"i": uuid.uuid4(), "t": self.tid, "c": self.conv, "d": direccion, "s": autor, "x": contenido,
                 "n": json.dumps(interactivo) if interactivo else None, "w": self.reloj},
            )

    async def dice(self, mensaje: str, *vueltas: Any) -> str:
        """El cliente escribe, el turno corre con ese guion y la respuesta sale. Devuelve la respuesta."""
        from core.orchestrator.loop import process_conversation
        from core.shared.tenant import tenant_scope

        self.guion = guion = _Guion(*vueltas)
        self.mp.setattr("core.orchestrator.loop.resolve_provider", lambda *a, **k: guion)
        await self.guardar("inbound", mensaje, "customer")
        async with tenant_scope(self.tid):
            resultado = await process_conversation(self.conv, mensaje)
        assert resultado is not None and not resultado.escalated, resultado
        assert not guion.vueltas, f"el modelo no usó: {guion.vueltas}"
        await self.guardar("outbound", resultado.text, "agent")
        return resultado.text

    async def visitas(self) -> list[Any]:
        from pack_inmobiliario.models import Visita
        from sqlalchemy import select

        from core.db.session import get_session
        from core.shared.tenant import tenant_scope

        async with tenant_scope(self.tid), get_session() as s:
            return list((await s.execute(select(Visita))).scalars())

    async def ofrecidos(self) -> list[datetime]:
        from pack_inmobiliario.visitas import ultima_oferta

        from core.mcp.types import ToolContext
        from core.shared.tenant import tenant_scope

        async with tenant_scope(self.tid):
            oferta = await ultima_oferta(ToolContext(self.conv, self.cliente, "k", "web"))
        assert oferta is not None
        return oferta.horarios


@pytest.fixture
async def chat(monkeypatch: pytest.MonkeyPatch) -> Any:
    from _api_helpers import ADMIN_EMAIL
    from _habilidades import onboard_tenant
    from _turno_sin_release import instalar
    from pack_calendar.capability import PackCalendarScheduling
    from pack_inmobiliario import visitas
    from pack_inmobiliario.models import Inmueble
    from pack_inmobiliario.suprimir import clave_redis

    from core.db.models import Conversation, Customer
    from core.db.session import get_session
    from core.memory.working import get_redis
    from core.plugin_manager import plugin_manager
    from core.scheduling import scheduling_registry
    from core.shared.tenant import tenant_scope
    from core.tenants import deactivate_tenant, purge_tenant

    scheduling_registry.register("pack_calendar", PackCalendarScheduling())
    slug = f"preg-{uuid.uuid4().hex[:8]}"
    tid, _ = await onboard_tenant(
        name=f"Pregunta {slug}", slug=slug, packs=["pack_calendar", "pack_inmobiliario"], admin_email=ADMIN_EMAIL,
        sembrar_ejemplos=False,
    )
    async with tenant_scope(tid):
        await plugin_manager.save_config("pack_calendar", {
            "source": "interno", "business_hours": HORAS, "timezone": "America/Bogota", "slot_minutes": 60,
            "buffer_minutes": 0, "event_duration_minutes": 60,
        })
        async with get_session() as s:
            cliente = Customer(tenant_id=tid, channel="web", external_id=f"web-{slug}", name="Cli")
            inmueble = Inmueble(
                codigo=slug, titulo=TITULO, operacion="arriendo", tipo="apartamento", canon_mensual=1_850_000,
                habitaciones=3, barrio_texto="Palermo", ciudad="Manizales", lat=5.0689, lng=-75.5174,
                direccion="Carrera 23 # 45-67", estado_comercial="publicado",
            )
            s.add_all([cliente, inmueble])
            await s.flush()
            conv = Conversation(tenant_id=tid, customer_id=cliente.id, channel="web")
            s.add(conv)
            await s.flush()
            ids = conv.id, cliente.id, inmueble.id
        await get_redis().set(clave_redis(tid, ids[0], "inmuebles_mostrados"), json.dumps([str(ids[2])]), ex=600)
    c = Chat(tid, ids[0], ids[1], monkeypatch)

    async def lista(_ctx: Any, config: Any, horarios: list[datetime]) -> bool:
        # Lo que deja `sender.send_interactive_to_conversation`: el cuerpo en `content` y las filas aparte.
        filas = [{"id": f"vis:{n}", "title": visitas.titulo_fila(h)} for n, h in enumerate(horarios, start=1)]
        await c.guardar("outbound", config.texto_lista_horarios, "agent", {"type": "list", "rows": filas})
        return True

    monkeypatch.setattr(visitas, "_enviar_lista", lista)
    instalar(monkeypatch)
    yield c
    scheduling_registry.unregister("pack_calendar")
    await deactivate_tenant(str(tid))
    await purge_tenant(str(tid), f"ELIMINAR {slug}")


async def _ve_horarios(chat: Chat, args: dict[str, Any] | None = None) -> None:
    await chat.dice("¿Cuándo lo puedo ver?", (DISPONIBILIDAD, args or {"indice": 1}), "Elige el horario que te sirva.")


def _por_confirmar(prompt: str) -> str:
    """El bloque de la acción por confirmar del prompt, o "" si no está."""
    from core.kernel.confirmacion_pendiente import textos

    encabezado = textos()["encabezado"]
    return prompt.split(encabezado, 1)[1][:2000] if encabezado in prompt else ""


async def test_un_solo_si_agenda_la_visita(chat: Chat) -> None:
    from pack_inmobiliario.visitas import etiqueta

    await _ve_horarios(chat)
    primero = (await chat.ofrecidos())[0]

    pregunta = await chat.dice("El primer horario")  # sin modelo: la pregunta la escribe el servidor

    assert pregunta == f"Visita a {TITULO}: {etiqueta(primero)} ¿Confirmas?"
    assert await chat.visitas() == []

    cierre = await chat.dice("Sí", "¡Perfecto!")  # el modelo solo escribe el cierre
    assert AGENDAR not in _por_confirmar(chat.guion.prompts[0])  # y no se le pide repetir la acción

    visitas = await chat.visitas()
    assert len(visitas) == 1 and visitas[0].inicio == primero and "quedó para el" in cierre
    assert ".." not in pregunta + cierre


async def test_si_el_modelo_llama_la_accion_la_pregunta_tambien_es_del_sistema(chat: Chat) -> None:
    await _ve_horarios(chat)

    pregunta = await chat.dice("me quedaría mejor el que va de primero", (AGENDAR, {"indice": 1, "horario": 1}),
                               "Perfecto, para visitar el apartamento de Palermo. ¿Confirmas?")

    assert pregunta.startswith(f"Visita a {TITULO}:")
    await chat.dice("Sí", "¡Listo!")
    assert len(await chat.visitas()) == 1


async def test_un_no_o_una_duda_no_agenda(chat: Chat) -> None:
    await _ve_horarios(chat)
    await chat.dice("1")
    await chat.dice("Sí, pero ¿aceptan mascotas?", "Déjame confirmarlo con el equipo.")
    await chat.dice("Sí", "¿Seguimos con la visita?")  # ese «sí» ya no contesta la pregunta de la visita
    assert await chat.visitas() == []


async def test_si_el_horario_se_ocupa_se_vuelve_a_preguntar(chat: Chat) -> None:
    from core.scheduling import scheduling_registry
    from core.shared.tenant import tenant_scope

    await _ve_horarios(chat)
    ocupado = (await chat.ofrecidos())[0]
    await chat.dice("1")
    async with tenant_scope(chat.tid):
        agenda = await scheduling_registry.para(solicitante="pack_cobranza")
        assert agenda is not None
        await agenda.reservar(customer_id=chat.cliente, admin_id=None, inicio=ocupado, duracion=60, titulo="Otra",
                              ref_local="x:1", idempotency_key="k-x")

    await chat.dice("Sí", "Ese horario se acaba de ocupar; elige otro.")
    nuevo = (await chat.ofrecidos())[0]
    assert await chat.visitas() == [] and nuevo != ocupado

    await chat.dice("1")
    assert await chat.visitas() == []  # la misma posición es otra hora: se pregunta de nuevo
    await chat.dice("Sí", "¡Listo!")
    assert [v.inicio for v in await chat.visitas()] == [nuevo]


async def test_si_la_lista_cambio_el_si_no_agenda_otra_hora(chat: Chat) -> None:
    from pack_inmobiliario import visitas
    from sqlalchemy import select

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    await _ve_horarios(chat)
    await chat.dice("1")
    async with tenant_scope(chat.tid):
        async with get_session() as s:
            inmueble = await s.scalar(select(visitas.Inmueble.id))
        await visitas._guardar_ofrecidos(chat.conv, inmueble, (await chat.ofrecidos())[1:])

    # El modelo repite los argumentos del pendiente: ahora son otra hora, así que se vuelve a preguntar.
    nueva = await chat.dice("Sí", (AGENDAR, {"indice": 1, "horario": 1}), "¡Agendada!")
    assert await chat.visitas() == []
    segundo = (await chat.ofrecidos())[1]
    assert nueva == f"Visita a {TITULO}: {visitas.etiqueta(segundo)} ¿Confirmas?"
    await chat.dice("Sí", "¡Listo!")
    assert [v.inicio for v in await chat.visitas()] == [segundo]


async def test_un_no_que_entra_justo_despues_del_si_detiene_la_visita(
    chat: Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    from core.kernel import pregunta_del_sistema

    await _ve_horarios(chat)
    await chat.dice("1")
    original, vistas = pregunta_del_sistema.aceptada, []

    async def con_no(*a: Any) -> Any:
        vistas.append(await original(*a))
        await chat.guardar("inbound", "no, espera, mejor otro día", "customer")
        return vistas[-1]

    monkeypatch.setattr(pregunta_del_sistema, "aceptada", con_no)
    await chat.dice("Sí", "Claro, ¿qué día te sirve?")
    assert vistas[0] is not None and await chat.visitas() == []


async def test_mover_la_visita_tambien_pide_un_solo_si(chat: Chat) -> None:
    await _ve_horarios(chat)
    await chat.dice("1")
    await chat.dice("Sí", "¡Listo!")
    await chat.dice("Quiero cambiarla", (DISPONIBILIDAD, {"visita": 1}), "Elige el nuevo horario.")
    nuevo = (await chat.ofrecidos())[1]

    pregunta = await chat.dice("la segunda opción")

    assert pregunta.startswith(f"Tu visita a {TITULO} pasaría al") and pregunta.endswith("¿Confirmas el cambio?")
    await chat.dice("Sí", "¡Listo!")
    visitas = await chat.visitas()
    assert len(visitas) == 1 and visitas[0].inicio == nuevo and visitas[0].estado == "reprogramada"


async def test_si_el_modelo_repite_la_accion_en_el_cierre_no_se_pregunta_otra_vez(chat: Chat) -> None:
    await _ve_horarios(chat)
    await chat.dice("1")
    cierre = await chat.dice("Sí", (AGENDAR, {"indice": 1, "horario": 1}), "¡Listo!")
    assert "¿Confirmas" not in cierre and len(await chat.visitas()) == 1

    await chat.dice("Quiero cambiarla", (DISPONIBILIDAD, {"visita": 1}), "Elige el nuevo horario.")
    nuevo = (await chat.ofrecidos())[1]
    await chat.dice("2")
    cierre = await chat.dice("Sí", ("inmo_reprogramar_visita", {"visita": 1, "horario": 2}), "¡Listo!")
    assert "¿Confirmas" not in cierre
    assert [v.inicio for v in await chat.visitas()] == [nuevo]


async def test_dos_turnos_con_el_mismo_si_agendan_una_vez(chat: Chat) -> None:
    from core.orchestrator.loop import process_conversation
    from core.shared.tenant import tenant_scope

    await _ve_horarios(chat)
    await chat.dice("1")
    await chat.guardar("inbound", "Sí", "customer")
    chat.mp.setattr("core.orchestrator.loop.resolve_provider", lambda *a, **k: _Guion("¡Listo!"))

    async def turno() -> Any:
        async with tenant_scope(chat.tid):
            return await process_conversation(chat.conv, "Sí")

    await asyncio.gather(turno(), turno(), return_exceptions=True)
    assert len(await chat.visitas()) == 1


async def test_con_una_tarea_en_foco_no_interviene(chat: Chat, monkeypatch: pytest.MonkeyPatch) -> None:
    from core.kernel import pregunta_del_sistema
    from core.kernel.procedures.ejecucion import ContextoMotor

    await _ve_horarios(chat)

    async def nunca(*_a: Any) -> None:
        raise AssertionError("con una tarea en foco confirma el motor")

    for nombre in ("elegida", "aceptada", "redactada"):
        monkeypatch.setattr(pregunta_del_sistema, nombre, nunca)
    monkeypatch.setattr(ContextoMotor, "en_foco", property(lambda _s: True))
    assert "¿Confirmas" not in await chat.dice("1", "Sigamos con lo que estábamos.")


async def test_en_la_prueba_del_panel_tambien_pregunta_el_sistema(chat: Chat) -> None:
    """Sin crear nada: horarios de ejemplo guardados en el sandbox. Allí la lista la escribe el modelo."""
    from pack_inmobiliario import eleccion_visita, visitas
    from pack_inmobiliario.config import config_del_negocio
    from pack_inmobiliario.models import Inmueble
    from sqlalchemy import select

    from core.db.session import get_session
    from core.mcp.sandbox import SandboxPrueba
    from core.mcp.types import ToolContext
    from core.shared.tenant import tenant_scope

    async with tenant_scope(chat.tid):
        async with get_session() as s:
            assert await s.scalar(select(Inmueble.id)) is not None
        ctx = ToolContext(chat.conv, chat.cliente, "k", "test")
        ctx.sandbox = SandboxPrueba(chat.tid, chat.conv)
        r = await visitas.disponibilidad_simulada({"indice": 1}, ctx, await config_del_negocio())
        lista = "\n".join(f"{h['n']}. {h['etiqueta']}" for h in r["horarios"])
        args = await eleccion_visita.AGENDAR.elegir(ctx, "El primer horario", lista)
        assert args == {"indice": 1, "horario": 1}
        assert await eleccion_visita.REPROGRAMAR.elegir(ctx, "El primer horario", lista) is None
        pregunta = await eleccion_visita.AGENDAR.redactar(args, ctx)
    assert pregunta == f"Visita a {TITULO}: {r['horarios'][0]['etiqueta']} ¿Confirmas?"
