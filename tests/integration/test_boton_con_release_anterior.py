"""El botón «Confirmar» con la release del turno: el agente está publicado con una versión del procedimiento y el
servidor ya trae otra (lo normal tras un despliegue, hasta que se republica). Antes se evaluaba con las definiciones del
servidor, no encontraba la tarea y el toque se perdía. Entra por el consumer, sin llamar al modelo."""

from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from test_enrutamiento_especialistas import (
    CITA,
    _con_dos_especialistas,
    _conversacion,
    _por_defecto,
    _proceso,  # noqa: F401  (fixture de módulo: packs y tools del proceso)
    _publicar_release,
    _sql,
    _turno_con_resultado,
)

pytestmark = [
    pytest.mark.aislamiento,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]


def _servidor_con_otra_version(monkeypatch: Any) -> None:
    """El binario pasa a traer `agendar_cita` en otra versión menor; la release sigue con la suya."""
    from core.mcp.host import mcp_host

    nuevos = {
        pack: [
            p.model_copy(update={"version": f"{p.version.split('.')[0]}.99.0"}, deep=True) if p.id == CITA else p for p in procs
        ]
        for pack, procs in mcp_host.get_procedures().items()
    }
    assert any(p.id == CITA for procs in nuevos.values() for p in procs)
    monkeypatch.setattr(mcp_host, "get_procedures", lambda: nuevos)


async def _tocar(tid: uuid.UUID, cid: uuid.UUID, conv: uuid.UUID, payload: str, monkeypatch: Any) -> None:
    """El toque, por el consumer de verdad. El turno del modelo que sigue no corre."""
    from core.orchestrator import consumer
    from core.shared.tenant import tenant_scope

    async def _sin_turno(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(consumer, "process_conversation", _sin_turno)
    monkeypatch.setattr(consumer, "schedule_debounce", _sin_turno)
    monkeypatch.setattr(consumer, "entregar", _sin_turno)
    ((externo,),) = await _sql(
        tid, "select cu.external_id from customers cu join conversations c on c.customer_id = cu.id where c.id = :c", c=conv
    )
    ((negocio,),) = await _sql(tid, "select external_id from channel_connections where id = :c", c=cid)
    async with tenant_scope(tid):
        await consumer._handle_inbound_scoped(
            {
                "channel": "instagram",
                "provider": "meta",
                "connection_id": str(cid),
                "business_external_id": negocio,
                "customer_external_id": externo,
                "external_message_id": f"m-{uuid.uuid4().hex}",
                "content": "Confirmar",
                "interactive_id": payload,
            }
        )


async def _cita_por_confirmar(monkeypatch: Any) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, str, dict[str, Any]]:
    tid, cid, _ = await _con_dos_especialistas()
    ((agenda,),) = await _sql(tid, "select id from agents where key = 'agenda'")
    # Con la acción de agendar en la versión publicada y Agenda por defecto.
    from core.agents import versiones
    from core.kernel.procedures import catalogo_de_acciones
    from core.plugin_manager import plugin_manager
    from core.shared.tenant import tenant_scope

    catalogo = catalogo_de_acciones(plugin_manager.scan())
    async with tenant_scope(tid):
        borrador = await versiones.obtener_borrador(tid, agenda)
        contenido = dict(borrador.content)
        contenido["tools"] = [*contenido["tools"], {"tool": "create_calendar_event", "enabled": True}]
        await versiones.guardar_borrador(tid, agenda, contenido, borrador.lock_version, catalogo=catalogo)
        await versiones.publicar(tid, agenda, catalogo=catalogo)
    await _por_defecto(tid, cid, agenda)
    await _publicar_release(tid, cid)

    conv = await _conversacion(tid, cid)
    dia = (datetime.now(ZoneInfo("America/Bogota")) + timedelta(days=7)).date().isoformat()
    args = {"title": "Cita con Ana", "start_datetime": f"{dia}T10:00:00", "attendee_email": "ana@example.com"}
    _, resultado = await _turno_con_resultado(tid, conv, monkeypatch, [
        ("iniciar_procedimiento", {"procedure_id": CITA}),
        ("list_appointment_types", {}),
        ("actualizar_tarea", {"slots": {"start_datetime": args["start_datetime"], "attendee_email": "ana@example.com"}}),
        ("create_calendar_event", args),
        "¿Confirmas?",
    ], "quiero una cita, soy Ana, mi correo es ana@example.com")
    assert resultado is not None and resultado.confirmacion is not None
    return tid, cid, conv, resultado.confirmacion.confirmacion.payload, args


async def _confirmaciones(tid: uuid.UUID, conv: uuid.UUID) -> int:
    ((n,),) = await _sql(
        tid,
        "select count(*) from task_events e join conversation_tasks t on t.id = e.task_id "
        "where t.conversation_id = :c and e.type = 'confirmed'",
        c=conv,
    )
    return int(n)


async def test_el_boton_confirma_aunque_el_servidor_traiga_otra_version(monkeypatch: Any) -> None:
    tid, cid, conv, payload, _ = await _cita_por_confirmar(monkeypatch)
    with monkeypatch.context() as m:
        _servidor_con_otra_version(m)
        await _tocar(tid, cid, conv, payload, m)
        assert await _confirmaciones(tid, conv) == 1
    decisiones = await _sql(tid, "select release_id from core_decisions where conversation_id = :c", c=conv)
    assert all(r is not None for (r,) in decisiones), "el toque no deja una decisión sin release"


async def test_lo_que_el_cliente_ya_rechazo_no_se_confirma_con_el_boton(monkeypatch: Any) -> None:
    tid, cid, conv, payload, _ = await _cita_por_confirmar(monkeypatch)
    await _turno_con_resultado(tid, conv, monkeypatch, ["Claro, ¿qué cambiamos?"], "no, mejor no")
    with monkeypatch.context() as m:
        _servidor_con_otra_version(m)
        await _tocar(tid, cid, conv, payload, m)
        assert await _confirmaciones(tid, conv) == 0


async def test_con_la_version_retirada_entre_el_resumen_y_el_toque_no_confirma(monkeypatch: Any) -> None:
    """La conversación pasa a la release activa y la tarea se revalida: lo que se iba a confirmar ya no está vigente."""
    tid, cid, conv, payload, _ = await _cita_por_confirmar(monkeypatch)
    ((activa,),) = await _sql(tid, "select active_release_id from channel_connections where id = :c", c=cid)
    from core.releases.promocion import rollback
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        await rollback(tid, cid, actor="test")
    await _sql(
        tid,
        "insert into release_events (id, tenant_id, connection_id, release_id, type, actor, data) "
        "values (:i, :t, :c, :r, 'invalid', 'test', '{}')",
        i=uuid.uuid4(), t=tid, c=cid, r=activa,
    )
    await _tocar(tid, cid, conv, payload, monkeypatch)
    assert await _confirmaciones(tid, conv) == 0
