"""Simuladores de los recordatorios para la prueba del panel (HU-ARCH-14, HU-PERS-06).

En el canal `test` los recordatorios quedan en el sandbox (Redis, por negocio y conversación); no se escribe en la
tabla real. Validan con las mismas reglas que el handler real.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, time
from decimal import Decimal
from typing import Any

from core.mcp.sandbox import SandboxPrueba
from core.mcp.types import ToolContext
from core.shared.tiempo_negocio import hoy_del_negocio, zona_del_negocio
from pack_personal import avisado, reglas

ESPACIO = "personal_recordatorios"
NO_ENCONTRADO = {"error": "No encuentro ese recordatorio entre los tuyos."}


def _sandbox(context: ToolContext) -> SandboxPrueba:
    if context.sandbox is None:
        raise RuntimeError("El simulador del asistente personal requiere sandbox de prueba")
    return context.sandbox


def _ficha(rid: str, d: reglas.Datos) -> dict[str, Any]:
    return {
        "recordatorio_id": rid,
        "titulo": d.titulo,
        "fecha": d.fecha.isoformat(),
        "monto": float(d.monto) if d.monto is not None else None,
        "moneda": "COP" if d.monto is not None else None,
        "recurrencia": d.recurrencia,
        "aviso_dias_antes": d.aviso_dias_antes,
        "hora": d.hora.strftime("%H:%M"),
    }


async def vigente(context: ToolContext, rid: str) -> reglas.Datos | None:
    """El recordatorio vigente de la prueba con ese id, o None: de aquí sale el resumen de la confirmación."""
    f = await _sandbox(context).leer(ESPACIO, rid)
    if f is None or f.get("cancelado"):
        return None
    return reglas.Datos(
        titulo=f["titulo"],
        fecha=date.fromisoformat(f["fecha"]),
        monto=Decimal(str(f["monto"])) if f.get("monto") is not None else None,
        recurrencia=f["recurrencia"],
        aviso_dias_antes=f["aviso_dias_antes"],
        hora=time.fromisoformat(f["hora"]),
    )


async def simular_crear(arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
    sandbox = _sandbox(context)
    try:
        datos = reglas.validar(arguments, hoy=await hoy_del_negocio())
        avisado.al_programar(
            datos.fecha, datos.hora, datos.aviso_dias_antes, datos.recurrencia,
            zona=await zona_del_negocio(), ahora=datetime.now(UTC),
        )
    except reglas.ReglaError as exc:
        return {"error": str(exc)}
    rid = str(uuid.uuid4())
    ficha = _ficha(rid, datos)
    await sandbox.guardar(ESPACIO, rid, ficha)
    return {"registrado": True, **ficha}


async def simular_listar(arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
    filas = [f for f in await _sandbox(context).listar(ESPACIO) if not f.get("cancelado")]
    filas.sort(key=lambda f: str(f.get("fecha")))
    return {"recordatorios": filas, "total": len(filas)}


async def simular_cambiar(arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
    sandbox = _sandbox(context)
    rid = str(arguments.get("recordatorio_id") or "")
    actual = await sandbox.leer(ESPACIO, rid)
    if actual is None or actual.get("cancelado"):
        return dict(NO_ENCONTRADO)
    try:
        hoy = await hoy_del_negocio()
        if arguments.get("titulo") is not None:
            actual["titulo"] = reglas.titulo(arguments["titulo"])
        if arguments.get("fecha") is not None:
            actual["fecha"] = reglas.fecha(arguments["fecha"], hoy=hoy).isoformat()
        if arguments.get("monto") is not None:
            m = reglas.monto(arguments["monto"])
            actual["monto"], actual["moneda"] = (float(m), "COP") if m is not None else (None, None)
        if arguments.get("recurrencia") is not None:
            actual["recurrencia"] = reglas.recurrencia(arguments["recurrencia"])
        if arguments.get("aviso_dias_antes") is not None:
            actual["aviso_dias_antes"] = reglas.aviso(arguments["aviso_dias_antes"])
        if str(arguments.get("hora") or "").strip():
            actual["hora"] = reglas.hora(arguments["hora"]).strftime("%H:%M")
        reglas.cabe_aviso(actual.get("aviso_dias_antes", 0), actual.get("recurrencia", "ninguna"))
    except reglas.ReglaError as exc:
        return {"error": str(exc)}
    await sandbox.guardar(ESPACIO, rid, actual)
    return {"cambiado": True, **actual}


async def simular_cancelar(arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
    sandbox = _sandbox(context)
    rid = str(arguments.get("recordatorio_id") or "")
    actual = await sandbox.leer(ESPACIO, rid)
    if actual is None:
        return dict(NO_ENCONTRADO)
    if actual.get("cancelado"):
        return {"cancelado": True, "ya_estaba_cancelado": True, "recordatorio_id": rid}
    actual["cancelado"] = True
    await sandbox.guardar(ESPACIO, rid, actual)
    return {"cancelado": True, "recordatorio_id": rid, "titulo": actual.get("titulo")}
