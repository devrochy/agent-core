"""Simuladores de Agenda para la prueba del panel (HU-ARCH-14).

Las citas de la prueba viven en el sandbox de la conversación: no se crea
`pack_calendar_appointments`, no se escribe en Google Calendar y no se envía correo.
La disponibilidad y el catálogo de agendas/tipos se leen reales (solo lectura).
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import Any

from core.mcp.sandbox import SandboxPrueba
from core.mcp.types import ToolContext


async def _sandbox(context: ToolContext) -> SandboxPrueba:
    if context.sandbox is None:
        raise RuntimeError("El simulador de agenda requiere sandbox de prueba")
    return context.sandbox


async def _citas(context: ToolContext) -> list[dict[str, Any]]:
    return await (await _sandbox(context)).listar("appointments")


async def _chequear(
    arguments: dict[str, Any], context: ToolContext, inicio: datetime
) -> tuple[dict[str, Any] | None, datetime, datetime]:
    """Valida el horario contra la agenda REAL antes de simular (HU-CAL-02).

    El simulador no miraba la disponibilidad y la prueba del panel "agendaba" encima
    de un bloqueo. Devuelve `(rechazo, inicio, fin)`: el rechazo listo para el modelo
    (con `free_slots`/`next_days`) o `None` y el rango resuelto. Sin configuración del
    pack no hay agenda contra la que validar y se mantiene abierto.
    """
    from zoneinfo import ZoneInfo

    from pack_calendar import agendas
    from pack_calendar.skills import _MOTIVO_MSG, CalendarSkill

    skill = CalendarSkill()
    duracion = int(arguments.get("duration_minutes") or 0)
    try:
        config = await skill._tenant_config()
    except Exception:
        return None, inicio, inicio + timedelta(minutes=duracion or 30)
    if inicio.tzinfo is None:
        inicio = inicio.replace(tzinfo=ZoneInfo(config.timezone))
    tipo = await skill._appointment_type(arguments.get("appointment_type_id"))
    if duracion <= 0:
        duracion = int(getattr(tipo, "duration_minutes", 0) or 0) or config.event_duration_minutes
    fin = inicio + timedelta(minutes=duracion)
    lista, multi = await skill._agendas(config)
    agenda, error = await skill._elegir_agenda(
        arguments.get("calendar"), config, lista, multi, context, requerida=False
    )
    if error is not None:
        return error, inicio, fin
    cfg = agendas.config_de(agenda, config) if agenda is not None else config
    agenda_multi = agenda if multi else None
    conflict = await skill._validate_internal_slot(cfg, inicio, fin, agenda=agenda_multi)
    if conflict is None:
        return None, inicio, fin
    alternativas = await skill._sugerencias(cfg, context, inicio, duracion, agenda_multi)
    return {
        "status": "rejected",
        "reason": conflict,
        "message": _MOTIVO_MSG.get(conflict, "Horario inválido."),
        **alternativas,
    }, inicio, fin


async def simular_create_event(arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
    email = str(arguments.get("attendee_email") or "").strip()
    if not email:
        return {
            "error": "Falta el email del cliente: pedíselo antes de agendar (es obligatorio).",
            "status": "needs_data",
            "missing": ["attendee_email"],
        }
    start = str(arguments.get("start_datetime") or "")
    try:
        inicio = datetime.fromisoformat(start)
    except ValueError:
        return {"error": "La fecha/hora de la cita no es válida.", "status": "failed"}
    rechazo, inicio, fin = await _chequear(arguments, context, inicio)
    if rechazo is not None:
        return rechazo
    event_id = str(uuid.uuid4())
    cita = {
        "event_id": event_id,
        "title": str(arguments.get("title") or "Cita"),
        "start": inicio.isoformat(),
        "end": fin.isoformat(),
        "attendee_email": email,
        "status": "programada",
    }
    await (await _sandbox(context)).guardar("appointments", event_id, cita)
    return {
        "event_id": event_id,
        "status": "created",
        "inicio": inicio.isoformat(),
        "fin": fin.isoformat(),
        "email_sent": False,
        "email_reason": "simulado",
        "_safe_append": f"📅 Tu cita quedó agendada para el {inicio.isoformat()} (simulada).",
    }


async def simular_update_event(arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
    sandbox = await _sandbox(context)
    event_id = str(arguments.get("event_id") or "")
    cita = await sandbox.leer("appointments", event_id) if event_id else None
    if cita is None:
        return {"status": "not_found", "message": "No encontré una cita simulada para reagendar."}
    try:
        inicio = datetime.fromisoformat(str(arguments.get("start_datetime") or cita["start"]))
        anterior = datetime.fromisoformat(str(cita["start"]))
        fin_anterior = datetime.fromisoformat(str(cita.get("end") or cita["start"]))
    except (TypeError, ValueError):
        return {"error": "La fecha/hora de la cita no es válida.", "status": "failed"}
    # Conserva la duración de la cita simulada si el modelo no manda otra.
    previa = int((fin_anterior - anterior).total_seconds() // 60)
    args = {**arguments, "duration_minutes": int(arguments.get("duration_minutes") or previa or 0)}
    rechazo, inicio, fin = await _chequear(args, context, inicio)
    if rechazo is not None:
        return rechazo
    cita["start"] = inicio.isoformat()
    cita["end"] = fin.isoformat()
    cita["status"] = "reagendada"
    await sandbox.guardar("appointments", event_id, cita)
    return {
        "status": "updated",
        "event_id": event_id,
        "inicio": cita["start"],
        "email_sent": False,
        "_safe_append": f"📅 Tu cita quedó reagendada para el {cita['start']} (simulada).",
    }


async def simular_cancel_event(arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
    sandbox = await _sandbox(context)
    citas = await _citas(context)
    ids = [str(e) for e in (arguments.get("event_ids") or []) if str(e)]
    single = str(arguments.get("event_id") or "")
    if single:
        ids.append(single)
    cancel_all = bool(arguments.get("cancel_all"))
    canceladas: list[str] = []
    for cita in citas:
        if cancel_all or cita["event_id"] in ids:
            cita["status"] = "cancelada"
            await sandbox.guardar("appointments", cita["event_id"], cita)
            canceladas.append(cita["event_id"])
    if not canceladas:
        return {"status": "not_found", "message": "No encontré una cita simulada para cancelar."}
    return {
        "status": "cancelled",
        "cancelled": canceladas,
        "email_sent": False,
        "event_id": canceladas[0],
        "_safe_append": (
            "✅ Tu cita quedó cancelada (simulada)."
            if len(canceladas) == 1
            else f"✅ Tus {len(canceladas)} citas quedaron canceladas (simuladas)."
        ),
    }


async def simular_list_appointments(arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
    citas = [c for c in await _citas(context) if c.get("status") != "cancelada"]
    futuras = []
    for i, cita in enumerate(citas):
        futuras.append(
            {
                "index": i + 1,
                "event_id": cita["event_id"],
                "title": cita.get("title", "Cita"),
                "inicio": cita.get("start"),
                "ya_paso": False,
            }
        )
    return {"appointments": futuras, "total": len(futuras), "proximas": len(futuras)}


__all__ = [
    "simular_cancel_event",
    "simular_create_event",
    "simular_list_appointments",
    "simular_update_event",
]
